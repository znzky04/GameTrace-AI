import json

import httpx
import pytest

from experiments.deepeval_spike import workflow
from experiments.deepeval_spike.budget import Ledger, RunStopped
from experiments.deepeval_spike.offline import HERE, ROOT, build_packet
from experiments.deepeval_spike.reviews import audit_reviews
from gametrace.config import Settings
from gametrace.llm_evaluation import load_llm_dataset, validate_llm_dataset


def write_reviews(path, records, *, bad_first=False):
    rows = workflow.blank_reviews(records)
    for index, row in enumerate(rows):
        payload = json.loads(records[index]["test_case"]["actual_output"])
        bad = index == 0 and bad_first
        row.update(
            label_origin="human",
            reviewer="TEST_FIXTURE_NOT_REAL_HUMAN",
            reviewed_at="2026-10-26T12:00:00+08:00",
            evidence_support=0 if bad else 2,
            actionability=2,
            severe_unsupported_claim=bad,
            error_excerpt=payload["root_cause"] if bad else None,
            rationale="Synthetic test label; never written to actual review data",
            claims_complete=True,
            status="completed",
            claims=[
                {
                    "text": payload["root_cause"],
                    "field": "root_cause",
                    "evidence_ids": payload["evidence_ids"],
                    "judgment": "unsupported" if bad else "supported",
                    "rationale": "Synthetic test fixture",
                },
                {
                    "text": payload["suggested_tests"][0],
                    "field": "suggested_tests",
                    "evidence_ids": [],
                    "judgment": "hypothesis",
                    "rationale": "Conditional test proposal in fixture",
                },
            ],
        )
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    return rows


def test_review_pending_and_claim_rate_requires_complete_review():
    records, _ = build_packet()
    humans, summary = audit_reviews(HERE / "human_review.jsonl", records)
    assert not humans
    assert summary["human_pending_answers"] == 15
    assert summary["unsupported_claim_rate"] is None


def test_complete_human_fixture_and_severe_false_accepts_are_visible(tmp_path):
    records, _ = build_packet()
    path = tmp_path / "reviews.jsonl"
    write_reviews(path, records, bad_first=True)
    humans, summary = audit_reviews(path, records)
    assert len(humans) == 15
    assert summary["reviewed_claim_count"] == 30
    assert summary["unsupported_claim_rate"] == 1 / 30
    results = workflow.score_records(
        records, workflow.mock_score, [r["answer_id"] for r in records[:5]], "mock"
    )
    report = workflow.calibration_report(records, results, path, "mock")
    assert report["agreement_count"] == 14
    assert report["agreement_denominator_all_selected"] == 15
    assert report["severe_claim_false_accepts"] == [records[0]["answer_id"]]
    assert report["stage_decision"] == "wait_live_results"
    assert report["is_publishable"] is False


@pytest.mark.parametrize(
    "change",
    [
        {"label_origin": None},
        {"output_hash": "stale"},
        {"reviewer": ""},
        {"evidence_support": 1.5},
        {"claims_complete": False},
    ],
)
def test_invalid_or_nonhuman_review_does_not_become_truth(tmp_path, change):
    records, _ = build_packet()
    path = tmp_path / "reviews.jsonl"
    rows = write_reviews(path, records)
    rows[0].update(change)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    humans, summary = audit_reviews(path, records)
    assert len(humans) == 14
    assert summary["review_errors"]
    assert summary["unsupported_claim_rate"] is None


def test_failures_not_scored_as_zero_and_repeat_coverage_is_separate(tmp_path):
    records, _ = build_packet()
    path = tmp_path / "reviews.jsonl"
    write_reviews(path, records)
    calls = 0

    def fail_once(record):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("fixture failure")
        return workflow.mock_score(record)

    results = workflow.score_records(
        records, fail_once, [r["answer_id"] for r in records[:5]], "mock"
    )
    assert results[0]["scores"] is None
    report = workflow.calibration_report(records, results, path, "mock")
    assert report["judge_failed_answers"] == 1
    assert report["agreement_count"] == 14
    assert report["agreement_denominator_all_selected"] == 15
    assert report["repeat_completed_pairs"] == 4


def test_stopped_run_keeps_every_unjudged_object():
    records, _ = build_packet()

    def stop(_):
        raise RunStopped("no_calls_allowed")

    results = workflow.score_records(records, stop, [r["answer_id"] for r in records[:5]], "live")
    assert len(results) == 20
    assert all(row["status"] == "not_run" and row["scores"] is None for row in results)


def test_cache_separates_configurations_and_repeats_bypass(tmp_path):
    records, _ = build_packet()
    calls = []

    def score(record):
        calls.append(1)
        return workflow.mock_score(record)

    first = workflow.cached_scorer(score, tmp_path, {"model": "fixture-a"})
    first(records[0])
    first(records[0])
    first(records[0] | {"cache_bypass": True})
    second = workflow.cached_scorer(score, tmp_path, {"model": "fixture-b"})
    second(records[0])
    assert len(calls) == 3
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_request_ledger_limits_unknown_cost_and_checkpoint(tmp_path):
    ledger = Ledger(1, 1, 1, 2, journal_path=tmp_path / "requests.jsonl")
    entry = ledger.begin({"prompt": "fixture"}, "judge")
    ledger.finish(
        entry, httpx.Response(200, json={"usage": {"prompt_tokens": 100, "completion_tokens": 20}})
    )
    assert ledger.report()["known_cost_cny"] == pytest.approx(0.00014)
    assert len((tmp_path / "requests.jsonl").read_text().splitlines()) == 2
    with pytest.raises(RunStopped, match="request_limit"):
        ledger.begin({}, "generation_A")
    unknown = Ledger(1, 5, 1, 2)
    entry = unknown.begin({}, "judge")
    with pytest.raises(RunStopped, match="cost_unknown"):
        unknown.finish(entry, httpx.Response(200, json={}))
    assert unknown.report()["cost_incomplete"] is True
    with pytest.raises(RunStopped):
        unknown.begin({}, "judge")


@pytest.mark.parametrize("budget", [-1, float("nan"), float("inf")])
def test_nonfinite_or_negative_budget_is_rejected(budget):
    with pytest.raises(ValueError):
        Ledger(budget, 1, 1, 1)


@pytest.mark.parametrize("limit", [0.5, True])
def test_request_limits_require_integers(limit):
    with pytest.raises(ValueError, match="limits"):
        Ledger(1, limit, 1, 1)


def test_ab_changes_only_system_prompt_and_keeps_parameters():
    item = validate_llm_dataset(load_llm_dataset(ROOT / "evals/llm_cases.json"))[0]
    settings = Settings(
        llm_api_key="unused", llm_base_url="https://unused.invalid", llm_model="fixed"
    )
    ledger = Ledger(0, 0, 1, 1)
    a = workflow.PromptVariantClient(settings, ledger, "A")
    b = workflow.PromptVariantClient(settings, ledger, "B")
    system_a, user_a = a._build_prompt(item.finding, item.case.events)
    system_b, user_b = b._build_prompt(item.finding, item.case.events)
    assert user_a == user_b
    assert system_b.startswith(system_a)
    pa, pb = a._payload(system_a, user_a), b._payload(system_b, user_b)
    for key in pa.keys() - {"messages"}:
        assert pa[key] == pb[key]


def test_ab_dry_run_covers_all_pairs_and_mock_is_never_adopted():
    split = json.loads((HERE / "split.json").read_text(encoding="utf-8"))
    assert set(split["development"]).isdisjoint(split["holdout"])
    dataset = load_llm_dataset(ROOT / "evals/llm_cases.json")
    rows = workflow.run_ab(dataset, split, "dry_run")
    report = workflow.paired_report(rows, "development", "dry_run")
    assert report["selected_cases"] == 20
    assert report["not_run_outputs"] == 40
    assert report["automatic_metrics"]["A"]["category_consistency"] is None
    assert report["unreviewed"] == 20
    rows = workflow.run_ab(dataset, split, "mock")
    report = workflow.paired_report(rows, "development", "mock")
    assert report["succeeded_outputs"] == 40
    assert report["is_publishable"] is False
    assert report["decision"] == "keep_A_pending_real_paired_review"


def test_cli_live_is_gated_before_any_component_is_constructed(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "workflow",
            "calibrate",
            "--mode",
            "live",
            "--confirm-live",
            "--output",
            str(tmp_path / "run"),
        ],
    )
    monkeypatch.setattr(workflow, "live_components", lambda _: pytest.fail("must not start live"))
    with pytest.raises(SystemExit):
        workflow.main()


def test_result_directory_never_silently_overwrites(tmp_path):
    workflow.write_bundle(tmp_path / "run", {"run_mode": "mock"}, [])
    with pytest.raises(FileExistsError):
        workflow.write_bundle(tmp_path / "run", {"run_mode": "mock"}, [])


def test_duplicate_and_disputed_human_labels_remain_unreviewed(tmp_path):
    records, _ = build_packet()
    path = tmp_path / "reviews.jsonl"
    rows = write_reviews(path, records)
    rows[1]["claims"][0]["judgment"] = "disputed"
    rows.append(rows[0].copy())
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    humans, report = audit_reviews(path, records)
    assert len(humans) == 13
    assert len(report["review_errors"]) == 3
    assert report["unsupported_claim_rate"] is None


def test_paired_improvement_never_adopts_mock_and_any_regression_blocks(tmp_path):
    split = json.loads((HERE / "split.json").read_text(encoding="utf-8"))
    dataset = load_llm_dataset(ROOT / "evals/llm_cases.json")
    rows = workflow.run_ab(dataset, {"development": split["development"][:1]}, "mock")
    path = tmp_path / "reviews.jsonl"
    reviews = write_reviews(path, [r["answer"] for r in rows])
    reviews[0]["evidence_support"] = 1
    reviews[0]["error_excerpt"] = "MOCK; no semantic claim"
    path.write_text("".join(json.dumps(row) + "\n" for row in reviews), encoding="utf-8")
    humans, _ = audit_reviews(path, [r["answer"] for r in rows])
    report = workflow.paired_report(rows, "development", "mock", humans)
    assert report["improved"] == 1
    assert report["decision"] == "keep_A_pending_real_paired_review"
    reviews[1]["actionability"] = 0
    reviews[1]["error_excerpt"] = "MOCK; no semantic claim"
    path.write_text("".join(json.dumps(row) + "\n" for row in reviews), encoding="utf-8")
    humans, _ = audit_reviews(path, [r["answer"] for r in rows])
    report = workflow.paired_report(rows, "development", "mock", humans)
    assert report["regressed"] == 1
    assert report["improved"] == 0


def test_config_rejects_embedded_key_before_reporting(tmp_path):
    config = json.loads((HERE / "live_config.example.json").read_text(encoding="utf-8"))
    config["api_key"] = "fixture-secret-do-not-report"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="environment"):
        workflow.read_config(path)
