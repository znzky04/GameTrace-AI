import asyncio
import json

import httpx
import pytest

from experiments.deepeval_spike.budget import Ledger
from experiments.product_comparison import workflow as comparison
from gametrace.config import Settings


def test_prepare_is_offline_and_reproducible(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("offline preparation created an HTTP transport")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", no_network)
    for name in ("first", "second"):
        asyncio.run(comparison.collect(tmp_path / name))
    packet = comparison.load(tmp_path / "first/packet.json")
    report = comparison.load(tmp_path / "first/initial-report.json")
    assert len({case["category"] for case in packet}) == 5
    assert packet == comparison.load(tmp_path / "second/packet.json")
    assert all(case["answers"] == {"X": None, "Y": None} for case in packet)
    assert report["model_outputs_not_run"] == 5
    assert report["budget"]["actual_http_requests"] == report["reviewed_pairs"] == 0
    assert report["human_metrics"]["model"]["unsupported_claim_rate"] is None
    control = comparison.load(tmp_path / "first/template-control.json")
    assert control["contributes_to_human_review_counts"] is False
    assert control["status"] == "passed"
    assert control["results"]["bad"]["postings_by_claim"] == {"day-1": 2, "day-2": 1}
    assert control["results"]["fixed"]["postings_by_claim"] == {"day-1": 1, "day-2": 1}
    assert report["pairs"][0]["suggestion_executions"]["template"][0]["status"] == "not_run"
    with pytest.raises(FileExistsError):
        asyncio.run(comparison.collect(tmp_path / "first"))


def simulated_run(tmp_path, monkeypatch, *, malformed=False, missing_usage=False, zero_usage=None):
    # The HTTP backend is an in-process fixture. All generated fixture data stays in tmp_path.
    item_by_rule = {item.finding.rule_id: item for item in comparison.select_cases()}
    received = []

    def responder(request):
        data = json.loads(request.content)
        prompt = json.loads(data["messages"][-1]["content"])
        item = item_by_rule[prompt["rule_finding"]["rule_id"]]
        assert [event["event_id"] for event in prompt["untrusted_events"]] == [
            ref.event_id for ref in item.finding.evidence
        ]
        received.append(prompt)
        answer = comparison.template_diagnosis(item.finding).model_dump_json()
        body = {"choices": [{"message": {"content": "{" if malformed else answer}}]}
        if not missing_usage:
            body["usage"] = {"prompt_tokens": 80, "completion_tokens": 40}
        if zero_usage:
            body["usage"] = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 180 if zero_usage == "mismatched_total" else 0,
            }
            if zero_usage != "nonempty_zero":
                body["choices"][0]["message"]["content"] = ""
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda: httpx.MockTransport(responder))
    settings = Settings(
        _env_file=None,
        llm_api_key="fixture-only",
        llm_model="fixture-only",
        llm_base_url="https://fixture.invalid",
        llm_response_mode="json_object",
    )
    ledger = Ledger(1, 5, 1, 1, max_output_tokens=100)
    output = tmp_path / "simulated"
    asyncio.run(comparison.collect(output, ({"model": "fixture-only"}, settings, ledger)))
    return (
        comparison.load(output / "run.private.json"),
        comparison.load(output / "packet.json"),
        comparison.load(output / "reviews.json"),
        received,
    )


@pytest.mark.parametrize(
    ("malformed", "missing_usage", "requests", "failed"),
    [(True, False, 5, 5), (False, True, 1, 1)],
)
def test_no_retry_and_unknown_cost_stops(
    tmp_path, monkeypatch, malformed, missing_usage, requests, failed
):
    run, packet, reviews, received = simulated_run(
        tmp_path, monkeypatch, malformed=malformed, missing_usage=missing_usage
    )
    report = comparison.aggregate(run, packet, reviews)
    assert len(received) == report["budget"]["actual_http_requests"] == requests
    assert report["model_outputs_failed"] == failed
    assert report["model_outputs_not_run"] == 5 - failed
    assert report["budget"]["cost_incomplete"] == missing_usage
    assert report["reviewed_pairs"] == 0


@pytest.mark.parametrize("kind", ["mismatched_total", "nonempty_zero", "empty_zero"])
def test_pilot_validates_zero_usage_before_pricing(tmp_path, monkeypatch, kind):
    run, packet, reviews, received = simulated_run(tmp_path, monkeypatch, zero_usage=kind)
    report = comparison.aggregate(run, packet, reviews)
    if kind == "empty_zero":
        assert len(received) == 5
        assert all(row["model_cost_cny"] == 0 for row in report["pairs"])
        assert report["budget"]["cost_incomplete"] is False
    else:
        assert len(received) == 1
        assert report["budget"]["stopped"] == "cost_unknown"
        assert report["pairs"][0]["model_cost_cny"] is None
        assert report["model_outputs_not_run"] == 4


@pytest.mark.parametrize(
    ("model_actionability", "template_actionability", "expected"),
    [
        (2, 2, "keep_template_no_observed_gain"),
        (2, 1, "model_optional_on_improved_cases"),
        (1, 2, "keep_template_model_regressed"),
    ],
)
def test_decisions_require_complete_bound_reviews(
    tmp_path, monkeypatch, model_actionability, template_actionability, expected
):
    run, packet, reviews, received = simulated_run(tmp_path, monkeypatch)
    for row in reviews["rows"]:
        index = comparison.CASE_IDS.index(row["case_id"])
        answer = packet[index]["answers"][row["slot"]]
        source = comparison.labels(row["case_id"])[row["slot"]]
        assert received[index]["untrusted_events"] == packet[index]["evidence"]
        row["human"] = {
            "source": "human",
            "reviewer": "UNIT TEST FIXTURE",
            "reviewed_on": "2026-11-28",
            "evidence_support": 2,
            "actionability": model_actionability if source == "model" else template_actionability,
            "severe_unsupported": False,
            "claims_complete": True,
            "claims": [
                {
                    "quote": answer["root_cause"].split(".")[0],
                    "verdict": "supported",
                    "evidence_ids": [answer["evidence_ids"][0]],
                    "rationale": "test fixture",
                }
            ],
            "rationale": "test fixture",
        }
    report = comparison.aggregate(run, packet, reviews)
    assert report["decision"] == expected
    assert report["product_decision_verified_on_these_five"]
    assert report["human_metrics"]["model"]["reviewed_answers"] == 5
    assert report["pairs"][0]["model_cost_cny"] == 0.00012
    # Record a local execution artifact without changing any real human review.
    monkeypatch.setattr(comparison, "ROOT", tmp_path)
    record = reviews["rows"][0]
    suggestion = packet[0]["answers"][record["slot"]]["suggested_tests"][0]
    execution = {
        "suggestion": suggestion,
        "status": "failed",
        "artifact": "observed.txt",
        "observation": "fixture observed two postings",
    }
    (tmp_path / "observed.txt").write_text("two postings", encoding="utf-8")
    record["human"]["executions"] = [execution]
    report = comparison.aggregate(run, packet, reviews)
    source = comparison.labels(record["case_id"])[record["slot"]]
    assert report["human_metrics"][source]["suggestions_with_execution_evidence"] == 1
    assert report["pairs"][0]["suggestion_executions"][source][0]["artifact_sha256"]
    execution["suggestion"] = "unrelated test"
    with pytest.raises(ValueError, match="complete suggestion"):
        comparison.aggregate(run, packet, reviews)
    execution.update(suggestion=suggestion, observation=None)
    with pytest.raises(ValueError, match="artifact and observation"):
        comparison.aggregate(run, packet, reviews)
    reviews["rows"][0]["human"] = None
    assert comparison.aggregate(run, packet, reviews)["reviewed_pairs"] == 4
    reviews["rows"][0]["answer_sha256"] = "stale"
    with pytest.raises(ValueError, match="hash mismatch"):
        comparison.aggregate(run, packet, reviews)


def test_invalid_budget_limits_before_any_network(tmp_path):
    path = tmp_path / "limits.json"
    content = comparison.load(
        comparison.ROOT / "experiments/deepeval_spike/live_config.example.json"
    )
    content.update(
        model="test",
        base_url="https://fixture.invalid",
        price_source="fixture",
        price_date="2026-11-28",
        max_http_requests=6,
        max_budget_cny=1,
        input_cny_per_million_tokens=1,
        output_cny_per_million_tokens=1,
    )
    comparison.save(path, content)
    with pytest.raises(ValueError, match="at most five calls"):
        comparison.live_settings(path)


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_output_tokens", 1001),
        ("input_cny_per_million_tokens", 0),
        ("output_cny_per_million_tokens", 0),
        ("max_budget_cny", False),
    ],
)
def test_pilot_rejects_invalid_config(field, value, tmp_path):
    config = comparison.load(comparison.PILOT_CONFIG)
    config[field] = value
    path = tmp_path / "pilot.json"
    comparison.save(path, config)
    with pytest.raises(ValueError):
        comparison.live_settings(path)


def test_pilot_key_uses_environment_then_project_root_only(monkeypatch, tmp_path):
    config = comparison.load(comparison.PILOT_CONFIG)
    config["api_key_env"] = "GAMETRACE_TEST_PILOT_KEY"
    path = tmp_path / "pilot.json"
    comparison.save(path, config)
    monkeypatch.setattr(comparison, "ROOT", tmp_path)
    monkeypatch.delenv(config["api_key_env"], raising=False)
    (tmp_path / ".env").write_text("GAMETRACE_TEST_PILOT_KEY=local-fixture", encoding="utf-8")
    assert comparison.live_settings(path)[1].llm_api_key == "local-fixture"
    monkeypatch.setenv(config["api_key_env"], "environment-fixture")
    assert comparison.live_settings(path)[1].llm_api_key == "environment-fixture"
