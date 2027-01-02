"""Replay only an action list. All evidence comes from two new server-side runs."""

from datetime import date, timedelta

from gametrace.reward_checks import DAY, _clock, _matches, check_postings
from gametrace.reward_sandbox import _MANUAL, _RACE, _STEPS, _step_error, available_actions

_FAULTS = {
    "race": "race",
    "timeout": "delay",
    "wrong_amount": "wrong_amount",
    "rollback": "rollback",
}


def timeline(actions):
    """Reject invalid transitions before allocating any database or sending a request."""
    if not isinstance(actions, list) or not 1 <= len(actions) <= 20:
        raise ValueError("Expected 1 to 20 steps")
    day = date.fromisoformat(DAY)
    claimed = False
    days = []
    for i, action in enumerate(actions):
        if action not in available_actions(actions[:i], day.isoformat(), claimed):
            raise ValueError("Invalid action or transition")
        if action == "next_day":
            day += timedelta(days=1)
            claimed = False
        elif action != "rollback":
            claimed = True
        days.append(day.isoformat())
    if all(action == "next_day" for action in actions):
        raise ValueError("No reward request")
    return days


def _audit(case, build, actions, days):
    """Check trigger evidence even after a business failure short-circuited normal judging."""
    if (
        case["build"] != build
        or case["actions"] != actions
        or len(case["snapshots"]) != len(actions)
    ):
        return "动作未完整执行"
    requests = iter(case["requests"])
    events = {e["event_id"]: e for e in case["events"]}
    if len(events) != len(case["events"]):
        return "服务事件编号重复"
    seen = set()
    last = None
    postings = []
    previous = {"ledger": [], "claims": []}
    identity = {
        key: case[key] for key in ("player_id", "build", "opening", "opening_player_exists")
    }
    fields = ("day", "balance", "expected_balance", "claims", "ledger", "player_exists", "verdict")
    for i, (action, day, snap) in enumerate(zip(actions, days, case["snapshots"], strict=True), 1):
        label = f"第 {i} 步"
        if not _matches(snap, action_index=i, action=action, day=day):
            return label + "动作或日期不匹配"
        steps = (
            () if action == "next_day" else _RACE.steps if action == "race" else (_STEPS[action],)
        )
        attempts = []
        for step in steps:
            row = next(requests, None)
            if (
                not _matches(
                    row,
                    action_index=i,
                    action=action,
                    step=step,
                    build=build,
                    player_id=case["player_id"],
                    activity_id="daily_login",
                    fault=_FAULTS.get(action, "none"),
                )
                or _clock(row.get("at")) != _clock(day + "T09:00:00+08:00")
                or (action == "race" and row.get("race_id") != case["player_id"])
            ):
                return label + "未触发预定请求、时间或故障"
            rid = row.get("request_id")
            if (
                not isinstance(rid, str)
                or not rid
                or (rid != last if action == "retry" else rid in seen)
            ):
                return label + "重试身份不符"
            seen.add(rid)
            last = rid
            attempts.append(row)
        if snap["request_ids"] != [row["request_id"] for row in attempts]:
            return label + "请求不匹配"
        observed = [events.pop(key, None) for key in snap["event_ids"]]
        if None in observed or len(observed) != len(attempts):
            return label + "服务事件不完整"

        # The bad fixture must exhibit its exact seeded failure. A missing trigger or
        # an arbitrary database failure on that build cannot prove a successful retest.
        claimed = any(d == day for d, _ in postings)
        start = len(postings)
        if action not in ("next_day", "rollback") and (build == "bad" or not claimed):
            amount = 150 if build == "bad" and action == "wrong_amount" else 100
            count = 2 if build == "bad" and action == "race" else 1
            postings.extend([(day, amount)] * count)
        if any(snap[key][:start] != previous[key] for key in ("ledger", "claims")):
            return label + "历史入账记录改变"
        # Never fill gaps in an earlier SQL read with values from the final state.
        state = {**identity, **snap}
        expected = 1000 + 100 * len({d for d, _ in postings})
        verdict = "PASSED" if snap["balance"] == expected else "FAILED"
        if not _matches(snap, expected_balance=expected, verdict=verdict):
            return label + "业务判定与逐日账务不符"
        error = check_postings(_MANUAL, state, postings) or _step_error(
            state, action, attempts, observed, claimed, new_posts=snap["ledger"][start:]
        )
        if error:
            return label + error[1]
        previous = snap
    if not _matches(case, **{key: previous[key] for key in fields}):
        return "最终记录与最后一步不一致"
    if events or next(requests, None) is not None:
        return "存在额外事件或请求"
    return None


def compare_replay(actions, bad, fixed):
    """Compare observable wallet state, excluding random IDs and race completion order."""
    days = timeline(actions)
    first = None
    try:
        error = _audit(bad, "bad", actions, days) or _audit(fixed, "fixed", actions, days)
        if bad["player_id"] == fixed["player_id"]:
            error = "两个版本复用了同一玩家"
        if not error:
            for i, (left, right) in enumerate(
                zip(bad["snapshots"], fixed["snapshots"], strict=True), 1
            ):
                if left["balance"] != right["balance"] or len(left["ledger"]) != len(
                    right["ledger"]
                ):
                    first = i
                    break
    except (KeyError, TypeError, IndexError, AttributeError):
        error = "回放证据缺失或格式错误"
    if fixed.get("verdict") == "FAILED":
        status, reason = "FAILED", "修复版仍有失败，查看逐步证据"
    elif error:
        status, reason = "INCONCLUSIVE", error
    elif bad["verdict"] == "FAILED" and first is not None and fixed["verdict"] == "PASSED":
        status, reason = "VERIFIED", "故障版复现异常，修复版在相同动作下通过"
    else:
        status, reason = "NO_FAILURE", "未复现可比较的故障，无法确认修复"
    return dict(
        actions=actions, bad=bad, fixed=fixed, first_difference=first, status=status, reason=reason
    )


def replay(game, actions):
    timeline(actions)
    runs = []
    for build in ("bad", "fixed"):
        game.reset(build)
        for action in actions:
            game.act(action)
        runs.append(game.state())
    return compare_replay(actions, *runs)
