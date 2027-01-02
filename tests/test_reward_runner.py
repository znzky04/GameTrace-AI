"""Acceptance criteria for the seeded matrix, independent of its saved summary."""

import json
import os
from collections import Counter
from copy import deepcopy
from itertools import count, product
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from gametrace.lab import lab_app
from gametrace.lab_export import export
from gametrace.log_analysis import detect_duplicate_rewards
from gametrace.reward_acceptance import DUPLICATES, verify_report
from gametrace.reward_checks import DAY, PLAN, judge
from gametrace.reward_perf import _reconcile
from gametrace.reward_runner import (
    BUILDS,
    BURST_SIZES,
    _send,
    candidate_summary,
    compare_cases,
    execute,
)
from gametrace.reward_score import evaluate_instances, measure
from gametrace.schemas import GameEvent
from tests.test_reward_checks import PLAYER, SPECS, T, trace


def test_instance_identity_and_repeated_predictions():
    assert measure(["a", "b"], ["a", "c"]) == dict(tp=1, fp=1, fn=1, precision=0.5, recall=0.5)
    assert measure(["a", "b"], ["a", "a"])["fp"] == 1
    assert measure([], []) == dict(tp=0, fp=0, fn=0, precision=None, recall=None)


def test_instance_gaps_count_as_misses():
    score = evaluate_instances()
    assert (score["instances"], score["tp"], score["fp"], score["fn"]) == (36, 12, 0, 6)
    assert score["recall"] == pytest.approx(2 / 3)
    assert score["abstain"] == len(score["missing_evidence"]) == 6
    assert score["sql"] == {k: score[k] for k in ("tp", "fp", "fn", "precision", "recall")}
    assert all(sorted(b["detected"]) == sorted(b["sql"]) for b in score["details"])


def test_absent_both_sides_never_verified():
    result = compare_cases([])
    assert len(result) == 15
    assert all(c["after"] == c["before"] == "NOT_COVERED" and not c["verified_fix"] for c in result)
    with pytest.raises(ValueError, match="Duplicate"):
        compare_cases([dict(id="GT001", build="bad")] * 2)
    assert verify_report({"schema_version": 1, "cases": []})


def test_lab_does_not_enable_configured_models_or_persistent_db(tmp_path, monkeypatch):
    monkeypatch.setenv("GAMETRACE_DATABASE_URL", "sqlite:///forbidden.db")
    monkeypatch.setenv("GAMETRACE_LLM_MODEL", "unused")
    app = lab_app(tmp_path)
    with TestClient(app) as client:
        assert app.state.container.settings.database_url == "sqlite://"
        assert app.state.container.settings.llm_model is None
        assert client.get("/health").json()["llm_configured"] is False
        assert client.get("/lab").status_code == 200
        assert client.get("/api/v1/lab").json()["enabled"] is False


@pytest.fixture(scope="module")
def observed():
    dsn = os.environ.get("GAMETRACE_TEST_MYSQL_DSN")
    if not dsn:
        pytest.skip("Use the isolated MySQL lab test command")
    report = execute(dsn, users=())
    assert dsn not in json.dumps(report)
    assert not verify_report(report, functional=True)
    return json.loads(json.dumps(report))


def test_archive_escapes_embedded_data_and_refuses_overwrite(observed, tmp_path):
    data = deepcopy(observed)
    data["source"] = "</script><script>bad()</script>"
    output = tmp_path / "archive.html"
    export(data, output)
    html = output.read_text(encoding="utf8")
    assert data["source"] not in html
    assert r"\u003c/script\u003e" in html
    with pytest.raises(FileExistsError):
        export(data, output)


def test_live_http_mysql_matrix(observed):
    assert verify_report(observed, functional=True) == []
    assert verify_report(observed) == ["Unexpected or missing burst"]
    assert len(observed["sql_duplicates"]) == 7
    assert sum(c["verified_fix"] for c in observed["comparisons"]) == 6
    for c in observed["cases"]:
        if c["id"] == "GT014":
            assert len(c["ledger"]) == 1 and len(c["events"]) == 2
            assert not c["log_alerts"]


@pytest.mark.parametrize(
    ("key", "remove"), [("GT008", "committed_before_retry"), ("GT009", "events")]
)
def test_missing_trigger_cannot_verify_fix(observed, key, remove):
    report = deepcopy(observed)
    bad = next(c for c in report["cases"] if c["build"] == "bad" and c["id"] == key)
    bad.pop(remove)
    comparison = next(c for c in compare_cases(report["cases"]) if c["id"] == key)
    assert comparison["before"] == "FAILED" and comparison["after"] == "PASSED"
    assert comparison["verified_fix"] is False
    assert verify_report(report, functional=True)


@pytest.mark.parametrize(
    "change",
    ["balance", "verdict", "case", "score", "comparison", "sql", "counts", "actual", "logs"],
)
def test_offline_replay_rejects_damaged_controls(observed, change):
    report = deepcopy(observed)
    if change == "balance":
        report["cases"][0]["balance"] += 50
    elif change == "sql":
        report["sql_duplicates"].pop()
    elif change == "counts":
        report["counts"]["fixed"]["PASSED"] = 15
    elif change == "actual":
        report["cases"][0]["actual"] += 50
    elif change == "logs":
        next(c for c in report["cases"] if c["log_alerts"])["log_alerts"][0]["severity"] = "warning"
    elif change == "case":
        report["cases"].pop()
    elif change == "score":
        report["score"]["fn"] = 0
    elif change == "comparison":
        report["comparisons"][-1]["verified_fix"] = False
    else:
        report["cases"][0]["verdict"] = "NOT_COVERED"
    assert verify_report(report, functional=True)


@pytest.fixture
def matrix():
    """Offline copies of the 15 traces, separated by player, case and build."""
    cases = []
    sql = []
    for spec in PLAN:
        for build in BUILDS:
            key = spec.id
            player = f"player-{build}-{key}"
            case = json.loads(json.dumps(trace(key, build)).replace(PLAYER, player))
            for req in case["requests"]:
                req.update(player_id=player, build=build, activity_id="daily_login")
                if key == "GT009":
                    req["race_id"] = player
            for group in [case, case.get("committed_before_retry", {})]:
                for rows in ("claims", "ledger", "requests", "events"):
                    for row in group.get(rows, []):
                        row["request_id"] = player + "-" + row["request_id"]
                        if "claim_id" in row:
                            row["claim_id"] += 10 * len(cases)
                        for ref in (row, row.get("body"), row.get("attributes")):
                            if ref and "entry_id" in ref:
                                ref["entry_id"] = player + "-" + ref["entry_id"]
            for event in case["events"]:
                event["event_id"] = f"{player}-{event['event_id']}"
            amount = len(spec.days) * 100
            delta = case["balance"] - case["opening"] if case["opening"] is not None else None
            alerts = detect_duplicate_rewards([GameEvent.model_validate(e) for e in case["events"]])
            duplicate = build == "bad" and key in DUPLICATES
            if duplicate:
                sql.append(
                    dict(player_id=player, activity_id="daily_login", game_day=DAY, postings=2)
                )
            case.update(
                id=key,
                title=spec.title,
                expected=amount,
                expected_balance=None if key == "GT005" else 1000 + amount,
                actual=delta,
                duration_ms=2.5,
                intervention="redeliver_event" if key == "GT014" else None,
                log_alerts=[a.model_dump(mode="json") for a in alerts],
                sql_duplicate=duplicate,
                committed_before_retry=case.get("committed_before_retry"),
            )
            cases.append(case)
    report = dict(
        schema_version=2,
        plan_mode="complete",
        load_enabled=False,
        performance=[],
        id="b" * 32,
        source="offline",
        created_at=T,
        environment=dict(
            mysql="fixture",
            isolation="fixture",
            packages={
                key: "fixture" for key in ("fastapi", "uvicorn", "sqlalchemy", "pymysql", "httpx")
            },
        ),
        cases=cases,
        sql_duplicates=sql,
        score=evaluate_instances(),
    )
    _refresh(report)
    return report


def _refresh(report):
    cases = report["cases"]
    for case in cases:
        case["verdict"], case["reason"] = judge(SPECS[case["id"]], case)
    pairs = compare_cases(cases)
    report.update(
        counts={b: dict(Counter(c["verdict"] for c in cases if c["build"] == b)) for b in BUILDS},
        comparisons=pairs,
        candidate=candidate_summary(
            cases, pairs, report["performance"], load_enabled=report["load_enabled"]
        ),
    )


def _fixed(matrix, key):
    return next(c for c in matrix["cases"] if c["id"] == key and c["build"] == "fixed")


@pytest.mark.parametrize(
    ("key", "at"),
    [
        ("GT006", "2027-01-01T04:00:01+08:00"),
        ("GT002", "2026-12-22T08:00:01+08:00"),
        ("GT008", "2026-12-22T07:59:59+08:00"),
        ("GT009", "2026-12-22T08:00:01+08:00"),
    ],
)
def test_clock_must_match_plan_even_if_events_agree(matrix, key, at):
    case = _fixed(matrix, key)
    request = case["requests"][-1]
    # GT002 reuses its request ID. GT009's events arrive in reverse order.
    event = next(e for e in reversed(case["events"]) if e["request_id"] == request["request_id"])
    request["at"] = event["timestamp"] = at
    _refresh(matrix)
    assert case["verdict"] == "NOT_COVERED"
    assert matrix["candidate"]["status"] == "HOLD"
    assert verify_report(matrix, functional=True)


def test_clock_accepts_equivalent_utc_and_later_new_requests(matrix):
    _fixed(matrix, "GT006")["requests"][0]["at"] = "2026-12-31T20:00:00Z"
    for key in ("GT002", "GT009"):
        _fixed(matrix, key)["requests"][1]["at"] = "2026-12-22T00:00:00Z"
    retry = _fixed(matrix, "GT008")
    retry["requests"][1]["at"] = retry["events"][1]["timestamp"] = "2026-12-22T08:00:01+08:00"
    _refresh(matrix)
    assert verify_report(matrix, functional=True) == []
    assert matrix["candidate"]["status"] == "PASS"


@pytest.mark.parametrize(
    ("build", "invalid"),
    [("normal", 0), ("fixed", None), ("fixed", True), ("fixed", 1.0), ("bad", 1)],
)
def test_claim_guard_must_match_build_when_present(matrix, build, invalid):
    case = next(c for c in matrix["cases"] if c["id"] == "GT001" and c["build"] == build)
    row = case["claims"][0]
    row["guard_key"] = None if build == "bad" else 1
    assert verify_report(matrix, functional=True) == []
    row["guard_key"] = invalid
    _refresh(matrix)
    assert case["verdict"] == "INCONCLUSIVE"
    assert matrix["candidate"]["status"] == "HOLD"
    assert verify_report(matrix, functional=True)


def test_claim_guard_before_retry_requires_exact_type(matrix):
    case = _fixed(matrix, "GT008")
    case["claims"][0]["guard_key"] = 1
    case["committed_before_retry"]["claims"][0]["guard_key"] = True
    _refresh(matrix)
    assert case["verdict"] == "INCONCLUSIVE"
    assert matrix["candidate"]["status"] == "HOLD"
    assert verify_report(matrix, functional=True)


@pytest.fixture
def loaded_matrix(matrix):
    """All bursts share the same two SQL primary key spaces as the functional cases."""
    ids = count(10_000)
    for n, mode, build in product(BURST_SIZES, ("hot", "individual"), ("bad", "fixed")):
        players = 1 if mode == "hot" else n
        bad = build == "bad"
        postings = 2 * n if bad else players
        details = []
        for index in range(players):
            player = f"perf-{n}-{mode}-{build}-{index}"
            claims, ledger = [], []
            for _ in range(postings // players):
                cid = next(ids)
                row = dict(
                    claim_id=cid,
                    request_id=f"req-{cid}",
                    player_id=player,
                    activity_id="daily_login",
                    game_day=DAY,
                )
                claims.append(dict(row, build=build, guard_key=None if bad else 1))
                ledger.append(dict(row, entry_id=f"entry-{cid}", amount=100))
            state = dict(
                player_exists=True, balance=1000 + 100 * len(ledger), claims=claims, ledger=ledger
            )
            details.append(_reconcile(player, build, 1000, state))
        matrix["performance"].append(
            dict(
                users=n,
                mode=mode,
                build=build,
                requests=2 * n,
                http_failures=0,
                response_failures=0,
                players_count=players,
                business_errors=int(bad) * players,
                ledger_count=postings,
                overpaid=(postings - players) * 100,
                p50_ms=5,
                p95_ms=5,
                mean_ms=5,
                duration_s=0.01,
                rps=200 * n,
                reconciliation=details,
            )
        )
    matrix["load_enabled"] = True
    matrix["environment"]["packages"]["locust"] = "fixture"
    _refresh(matrix)
    assert matrix["candidate"]["status"] == "PASS"
    assert verify_report(matrix) == []
    return matrix


@pytest.mark.parametrize("source", ["functional", "other_burst", "other_player"])
@pytest.mark.parametrize("key", ["entry_id", "claim_id"])
def test_burst_rejects_reused_primary_key(loaded_matrix, source, key):
    bursts = loaded_matrix["performance"]
    target = bursts[-1]["reconciliation"][-1]
    origin = {
        "functional": _fixed(loaded_matrix, "GT001"),
        "other_burst": bursts[0]["reconciliation"][0],
        "other_player": bursts[-1]["reconciliation"][0],
    }[source]
    target["ledger"][0][key] = origin["ledger"][0][key]
    if key == "claim_id":
        target["claims"][0][key] = origin["claims"][0][key]
    _refresh(loaded_matrix)
    assert loaded_matrix["candidate"]["status"] == "HOLD"
    assert verify_report(loaded_matrix)


@pytest.mark.parametrize(("index", "invalid"), [(0, 1), (-1, True)])
def test_burst_rejects_inconsistent_guard(loaded_matrix, index, invalid):
    detail = loaded_matrix["performance"][index]["reconciliation"][0]
    detail["claims"][0]["guard_key"] = invalid
    _refresh(loaded_matrix)
    assert loaded_matrix["candidate"]["status"] == "HOLD"
    assert verify_report(loaded_matrix)


def _controls(matrix):
    matrix["plan_mode"] = "controls"
    empty = _fixed(matrix, "GT011")
    empty.update(
        executed=[],
        requests=[],
        events=[],
        ledger=[],
        claims=[],
        balance=1000,
        actual=0,
        intervention="omit_claims",
    )
    partial = _fixed(matrix, "GT012")
    for field in ("requests", "events", "executed"):
        partial[field] = partial[field][:1]
    partial["intervention"] = "omit_retry"
    _fixed(matrix, "GT013").update(events=[], intervention="drop_events")
    _refresh(matrix)


def test_complete_summary_and_export(matrix, tmp_path):
    assert verify_report(matrix, functional=True) == []
    assert verify_report(matrix) == ["Unexpected or missing burst"]
    assert matrix["counts"] == {
        "normal": {"PASSED": 15},
        "bad": {"FAILED": 8, "PASSED": 7},
        "fixed": {"PASSED": 15},
    }
    summary = matrix["candidate"]
    assert summary["status"] == "PASS" and summary["verified_fixes"] == 8
    assert summary["passed"] == summary["total"] == 15 and summary["unresolved"] == []
    assert "未执行压测" in summary["reason"]
    export(matrix, tmp_path / "complete.html")


def test_controls_hold_and_legacy_replay(matrix):
    _controls(matrix)
    assert verify_report(matrix, functional=True) == []
    summary = matrix["candidate"]
    assert summary["status"] == "HOLD" and summary["verified_fixes"] == 6
    assert summary["unresolved"] == ["GT011", "GT012", "GT013"]
    assert summary["passed"] == 12 and summary["total"] == 15
    for field in ("candidate", "plan_mode", "load_enabled"):
        del matrix[field]
    matrix["schema_version"] = 1
    assert verify_report(matrix, functional=True) == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("plan_mode", "controls"),
        ("plan_mode", "default"),
        ("plan_mode", None),
        ("schema_version", 1),
        ("schema_version", True),
        ("load_enabled", 0),
        ("load_enabled", True),
        ("candidate", {}),
        ("performance", None),
        ("source", ""),
        ("source", 123),
        ("source", "\ud800"),
        ("id", "bad/path"),
        ("id", []),
        ("created_at", "2026-12-22T12:34:56"),
        ("created_at", "invalid"),
        ("cases", [None]),
        ("cases", {}),
        ("performance", [{"users": [], "build": "fixed", "mode": "hot"}]),
        ("comparisons", []),
        ("counts", None),
        ("score", float("nan")),
    ],
)
def test_corrupt_header_rejected(matrix, key, value):
    matrix[key] = value
    assert verify_report(matrix, functional=True)


@pytest.mark.parametrize(
    "field",
    [
        "candidate",
        "plan_mode",
        "load_enabled",
        "performance",
        "score",
        "source",
        "id",
        "created_at",
        "environment",
    ],
)
def test_missing_data_rejected(matrix, field):
    del matrix[field]
    assert verify_report(matrix, functional=True)


@pytest.mark.parametrize("value", [None, [], "", 1, {"schema_version": []}])
def test_malformed_report_never_raises(value):
    assert verify_report(value)


def test_reused_event_identity_is_not_local_to_a_case(matrix):
    case = _fixed(matrix, "GT001")
    case["events"][0]["event_id"] = _fixed(matrix, "GT013")["events"][0]["event_id"]
    assert "Reused event_id across scenarios" in verify_report(matrix, functional=True)


def test_invalid_request_envelope_rejected_even_when_other_records_agree(matrix):
    case = _fixed(matrix, "GT009")
    for req in case["requests"]:
        del req["race_id"]
    assert verify_report(matrix, functional=True)


def test_missing_load_details_hold_for_evidence(matrix):
    matrix["load_enabled"] = True
    matrix["performance"] = [dict(users=10, mode="hot", build="fixed")]
    _refresh(matrix)
    assert matrix["candidate"]["status"] == "HOLD"
    assert verify_report(matrix)


def test_load_disappearing_cannot_downgrade_to_functional(matrix, tmp_path):
    matrix["load_enabled"] = True
    matrix["environment"]["packages"]["locust"] = "fixture"
    assert verify_report(matrix)
    assert verify_report(matrix, functional=True)
    with pytest.raises(ValueError, match="missing burst"):
        export(matrix, tmp_path / "incomplete.html")
    _refresh(matrix)
    assert matrix["candidate"]["status"] == "HOLD"
    matrix["load_enabled"] = False
    _refresh(matrix)
    assert verify_report(matrix, functional=True)


@pytest.mark.parametrize("key", ["GT011", "GT012", "GT013"])
def test_control_intervention_must_match_actual_trace(matrix, key):
    _controls(matrix)
    case = _fixed(matrix, key)
    if key == "GT011":
        case["balance"] = 1100
        case["actual"] = 100
    elif key == "GT012":
        case["requests"] = []
    else:
        case["events"] = [_fixed(matrix, "GT001")["events"][0]]
    _refresh(matrix)
    assert verify_report(matrix, functional=True)


def test_incomplete_baseline_keeps_unresolved_and_prevents_pass(matrix):
    bad = next(c for c in matrix["cases"] if c["id"] == "GT008" and c["build"] == "bad")
    bad["committed_before_retry"] = None
    _refresh(matrix)
    assert matrix["candidate"]["status"] == "HOLD"
    assert matrix["candidate"]["unresolved"] == ["GT008"]
    assert matrix["candidate"]["verified_fixes"] == 7
    assert verify_report(matrix, functional=True)


def test_fixed_failure_overrides_control_gaps(matrix):
    _controls(matrix)
    _fixed(matrix, "GT001")["balance"] += 100
    _refresh(matrix)
    assert matrix["candidate"]["status"] == "FAIL"
    assert "GT001" in matrix["candidate"]["unresolved"]
    assert verify_report(matrix, functional=True)


def test_fixed_load_failure_overrides_pass(matrix):
    matrix["load_enabled"] = True
    matrix["performance"] = [
        dict(build="fixed", mode="hot", users=10, reconciliation=[], requests=20, http_failures=1)
    ]
    _refresh(matrix)
    assert matrix["candidate"]["status"] == "FAIL"
    assert verify_report(matrix)


def test_mismatched_comparison_rejected(matrix):
    matrix["comparisons"][0] = matrix["comparisons"][1]
    assert verify_report(matrix, functional=True)
    assert candidate_summary(matrix["cases"], matrix["comparisons"], [])["status"] == "HOLD"


def test_case_and_candidate_duplicates_rejected(matrix):
    matrix["candidate"]["verified_fixes"] = 6
    assert verify_report(matrix, functional=True)
    matrix["candidate"]["verified_fixes"] = 8
    matrix["cases"].append(matrix["cases"][1])
    assert verify_report(matrix, functional=True)


def test_sandbox_clock_override():
    client = Mock()
    client.post.return_value.status_code = 200
    client.post.return_value.json.return_value = {}
    assert _send(client, "player-01", "fixed", "r", "领取", at=T)["at"] == T
    assert client.post.call_args.kwargs["json"]["at"] == T


def test_live_complete_http_matrix():
    dsn = os.environ.get("GAMETRACE_TEST_MYSQL_DSN")
    if not dsn:
        pytest.skip("Use the isolated MySQL lab test command")
    report = execute(dsn, users=(), complete=True)
    assert verify_report(report, functional=True) == []
    assert report["candidate"]["status"] == "PASS"
    assert report["candidate"]["verified_fixes"] == 8
    assert len(report["cases"]) == 45
    assert all(case["planned"] == case["executed"] for case in report["cases"])
