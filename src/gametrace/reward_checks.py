"""Test specifications and a database oracle independent of the reward implementation."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

DAY = "2026-12-22"
NEXT = "2026-12-23"


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    steps: tuple[str, ...]
    days: tuple[str, ...] = (DAY,)


PLAN = (
    Scenario("GT001", "单次领取", ("领取",)),
    Scenario("GT002", "同一请求重发", ("领取", "原请求重发")),
    Scenario("GT003", "更换请求号重试", ("领取", "新请求重试")),
    Scenario("GT004", "凌晨四点刷新", ("03:59:59", "04:00:00"), (DAY, NEXT)),
    Scenario("GT005", "未知玩家", ("未知玩家",), ()),
    Scenario("GT006", "活动结束", ("活动结束",), ()),
    Scenario("GT007", "写入中断 · 回滚", ("事务中断",), ()),
    Scenario("GT008", "提交后读超时", ("等待超时", "新请求重试")),
    Scenario("GT009", "双连接并发", ("并发 A", "并发 B")),
    Scenario("GT010", "重试后次日领取", ("领取", "新请求重试", "04:00:00"), (DAY, NEXT)),
    Scenario("GT011", "未执行领奖对照", ("领取", "新请求重试")),
    Scenario("GT012", "同编号遗漏重试", ("领取", "新请求重试")),
    Scenario("GT013", "执行后缺少日志", ("领取",)),
    Scenario("GT014", "重报同一笔流水", ("领取",)),
    Scenario("GT015", "单笔金额错误", ("金额故障",)),
)


def read_state(engine, player):
    """Independent, read-only transaction. Never consult service response objects."""
    with engine.connect() as conn:
        conn.exec_driver_sql("START TRANSACTION READ ONLY")
        p = {"p": player}
        registered = conn.scalar(text("SELECT EXISTS(SELECT 1 FROM players WHERE player_id=:p)"), p)
        balance = conn.scalar(text("SELECT balance FROM wallets WHERE player_id=:p"), p)
        claims = conn.execute(
            text("SELECT * FROM reward_claims WHERE player_id=:p ORDER BY claim_id"), p
        )
        ledger = conn.execute(
            text("SELECT * FROM wallet_ledger WHERE player_id=:p ORDER BY claim_id"), p
        )
        return dict(
            player_exists=bool(registered),
            balance=balance,
            claims=[dict(r, game_day=str(r["game_day"])) for r in claims.mappings()],
            ledger=[dict(r, game_day=str(r["game_day"])) for r in ledger.mappings()],
        )


_ZONE = timezone(timedelta(hours=8))
_BOUNDARY = datetime(2026, 12, 23, 4, tzinfo=_ZONE)
_END = datetime(2027, 1, 1, 4, tzinfo=_ZONE)
_FAULT = {
    "等待超时": "delay",
    "事务中断": "rollback",
    "并发 A": "race",
    "并发 B": "race",
    "金额故障": "wrong_amount",
}
_REJECTIONS = {
    "未知玩家": ("404", "Unknown player"),
    "活动结束": ("409", "Inactive activity"),
    "事务中断": ("503", "Injected rollback after wallet update"),
}
_IDENTITY = ("claim_id", "player_id", "activity_id", "game_day", "request_id")


def _text(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


def _clock(value):
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(_ZONE) if at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _in_window(step, at):
    # Explicit test windows keep the oracle independent of reward_api.game_day.
    if step == "活动结束":
        return at == _END
    if step == "04:00:00":
        return at == _BOUNDARY
    if step == "03:59:59":
        return at == _BOUNDARY - timedelta(seconds=1)
    return _BOUNDARY - timedelta(days=1) <= at < _BOUNDARY


def _matches(row, **expected):
    # In Python False == 0, which would otherwise accept invalid JSON amounts.
    return isinstance(row, dict) and all(
        type(row.get(key)) is type(value) and row.get(key) == value
        for key, value in expected.items()
    )


def _same_single_row(rows, first):
    return (
        isinstance(rows, list)
        and len(rows) == 1
        and rows[0] == first
        and all(type(rows[0][key]) is type(value) for key, value in first.items())
    )


def claim_guard_valid(row):
    """Older traces omit MySQL's generated column. If recorded, it must match the build."""
    return "guard_key" not in row or _matches(row, guard_key=None if row["build"] == "bad" else 1)


def _request_error(spec, case):
    requests = case.get("requests")
    if not isinstance(requests, list) or len(requests) != len(spec.steps):
        return "INCONCLUSIVE", "缺少逐步请求记录"
    ids = []
    previous = None
    for step, row in zip(spec.steps, requests, strict=True):
        if not isinstance(row, dict) or row.get("step") != step:
            return "INCONCLUSIVE", "请求记录与执行清单不匹配"
        # A captured request envelope is additional evidence of the target identity.
        if (
            row.get("player_id", case["player_id"]) != case["player_id"]
            or row.get("build", case["build"]) != case["build"]
            or row.get("activity_id", "daily_login") != "daily_login"
        ):
            return "INCONCLUSIVE", "请求的玩家、版本或活动与用例不一致"
        at = _clock(row.get("at"))
        latency = row.get("latency_ms")
        if (
            at is None
            or not _text(row.get("request_id"))
            or not _text(row.get("status"))
            or not _text(row.get("fault"))
            or "body" not in row
            or type(latency) not in (int, float)
            or not 0 <= latency < float("inf")
        ):
            return "INCONCLUSIVE", "请求标识、时间、故障参数或响应记录不完整"
        if not _in_window(step, at) or row["fault"] != _FAULT.get(step, "none"):
            return "NOT_COVERED", "未按计划触发指定时间窗口或故障"
        if previous is not None:
            if step in ("原请求重发", "并发 B") and at != previous:
                return "NOT_COVERED", "原请求重发或并发请求的模拟时刻不一致"
            if at < previous:
                return "NOT_COVERED", "后续请求的模拟时刻早于前一步"
        previous = at
        ids.append(row["request_id"])
    if len(set(ids)) != len(ids) - int("原请求重发" in spec.steps):
        return "NOT_COVERED", "重试身份与计划不符"
    if spec.id == "GT009" and any("race_id" in row for row in requests):
        race = requests[0].get("race_id")
        if not _text(race) or requests[1].get("race_id") != race:
            return "NOT_COVERED", "两个请求没有进入同一并发测试组"
    return None


def _db_error(spec, case, days, amount):
    return check_postings(spec, case, [(day, amount) for day in days], unit=amount)


def check_postings(spec, case, postings, *, unit=None):
    """Reconcile SQL against explicit (activity day, amount) expectations."""
    if not {"opening", "balance", "claims", "ledger"} <= case.keys():
        return "INCONCLUSIVE", "缺少独立的数据库快照"
    for field in ("opening_player_exists", "player_exists"):
        if type(case.get(field)) is not bool:
            return "INCONCLUSIVE", "缺少玩家表的独立查询结果"
        if case[field] != (spec.id != "GT005"):
            return "FAILED", "玩家注册状态与用例前置条件或执行结果不一致"
    claims, entries = case["claims"], case["ledger"]
    if not isinstance(claims, list) or not isinstance(entries, list):
        return "INCONCLUSIVE", "缺少领取记录或流水明细"
    if spec.id == "GT005":
        if claims or entries or case["opening"] is not None or case["balance"] is not None:
            return "FAILED", "未知玩家存在钱包、领取记录或流水"
        return None
    if type(case["opening"]) is not int or type(case["balance"]) is not int:
        return "INCONCLUSIVE", "缺少有效的钱包余额快照"
    if (
        any(
            not isinstance(row, dict)
            or type(row.get("claim_id")) is not int
            or row["claim_id"] <= 0
            or not all(_text(row.get(key)) for key in _IDENTITY[1:])
            for row in [*claims, *entries]
        )
        or any(
            type(row.get("amount")) is not int or not _text(row.get("entry_id")) for row in entries
        )
        or any(not _text(row.get("build")) for row in claims)
    ):
        return "INCONCLUSIVE", "领取或流水快照缺少可核验的字段"
    posted = Counter((row["game_day"], row["amount"]) for row in entries)
    if posted != Counter(postings):
        expected = f"{len(postings)} 笔"
        if unit is not None:
            expected += f"各 {unit}"
        total = sum(row["amount"] for row in entries)
        actual = "、".join(f"{r['game_day']} 入账 {r['amount']}" for r in entries)
        return "FAILED", (
            f"按活动日核对不符，应有 {expected}，实有 {len(entries)} 笔共 {total}"
            + (f"（{actual}）" if actual else "")
        )
    if case["opening"] != 1000 or case["balance"] != 1000 + sum(value for _, value in postings):
        return "FAILED", "钱包余额与独立预期不一致"
    if len({row["entry_id"] for row in entries}) != len(entries) or len(
        {row["claim_id"] for row in claims}
    ) != len(claims):
        return "FAILED", "领取记录或流水编号重复"

    def identities(rows):
        return Counter(tuple(row[key] for key in _IDENTITY) for row in rows)

    if identities(claims) != identities(entries) or any(
        row["player_id"] != case["player_id"]
        or row["activity_id"] != "daily_login"
        or row["build"] != case["build"]
        for row in claims
    ):
        return "FAILED", "领取权益与流水归属不一致"
    if not all(claim_guard_valid(row) for row in claims):
        return "INCONCLUSIVE", "领取记录的唯一性保护列与版本不一致"
    if spec.id == "GT008":
        before = case.get("committed_before_retry")
        if (
            not isinstance(before, dict)
            or not _same_single_row(before.get("ledger"), entries[0])
            or not _same_single_row(before.get("claims"), claims[0])
            or entries[0]["claim_id"] != claims[0]["claim_id"]
            or not _matches(before, balance=1100, player_exists=True)
            or not _matches(entries[0], request_id=case["requests"][0]["request_id"])
        ):
            return "INCONCLUSIVE", "缺少重试前已提交同一笔流水的独立快照"
    return None


def _response_error(spec, case):
    """Derive expected response and server events from the independent ledger."""
    entries = case["ledger"]  # read_state orders by claim_id, not by HTTP completion.
    requests = case["requests"]
    concurrent = spec.id == "GT009"
    if concurrent:
        winners = {row["request_id"]: row for row in entries}
        if len(winners) != len(entries) or not winners.keys() <= {
            r["request_id"] for r in requests
        }:
            return "FAILED", "流水与并发请求未一一对应"
        # Both posts are serialized by the wallet update, but either transaction can win.
        balances = [
            r["body"].get("balance") if isinstance(r["body"], dict) else None for r in requests
        ]
        if not all(type(b) is int for b in balances) or sorted(balances) != [1100, case["balance"]]:
            return "FAILED", "并发响应与实际钱包余额不匹配"
    balance = 1000
    by_day = {row["game_day"]: row for row in entries}
    repeated = len(entries) > len(spec.days)
    expected_events = []
    for i, row in enumerate(requests):
        step, body = row["step"], row["body"]
        day = NEXT if step == "04:00:00" else DAY
        if step == "活动结束":
            day = (_clock(row["at"]) - timedelta(hours=4)).date().isoformat()
        attrs = {"quest_id": "daily_login", "claim_instance_id": day}
        if step in _REJECTIONS:
            status, reason = _REJECTIONS[step]
            if row["status"] != status or body != {"detail": reason}:
                return "FAILED", "拒绝状态或错误原因与预期不一致"
            attrs["reason"] = reason
            kind = "reward_rejected"
        else:
            if concurrent:
                entry = winners.get(row["request_id"], entries[0])
                retry = row["request_id"] not in winners
            else:
                entry = entries[i] if repeated else by_day[day]
                retry = not repeated and step in ("原请求重发", "新请求重试")
            if entry["game_day"] != day or (not retry and row["request_id"] != entry["request_id"]):
                return "FAILED", "流水与成功领取的请求或活动日不一致"
            amount = 0 if retry else entry["amount"]
            balance += amount
            grant = "already_granted" if retry else "granted"
            if step == "等待超时":
                if row["status"] != "READ_TIMEOUT" or body not in (None, {}):
                    return "FAILED", "未观察到提交后客户端读超时"
            elif row["status"] != "200" or not _matches(
                body,
                status=grant,
                entry_id=entry["entry_id"],
                game_day=day,
                player_id=case["player_id"],
                amount=amount,
                balance=balances[i] if concurrent else balance,
            ):
                return "FAILED", "HTTP 成功响应与实际入账不匹配"
            decision = "posted"
            if retry:
                decision = "unique_conflict" if spec.id == "GT009" else "prior_read"
            attrs.update(entry_id=entry["entry_id"], amount=amount, decision=decision)
            kind = "reward_" + grant
            status = "200"  # The service commits even when the client times out.
        expected_events.append((row["request_id"], _clock(row["at"]), kind, int(status), attrs))
    return _event_error(spec, case, expected_events)


def _event_error(spec, case, expected):
    events = case.get("events")
    if spec.id == "GT014":
        expected.append(expected[0])
    if not isinstance(events, list) or len(events) != len(expected):
        return "INCONCLUSIVE", "服务事件数量与计划不一致，无法确认完整链路"
    seen = set()
    connections = set()
    for event in events:
        if (
            not _matches(
                event,
                player_hash=case["player_id"],
                release_version=case["build"],
                service="rewards",
            )
            or not _text(event.get("event_id"))
            or event["event_id"] in seen
            or type(event.get("latency_ms")) is not int
            or event["latency_ms"] < 0
        ):
            return "INCONCLUSIVE", "服务事件归属、编号或耗时无效"
        seen.add(event["event_id"])
        attrs = event.get("attributes")
        if not isinstance(attrs, dict):
            return "INCONCLUSIVE", "服务事件缺少属性"
        if spec.id == "GT007" and (
            not _matches(attrs, balance_before_rollback=1100)
            or any(
                type(attrs.get(k)) is not int or attrs[k] <= 0
                for k in ("claim_id_before_rollback", "connection_id")
            )
        ):
            return "INCONCLUSIVE", "缺少回滚前已写入领取记录并更新钱包的事务证据"
        if spec.id == "GT009":
            conn = attrs.get("connection_id")
            if type(conn) is not int or conn <= 0 or attrs.get("prior_seen") is not False:
                return "INCONCLUSIVE", "缺少并发事务读取未领取状态的证据"
            connections.add(conn)
        # Match a multiset. Request IDs may repeat and concurrent events may arrive reversed.
        for index, (request, at, kind, status, fields) in enumerate(expected):
            if (
                _matches(
                    event,
                    request_id=request,
                    event_type=kind,
                    status_code=status,
                    severity="info" if status == 200 else "error",
                )
                and _clock(event.get("timestamp")) == at
                and _matches(attrs, **fields)
                and (status == 200 or not {"amount", "entry_id", "decision"} & attrs.keys())
            ):
                expected.pop(index)
                break
        else:
            return "INCONCLUSIVE", "服务事件与请求、归属日、金额或已提交流水不匹配"
    if spec.id == "GT009" and len(connections) != 2:
        return "INCONCLUSIVE", "缺少两个独立数据库连接的证据"
    return None


def _plan_error(spec, case):
    if (
        not isinstance(case, dict)
        or case.get("id", spec.id) != spec.id
        or case.get("planned") != list(spec.steps)
        or not isinstance(case.get("executed"), list)
    ):
        return "INCONCLUSIVE", "缺少可核对的测试计划或执行清单"
    if case["executed"] != list(spec.steps):
        return "NOT_COVERED", "未完整执行触发条件，不能判定修复"
    if not _text(case.get("player_id")) or case.get("build") not in ("normal", "bad", "fixed"):
        return "INCONCLUSIVE", "缺少玩家或版本标识"
    return _request_error(spec, case)


def trigger_verified(spec: Scenario, case: dict) -> bool:
    """Verify the full experiment, including the *observed* injected fault on a bad build.

    A failing business assertion alone cannot establish a reproducible baseline.
    In particular, a missing server event must disqualify an otherwise real double post.
    """
    if _plan_error(spec, case):
        return False
    days, amount = spec.days, 100
    if case["build"] == "bad":
        if spec.id == "GT015":
            amount = 150
        elif spec.id == "GT009" or {"原请求重发", "新请求重试"}.intersection(spec.steps):
            days = (DAY, *days)
    return _db_error(spec, case, days, amount) is None and _response_error(spec, case) is None


def judge(spec: Scenario, case: dict) -> tuple[str, str]:
    """Apply the same business rules to all builds, regardless of fault injection."""
    return (
        _plan_error(spec, case)
        or _db_error(spec, case, spec.days, 100)
        or _response_error(spec, case)
        or ("PASSED", "执行完整，逐日权益、流水、余额、响应与事件一致")
    )
