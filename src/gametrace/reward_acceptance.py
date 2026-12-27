"""Predeclared expectations for this seeded experiment, never a general release gate."""

import json
import re
from collections import Counter
from dataclasses import replace
from datetime import datetime

from gametrace.log_analysis import detect_duplicate_rewards
from gametrace.reward_checks import PLAN, judge, trigger_verified
from gametrace.reward_runner import BUILDS, burst_issues, candidate_summary, compare_cases
from gametrace.reward_score import evaluate_instances
from gametrace.schemas import GameEvent

DUPLICATES = {"GT002", "GT003", "GT008", "GT009", "GT010", "GT011", "GT012"}
FAILURES = DUPLICATES | {"GT015"}
GAPS = {"GT011": "NOT_COVERED", "GT012": "NOT_COVERED", "GT013": "INCONCLUSIVE"}


def _same_json(a, b):
    # Preserve booleans and integers as distinct JSON types.
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(
        b, sort_keys=True, allow_nan=False
    )


def _evidence_matches(spec, case, gaps):
    key = spec.id
    if (
        case["title"] != spec.title
        or type(case["duration_ms"]) not in (int, float)
        or not 0 <= case["duration_ms"] < float("inf")
    ):
        return False
    if key != "GT008" and case["committed_before_retry"] is not None:
        return False
    for request in case["requests"]:
        if (
            request["player_id"] != case["player_id"]
            or request["activity_id"] != "daily_login"
            or request["build"] != case["build"]
            or (key == "GT009") != ("race_id" in request)
        ):
            return False
    if case["build"] == "fixed" and key in gaps:
        interventions = {"GT011": "omit_claims", "GT012": "omit_retry", "GT013": "drop_events"}
        if case["intervention"] != interventions[key]:
            return False
        if key == "GT013":
            # The only missing evidence must be the deliberately removed event.
            return case["events"] == [] and judge(spec, case) == (
                "INCONCLUSIVE",
                "服务事件数量与计划不一致，无法确认完整链路",
            )
        # Verify the prefix that actually ran instead of accepting any partial trace.
        stop = 0 if key == "GT011" else 1
        prefix = replace(spec, steps=spec.steps[:stop], days=spec.days[:stop])
        return case["planned"] == list(spec.steps) and trigger_verified(
            prefix, dict(case, planned=list(prefix.steps))
        )
    intervention = "redeliver_event" if key == "GT014" else None
    return case["intervention"] == intervention and trigger_verified(spec, case)


def _valid_header(report, version):
    if type(version) is not int or version not in (1, 2):
        return False
    env = report["environment"]
    packages = env["packages"]
    required = {"fastapi", "uvicorn", "sqlalchemy", "pymysql", "httpx"}
    if (
        not isinstance(packages, dict)
        or not required <= packages.keys()
        or not all(
            isinstance(value, str) and value.strip()
            for value in (report["source"], env["mysql"], env["isolation"], *packages.values())
        )
        or not re.fullmatch(r"[0-9a-f]{32}", report["id"])
        or datetime.fromisoformat(report["created_at"]).tzinfo is None
        or any(
            not isinstance(report[k], list)
            for k in ("cases", "comparisons", "performance", "sql_duplicates")
        )
    ):
        return False
    if version == 1:
        return not {"plan_mode", "load_enabled", "candidate"}.intersection(report)
    return report["plan_mode"] in ("controls", "complete") and type(report["load_enabled"]) is bool


def verify_report(report, *, functional=False):
    """Replay evidence and check expectations independently of the saved verdict text."""
    errors = []
    specs = {s.id: s for s in PLAN}
    try:
        if not isinstance(report, dict) or type(functional) is not bool:
            return ["Incomplete or malformed report"]
        # A report also has to survive a strict UTF-8 JSON export.
        json.dumps(report, ensure_ascii=False, allow_nan=False).encode("utf-8")
        version = report["schema_version"]
        if not _valid_header(report, version):
            return ["Invalid report header, version or plan mode"]
        cases = report["cases"]
        gaps = GAPS if report.get("plan_mode", "controls") == "controls" else {}
        perf = report["performance"]
        enabled = report.get("load_enabled", not functional)
        packages = report["environment"]["packages"]
        if enabled == functional or ("locust" in packages) != enabled:
            errors.append("Unexpected or missing burst")
        keys = Counter((c["id"], c["build"]) for c in cases)
        if keys != Counter((id_, build) for id_ in specs for build in BUILDS):
            return ["Expected exactly one result per build and scenario"]
        if len({c["player_id"] for c in cases}) != len(cases):
            errors.append("Test identities were reused")
        for group, key in (
            ("events", "event_id"),
            ("ledger", "entry_id"),
            ("claims", "claim_id"),
            ("requests", "request_id"),
        ):
            # A request may repeat within GT002, but never across isolated runs.
            ids = [k for c in cases for k in {row[key] for row in c[group]}]
            if len(ids) != len(set(ids)):
                errors.append(f"Reused {key} across scenarios")
        expected_counts = {
            b: dict(Counter(c["verdict"] for c in cases if c["build"] == b)) for b in BUILDS
        }
        if not _same_json(report["counts"], expected_counts):
            errors.append("Summary counts disagree with cases")
        sql_rows = []
        for c in cases:
            key, b = c["id"], c["build"]
            expected = "PASSED"
            if b == "bad" and key in FAILURES:
                expected = "FAILED"
            if b == "fixed":
                expected = gaps.get(key, expected)
            actual, reason = judge(specs[key], c)
            if not _evidence_matches(specs[key], c, gaps):
                errors.append(f"{key} {b} unexpected trigger or intervention")
            delta = c["balance"] - c["opening"] if c["opening"] is not None else None
            amount = len(specs[key].days) * 100
            if (
                not _same_json(c["actual"], delta)
                or not _same_json(c["expected"], amount)
                or not _same_json(c["expected_balance"], None if key == "GT005" else 1000 + amount)
                or c["reason"] != reason
            ):
                errors.append(f"{key} {b} inconsistent displayed result")
            logs = detect_duplicate_rewards([GameEvent.model_validate(e) for e in c["events"]])
            if not _same_json(c["log_alerts"], [a.model_dump(mode="json") for a in logs]):
                errors.append(f"{key} {b} inconsistent event evidence")
            grouped = Counter(
                (r["player_id"], r["activity_id"], r["game_day"]) for r in c["ledger"]
            )
            sql_rows.extend((*identity, n) for identity, n in grouped.items() if n > 1)
            if actual != expected or actual != c["verdict"]:
                errors.append(f"{key} {b} expected {expected}, replayed {actual}")
            duplicate = b == "bad" and key in DUPLICATES
            if c["sql_duplicate"] is not duplicate or len(c["log_alerts"]) != int(duplicate):
                errors.append(f"{key} {b} unexpected duplicate observation")
        if any(type(row["postings"]) is not int for row in report["sql_duplicates"]) or Counter(
            sql_rows
        ) != Counter(
            (r["player_id"], r["activity_id"], r["game_day"], r["postings"])
            for r in report["sql_duplicates"]
        ):
            errors.append("SQL summary disagrees with ledger")
        pairs = compare_cases(cases)
        if not _same_json(pairs, report["comparisons"]) or {
            p["id"] for p in pairs if p["verified_fix"]
        } != FAILURES - set(gaps):
            errors.append("Unexpected paired comparison or missing trigger evidence")
        score = report["score"]
        if not _same_json(score, evaluate_instances()):
            errors.append("Synthetic results differ from replay")
        if (score["instances"], score["abstain"]) != (36, 6) or any(
            (s["tp"], s["fp"], s["fn"]) != (12, 0, 6) for s in (score, score["sql"])
        ):
            errors.append("Unexpected synthetic instance score")
        issues, _ = burst_issues(perf, cases, enabled)
        errors.extend(issues)
        if version == 2 and not _same_json(
            report["candidate"], candidate_summary(cases, pairs, perf, load_enabled=enabled)
        ):
            errors.append("Candidate summary disagrees with replay")
    except (
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        AttributeError,
        ArithmeticError,
        RecursionError,
    ):
        errors.append("Incomplete or malformed report")
    return list(dict.fromkeys(errors))
