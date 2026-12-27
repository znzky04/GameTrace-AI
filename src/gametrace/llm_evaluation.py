import hashlib
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gametrace.llm import (
    DiagnosisClient,
    LLMError,
    LLMOutputError,
    LLMUnavailableError,
)
from gametrace.rules import analyze_rules
from gametrace.schemas import Diagnosis, FindingRead, GameEvent, ReviewStatus


class ExpectedDiagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str = Field(min_length=1)
    fault_category: str = Field(min_length=1)
    allowed_evidence_ids: list[str] = Field(min_length=1)
    required_evidence_ids: list[str] = Field(min_length=1)
    root_cause_terms: list[str] = Field(min_length=1)
    suggested_test_terms: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_non_empty_unique_values(self) -> "ExpectedDiagnosis":
        fields = (
            "allowed_evidence_ids",
            "required_evidence_ids",
            "root_cause_terms",
            "suggested_test_terms",
        )
        for field_name in fields:
            values = getattr(self, field_name)
            if any(not value.strip() for value in values):
                raise ValueError(f"{field_name} cannot contain blank values")
            if len(values) != len(set(values)):
                raise ValueError(f"{field_name} cannot contain duplicate values")
        if not set(self.required_evidence_ids).issubset(self.allowed_evidence_ids):
            raise ValueError("required_evidence_ids must be a subset of allowed_evidence_ids")
        return self


class LLMEvaluationCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1, max_length=128)
    release_version: str = Field(min_length=1, max_length=64)
    events: list[GameEvent] = Field(min_length=1)
    expected: ExpectedDiagnosis


class LLMEvaluationDataset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_version: Literal["llm-diagnosis-v1"]
    cases: list[LLMEvaluationCase] = Field(min_length=1)

    @model_validator(mode="after")
    def case_ids_must_be_unique(self) -> "LLMEvaluationDataset":
        case_ids = [case.case_id for case in self.cases]
        if len(case_ids) != len(set(case_ids)):
            raise ValueError("case_id values must be unique")
        return self


@dataclass(frozen=True)
class PreparedEvaluationCase:
    case: LLMEvaluationCase
    finding: FindingRead
    input_hash: str


class LLMEvaluationCaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    status: Literal[
        "validated",
        "succeeded",
        "error",
        "budget_skipped",
        "usage_skipped",
        "skipped_fail_fast",
    ]
    model: str | None
    prompt_version: str | None
    input_hash: str
    request_hash: str | None = None
    error_class: str | None = None
    error_message: str | None = None
    structured_success: bool | None = None
    category_consistent: bool | None = None
    citation_valid: bool | None = None
    required_evidence_coverage: float | None = None
    root_cause_term_coverage: float | None = None
    suggested_test_term_coverage: float | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_cny: float | None = None
    repair_used: bool | None = None
    retry_count: int | None = None
    total_tokens: int | None = None
    usage_complete: bool | None = None
    diagnosis: Diagnosis | None = None


class LLMEvaluationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_version: str
    dataset_hash: str
    generated_at: datetime
    run_mode: Literal["dry_run", "mock", "live"]
    is_publishable: bool
    model: str | None
    prompt_version: str | None
    dataset_case_count: int
    selected_case_count: int
    attempted_case_count: int
    succeeded_case_count: int
    error_case_count: int
    skipped_case_count: int
    stopped_early: bool
    last_completed_case_id: str | None
    stop_reason: Literal[
        "dry_run_complete",
        "completed",
        "max_cases_reached",
        "budget_exhausted",
        "usage_unavailable",
        "cost_unknown_after_error",
        "fail_fast",
    ]
    metrics_status: Literal["available", "unavailable"]
    metric_denominators: dict[str, int] | None
    structured_success_rate: float | None
    category_consistency: float | None
    citation_validity: float | None
    required_evidence_coverage: float | None
    root_cause_term_coverage: float | None
    suggested_test_term_coverage: float | None
    unsupported_claim_rate: None = None
    manual_review_status: Literal["pending"] = "pending"
    p50_latency_ms: float | None
    p95_latency_ms: float | None
    latency_sample_count: int
    total_input_tokens: int | None
    total_output_tokens: int | None
    total_tokens: int | None
    total_cost_cny: float | None
    usage_incomplete: bool
    cost_incomplete: bool
    max_budget_cny: float | None
    error_class_counts: dict[str, int]
    limitations: list[str]


class LLMEvaluationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: LLMEvaluationSummary
    cases: list[LLMEvaluationCaseResult]


def load_llm_dataset(path: Path) -> LLMEvaluationDataset:
    """Load a versioned dataset and reject unknown or malformed fields."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    return LLMEvaluationDataset.model_validate(payload)


def validate_llm_dataset(dataset: LLMEvaluationDataset) -> list[PreparedEvaluationCase]:
    """Verify each fixture produces exactly the single rule finding it declares."""
    return [_prepare_case(case) for case in dataset.cases]


def dry_run_llm_evaluation(
    dataset: LLMEvaluationDataset, *, max_cases: int | None = None
) -> LLMEvaluationReport:
    """Validate fixtures without calling a model or emitting simulated model metrics."""
    if max_cases is not None and max_cases < 0:
        raise ValueError("max_cases must be non-negative")
    all_prepared = validate_llm_dataset(dataset)
    prepared = all_prepared if max_cases is None else all_prepared[:max_cases]
    results = [
        LLMEvaluationCaseResult(
            case_id=item.case.case_id,
            status="validated",
            model=None,
            prompt_version=None,
            input_hash=item.input_hash,
        )
        for item in prepared
    ]
    summary = LLMEvaluationSummary(
        dataset_version=dataset.dataset_version,
        dataset_hash=_dataset_hash(dataset),
        generated_at=datetime.now(UTC),
        run_mode="dry_run",
        is_publishable=False,
        model=None,
        prompt_version=None,
        dataset_case_count=len(dataset.cases),
        selected_case_count=len(prepared),
        attempted_case_count=0,
        succeeded_case_count=0,
        error_case_count=0,
        skipped_case_count=0,
        stopped_early=False,
        last_completed_case_id=None,
        stop_reason="dry_run_complete",
        metrics_status="unavailable",
        metric_denominators=None,
        structured_success_rate=None,
        category_consistency=None,
        citation_validity=None,
        required_evidence_coverage=None,
        root_cause_term_coverage=None,
        suggested_test_term_coverage=None,
        p50_latency_ms=None,
        p95_latency_ms=None,
        latency_sample_count=0,
        total_input_tokens=None,
        total_output_tokens=None,
        total_tokens=None,
        total_cost_cny=None,
        usage_incomplete=False,
        cost_incomplete=False,
        max_budget_cny=None,
        error_class_counts={},
        limitations=[
            "Dry-run validates dataset schema, rule truth, and input hashes only.",
            "No model was called; model quality, latency, token, and cost metrics are unavailable.",
            "Unsupported claims require manual review and are not scored automatically.",
        ],
    )
    return LLMEvaluationReport(summary=summary, cases=results)


async def evaluate_llm_dataset(
    dataset: LLMEvaluationDataset,
    client: DiagnosisClient,
    *,
    run_mode: Literal["mock", "live"],
    max_cases: int | None = None,
    max_budget_cny: float | None = None,
    fail_fast: bool = False,
) -> LLMEvaluationReport:
    """Evaluate evidence-grounded diagnoses with explicit case and budget limits."""
    if max_cases is not None and max_cases < 0:
        raise ValueError("max_cases must be non-negative")
    if max_budget_cny is not None and max_budget_cny < 0:
        raise ValueError("max_budget_cny must be non-negative")

    all_prepared = validate_llm_dataset(dataset)
    selected = all_prepared if max_cases is None else all_prepared[:max_cases]
    results: list[LLMEvaluationCaseResult] = []
    total_cost = 0.0
    stop_reason: str | None = None

    for index, prepared in enumerate(selected):
        if max_budget_cny is not None and total_cost >= max_budget_cny:
            stop_reason = "budget_exhausted"
            results.extend(
                _skipped_results(
                    selected[index:], client, status="budget_skipped", reason=stop_reason
                )
            )
            break

        started = time.perf_counter()
        request_hash = _request_hash(client, prepared)
        try:
            model_result = await client.diagnose(prepared.finding, prepared.case.events)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - started) * 1000)
            error_class = (
                _classify_llm_error(exc) if isinstance(exc, LLMError) else "internal_error"
            )
            error_message = (
                str(exc)
                if isinstance(exc, LLMError)
                else f"Unexpected diagnosis client error: {type(exc).__name__}"
            )
            results.append(
                LLMEvaluationCaseResult(
                    case_id=prepared.case.case_id,
                    status="error",
                    model=client.model,
                    prompt_version=client.prompt_version,
                    input_hash=prepared.input_hash,
                    request_hash=request_hash,
                    error_class=error_class,
                    error_message=error_message,
                    structured_success=False,
                    latency_ms=latency_ms,
                )
            )
            if run_mode == "live" or fail_fast:
                stop_reason = "cost_unknown_after_error" if run_mode == "live" else "fail_fast"
                results.extend(
                    _skipped_results(
                        selected[index + 1 :],
                        client,
                        status="usage_skipped" if run_mode == "live" else "skipped_fail_fast",
                        reason=stop_reason,
                    )
                )
                break
            continue

        expected = prepared.case.expected
        diagnosis = model_result.diagnosis
        allowed_ids = {evidence.event_id for evidence in prepared.finding.evidence}
        cited_ids = set(diagnosis.evidence_ids)
        required_ids = set(expected.required_evidence_ids)
        if model_result.estimated_cost_cny is not None:
            total_cost += model_result.estimated_cost_cny
        results.append(
            LLMEvaluationCaseResult(
                case_id=prepared.case.case_id,
                status="succeeded",
                model=client.model,
                prompt_version=client.prompt_version,
                input_hash=prepared.input_hash,
                request_hash=request_hash,
                structured_success=True,
                category_consistent=(diagnosis.fault_category == expected.fault_category),
                citation_valid=cited_ids.issubset(allowed_ids),
                required_evidence_coverage=_set_coverage(required_ids, cited_ids),
                root_cause_term_coverage=_term_coverage(
                    expected.root_cause_terms, diagnosis.root_cause
                ),
                suggested_test_term_coverage=_term_coverage(
                    expected.suggested_test_terms, "\n".join(diagnosis.suggested_tests)
                ),
                latency_ms=model_result.latency_ms,
                input_tokens=model_result.input_tokens,
                output_tokens=model_result.output_tokens,
                estimated_cost_cny=model_result.estimated_cost_cny,
                repair_used=model_result.repair_used,
                retry_count=model_result.retry_count,
                total_tokens=model_result.total_tokens,
                usage_complete=model_result.usage_complete,
                diagnosis=diagnosis,
            )
        )
        if run_mode == "live" and not model_result.usage_complete:
            stop_reason = "usage_unavailable"
            results.extend(
                _skipped_results(
                    selected[index + 1 :],
                    client,
                    status="usage_skipped",
                    reason=stop_reason,
                )
            )
            break

    if stop_reason is None:
        stop_reason = (
            "max_cases_reached"
            if max_cases is not None and len(selected) < len(all_prepared)
            else "completed"
        )

    summary = _summarize_model_results(
        dataset=dataset,
        run_mode=run_mode,
        selected_count=len(selected),
        results=results,
        stop_reason=stop_reason,
        max_budget_cny=max_budget_cny,
    )
    return LLMEvaluationReport(summary=summary, cases=results)


def write_llm_evaluation_results(
    report: LLMEvaluationReport,
    *,
    jsonl_path: Path,
    summary_path: Path,
) -> None:
    """Atomically replace per-case JSONL and summary JSON result files."""
    jsonl = "".join(
        json.dumps(item.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")) + "\n"
        for item in report.cases
    )
    summary = json.dumps(report.summary.model_dump(mode="json"), ensure_ascii=False, indent=2)
    _atomic_write_text(jsonl_path, jsonl)
    _atomic_write_text(summary_path, summary + "\n")


def _prepare_case(case: LLMEvaluationCase) -> PreparedEvaluationCase:
    findings = analyze_rules(case.events, case.release_version)
    if len(findings) != 1:
        raise ValueError(
            f"case {case.case_id!r} must produce exactly one rule finding; got {len(findings)}"
        )
    draft = findings[0]
    expected = case.expected
    actual_ids = {item.event_id for item in draft.evidence}
    expected_ids = set(expected.allowed_evidence_ids)
    if draft.rule_id != expected.rule_id:
        raise ValueError(
            f"case {case.case_id!r} expected rule {expected.rule_id!r}; got {draft.rule_id!r}"
        )
    if draft.category != expected.fault_category:
        raise ValueError(
            f"case {case.case_id!r} expected category {expected.fault_category!r}; "
            f"got {draft.category!r}"
        )
    if actual_ids != expected_ids:
        raise ValueError(
            f"case {case.case_id!r} evidence IDs differ: "
            f"expected {sorted(expected_ids)!r}, got {sorted(actual_ids)!r}"
        )

    finding = FindingRead(
        id=f"eval-finding-{case.case_id}",
        run_id=f"eval-run-{case.case_id}",
        fingerprint=draft.fingerprint,
        rule_id=draft.rule_id,
        category=draft.category,
        title=draft.title,
        severity=draft.severity,
        evidence=draft.evidence,
        diagnosis=None,
        review_status=ReviewStatus.UNREVIEWED,
        created_at=min(event.timestamp for event in case.events).astimezone(UTC),
    )
    return PreparedEvaluationCase(
        case=case,
        finding=finding,
        input_hash=_input_hash(finding, case.events),
    )


def _input_hash(finding: FindingRead, events: list[GameEvent]) -> str:
    by_id = {event.event_id: event for event in events}
    prompt_input = {
        "rule_finding": {
            "rule_id": finding.rule_id,
            "category": finding.category,
            "title": finding.title,
        },
        "allowed_evidence_ids": [item.event_id for item in finding.evidence],
        "untrusted_events": [
            by_id[item.event_id].model_dump(mode="json")
            for item in finding.evidence
            if item.event_id in by_id
        ],
    }
    encoded = json.dumps(
        prompt_input, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _skipped_results(
    prepared_cases: list[PreparedEvaluationCase],
    client: DiagnosisClient,
    *,
    status: Literal["budget_skipped", "usage_skipped", "skipped_fail_fast"],
    reason: str,
) -> list[LLMEvaluationCaseResult]:
    return [
        LLMEvaluationCaseResult(
            case_id=item.case.case_id,
            status=status,
            model=client.model,
            prompt_version=client.prompt_version,
            input_hash=item.input_hash,
            request_hash=_request_hash(client, item),
            error_class=reason,
            error_message="Model call was not attempted.",
        )
        for item in prepared_cases
    ]


def _summarize_model_results(
    *,
    dataset: LLMEvaluationDataset,
    run_mode: Literal["mock", "live"],
    selected_count: int,
    results: list[LLMEvaluationCaseResult],
    stop_reason: str,
    max_budget_cny: float | None,
) -> LLMEvaluationSummary:
    attempted = [item for item in results if item.status in {"succeeded", "error"}]
    succeeded = [item for item in results if item.status == "succeeded"]
    errors = [item for item in results if item.status == "error"]
    skipped = [
        item
        for item in results
        if item.status in {"budget_skipped", "usage_skipped", "skipped_fail_fast"}
    ]
    attempted_count = len(attempted)
    succeeded_count = len(succeeded)
    latencies = [item.latency_ms for item in attempted if item.latency_ms is not None]
    known_usage = [item for item in succeeded if item.usage_complete]
    known_totals = [item.total_tokens for item in succeeded if item.total_tokens is not None]
    known_costs = [
        item.estimated_cost_cny for item in succeeded if item.estimated_cost_cny is not None
    ]
    input_tokens = sum(item.input_tokens or 0 for item in known_usage)
    output_tokens = sum(item.output_tokens or 0 for item in known_usage)
    usage_incomplete = bool(errors) or len(known_usage) != succeeded_count
    cost_incomplete = bool(errors) or len(known_costs) != succeeded_count

    limitations = [
        "Structured success uses all attempted cases as its denominator.",
        (
            "Category consistency, citation, evidence, and keyword metrics use all attempted "
            "cases; failed outputs contribute zero."
        ),
        "Unsupported claims require manual review; unsupported_claim_rate is unavailable.",
        "Automatic-only runs are not publishable until the manual review is complete.",
    ]
    if attempted_count and len(latencies) != attempted_count:
        limitations.append("Some attempted cases have no latency sample.")
    if latencies and len(latencies) < 20:
        limitations.append("P95 latency is based on fewer than 20 samples and is unstable.")
    if usage_incomplete:
        limitations.append("Failed calls do not expose usage, so token totals may be incomplete.")
    if cost_incomplete:
        limitations.append("Failed calls do not expose cost, so total cost may be incomplete.")
    if max_budget_cny is not None:
        limitations.append(
            "Cost is known only after a response, so the final call may exceed the budget cap."
        )

    return LLMEvaluationSummary(
        dataset_version=dataset.dataset_version,
        dataset_hash=_dataset_hash(dataset),
        generated_at=datetime.now(UTC),
        run_mode=run_mode,
        is_publishable=False,
        model=next((item.model for item in results if item.model), None),
        prompt_version=next((item.prompt_version for item in results if item.prompt_version), None),
        dataset_case_count=len(dataset.cases),
        selected_case_count=selected_count,
        attempted_case_count=attempted_count,
        succeeded_case_count=succeeded_count,
        error_case_count=len(errors),
        skipped_case_count=len(skipped),
        stopped_early=stop_reason
        in {"budget_exhausted", "usage_unavailable", "cost_unknown_after_error", "fail_fast"},
        last_completed_case_id=succeeded[-1].case_id if succeeded else None,
        stop_reason=stop_reason,
        metrics_status="available" if attempted_count else "unavailable",
        metric_denominators={
            "structured_success_rate": attempted_count,
            "category_consistency": attempted_count,
            "citation_validity": attempted_count,
            "required_evidence_coverage": attempted_count,
            "root_cause_term_coverage": attempted_count,
            "suggested_test_term_coverage": attempted_count,
        },
        structured_success_rate=_rate(succeeded_count, attempted_count),
        category_consistency=_boolean_rate_over_attempts(
            succeeded, "category_consistent", attempted_count
        ),
        citation_validity=_boolean_rate_over_attempts(succeeded, "citation_valid", attempted_count),
        required_evidence_coverage=_average_over_attempts(
            succeeded, "required_evidence_coverage", attempted_count
        ),
        root_cause_term_coverage=_average_over_attempts(
            succeeded, "root_cause_term_coverage", attempted_count
        ),
        suggested_test_term_coverage=_average_over_attempts(
            succeeded, "suggested_test_term_coverage", attempted_count
        ),
        p50_latency_ms=_percentile(latencies, 0.50),
        p95_latency_ms=_percentile(latencies, 0.95),
        latency_sample_count=len(latencies),
        total_input_tokens=input_tokens if known_usage else None,
        total_output_tokens=output_tokens if known_usage else None,
        total_tokens=sum(known_totals) if known_totals else None,
        total_cost_cny=round(sum(known_costs), 8) if known_costs else None,
        usage_incomplete=usage_incomplete,
        cost_incomplete=cost_incomplete,
        max_budget_cny=max_budget_cny,
        error_class_counts=_error_counts(errors),
        limitations=limitations,
    )


def _classify_llm_error(error: LLMError) -> str:
    message = str(error).casefold()
    if isinstance(error, LLMUnavailableError):
        if "invalid json" in message:
            return "invalid_json"
        if "rate limit" in message or "429" in message:
            return "rate_limited"
        if "timed out" in message or "timeout" in message:
            return "timeout"
        if "network" in message:
            return "transport_error"
        if "http" in message:
            return "http_error"
        return "transport_error"
    if isinstance(error, LLMOutputError):
        for error_class in (
            "refusal",
            "empty_response",
            "invalid_json",
            "schema_invalid",
            "invalid_evidence",
        ):
            if message.startswith(f"{error_class}:"):
                return error_class
        return "schema_invalid"
    return "internal_error"


def _set_coverage(expected: set[str], actual: set[str]) -> float:
    return round(len(expected & actual) / len(expected), 4) if expected else 1.0


def _term_coverage(expected_terms: list[str], text: str) -> float:
    normalized = text.casefold()
    matched = sum(term.casefold() in normalized for term in expected_terms)
    return round(matched / len(expected_terms), 4) if expected_terms else 1.0


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _boolean_rate_over_attempts(
    results: list[LLMEvaluationCaseResult], field_name: str, attempted_count: int
) -> float | None:
    if not attempted_count:
        return None
    return round(sum(bool(getattr(item, field_name)) for item in results) / attempted_count, 4)


def _average_over_attempts(
    results: list[LLMEvaluationCaseResult], field_name: str, attempted_count: int
) -> float | None:
    if not attempted_count:
        return None
    values = [getattr(item, field_name) for item in results]
    numeric = [value for value in values if value is not None]
    return round(sum(numeric) / attempted_count, 4)


def _percentile(values: list[int], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = max(1, math.ceil(percentile * len(ordered)))
    return float(ordered[position - 1])


def _dataset_hash(dataset: LLMEvaluationDataset) -> str:
    encoded = json.dumps(
        dataset.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _request_hash(client: DiagnosisClient, prepared: PreparedEvaluationCase) -> str:
    cache_key = client.cache_key(prepared.finding, prepared.case.events)
    if len(cache_key) == 64 and all(character in "0123456789abcdef" for character in cache_key):
        return cache_key
    return hashlib.sha256(cache_key.encode()).hexdigest()


def _error_counts(errors: list[LLMEvaluationCaseResult]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in errors:
        error_class = item.error_class or "unknown"
        counts[error_class] = counts.get(error_class, 0) + 1
    return counts


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            temp_name = handle.name
        Path(temp_name).replace(path)
    finally:
        if temp_name is not None:
            Path(temp_name).unlink(missing_ok=True)
