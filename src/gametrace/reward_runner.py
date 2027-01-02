"""Drive the controlled reward target over TCP and compare committed MySQL state."""

import socket
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from uuid import uuid4

import httpx
import uvicorn
from sqlalchemy import text

from gametrace.log_analysis import detect_duplicate_rewards
from gametrace.reward_api import create_reward_app, reward_engine
from gametrace.reward_checks import PLAN, claim_guard_valid, judge, read_state, trigger_verified
from gametrace.reward_score import evaluate_instances
from gametrace.schemas import GameEvent

BUILDS = ("normal", "bad", "fixed")
CLOCKS = {
    "03:59:59": "2026-12-23T03:59:59+08:00",
    "04:00:00": "2026-12-23T04:00:00+08:00",
    "活动结束": "2027-01-01T04:00:00+08:00",
}
FAULTS = {
    "等待超时": "delay",
    "事务中断": "rollback",
    "并发 A": "race",
    "并发 B": "race",
    "金额故障": "wrong_amount",
}


@contextmanager
def live_target(dsn):
    """Reserve the loopback port before starting the worker. No external proxy."""
    app = create_reward_app(dsn)
    config = uvicorn.Config(
        app,
        log_config=None,
        access_log=False,
        proxy_headers=False,
        ws="none",
        lifespan="on",
        log_level="warning",
    )
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 20
            while not server.started:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Reward service did not start")
                time.sleep(0.03)
            with httpx.Client(base_url=url, trust_env=False, timeout=15) as client:
                yield client, app.state
        finally:
            server.should_exit = True
            worker.join(20)
            if worker.is_alive():
                raise RuntimeError("Reward service did not stop")


def _send(client, player, build, request_id, step, *, at=None):
    at = at or CLOCKS.get(step, "2026-12-22T09:00:00+08:00")
    fault = FAULTS.get(step, "none")
    payload = dict(
        player_id=player,
        request_id=request_id,
        at=at,
        build=build,
        activity_id="daily_login",
        fault=fault,
    )
    if fault == "race":
        payload["race_id"] = player
    started = time.perf_counter()
    try:
        timeout = httpx.Timeout(15, read=0.3) if fault == "delay" else 15
        response = client.post("/rewards/claim", json=payload, timeout=timeout)
        status, body = str(response.status_code), response.json()
    except httpx.ReadTimeout:
        status, body = "READ_TIMEOUT", None
    return dict(
        **payload,
        step=step,
        status=status,
        body=body,
        latency_ms=round(1000 * (time.perf_counter() - started), 3),
    )


def _scenario(client, engine, events, spec, build, *, complete=False):
    started = time.perf_counter()
    player = "gt_" + uuid4().hex
    if spec.id != "GT005":
        client.post("/players", json={"player_id": player}).raise_for_status()
    initial = read_state(engine, player)
    opening = initial["balance"]
    steps = spec.steps
    intervention = None
    if build == "fixed" and not complete:
        # The comparison needs both a missing run and a plausible-looking partial run.
        if spec.id in ("GT011", "GT012"):
            steps = steps[: 0 if spec.id == "GT011" else 1]
            intervention = "omit_claims" if not steps else "omit_retry"
    requests = []
    snapshot = None
    if spec.id == "GT009":
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(_send, client, player, build, uuid4().hex, step) for step in steps]
            requests = [f.result() for f in tasks]
    else:
        for step in steps:
            rid = requests[0]["request_id"] if step == "原请求重发" else uuid4().hex
            requests.append(_send(client, player, build, rid, step))
            if step == "等待超时":
                snapshot = read_state(engine, player)

    state = read_state(engine, player)
    observed = [e for e in events if e["player_hash"] == player]
    if spec.id == "GT013" and build == "fixed" and not complete:
        intervention = "drop_events"
        observed = []
    if spec.id == "GT014" and observed:
        intervention = "redeliver_event"
        observed.append(dict(observed[0], event_id=uuid4().hex))
    expected = len(spec.days) * 100
    balance = state["balance"]
    case = dict(
        id=spec.id,
        title=spec.title,
        build=build,
        player_id=player,
        expected=expected,
        expected_balance=None if spec.id == "GT005" else 1000 + expected,
        opening=opening,
        opening_player_exists=initial["player_exists"],
        actual=balance - opening if None not in (opening, balance) else None,
        **state,
        planned=list(spec.steps),
        executed=[r["step"] for r in requests],
        requests=requests,
        events=observed,
        intervention=intervention,
        committed_before_retry=snapshot,
        duration_ms=round((time.perf_counter() - started) * 1000, 3),
    )
    case["verdict"], case["reason"] = judge(spec, case)
    alerts = detect_duplicate_rewards([GameEvent.model_validate(e) for e in observed])
    case["log_alerts"] = [a.model_dump(mode="json") for a in alerts]
    return case


def compare_cases(cases):
    by_key = {(c["id"], c["build"]): c for c in cases}
    if len(by_key) != len(cases):
        raise ValueError("Duplicate case identity")
    pairs = []
    for spec in PLAN:
        old = by_key.get((spec.id, "bad"))
        new = by_key.get((spec.id, "fixed"))
        before = judge(spec, old)[0] if old else "NOT_COVERED"
        after, reason = judge(spec, new) if new else ("NOT_COVERED", "缺少修复版运行")
        verified = (
            before == "FAILED"
            and after == "PASSED"
            and trigger_verified(spec, old)
            and trigger_verified(spec, new)
        )
        if verified:
            reason = "同条件复验通过，原异常未复现"
        elif before == "FAILED" and after == "PASSED":
            reason = "未证实两次触发条件一致，保留原异常"
        elif before == "PASSED" and after == "PASSED":
            reason = "两次均符合预期"
        elif before in ("NOT_COVERED", "INCONCLUSIVE") and after == "PASSED":
            reason = "基线证据不全，仅能说明本次通过"
        pairs.append(
            dict(
                id=spec.id,
                title=spec.title,
                before=before,
                after=after,
                reason=reason,
                verified_fix=verified,
            )
        )
    return pairs


BURST_SIZES = (1, 10, 50, 100)


def _burst_valid(p, identities):
    """Reconcile a burst with committed rows, even when the headline looks clean."""
    n = p["users"]
    players = 1 if p["mode"] == "hot" else n
    bad = p["build"] == "bad"
    count = 2 * n if bad else players
    details = p["reconciliation"]
    expected_counts = dict(
        requests=2 * n,
        http_failures=0,
        response_failures=0,
        players_count=players,
        business_errors=int(bad) * players,
        ledger_count=count,
        overpaid=(count - players) * 100,
    )
    if (
        any(type(p[k]) is not int or p[k] != v for k, v in expected_counts.items())
        or not isinstance(details, list)
        or len(details) != players
        or any(
            type(p[k]) not in (int, float)
            for k in ("p50_ms", "p95_ms", "mean_ms", "duration_s", "rps")
        )
        or not 0 < p["p50_ms"] <= p["p95_ms"] < 60_000
        or not 0 < p["mean_ms"] < 60_000
        or not 0 < p["duration_s"] < float("inf")
        or not abs(p["rps"] - 2 * n / p["duration_s"]) <= 0.1
    ):
        return False
    for d in details:
        player = d["player_id"]
        claims, ledger = d["claims"], d["ledger"]
        if (
            not isinstance(player, str)
            or not player
            or player in identities
            or any(
                type(d[k]) is not int
                for k in ("opening", "balance", "expected_balance", "overpaid")
            )
            or d["opening"] != 1000
            or d["expected_balance"] != 1100
            or d["balance"] != 1000 + 100 * count // players
            or d["overpaid"] != max(0, d["balance"] - 1100)
            or d["player_exists"] is not True
            or d["errors"] != (["wallet_delta", "posting_count"] if bad else [])
            or len(claims) != count // players
            or len(ledger) != count // players
            or len({r["entry_id"] for r in ledger}) != len(ledger)
            or len({r["claim_id"] for r in claims}) != len(claims)
            or len({r["request_id"] for r in claims}) != len(claims)
            or any(r["build"] != p["build"] for r in claims)
            or any(
                not isinstance(r["entry_id"], str)
                or not r["entry_id"]
                or type(r["amount"]) is not int
                or r["amount"] != 100
                for r in ledger
            )
            or any(
                r["player_id"] != player
                or r["activity_id"] != "daily_login"
                or r["game_day"] != "2026-12-22"
                or not isinstance(r["request_id"], str)
                or not r["request_id"]
                or type(r["claim_id"]) is not int
                or r["claim_id"] <= 0
                for r in ledger + claims
            )
            or [(r["claim_id"], r["request_id"]) for r in claims]
            != [(r["claim_id"], r["request_id"]) for r in ledger]
        ):
            return False
        identities.add(player)
    return True


def burst_issues(performance, cases, load_enabled):
    """Check load outcomes and the SQL identities shared with the functional cases."""
    sizes = BURST_SIZES if load_enabled else ()
    expected = Counter(
        (n, m, b) for n in sizes for m in ("hot", "individual") for b in ("bad", "fixed")
    )
    errors = []
    failed = False
    identities = {c["player_id"] for c in cases}
    snapshots = list(cases)
    if not isinstance(performance, list):
        return ["Unexpected or missing burst"], False
    if Counter((p["users"], p["mode"], p["build"]) for p in performance) != expected:
        errors.append("Unexpected or missing burst")
    for p in performance:
        if type(p["users"]) is not int or p["users"] not in sizes:
            errors.append("Unexpected burst size")
            continue
        try:
            valid = _burst_valid(p, identities)
        except (KeyError, TypeError, ArithmeticError):
            errors.append("Incomplete burst evidence")
            continue
        if not valid:
            errors.append(f"Unexpected burst outcome for {p['users']} / {p['mode']} / {p['build']}")
            failed |= p["build"] == "fixed"
            continue
        snapshots.extend(p["reconciliation"])
        if not all(claim_guard_valid(r) for d in p["reconciliation"] for r in d["claims"]):
            errors.append("Burst claim guard disagrees with build")

    # One database for the whole run. Count only final committed rows, never retry
    # snapshots or redelivered events. Conflicting evidence alone cannot prove a failure.
    for table, key in (("ledger", "entry_id"), ("claims", "claim_id")):
        try:
            ids = [row[key] for snapshot in snapshots for row in snapshot[table]]
            if len(ids) != len(set(ids)):
                errors.append(f"Reused {key} across scenarios")
        except (KeyError, TypeError):
            errors.append(f"Incomplete {key} evidence")
    return errors, failed


def candidate_summary(cases, comparisons, performance, *, load_enabled=False):
    """Summarize replayed evidence. Verification of the seeded controls is a separate check."""
    by_key = {(c["id"], c["build"]): c for c in cases}
    supplied = {c["id"]: c for c in comparisons}
    unresolved = []
    failed = False
    passed = fixes = 0
    for spec, pair in zip(PLAN, compare_cases(cases), strict=True):
        key = spec.id
        control = by_key.get((key, "normal"))
        baseline = by_key.get((key, "bad"))
        passed += pair["after"] == "PASSED"
        failed |= pair["after"] == "FAILED"
        proven = (
            supplied.get(key) == pair
            and control is not None
            and trigger_verified(spec, control)
            and baseline is not None
            and trigger_verified(spec, baseline)
            and pair["after"] == "PASSED"
            and (pair["before"] == "PASSED" or pair["verified_fix"])
        )
        if not proven:
            unresolved.append(key)
        elif pair["verified_fix"]:
            fixes += 1
    load_issues, load_failure = burst_issues(performance, cases, load_enabled)
    if failed or load_failure:
        status = "FAIL"
        reason = "修复版压测出现异常" if load_failure else "修复版仍有业务断言失败"
    elif unresolved or load_issues or len(comparisons) != len(PLAN):
        status = "HOLD"
        reason = "复验未完成或证据不足" if unresolved else "对照或压测证据不完整"
    else:
        status = "PASS"
        reason = (
            "全部用例复验通过，修复版压测符合预期"
            if load_enabled
            else "全部功能用例复验通过，本次未执行压测"
        )
    return dict(
        status=status,
        reason=reason,
        verified_fixes=fixes,
        unresolved=unresolved,
        passed=passed,
        total=len(PLAN),
    )


def _sql_duplicates(engine, cases):
    """Compare a minimal SQL duplicate detector against these same isolated players."""
    from sqlalchemy import bindparam

    query = text("""SELECT player_id, activity_id, game_day, COUNT(DISTINCT entry_id) AS postings
        FROM wallet_ledger WHERE player_id IN :players
        GROUP BY player_id,activity_id,game_day HAVING COUNT(DISTINCT entry_id)>1
    """).bindparams(bindparam("players", expanding=True))
    with engine.connect() as db:
        rows = db.execute(query, {"players": [c["player_id"] for c in cases]}).mappings().all()
    ids = {r["player_id"] for r in rows}
    for c in cases:
        c["sql_duplicate"] = c["player_id"] in ids
    return [dict(r, game_day=str(r["game_day"])) for r in rows]


def execute(dsn, *, users=BURST_SIZES, complete=False):
    """The URL stays in memory. Every version and scenario has a fresh player."""
    from gametrace.reward_perf import run_bursts

    if type(complete) is not bool:
        raise ValueError("complete must be a boolean")
    engine = reward_engine(dsn)
    try:
        with live_target(dsn) as (client, state):
            with engine.connect() as db:
                mysql = db.scalar(text("SELECT VERSION()"))
                isolation = db.scalar(text("SELECT @@transaction_isolation"))
            cases = [
                _scenario(client, engine, state.events, spec, b, complete=complete)
                for spec in PLAN
                for b in BUILDS
            ]
            duplicates = _sql_duplicates(engine, cases)
            performance = run_bursts(client, engine, users) if users else []
            if state.dropped_events:
                raise RuntimeError("Event buffer overflow")
    finally:
        engine.dispose()
    comparisons = compare_cases(cases)
    return dict(
        schema_version=2,
        plan_mode="complete" if complete else "controls",
        load_enabled=bool(users),
        id=uuid4().hex,
        created_at=datetime.now(UTC).isoformat(),
        source=f"本机 HTTP · MySQL {mysql} / InnoDB · 受控故障",
        environment={
            "mysql": mysql,
            "isolation": isolation,
            "packages": {
                p: version(p)
                for p in (
                    "fastapi",
                    "uvicorn",
                    "sqlalchemy",
                    "pymysql",
                    "httpx",
                    *(("locust",) if users else ()),
                )
            },
        },
        cases=cases,
        performance=performance,
        score=evaluate_instances(),
        comparisons=comparisons,
        candidate=candidate_summary(cases, comparisons, performance, load_enabled=bool(users)),
        sql_duplicates=duplicates,
        counts={b: dict(Counter(c["verdict"] for c in cases if c["build"] == b)) for b in BUILDS},
    )
