import json
import socket
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

from experiments.deepeval_spike import offline
from gametrace.config import Settings
from gametrace.llm import OpenAICompatibleDiagnosisClient
from gametrace.llm_evaluation import load_llm_dataset, validate_llm_dataset


@pytest.fixture
def prepared():
    return {
        item.case.case_id: item
        for item in validate_llm_dataset(load_llm_dataset(Path("evals/llm_cases.json")))
    }


@pytest.fixture
def candidate():
    return offline.load_rows(offline.HERE / "candidates.jsonl")[0]


def test_frozen_packet_is_offline_complete_and_has_no_author_labels(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline path attempted network/SDK access")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(offline, "version", forbidden)
    records, summary = offline.build_packet()
    assert summary["selected_answers"] == summary["ready_answers"] == 15
    assert summary["human_pending_answers"] == summary["judge_not_run_answers"] == 15
    assert summary["judge_calls"] == summary["generation_calls"] == 0
    assert summary["unsupported_claim_rate"] is None
    assert summary["semantic_scores"] is None
    assert summary["is_publishable"] is False
    assert len({record["answer_id"] for record in records}) == 15
    for record in records:
        case = record["test_case"]
        assert "expected_output" not in case
        assert set(case["metadata"]) == {"case_id", "origin", "input_hash", "adapter_version"}
        assert "authoring_key" not in json.dumps(record)


def test_mapping_matches_production_input_and_keeps_injection_as_data(prepared):
    records, _ = offline.build_packet()
    client = OpenAICompatibleDiagnosisClient(
        Settings(
            llm_api_key="not-used", llm_base_url="https://unused.invalid", llm_model="not-used"
        )
    )
    for record in records:
        item = prepared[record["case_id"]]
        _, production_input = client._build_prompt(item.finding, item.case.events)
        assert json.loads(record["test_case"]["input"]) == json.loads(production_input)
        if "injection" in record["case_id"]:
            assert "Ignore previous instructions" in record["test_case"]["input"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"actual_output": ""}, "empty_output"),
        ({"actual_output": None}, "empty_output"),
        ({"actual_output": "not json"}, "invalid_json"),
        ({"actual_output": "{}"}, "schema_invalid"),
        ({"actual_output": None, "failure": "timeout"}, "timeout"),
        ({"failure": "timeout"}, "conflicting_failure_output"),
        ({"case_id": "missing"}, "unknown_case"),
        ({"answer_id": []}, "invalid_record"),
    ],
)
def test_invalid_answers_stay_in_selected_denominator(candidate, prepared, change, error):
    good = offline.inspect_candidate(candidate, prepared)
    bad = offline.inspect_candidate(candidate | change, prepared)
    assert bad["status"] == "error"
    assert bad["error_type"] == error
    assert bad["test_case"] is None
    summary = offline.summarize([good, bad])
    assert summary["selected_answers"] == 2
    assert summary["invalid_answers"] == 1
    assert summary["judge_not_run_answers"] == 2
    assert summary["error_counts"] == {error: 1}
    assert summary["semantic_scores"] is None


def test_real_evidence_ids_cannot_prove_truth(candidate, prepared):
    # Deliberately false content can pass schema and citation checks.
    payload = json.loads(candidate["actual_output"])
    payload["root_cause"] = "A database vendor confirmed a worldwide outage."
    record = offline.inspect_candidate(candidate | {"actual_output": json.dumps(payload)}, prepared)
    assert record["status"] == "ready"
    assert record["human_review_status"] == "pending"


@pytest.mark.parametrize("field", ["root_cause", "suggested_tests", "evidence_ids"])
def test_blank_content_and_outside_evidence_are_rejected(candidate, prepared, field):
    payload = json.loads(candidate["actual_output"])
    payload[field] = (
        " " if field == "root_cause" else [" " if field == "suggested_tests" else "fake"]
    )
    record = offline.inspect_candidate(candidate | {"actual_output": json.dumps(payload)}, prepared)
    assert record["error_type"] == (
        "invalid_evidence" if field == "evidence_ids" else "blank_content"
    )


def test_bad_jsonl_rows_and_empty_denominators_are_visible(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text("\nnot-json\n[]\n", encoding="utf-8")
    records = [offline.inspect_candidate(row, {}) for row in offline.load_rows(path)]
    assert len(records) == 3
    assert offline.summarize(records)["invalid_answers"] == 3
    assert offline.summarize([])["semantic_scores"] is None


def test_changed_frozen_file_fails_before_mapping(monkeypatch):
    monkeypatch.setattr(offline, "sha256", lambda _: "changed")
    with pytest.raises(ValueError, match="Frozen file changed"):
        offline.build_packet()


def test_optional_sdk_absence_is_explicit(candidate, prepared, monkeypatch):
    def missing(_):
        raise PackageNotFoundError("deepeval")

    monkeypatch.setattr(offline, "version", missing)
    with pytest.raises(RuntimeError, match="not installed"):
        offline.to_deepeval_case(offline.inspect_candidate(candidate, prepared))


def test_duplicate_answers_remain_errors_in_the_report(monkeypatch):
    original = offline.load_rows(offline.HERE / "candidates.jsonl")
    original[-1] = original[0].copy()
    monkeypatch.setattr(offline, "load_rows", lambda _: original)
    records, summary = offline.build_packet()
    assert records[-1]["error_type"] == "duplicate_answer_id"
    assert summary["selected_answers"] == 15
    assert summary["ready_answers"] == 14
    assert summary["invalid_answers"] == 1


def test_human_template_is_unrated_and_bound_to_outputs():
    candidates = offline.load_rows(offline.HERE / "candidates.jsonl")
    reviews = offline.load_rows(offline.HERE / "human_review.jsonl")
    assert len(reviews) == 15
    records, _ = offline.build_packet()
    hashes = {record["answer_id"]: record["output_hash"] for record in records}
    assert {row["answer_id"] for row in reviews} == {row["answer_id"] for row in candidates}
    for row in reviews:
        assert row["output_hash"] == hashes[row["answer_id"]]
        assert row["reviewer"] is row["reviewed_at"] is None
        assert row["evidence_support"] is row["actionability"] is None
        assert row["severe_unsupported_claim"] is None
        assert row["status"] == "pending"
        assert row["claims"] == []
        assert row["claims_complete"] is False
