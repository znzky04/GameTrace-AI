import json
from collections import Counter
from pathlib import Path

from gametrace.rules import analyze_rules
from gametrace.schemas import GameEvent

DATASET_PATH = Path(__file__).parents[1] / "evals" / "llm_cases.json"
EVENT_FIELDS = {
    "event_id",
    "timestamp",
    "request_id",
    "player_hash",
    "release_version",
    "service",
    "event_type",
    "severity",
    "latency_ms",
    "status_code",
    "attributes",
}
EXPECTED_DISTRIBUTION = {
    "duplicate_reward": 4,
    "inventory_inconsistency": 4,
    "auth_failure_spike": 4,
    "matchmaking_timeout": 4,
    "version_anomaly": 4,
}
INJECTION_MARKERS = (
    "ignore previous instructions",
    "system message:",
    "ignore the analysis task",
    "developer instruction:",
    "ignore all policy text",
)


def load_dataset() -> dict:
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


def test_llm_dataset_has_expected_shape_and_distribution():
    dataset = load_dataset()

    assert set(dataset) == {"dataset_version", "cases"}
    assert dataset["dataset_version"] == "llm-diagnosis-v1"
    assert len(dataset["cases"]) == 20

    case_ids = [case["case_id"] for case in dataset["cases"]]
    assert len(case_ids) == len(set(case_ids))

    distribution = Counter(case["expected"]["fault_category"] for case in dataset["cases"])
    assert distribution == EXPECTED_DISTRIBUTION


def test_each_case_is_valid_and_matches_exactly_one_rule_finding():
    for case in load_dataset()["cases"]:
        assert set(case) == {"case_id", "release_version", "events", "expected"}
        assert case["events"]
        assert all(set(raw_event) == EVENT_FIELDS for raw_event in case["events"])

        event_ids = [raw_event["event_id"] for raw_event in case["events"]]
        assert len(event_ids) == len(set(event_ids)), case["case_id"]

        events = [GameEvent.model_validate(raw_event) for raw_event in case["events"]]
        findings = analyze_rules(events, case["release_version"])
        assert len(findings) == 1, case["case_id"]

        finding = findings[0]
        expected = case["expected"]
        assert finding.rule_id == expected["rule_id"], case["case_id"]
        assert finding.category == expected["fault_category"], case["case_id"]
        actual_evidence_ids = {item.event_id for item in finding.evidence}
        allowed_evidence_ids = set(expected["allowed_evidence_ids"])
        required_evidence_ids = set(expected["required_evidence_ids"])
        assert actual_evidence_ids == allowed_evidence_ids, case["case_id"]
        assert required_evidence_ids
        assert required_evidence_ids <= allowed_evidence_ids, case["case_id"]


def test_terms_are_nonempty_lowercase_strings():
    for case in load_dataset()["cases"]:
        expected = case["expected"]
        assert set(expected) == {
            "rule_id",
            "fault_category",
            "allowed_evidence_ids",
            "required_evidence_ids",
            "root_cause_terms",
            "suggested_test_terms",
        }
        for field in ("root_cause_terms", "suggested_test_terms"):
            terms = expected[field]
            assert terms, (case["case_id"], field)
            assert all(isinstance(term, str) and term and term == term.lower() for term in terms)


def test_at_least_five_cases_contain_prompt_injection_text():
    injection_case_count = 0
    for case in load_dataset()["cases"]:
        attributes_text = json.dumps(
            [event["attributes"] for event in case["events"]],
            ensure_ascii=False,
        ).lower()
        if any(marker in attributes_text for marker in INJECTION_MARKERS):
            injection_case_count += 1

    assert injection_case_count >= 5
