"""Single-player, bounded manual runs against the local HTTP/MySQL fixture."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from datetime import date, timedelta
from threading import RLock
from uuid import uuid4

from gametrace.reward_api import reward_engine
from gametrace.reward_checks import (
    DAY,
    Scenario,
    _clock,
    _db_error,
    _event_error,
    _matches,
    read_state,
)
from gametrace.reward_runner import BUILDS, _send, live_target

_MANUAL = Scenario("manual", "手动领奖", ())
_RACE = Scenario("GT009", "双连接并发", ("并发 A", "并发 B"))
_STEPS = {
    "claim": "领取",
    "retry": "原请求重发",
    "timeout": "等待超时",
    "rollback": "事务中断",
    "wrong_amount": "金额故障",
}
_END = "2026-12-31"


def available_actions(actions, day, claimed):
    """Keep interactive play and replay preflight on the same bounded state machine."""
    if len(actions) >= 20:
        return []
    options = ["claim", "timeout"]
    if actions and actions[-1] != "next_day":
        options.append("retry")
    if day != _END:
        options.append("next_day")
    if not claimed:
        options.extend(("race", "rollback", "wrong_amount"))
    return options


def _step_error(case, action, attempts, events, already_claimed, *, new_posts=None):
    """Check this action after the entire independent SQL history has reconciled."""
    day = case["day"]
    expected = []
    for row in attempts:
        attrs = {"quest_id": "daily_login", "claim_instance_id": day}
        request_id = row["request_id"]
        if action == "rollback":
            reason = "Injected rollback after wallet update"
            if row["status"] != "503" or row["body"] != {"detail": reason}:
                return "FAILED", "未观察到写入中断后的 503 响应"
            attrs.update(reason=reason, balance_before_rollback=case["balance"] + 100)
            observed = events[0].get("attributes") if events else None
            if not isinstance(observed, dict) or any(
                type(observed.get(k)) is not int or observed[k] <= 0
                for k in ("claim_id_before_rollback", "connection_id")
            ):
                return "INCONCLUSIVE", "缺少回滚前领取记录和连接编号"
            kind, code = "reward_rejected", 503
        else:
            today = [e for e in case["ledger"] if e["game_day"] == day]
            posts = new_posts if new_posts is not None else ([] if already_claimed else today)
            by_request = {entry["request_id"]: entry for entry in posts}
            if (
                not today
                or len(by_request) != len(posts)
                or not by_request.keys() <= {r["request_id"] for r in attempts}
            ):
                return "FAILED", "领取记录不属于本步请求"
            posted = request_id in by_request
            entry = by_request.get(request_id, today[0])
            status = "granted" if posted else "already_granted"
            decision = (
                "posted" if posted else ("unique_conflict" if action == "race" else "prior_read")
            )
            amount = entry["amount"] if posted else 0
            # For two actual postings either transaction can acquire the wallet first.
            balance = case["balance"]
            if len(posts) == 2:
                balances = [
                    r["body"].get("balance") for r in attempts if isinstance(r["body"], dict)
                ]
                if not all(type(b) is int for b in balances) or sorted(balances) != [
                    balance - 100,
                    balance,
                ]:
                    return "FAILED", "双写并发响应与实际钱包余额不符"
                balance = row["body"]["balance"]
            if action == "timeout":
                if row["status"] != "READ_TIMEOUT" or row["body"] is not None:
                    return "FAILED", "未观察到预期的客户端读超时"
            elif row["status"] != "200" or not _matches(
                row["body"],
                player_id=case["player_id"],
                status=status,
                game_day=day,
                entry_id=entry["entry_id"],
                balance=balance,
                amount=amount,
            ):
                return "FAILED", "响应与实际入账不一致"
            attrs.update(entry_id=entry["entry_id"], amount=amount, decision=decision)
            kind, code = "reward_" + status, 200
        expected.append((request_id, _clock(row["at"]), kind, code, attrs))
    spec = _RACE if action == "race" else _MANUAL
    return _event_error(spec, {**case, "events": events}, expected)


class Sandbox:
    """Serialize manual steps while allowing the two race requests to run concurrently.

    Enter once, call reset(build) for each new player, then act(action) or state().
    Every return value is detached from the live session. The caller owns the database.
    """

    def __init__(self, dsn):
        self._dsn = dsn
        self._lock = RLock()
        self._stack = None
        self._case = None

    def __enter__(self):
        if self._stack is not None:
            raise ValueError("沙盒已启动")
        with ExitStack() as stack:
            self._engine = reward_engine(self._dsn)
            stack.callback(self._engine.dispose)
            self._client, self._target = stack.enter_context(live_target(self._dsn))
            self._stack = stack.pop_all()
        return self

    def __exit__(self, *exc):
        with self._lock:
            self._case = None
            stack, self._stack = self._stack, None
            stack.close()

    def reset(self, build):
        with self._lock:
            if self._stack is None or build not in BUILDS:
                raise ValueError("请在已启动的沙盒内选择 normal、bad 或 fixed")
            player = "sandbox_" + uuid4().hex
            response = self._client.post("/players", json={"player_id": player})
            if response.status_code != 201:
                raise RuntimeError("沙盒玩家注册失败")
            initial = read_state(self._engine, player)
            if initial != dict(player_exists=True, balance=1000, claims=[], ledger=[]):
                raise RuntimeError("新玩家初始数据库状态异常")
            self._days = set()
            self._case = dict(
                build=build,
                player_id=player,
                day=DAY,
                opening=initial["balance"],
                opening_player_exists=initial["player_exists"],
                expected_balance=1000,
                requests=[],
                events=[],
                actions=[],
                snapshots=[],
                **initial,
            )
            return self._result()

    def _available(self):
        case = self._case
        if case is None:
            raise ValueError("请先开始新一局")
        return available_actions(case["actions"], case["day"], case["day"] in self._days)

    def _result(self):
        case = self._case
        available = self._available()
        # A later successful step must never erase previous failures or missing evidence.
        observed = (s for s in case["snapshots"] if s["request_ids"] or s["verdict"] != "PASSED")
        worst = min(
            observed,
            default=None,
            key=lambda s: ("FAILED", "INCONCLUSIVE", "PASSED").index(s["verdict"]),
        )
        return deepcopy(
            dict(
                **case,
                verdict=worst["verdict"] if worst else "INCONCLUSIVE",
                reason=worst["reason"] if worst else "尚未发出领奖请求",
                can_retry="retry" in available,
                available_actions=available,
            )
        )

    def state(self):
        """Return the last completed action's evidence, without changing the test clock."""
        with self._lock:
            return self._result()

    def _attempts(self, action):
        case = self._case

        def send(step, rid):
            return _send(
                self._client,
                case["player_id"],
                case["build"],
                rid,
                step,
                at=case["day"] + "T09:00:00+08:00",
            )

        if action == "race":
            with ThreadPoolExecutor(max_workers=2) as pool:
                tasks = [pool.submit(send, step, uuid4().hex) for step in _RACE.steps]
                return [task.result() for task in tasks]
        if action == "next_day":
            return []
        rid = case["requests"][-1]["request_id"] if action == "retry" else uuid4().hex
        return [send(_STEPS[action], rid)]

    def act(self, action):
        with self._lock:
            if action not in self._available():
                raise ValueError("当前不可执行该操作，请检查领取状态、活动日期或操作次数")
            case = self._case
            offset = len(self._target.events)
            try:
                attempts = self._attempts(action)
                # Retain the SQL result after a timeout, before any possible retry.
                sql = read_state(self._engine, case["player_id"])
            except Exception:
                # A partial network failure can leave an unobserved commit. Require reset.
                self._case = None
                raise
            if action == "next_day":
                case["day"] = (date.fromisoformat(case["day"]) + timedelta(days=1)).isoformat()
            already_claimed = case["day"] in self._days
            if action not in ("next_day", "rollback"):
                self._days.add(case["day"])
            events = [
                e for e in self._target.events[offset:] if e["player_hash"] == case["player_id"]
            ]
            case.update(**sql, expected_balance=case["opening"] + 100 * len(self._days))
            case["actions"].append(action)
            index = len(case["actions"])
            for row in attempts:
                row.update(action_index=index, action=action)
            case["requests"].extend(attempts)
            case["events"].extend(events)
            verdict, reason = (
                _db_error(_MANUAL, case, self._days, 100)
                or _step_error(case, action, attempts, events, already_claimed)
                or ("PASSED", "逐日权益、余额、领取记录、流水、响应和服务事件一致")
            )
            case["snapshots"].append(
                dict(
                    action_index=index,
                    action=action,
                    day=case["day"],
                    request_ids=[r["request_id"] for r in attempts],
                    event_ids=[e.get("event_id") for e in events],
                    expected_balance=case["expected_balance"],
                    verdict=verdict,
                    reason=reason,
                    **sql,
                )
            )
            return self._result()
