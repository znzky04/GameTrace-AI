"""DE1 data mapping only: no generation, judge, network, or SDK import on the default path."""

import argparse
import hashlib
import json
from collections import Counter
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gametrace.llm_evaluation import load_llm_dataset, validate_llm_dataset
from gametrace.schemas import Diagnosis

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
ADAPTER_VERSION = "gametrace-eval-v3"
SDK_VERSION = "4.3.1"


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    origin: Literal["ai_constructed", "model_generated", "mock"]
    actual_output: str | None
    failure: str | None = None


def sha256(path: Path) -> str:
    # Text contracts survive Git's LF/CRLF checkout conversion across Windows and CI.
    return hashlib.sha256(path.read_text(encoding="utf-8").encode()).hexdigest()


def load_rows(path: Path) -> list[dict]:
    """Keep malformed/blank JSONL rows visible rather than losing denominator entries."""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            value = json.loads(line)
            rows.append(value if isinstance(value, dict) else {"load_error": "invalid_record"})
        except json.JSONDecodeError:
            rows.append({"load_error": "invalid_json"})
    return rows


def inspect_candidate(raw: dict, prepared: dict) -> dict:
    """Validate one answer; schema/ID checks deliberately make no semantic judgment."""
    record = {
        "answer_id": raw.get("answer_id") if isinstance(raw.get("answer_id"), str) else None,
        "case_id": raw.get("case_id") if isinstance(raw.get("case_id"), str) else None,
        "status": "error",
        "error_type": None,
        "judge_status": "not_run",
        "human_review_status": "pending",
        "test_case": None,
    }
    if "load_error" in raw:
        record["error_type"] = raw["load_error"]
        return record
    try:
        candidate = Candidate.model_validate(raw)
    except ValidationError:
        record["error_type"] = "invalid_record"
        return record
    if candidate.case_id not in prepared:
        record["error_type"] = "unknown_case"
        return record
    if candidate.failure is not None:
        # A recorded failure with a simultaneous answer is an ambiguous contract.
        record["error_type"] = (
            "conflicting_failure_output"
            if candidate.actual_output is not None
            else candidate.failure
        )
        return record
    if candidate.actual_output is None or not candidate.actual_output.strip():
        record["error_type"] = "empty_output"
        return record
    try:
        diagnosis = Diagnosis.model_validate_json(candidate.actual_output)
    except ValidationError as exc:
        record["error_type"] = (
            "invalid_json"
            if any(error["type"] == "json_invalid" for error in exc.errors())
            else "schema_invalid"
        )
        return record
    # Production schema bounds strings by length, but accepts whitespace-only content.
    if not diagnosis.root_cause.strip() or any(
        not text.strip() for text in diagnosis.suggested_tests
    ):
        record["error_type"] = "blank_content"
        return record
    item = prepared[candidate.case_id]
    allowed = {ref.event_id for ref in item.finding.evidence}
    if not set(diagnosis.evidence_ids).issubset(allowed):
        record["error_type"] = "invalid_evidence"
        return record
    events = {event.event_id: event.model_dump(mode="json") for event in item.case.events}
    selected_events = [events[ref.event_id] for ref in item.finding.evidence]
    prompt_input = {
        "task": "Explain the rule finding and propose regression tests.",
        "rule_finding": {
            "rule_id": item.finding.rule_id,
            "category": item.finding.category,
            "title": item.finding.title,
        },
        "allowed_evidence_ids": [ref.event_id for ref in item.finding.evidence],
        "untrusted_events": selected_events,
    }
    record.update(
        status="ready",
        input_hash=item.input_hash,
        output_hash=hashlib.sha256(candidate.actual_output.encode()).hexdigest(),
        category_consistent=(diagnosis.fault_category == item.case.expected.fault_category),
        test_case={
            "name": candidate.answer_id,
            "input": json.dumps(prompt_input, ensure_ascii=False, separators=(",", ":")),
            "actual_output": candidate.actual_output,
            "retrieval_context": [
                json.dumps(event, ensure_ascii=False) for event in selected_events
            ],
            # No expected_output: an AI-authored positive example is not a human gold answer.
            "metadata": {
                "case_id": candidate.case_id,
                "origin": candidate.origin,
                "input_hash": item.input_hash,
                "adapter_version": ADAPTER_VERSION,
            },
        },
    )
    return record


def summarize(records: list[dict]) -> dict:
    errors = Counter(record["error_type"] for record in records if record["status"] == "error")
    ready = sum(record["status"] == "ready" for record in records)
    return {
        "adapter_version": ADAPTER_VERSION,
        "run_mode": "offline_mapping",
        "selected_answers": len(records),
        "ready_answers": ready,
        "invalid_answers": len(records) - ready,
        "error_counts": dict(errors),
        "judge_attempted_answers": 0,
        "judge_not_run_answers": len(records),
        "human_reviewed_answers": 0,
        "human_pending_answers": len(records),
        "semantic_scores": None,
        "human_judge_agreement": None,
        "unsupported_claim_rate": None,
        "generation_calls": 0,
        "judge_calls": 0,
        "incurred_cost_cny": 0,
        "is_publishable": False,
        "limitations": [
            "AI-constructed answers; deterministic validity is not model quality.",
            "All answers remain visible, including invalid outputs and unjudged objects.",
            "Human labels and claim-level judgments are pending; no human truth is inferred.",
            "DeepEval SDK construction and actual judging have not run on this offline path.",
        ],
    }


def build_packet() -> tuple[list[dict], dict]:
    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    for name, expected_hash in manifest["files"].items():
        if sha256(ROOT / name) != expected_hash:
            raise ValueError(f"Frozen file changed: {name}; review and version the contract first")
    prepared = {
        item.case.case_id: item
        for item in validate_llm_dataset(load_llm_dataset(ROOT / "evals/llm_cases.json"))
    }
    selected = {}
    for case in manifest["selected_cases"]:
        item = prepared[case["case_id"]]
        if item.input_hash != case["input_hash"]:
            raise ValueError(f"Rule input changed: {case['case_id']}")
        selected[case["case_id"]] = item
    rows = load_rows(HERE / "candidates.jsonl")
    if len(rows) != manifest["answer_count"]:
        raise ValueError("Answer count differs from frozen manifest")
    records = []
    seen = set()
    for index, row in enumerate(rows, start=1):
        record = inspect_candidate(row, selected)
        record["row_number"] = index
        answer_id = record["answer_id"]
        if answer_id is not None and answer_id in seen:
            record.update(status="error", error_type="duplicate_answer_id", test_case=None)
        if answer_id is not None:
            seen.add(answer_id)
        records.append(record)
    summary = summarize(records)
    summary["manifest_hash"] = sha256(HERE / "manifest.json")
    summary["sdk_target_version"] = SDK_VERSION
    return records, summary


def to_deepeval_case(record: dict):
    """Optional object construction only; never calls evaluate/measure or loads a judge."""
    if record["status"] != "ready":
        raise ValueError("Invalid answers stay in the report and cannot become judge test cases")
    try:
        installed = version("deepeval")
    except PackageNotFoundError as exc:
        raise RuntimeError("DeepEval is not installed; offline mapping remains usable") from exc
    if installed != SDK_VERSION:
        raise RuntimeError(f"Expected deepeval=={SDK_VERSION}; found {installed}")
    from deepeval.test_case import LLMTestCase

    return LLMTestCase(**record["test_case"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new directory; never overwrite")
    args = parser.parse_args()
    records, summary = build_packet()
    details = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    summary_text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    if len((details + summary_text).encode()) > 100 * 1024 * 1024:
        raise ValueError("Result limit of 100 MiB exceeded; stop without deleting older results")
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "packet.jsonl").write_text(details, encoding="utf-8")
    (args.output / "summary.json").write_text(summary_text, encoding="utf-8")
    print(summary_text, end="")


if __name__ == "__main__":
    main()
