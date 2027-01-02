import pytest

from gametrace.database import FindingRecord
from gametrace.log_analysis import analyze_logs
from gametrace.repository import Repository
from gametrace.rules import detect_matchmaking_timeout as legacy_timeouts
from gametrace.schemas import GameEvent, RunStatus
from tests.conftest import make_event
from tests.test_api import create_run


def timeout(index, player="player-1", request="same-request", **fields):
    defaults = {"event_type": "matchmaking_completed", "latency_ms": 35_000}
    return make_event(
        index,
        service="matchmaking",
        player_hash=player,
        request_id=request,
        **(defaults | fields),
    )


def test_grouped_timeout_evidence_uses_actual_measurement_and_strict_threshold():
    logs = [
        timeout(1, latency_ms=30_000),
        timeout(2, attributes={"wait_ms": 30_000}),
        timeout(3, event_type="matchmaking_started"),
        timeout(4, event_type="matchmaking_failed", status_code=504),
        timeout(5, latency_ms=75, attributes={"wait_ms": 30_001}),
    ]
    events = [GameEvent.model_validate(row) for row in reversed(logs)]
    (finding,) = analyze_logs(events, "1.1.0")
    assert [(ref.event_id, ref.field) for ref in finding.evidence] == [
        ("evt-4", "latency_ms"),
        ("evt-5", "attributes.wait_ms"),
    ]
    many = [GameEvent.model_validate(timeout(i)) for i in range(15, 0, -1)]
    (limited,) = analyze_logs(many, "1.1.0")
    assert [ref.event_id for ref in limited.evidence] == [f"evt-{i}" for i in range(1, 13)]


def test_comparison_distinguishes_players_and_requests_and_links_all_evidence(client):
    baseline = create_run(
        client, "1.1.0", timeout(1), timeout(2), timeout(3, "player-2"), timeout(4, request="x")
    )
    candidate = create_run(
        client, "1.2.0", timeout(5, version="1.2.0"), timeout(6, "player-3", version="1.2.0")
    )
    for run in (baseline, candidate):
        result = client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": False})
        assert result.status_code == 200
    rows = client.get(f"/api/v1/runs/{baseline['id']}/findings").json()
    assert len(rows) == len({row["fingerprint"] for row in rows}) == 3
    grouped = next(row for row in rows if len(row["evidence"]) == 2)
    timeline = client.get(f"/api/v1/findings/{grouped['id']}/timeline").json()
    assert [row["event_id"] for row in timeline] == ["evt-1", "evt-2"]
    pair = {"baseline_run_id": baseline["id"], "candidate_run_id": candidate["id"]}
    result = client.post("/api/v1/comparisons", json=pair).json()
    assert len(result["candidate_only"]) == 1
    assert len(result["baseline_only"]) == 2
    (shared,) = result["observed_both"]
    assert shared["fingerprint"] == grouped["fingerprint"]


def test_legacy_timeout_comparison_and_reanalysis_keep_correct_player_links(client):
    old = create_run(client, "1.1.0", timeout(1, "player-2"), timeout(2))
    new = create_run(client, "1.1.0", timeout(1))
    with client.app.state.container.session_factory() as session:
        repo = Repository(session)
        legacy = repo.replace_findings(old["id"], legacy_timeouts(repo.get_events(old["id"])))
        repo.update_run_status(old["id"], RunStatus.COMPLETED, "skipped")
    old_ids = {row.evidence[0].event_id: row.id for row in legacy}
    client.post(f"/api/v1/runs/{new['id']}/analyze", json={"use_llm": False})
    pair = {"baseline_run_id": old["id"], "candidate_run_id": new["id"]}
    result = client.post("/api/v1/comparisons", json=pair).json()
    assert len(result["observed_both"]) == 1 and not result["candidate_only"]
    assert [row["finding_id"] for row in result["baseline_only"]] == [old_ids["evt-1"]]
    with client.app.state.container.session_factory() as session:
        original = session.get(FindingRecord, old_ids["evt-1"])
        assert original.fingerprint == legacy[0].fingerprint
    refreshed = client.post(f"/api/v1/runs/{old['id']}/analyze", json={"use_llm": False})
    rows = refreshed.json()["findings"]
    assert {row["evidence"][0]["event_id"]: row["id"] for row in rows} == old_ids
    assert len({row["fingerprint"] for row in rows}) == 2


@pytest.mark.parametrize("conflicting", [False, True])
def test_untraceable_legacy_timeouts_do_not_match_across_runs(client, conflicting):
    # A historical row can reference a missing event, or an event ID with two owners.
    event = GameEvent.model_validate(timeout(1))
    events = [event, event.model_copy(update={"player_hash": "player-2"})] if conflicting else []
    pair = {}
    with client.app.state.container.session_factory() as session:
        repo = Repository(session)
        for role in ("baseline", "candidate"):
            run = repo.create_run("1.1.0", role, events)
            pair[f"{role}_run_id"] = run.id
            repo.replace_findings(run.id, legacy_timeouts([event]))
            repo.update_run_status(run.id, RunStatus.COMPLETED, "skipped")
    result = client.post("/api/v1/comparisons", json=pair).json()
    assert not result["observed_both"]
    assert len(result["baseline_only"]) == len(result["candidate_only"]) == 1
