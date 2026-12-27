"""Regression checks for production log analysis, independent of the frozen v1 dataset."""

import json

import pytest

from gametrace.log_analysis import analyze_logs
from gametrace.reward_replay import RELEASES, simulate_reward
from gametrace.schemas import GameEvent
from tests.conftest import make_event
from tests.test_api import create_run


def replay(name):
    raw, _ = simulate_reward(name)
    return [json.loads(line) for line in raw.splitlines()]


def analyze(client, run):
    response = client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": False})
    assert response.status_code == 200
    return response.json()["findings"]


@pytest.mark.parametrize("scenario", ["login", "skip_retry", "fixed", "lost_claim", "lost_event"])
def test_absence_in_a_log_never_proves_fix(client, scenario):
    old = create_run(client, RELEASES["bad"], *replay("bad"))
    rows = replay("fixed")
    if scenario == "login":
        rows = [make_event(1, version=RELEASES["fixed"])]
    elif scenario == "skip_retry":
        rows.pop(1)
    elif scenario in ("lost_claim", "lost_event"):
        rows = replay("bad")
        for row in rows:
            row["release_version"] = RELEASES["fixed"]
        if scenario == "lost_claim":
            rows[0]["attributes"].pop("claim_instance_id")
        else:
            rows.pop(1)
    new = create_run(client, RELEASES["fixed"], *rows)
    original = analyze(client, old)
    current = analyze(client, new)
    assert len(original) == 1 and original[0]["severity"] == "critical"
    if scenario == "lost_claim":
        assert len(current) == 1 and current[0]["severity"] == "warning"
    else:
        assert not current
    pair = {"baseline_run_id": old["id"], "candidate_run_id": new["id"]}
    result = client.post("/api/v1/comparisons", json=pair).json()
    assert result["verdict"] == "INCONCLUSIVE"
    assert "executed steps" in result["reason"]
    assert "resolved" not in result
    assert result["baseline_only"][0]["fingerprint"] == original[0]["fingerprint"]
    html = client.get("/comparisons", params=pair).text
    assert "INCONCLUSIVE" in html and "Baseline only" in html
    assert "Resolved incidents" not in html


def test_timeline_and_both_exports_include_posting_evidence(client):
    run = create_run(client, RELEASES["bad"], *replay("bad"))
    finding = analyze(client, run)[0]
    timeline = client.get(f"/api/v1/findings/{finding['id']}/timeline").json()
    assert [(x["claim_instance_id"], x["entry_id"], x["amount"]) for x in timeline] == [
        ("day-1", "entry-1", 100),
        ("day-1", "entry-2", 100),
    ]
    report = f"/api/v1/runs/{run['id']}/report"
    html = client.get(f"/runs/{run['id']}").text
    markdown = client.get(report).text
    result = client.get(report, params={"format": "json"}).json()
    assert result["verdict"] == "INCONCLUSIVE"
    for text in (html, markdown, result["findings"][0]["evidence"][1]["summary"]):
        assert "request-retry" in text and "entry-2" in text and "amount 100" in text


def test_repeat_event_and_next_day_do_not_create_duplicate_postings():
    first, retry, tomorrow = [GameEvent.model_validate(row) for row in replay("bad")]
    repeats = [first.model_copy(update={"event_id": f"copy-{i}"}) for i in range(15)]
    events = [first, *repeats, tomorrow]
    assert not analyze_logs(events, RELEASES["bad"])
    # The second real entry must survive the 12-item evidence cap, even after a resend storm.
    (finding,) = analyze_logs([*events, retry], RELEASES["bad"])
    assert finding.severity == "critical"
    assert [ref.event_id for ref in finding.evidence] == [first.event_id, retry.event_id]


@pytest.mark.parametrize("field", ["quest_id", "claim_instance_id", "entry_id"])
@pytest.mark.parametrize("bad_value", [None, "  ", "padded ", False, {}])
def test_incomplete_grants_are_inconclusive(field, bad_value):
    rows = replay("bad")
    rows[0]["attributes"][field] = bad_value
    (finding,) = analyze_logs([GameEvent.model_validate(r) for r in rows], RELEASES["bad"])
    assert finding.severity == "warning"
    assert any(e.event_id == "evt-request-first" for e in finding.evidence)


def test_same_entry_with_inconsistent_amount_is_a_warning():
    rows = replay("bad")
    rows[1]["attributes"].update(entry_id="entry-1", amount=150)
    (finding,) = analyze_logs([GameEvent.model_validate(r) for r in rows], RELEASES["bad"])
    assert finding.severity == "warning"
    assert "conflicting" in finding.title


def test_contradictory_failed_grant_cannot_confirm_a_second_entry():
    rows = replay("bad")
    rows[1]["status_code"] = 503
    (finding,) = analyze_logs([GameEvent.model_validate(r) for r in rows], RELEASES["bad"])
    assert finding.severity == "warning"


def test_long_identity_retains_evidence_and_renders_report(client):
    rows = replay("bad")
    for row in rows:
        row["attributes"]["quest_id"] = "x" * 1200
    run = create_run(client, RELEASES["bad"], *rows)
    (finding,) = analyze(client, run)
    assert len(finding["title"]) <= 200
    assert "2 distinct entry IDs" in finding["title"]
    assert "x" * 1200 in finding["evidence"][0]["summary"]
    assert client.get(f"/api/v1/runs/{run['id']}/report").status_code == 200
