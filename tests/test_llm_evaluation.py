import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gametrace.llm import LLMError, LLMResult
from gametrace.llm_evaluation import (
    LLMEvaluationCase,
    LLMEvaluationDataset,
    dry_run_llm_evaluation,
    evaluate_llm_dataset,
    load_llm_dataset,
    validate_llm_dataset,
    write_llm_evaluation_results,
)
from gametrace.schemas import Diagnosis, FindingRead, GameEvent


def _duplicate_case(index: int) -> LLMEvaluationCase:
    player = f"player-{index:04d}"
    quest = f"quest-{index}"
    events = [
        _event(
            index * 10 + offset,
            player_hash=player,
            event_id=f"case-{index}-event-{offset}",
            request_id=f"case-{index}-request-{offset}",
            attributes={"quest_id": quest, "amount": 100},
        )
        for offset in range(2)
    ]
    return LLMEvaluationCase.model_validate(
        {
            "case_id": f"duplicate-{index}",
            "release_version": "1.1.0",
            "events": [event.model_dump(mode="json") for event in events],
            "expected": {
                "rule_id": "R001_DUPLICATE_REWARD",
                "fault_category": "duplicate_reward",
                "allowed_evidence_ids": [event.event_id for event in events],
                "required_evidence_ids": [event.event_id for event in events],
                "root_cause_terms": ["duplicate", "idempotency"],
                "suggested_test_terms": ["retry"],
            },
        }
    )


def _event(
    index: int,
    *,
    player_hash: str,
    event_id: str,
    request_id: str,
    attributes: dict,
) -> GameEvent:
    return GameEvent(
        event_id=event_id,
        timestamp=datetime(2026, 10, 19, tzinfo=UTC) + timedelta(seconds=index),
        request_id=request_id,
        player_hash=player_hash,
        release_version="1.1.0",
        service="rewards",
        event_type="reward_granted",
        severity="info",
        latency_ms=20,
        status_code=200,
        attributes=attributes,
    )


def _dataset(size: int = 3) -> LLMEvaluationDataset:
    return LLMEvaluationDataset(
        dataset_version="llm-diagnosis-v1",
        cases=[_duplicate_case(index) for index in range(size)],
    )


class StubDiagnosisClient:
    model = "stub-model"
    prompt_version = "test-v1"

    def __init__(
        self,
        *,
        error_calls: set[int] | None = None,
        cost_cny: float = 0.6,
        usage_complete: bool = True,
    ):
        self.error_calls = error_calls or set()
        self.cost_cny = cost_cny
        self.usage_complete = usage_complete
        self.calls = 0

    async def diagnose(self, finding: FindingRead, events: list[GameEvent]) -> LLMResult:
        self.calls += 1
        if self.calls in self.error_calls:
            raise LLMError("stub failure")
        return LLMResult(
            diagnosis=Diagnosis(
                fault_category=finding.category,
                root_cause="Duplicate delivery indicates a missing idempotency guard.",
                evidence_ids=[item.event_id for item in finding.evidence],
                confidence="high",
                suggested_tests=["Retry the same reward request and assert one grant."],
            ),
            latency_ms=self.calls * 10,
            input_tokens=100,
            output_tokens=25,
            estimated_cost_cny=self.cost_cny if self.usage_complete else None,
            total_tokens=125 if self.usage_complete else None,
            usage_complete=self.usage_complete,
        )

    def cache_key(self, finding: FindingRead, events: list[GameEvent]) -> str:
        return f"{finding.id}-{len(events)}"


class BrokenDiagnosisClient(StubDiagnosisClient):
    async def diagnose(self, finding: FindingRead, events: list[GameEvent]) -> LLMResult:
        self.calls += 1
        raise AttributeError("unexpected provider shape")


def test_load_and_validate_dataset(tmp_path: Path):
    dataset = _dataset(1)
    path = tmp_path / "cases.json"
    path.write_text(dataset.model_dump_json(indent=2), encoding="utf-8")

    loaded = load_llm_dataset(path)
    prepared = validate_llm_dataset(loaded)

    assert loaded.dataset_version == "llm-diagnosis-v1"
    assert prepared[0].finding.rule_id == "R001_DUPLICATE_REWARD"
    assert len(prepared[0].input_hash) == 64


def test_rule_truth_mismatch_is_rejected():
    dataset = _dataset(1)
    dataset.cases[0].expected.allowed_evidence_ids = ["wrong-event"]
    dataset.cases[0].expected.required_evidence_ids = ["wrong-event"]

    with pytest.raises(ValueError, match="evidence IDs differ"):
        validate_llm_dataset(dataset)


def test_dry_run_never_calls_model_and_marks_metrics_unavailable():
    client = StubDiagnosisClient()

    report = dry_run_llm_evaluation(_dataset(2))

    assert client.calls == 0
    assert report.summary.metrics_status == "unavailable"
    assert report.summary.structured_success_rate is None
    assert report.summary.p50_latency_ms is None
    assert report.summary.total_tokens is None
    assert report.summary.total_cost_cny is None
    assert {item.status for item in report.cases} == {"validated"}


def test_model_evaluation_scores_successful_results():
    client = StubDiagnosisClient()

    report = asyncio.run(evaluate_llm_dataset(_dataset(2), client, run_mode="mock"))

    assert client.calls == 2
    assert report.summary.stop_reason == "completed"
    assert report.summary.attempted_case_count == 2
    assert report.summary.succeeded_case_count == 2
    assert report.summary.structured_success_rate == 1.0
    assert report.summary.category_consistency == 1.0
    assert report.summary.citation_validity == 1.0
    assert report.summary.required_evidence_coverage == 1.0
    assert report.summary.root_cause_term_coverage == 1.0
    assert report.summary.suggested_test_term_coverage == 1.0
    assert report.summary.p50_latency_ms == 10.0
    assert report.summary.p95_latency_ms == 20.0
    assert report.summary.total_tokens == 250
    assert report.summary.total_cost_cny == 1.2
    assert report.summary.unsupported_claim_rate is None
    assert report.summary.manual_review_status == "pending"
    assert report.summary.run_mode == "mock"
    assert report.summary.is_publishable is False
    assert len(report.summary.dataset_hash) == 64
    assert report.summary.latency_sample_count == 2


def test_llm_error_is_recorded_and_evaluation_continues():
    client = StubDiagnosisClient(error_calls={1})

    report = asyncio.run(evaluate_llm_dataset(_dataset(2), client, run_mode="mock"))

    assert client.calls == 2
    assert [item.status for item in report.cases] == ["error", "succeeded"]
    assert report.cases[0].error_class == "internal_error"
    assert report.summary.structured_success_rate == 0.5
    assert report.summary.category_consistency == 0.5
    assert report.summary.required_evidence_coverage == 0.5
    assert report.summary.error_case_count == 1
    assert report.summary.usage_incomplete is True
    assert report.summary.cost_incomplete is True


def test_unexpected_client_error_is_sanitized_and_recorded():
    client = BrokenDiagnosisClient()

    report = asyncio.run(evaluate_llm_dataset(_dataset(1), client, run_mode="mock"))

    assert report.cases[0].status == "error"
    assert report.cases[0].error_class == "internal_error"
    assert report.cases[0].error_message == "Unexpected diagnosis client error: AttributeError"


def test_budget_stops_before_next_call_and_marks_skipped_cases():
    client = StubDiagnosisClient(cost_cny=0.6)

    report = asyncio.run(
        evaluate_llm_dataset(_dataset(3), client, run_mode="mock", max_budget_cny=1.0)
    )

    assert client.calls == 2
    assert report.summary.stop_reason == "budget_exhausted"
    assert report.summary.attempted_case_count == 2
    assert report.summary.skipped_case_count == 1
    assert report.cases[-1].status == "budget_skipped"
    assert report.summary.total_cost_cny == 1.2
    assert any("may exceed" in item for item in report.summary.limitations)


def test_live_evaluation_stops_when_usage_is_unavailable():
    client = StubDiagnosisClient(usage_complete=False)

    report = asyncio.run(evaluate_llm_dataset(_dataset(2), client, run_mode="live"))

    assert client.calls == 1
    assert report.summary.stop_reason == "usage_unavailable"
    assert report.summary.stopped_early is True
    assert report.summary.usage_incomplete is True
    assert report.summary.cost_incomplete is True
    assert report.summary.total_cost_cny is None
    assert report.cases[1].status == "usage_skipped"


def test_live_evaluation_stops_after_error_with_unknown_cost():
    client = StubDiagnosisClient(error_calls={1})

    report = asyncio.run(evaluate_llm_dataset(_dataset(2), client, run_mode="live"))

    assert client.calls == 1
    assert report.summary.stop_reason == "cost_unknown_after_error"
    assert report.summary.stopped_early is True
    assert report.summary.cost_incomplete is True
    assert report.cases[1].status == "usage_skipped"


def test_max_cases_limits_selection():
    client = StubDiagnosisClient()

    report = asyncio.run(evaluate_llm_dataset(_dataset(3), client, run_mode="mock", max_cases=1))

    assert client.calls == 1
    assert report.summary.selected_case_count == 1
    assert report.summary.attempted_case_count == 1
    assert report.summary.skipped_case_count == 0
    assert report.summary.stop_reason == "max_cases_reached"
    assert len(report.cases) == 1


def test_fail_fast_stops_after_first_error():
    client = StubDiagnosisClient(error_calls={1})

    report = asyncio.run(evaluate_llm_dataset(_dataset(3), client, run_mode="mock", fail_fast=True))

    assert client.calls == 1
    assert report.summary.stop_reason == "fail_fast"
    assert report.summary.error_case_count == 1
    assert report.summary.skipped_case_count == 2
    assert [item.status for item in report.cases] == [
        "error",
        "skipped_fail_fast",
        "skipped_fail_fast",
    ]


def test_result_files_are_valid_and_replace_existing_content(tmp_path: Path):
    report = dry_run_llm_evaluation(_dataset(2))
    jsonl_path = tmp_path / "details.jsonl"
    summary_path = tmp_path / "summary.json"
    jsonl_path.write_text("old partial data", encoding="utf-8")
    summary_path.write_text("old partial data", encoding="utf-8")

    write_llm_evaluation_results(
        report,
        jsonl_path=jsonl_path,
        summary_path=summary_path,
    )

    lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert len(lines) == 2
    assert lines[0]["status"] == "validated"
    assert summary["run_mode"] == "dry_run"
    assert not list(tmp_path.glob("*.tmp"))
