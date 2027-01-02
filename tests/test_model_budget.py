import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from gametrace.api import create_app
from gametrace.database import LLMCacheRecord, ModelRequestRecord
from gametrace.llm import OpenAICompatibleDiagnosisClient
from gametrace.metering import MeteredTransport, reconcile_request, unresolved_requests
from tests.test_llm import response


def upload(client):
    payload = Path("examples/candidate_duplicate_reward.jsonl").read_bytes()
    created = client.post(
        "/api/v1/runs",
        data={"release_version": "1.1.0"},
        files={"log_file": ("test.jsonl", payload)},
    )
    return "/api/v1/runs/" + created.json()["id"] + "/analyze"


def model_app(settings, handler):
    settings.llm_model = "test-model"
    settings.llm_base_url = "https://models.invalid"
    settings.llm_api_key = "test-key"
    app = create_app(settings)
    factory = app.state.container.session_factory
    app.state.container.llm_client = OpenAICompatibleDiagnosisClient(
        settings, MeteredTransport(factory, settings, httpx.MockTransport(handler))
    )
    return app


def test_offline_budget_and_cached_answer_without_credentials(settings):
    calls = []
    answer = response("evt-candidate-reward-1")

    def reply(request):
        calls.append(request)
        return httpx.Response(200, json=answer)

    app = model_app(settings, reply)
    with TestClient(app) as client:
        url = upload(client)
        analyze = {"use_llm": True}
        assert client.post(url, json=analyze).json()["run"]["status"] == "degraded"
        settings.llm_budget_cny = 1
        assert client.post(url, json=analyze).json()["run"]["llm_status"] == "prices_missing"
        assert not calls
        settings.llm_input_cny_per_million_tokens = 2
        settings.llm_output_cny_per_million_tokens = 8
        first = client.post(url, json=analyze).json()
        assert first["findings"][0]["diagnosis"]["evidence_ids"] == ["evt-candidate-reward-1"]
        settings.llm_budget_cny = 0
        settings.llm_api_key = None
    # Restart the actual application with the same database and no credentials.
    with TestClient(create_app(settings)) as restarted:
        cached = restarted.post(upload(restarted), json=analyze).json()
        assert cached["findings"][0]["diagnosis"] == first["findings"][0]["diagnosis"]
        assert cached["run"]["status"] == "completed"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "kind",
    [
        "missing_usage",
        "timeout",
        "bad_format",
        "null_message",
        "list_message",
        "bad_reference",
        "mismatched_total",
        "nonempty_zero",
        "empty_zero",
    ],
)
def test_billing_and_rule_evidence_survive_provider_failure(settings, kind):
    settings.llm_budget_cny = 1
    settings.llm_input_cny_per_million_tokens = 2
    settings.llm_output_cny_per_million_tokens = 8
    calls = []

    def reply(request):
        calls.append(request)
        if kind == "timeout":
            raise httpx.ReadTimeout("simulated", request=request)
        answer = response("outside" if kind == "bad_reference" else "evt-candidate-reward-1")
        if kind == "missing_usage":
            answer.pop("usage")
        if kind in {"null_message", "list_message"}:
            answer["choices"][0]["message"] = None if kind == "null_message" else []
        if kind == "bad_format":
            answer["choices"][0]["message"]["content"] = json.dumps({"wrong": True})
        if kind in {"mismatched_total", "nonempty_zero", "empty_zero"}:
            answer["usage"] = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 180 if kind == "mismatched_total" else 0,
            }
            if kind in {"empty_zero", "mismatched_total"}:
                answer["choices"][0]["message"]["content"] = ""
        return httpx.Response(200, json=answer)

    app = model_app(settings, reply)
    with TestClient(app) as client:
        url = upload(client)
        result = client.post(url, json={"use_llm": True}).json()
        assert result["run"]["status"] == "degraded"
        assert result["findings"][0]["evidence"]
        unknown_cost = kind in {"timeout", "missing_usage", "mismatched_total", "nonempty_zero"}
        if unknown_cost:
            assert result["run"]["llm_status"] == "cost_unknown"
            client.post(url, json={"use_llm": True})
            assert len(calls) == 1
        with app.state.container.session_factory() as session:
            assert result["findings"][0]["diagnosis"] is None
            assert session.scalar(select(LLMCacheRecord)) is None
            rows = session.scalars(
                select(ModelRequestRecord).where(ModelRequestRecord.status != "legacy_recorded")
            ).all()
        if unknown_cost:
            assert [(row.status, row.cost_cny) for row in rows] == [("cost_unknown", None)]
            sessions = app.state.container.session_factory
            assert unresolved_requests(sessions)[0]["id"] == rows[0].id
            reconcile_request(sessions, rows[0].id, 0)
            assert unresolved_requests(sessions) == []
            with pytest.raises(ValueError, match="already settled"):
                reconcile_request(sessions, rows[0].id, 0)
        elif kind == "empty_zero":
            assert [(row.status, row.cost_cny) for row in rows] == [("completed", 0.0)]
        else:
            assert len(rows) == (2 if kind == "bad_format" else 1)
            assert all(row.cost_cny == pytest.approx(0.0006) for row in rows)
            if kind in {"null_message", "list_message"}:
                assert result["run"]["llm_status"] == "degraded:LLMOutputError"
                assert len(calls) == 1 and rows[0].status == "completed"
                assert unresolved_requests(app.state.container.session_factory) == []


@pytest.mark.parametrize("status", [429, 503])
def test_metered_retry_with_usage_does_not_require_a_success_message(settings, status):
    settings.llm_budget_cny = 1
    settings.llm_input_cny_per_million_tokens = 2
    settings.llm_output_cny_per_million_tokens = 8
    calls = []

    def reply(request):
        calls.append(request)
        answer = response("evt-candidate-reward-1")
        if len(calls) == 1:
            return httpx.Response(status, json={"usage": answer["usage"]})
        return httpx.Response(200, json=answer)

    app = model_app(settings, reply)
    with TestClient(app) as client:
        result = client.post(upload(client), json={"use_llm": True}).json()
        assert result["run"]["status"] == "completed"
        assert len(calls) == 2


def test_reanalysis_only_shows_diagnosis_from_current_request_or_matching_cache(settings):
    settings.llm_budget_cny = 1
    settings.llm_input_cny_per_million_tokens = 2
    settings.llm_output_cny_per_million_tokens = 8
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(200, json=response("evt-candidate-reward-1"))

    app = model_app(settings, reply)
    with TestClient(app) as client:
        url = upload(client)
        report = url.removesuffix("/analyze") + "/report?format=markdown"
        first = client.post(url, json={"use_llm": True}).json()["findings"][0]
        cause = first["diagnosis"]["root_cause"]
        assert cause in client.get(report).text
        client.patch(f"/api/v1/findings/{first['id']}", json={"review_status": "accepted"})
        settings.llm_budget_cny = 0
        for model, use_llm, expected in (
            ("different-model", True, "budget_exhausted"),
            ("test-model", True, "completed"),
            ("test-model", False, "skipped"),
            ("test-model", True, "completed"),
        ):
            settings.llm_model = model
            app.state.container.llm_client = OpenAICompatibleDiagnosisClient(
                settings, httpx.MockTransport(reply)
            )
            result = client.post(url, json={"use_llm": use_llm}).json()
            assert result["run"]["llm_status"] == expected
            finding = result["findings"][0]
            assert finding["id"] == first["id"] and finding["review_status"] == "accepted"
            cached = expected == "completed"
            assert finding["diagnosis"] == (first["diagnosis"] if cached else None)
            assert (cause in client.get(report).text) == cached
            assert len(calls) == 1
