import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from gametrace.api import create_app
from gametrace.llm import LLMResult
from gametrace.repository import Repository
from gametrace.schemas import Diagnosis, RunStatus
from gametrace.service import AnalysisService
from tests.conftest import jsonl, make_event


def create_run(client, version, *events):
    response = client.post(
        "/api/v1/runs",
        data={"release_version": version, "description": f"build {version}"},
        files={"log_file": ("events.jsonl", jsonl(*events), "application/json")},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_health_and_web_smoke(client):
    assert client.get("/health").json()["status"] == "ok"
    page = client.get("/")
    assert page.status_code == 200
    assert "Trace the failure" in page.text


def test_create_analyze_degrade_and_export(client):
    quest = {"quest_id": "daily-1", "amount": 500}
    run = create_run(
        client,
        "1.1.0",
        make_event(
            1,
            service="rewards",
            event_type="reward_granted",
            player_hash="same-player",
            attributes=quest,
        ),
        make_event(
            2,
            service="rewards",
            event_type="reward_granted",
            player_hash="same-player",
            attributes=quest,
        ),
    )
    response = client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": True})
    assert response.status_code == 200
    body = response.json()
    assert body["run"]["status"] == "degraded"
    assert body["run"]["llm_status"] == "not_configured"
    assert body["findings"][0]["category"] == "duplicate_reward"
    assert body["findings"][0]["severity"] == "warning"

    markdown = client.get(f"/api/v1/runs/{run['id']}/report?format=markdown")
    assert markdown.status_code == 200
    assert "R001_DUPLICATE_REWARD" in markdown.text
    assert body["findings"][0]["fingerprint"] in markdown.text
    json_report = client.get(f"/api/v1/runs/{run['id']}/report?format=json")
    assert json_report.status_code == 200


def test_invalid_upload_returns_line_errors(client):
    response = client.post(
        "/api/v1/runs",
        data={"release_version": "1.1.0", "description": "bad"},
        files={"log_file": ("bad.jsonl", b"{bad", "application/json")},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["line"] == 1


def test_comparison_and_feedback(client):
    baseline = create_run(client, "1.0.0", make_event(1, version="1.0.0"))
    quest = {"quest_id": "daily-2"}
    candidate = create_run(
        client,
        "1.1.0",
        make_event(
            2,
            service="rewards",
            event_type="reward_granted",
            player_hash="same-player",
            attributes=quest,
        ),
        make_event(
            3,
            service="rewards",
            event_type="reward_granted",
            player_hash="same-player",
            attributes=quest,
        ),
    )
    for run in (baseline, candidate):
        assert (
            client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": False}).status_code
            == 200
        )
    comparison = client.post(
        "/api/v1/comparisons",
        json={"baseline_run_id": baseline["id"], "candidate_run_id": candidate["id"]},
    ).json()
    assert [item["category"] for item in comparison["candidate_only"]] == ["duplicate_reward"]

    findings = client.get(f"/api/v1/runs/{candidate['id']}/findings").json()
    feedback = client.patch(
        f"/api/v1/findings/{findings[0]['id']}", json={"review_status": "accepted"}
    )
    assert feedback.json()["review_status"] == "accepted"


def reward_pair(start, player, quest, version):
    return (
        make_event(
            start,
            version=version,
            service="rewards",
            event_type="reward_granted",
            player_hash=player,
            attributes={"quest_id": quest},
        ),
        make_event(
            start + 1,
            version=version,
            service="rewards",
            event_type="reward_granted",
            player_hash=player,
            attributes={"quest_id": quest},
        ),
    )


@pytest.mark.parametrize("state", [RunStatus.VALIDATED, RunStatus.ANALYZING, RunStatus.FAILED])
@pytest.mark.parametrize("incomplete_role", ["baseline", "candidate"])
def test_comparison_requires_two_finished_rule_runs(client, state, incomplete_role):
    events = reward_pair(10, "player-retry", "daily", "1.1.0")
    runs = {role: create_run(client, "1.1.0", *events) for role in ("baseline", "candidate")}
    for role, run in runs.items():
        if role == incomplete_role:
            with client.app.state.container.session_factory() as session:
                Repository(session).update_run_status(run["id"], state, "pending")
        else:
            response = client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": True})
            assert response.json()["run"]["status"] == "degraded"

    pair = {f"{role}_run_id": run["id"] for role, run in runs.items()}
    response = client.post("/api/v1/comparisons", json=pair)
    assert response.status_code == 409
    assert incomplete_role in response.json()["detail"].lower()
    assert state.value in response.json()["detail"]
    page = client.get("/comparisons", params=pair)
    assert page.status_code == 409
    assert 'role="alert"' in page.text
    assert "Baseline only" not in page.text
    assert f'href="/runs/{runs[incomplete_role]["id"]}"' in page.text

    if state == RunStatus.VALIDATED:
        client.post(f"/api/v1/runs/{runs[incomplete_role]['id']}/analyze", json={"use_llm": False})
        response = client.post("/api/v1/comparisons", json=pair)
        assert response.status_code == 200
        assert len(response.json()["observed_both"]) == 1
        assert not response.json()["candidate_only"] and not response.json()["baseline_only"]


@pytest.mark.parametrize("review_status", ["accepted", "rejected"])
def test_reanalysis_preserves_review_and_evidence_link(client, review_status):
    run = create_run(client, "1.1.0", *reward_pair(10, "player-retry", "daily", "1.1.0"))
    analyze_url = f"/api/v1/runs/{run['id']}/analyze"
    finding = client.post(analyze_url, json={"use_llm": False}).json()["findings"][0]
    client.patch(f"/api/v1/findings/{finding['id']}", json={"review_status": review_status})
    result = client.post(analyze_url, json={"use_llm": True}).json()["findings"][0]
    assert result["id"] == finding["id"] and result["review_status"] == review_status
    assert result["created_at"] == finding["created_at"]
    timeline = client.get(f"/api/v1/findings/{finding['id']}/timeline")
    assert [item["event_id"] for item in timeline.json()] == ["evt-10", "evt-11"]


def test_simultaneous_analysis_returns_conflict_and_allows_retry(client, monkeypatch):
    run = create_run(client, "1.1.0", make_event(1))
    path = f"/api/v1/runs/{run['id']}/analyze"
    entered, release = Event(), Event()
    original = AnalysisService.analyze

    async def pending(service, run_id, *, use_llm):
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return await original(service, run_id, use_llm=use_llm)

    monkeypatch.setattr(AnalysisService, "analyze", pending)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, path, json={"use_llm": False})
        try:
            assert entered.wait(5)
            second = client.post(path, json={"use_llm": False})
            assert second.status_code == 409
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert client.post(path, json={"use_llm": False}).status_code == 200


def test_comparison_tracks_multiple_instances_of_the_same_rule(client):
    baseline = create_run(
        client,
        "1.0.0",
        *reward_pair(10, "player-removed", "daily", "1.0.0"),
        *reward_pair(20, "player-shared", "daily", "1.0.0"),
    )
    candidate = create_run(
        client,
        "1.1.0",
        *reward_pair(30, "player-shared", "daily", "1.1.0"),
        *reward_pair(40, "player-added", "daily", "1.1.0"),
    )
    for run in (baseline, candidate):
        response = client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": False})
        assert response.status_code == 200

    response = client.post(
        "/api/v1/comparisons",
        json={"baseline_run_id": baseline["id"], "candidate_run_id": candidate["id"]},
    )
    assert response.status_code == 200
    comparison = response.json()
    assert len(comparison["candidate_only"]) == 1
    assert len(comparison["baseline_only"]) == 1
    assert len(comparison["observed_both"]) == 1
    assert comparison["verdict"] == "INCONCLUSIVE"
    assert "resolved" not in comparison
    assert comparison["observed_both"][0]["baseline_severity"] == "warning"
    assert comparison["observed_both"][0]["candidate_severity"] == "warning"


def test_evidence_timeline_and_comparison_page(client):
    baseline = create_run(client, "1.0.0", make_event(50, version="1.0.0"))
    candidate = create_run(
        client,
        "1.1.0",
        *reward_pair(60, "player-timeline", "daily", "1.1.0"),
    )
    for run in (baseline, candidate):
        client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": False})

    finding = client.get(f"/api/v1/runs/{candidate['id']}/findings").json()[0]
    timeline = client.get(f"/api/v1/findings/{finding['id']}/timeline")
    assert timeline.status_code == 200
    assert [item["event_id"] for item in timeline.json()] == ["evt-60", "evt-61"]
    assert timeline.json()[0]["service"] == "rewards"

    page = client.get(
        "/comparisons",
        params={"baseline_run_id": baseline["id"], "candidate_run_id": candidate["id"]},
    )
    assert page.status_code == 200
    assert "Release regression comparison" in page.text
    assert "Candidate only" in page.text and "INCONCLUSIVE" in page.text


class StubDiagnosisClient:
    model = "stub-model"
    prompt_version = "stub-v1"

    def __init__(self):
        self.calls = 0

    def cache_key(self, finding, events):
        return f"{finding.rule_id}:{','.join(event.event_id for event in events)}"

    async def diagnose(self, finding, events):
        self.calls += 1
        return LLMResult(
            diagnosis=Diagnosis(
                fault_category=finding.category,
                root_cause="Stub diagnosis uses only the supplied finding.",
                evidence_ids=[finding.evidence[0].event_id],
                confidence="high",
                suggested_tests=["Replay the duplicate request and assert one reward."],
            ),
            latency_ms=1,
            input_tokens=10,
            output_tokens=10,
            estimated_cost_cny=0.01,
        )


def test_llm_diagnosis_is_persisted_and_cached(settings):
    settings.llm_budget_cny = 1
    settings.llm_input_cny_per_million_tokens = 1
    settings.llm_output_cny_per_million_tokens = 2
    stub = StubDiagnosisClient()
    with TestClient(create_app(settings, llm_client=stub)) as app_client:
        run = create_run(
            app_client,
            "1.1.0",
            make_event(
                1,
                service="rewards",
                event_type="reward_granted",
                player_hash="same-player",
                attributes={"quest_id": "daily-3"},
            ),
            make_event(
                2,
                service="rewards",
                event_type="reward_granted",
                player_hash="same-player",
                attributes={"quest_id": "daily-3"},
            ),
        )
        result = app_client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": True})
        assert result.json()["run"]["status"] == "completed"
        assert result.json()["findings"][0]["diagnosis"]["confidence"] == "high"
        assert stub.calls == 1

        app_client.post(f"/api/v1/runs/{run['id']}/analyze", json={"use_llm": True})
        assert stub.calls == 1
