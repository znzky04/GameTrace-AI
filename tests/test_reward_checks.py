"""Offline adversarial checks for the reward oracle. No service or database needed."""

from copy import deepcopy

import pytest

from gametrace.reward_checks import PLAN, judge, trigger_verified

SPECS = {spec.id: spec for spec in PLAN}
T = "2026-12-22T08:00:00+08:00"
BEFORE = "2026-12-23T03:59:59+08:00"
AFTER = "2026-12-23T04:00:00+08:00"
END = "2027-01-01T04:00:00+08:00"
PLAYER = "player-001"
FIRST = ("first", T, "none", "posted")
RETRY = ("second", T, "none", "prior_read")
TOMORROW = ("tomorrow", AFTER, "none", "posted")
# Explicit server outcomes, including B winning the race while request A appears first.
TRACES = {
    "GT001": [FIRST],
    "GT002": [FIRST, ("first", T, "none", "prior_read")],
    "GT003": [FIRST, RETRY],
    "GT004": [("first", BEFORE, "none", "posted"), TOMORROW],
    "GT005": [("first", T, "none", "404")],
    "GT006": [("first", END, "none", "409")],
    "GT007": [("first", T, "rollback", "503")],
    "GT008": [("first", T, "delay", "posted"), RETRY],
    "GT009": [("a", T, "race", "unique_conflict"), ("b", T, "race", "posted")],
    "GT010": [FIRST, RETRY, TOMORROW],
    "GT011": [FIRST, RETRY],
    "GT012": [FIRST, RETRY],
    "GT013": [FIRST],
    "GT014": [FIRST],
    "GT015": [("first", T, "wrong_amount", "posted")],
}
REASONS = {
    "404": "Unknown player",
    "409": "Inactive activity",
    "503": "Injected rollback after wallet update",
}


def trace(key, build="fixed"):
    steps = list(SPECS[key].steps)
    opening = None if key == "GT005" else 1000
    case = dict(
        planned=steps,
        executed=steps.copy(),
        player_id=PLAYER,
        build=build,
        opening=opening,
        balance=opening,
        opening_player_exists=key != "GT005",
        player_exists=key != "GT005",
        ledger=[],
        claims=[],
        requests=[],
        events=[],
    )
    for i, (rid, at, fault, outcome) in enumerate(TRACES[key]):
        if build == "bad" and outcome in ("prior_read", "unique_conflict"):
            outcome = "posted"
        day = {AFTER: "2026-12-23", END: "2027-01-01"}.get(at, "2026-12-22")
        attrs = dict(quest_id="daily_login", claim_instance_id=day)
        if outcome in REASONS:
            code = outcome
            kind = "reward_rejected"
            body = {"detail": REASONS[code]}
            attrs.update(reason=REASONS[code])
            if fault == "rollback":
                attrs.update(
                    balance_before_rollback=1100, claim_id_before_rollback=5, connection_id=2
                )
        else:
            granted = outcome == "posted"
            code = "200"
            status = "granted" if granted else "already_granted"
            kind = "reward_" + status
            entry = "ledger-" + day
            amount = 100 if granted else 0
            if build == "bad":
                entry = f"posting-{i}"
                if key == "GT015":
                    amount = 150
            if granted:
                record = dict(
                    claim_id=i + 1,
                    player_id=PLAYER,
                    activity_id="daily_login",
                    game_day=day,
                    request_id=rid,
                )
                case["ledger"].append(dict(record, entry_id=entry, amount=amount))
                case["claims"].append(dict(record, build=build))
                case["balance"] += amount
            if fault == "delay":
                case["committed_before_retry"] = deepcopy(
                    {k: case[k] for k in ("balance", "claims", "ledger", "player_exists")}
                )
            body = dict(
                entry_id=entry,
                amount=amount,
                player_id=PLAYER,
                status=status,
                game_day=day,
                balance=1100 if outcome == "unique_conflict" else case["balance"],
            )
            attrs.update(entry_id=entry, amount=amount, decision=outcome)
            if fault == "race":
                attrs.update(connection_id=i + 10, prior_seen=False)
        case["requests"].append(
            dict(
                step=steps[i],
                request_id=rid,
                at=at,
                fault=fault,
                latency_ms=1.2,
                body=None if fault == "delay" else body,
                status="READ_TIMEOUT" if fault == "delay" else code,
            )
        )
        case["events"].append(
            dict(
                event_id=f"event-{i}",
                timestamp=at,
                player_hash=PLAYER,
                request_id=rid,
                release_version=build,
                service="rewards",
                event_type=kind,
                status_code=int(code),
                severity="info" if code == "200" else "error",
                latency_ms=1,
                attributes=attrs,
            )
        )
    if key == "GT009":
        case["events"].reverse()
    if key == "GT014":
        case["events"].append(dict(deepcopy(case["events"][0]), event_id="resend"))
    return case


@pytest.mark.parametrize("key", list(SPECS))
def test_complete_trace_passes_without_mutating_evidence(key):
    case = trace(key)
    original = deepcopy(case)
    assert judge(SPECS[key], case)[0] == "PASSED"
    assert trigger_verified(SPECS[key], case)
    assert case == original


def test_build_name_alone_cannot_decide_oracle():
    case = trace("GT009")
    case["build"] = case["claims"][0]["build"] = "bad"
    for row in case["requests"]:
        row.update(player_id=PLAYER, build="bad", activity_id="daily_login", race_id=PLAYER)
    for event in case["events"]:
        event["release_version"] = "bad"
    assert judge(SPECS["GT009"], case)[0] == "PASSED"
    assert not trigger_verified(SPECS["GT009"], case)


@pytest.mark.parametrize(("key", "completed"), [("GT011", 0), ("GT012", 1)])
def test_omitted_trigger_not_covered(key, completed):
    case = trace(key)
    for field in ("executed", "requests", "events"):
        case[field] = case[field][:completed]
    assert judge(SPECS[key], case)[0] == "NOT_COVERED"
    assert not trigger_verified(SPECS[key], case)


@pytest.mark.parametrize("field", ["opening", "balance", "claims", "ledger"])
def test_unknown_player_requires_explicit_absence(field):
    case = trace("GT005")
    del case[field]
    assert judge(SPECS["GT005"], case)[0] == "INCONCLUSIVE"
    case[field] = 0 if field in ("opening", "balance") else [{}]
    assert judge(SPECS["GT005"], case)[0] == "FAILED"


def test_wrong_amount_fails_even_when_all_systems_agree():
    case = trace("GT015", "bad")
    verdict, reason = judge(SPECS["GT015"], case)
    assert verdict == "FAILED" and "150" in reason and "100" in reason
    assert trigger_verified(SPECS["GT015"], case)


def test_committed_double_post_outranks_missing_event():
    case = trace("GT003")
    case["claims"].append(dict(case["claims"][0], claim_id=2, request_id="second"))
    case["ledger"].append(dict(case["ledger"][0], claim_id=2, request_id="second", entry_id="new"))
    case["balance"] = 1200
    case["events"] = []
    assert judge(SPECS["GT003"], case)[0] == "FAILED"


@pytest.mark.parametrize(
    ("key", "path", "value", "expected"),
    [
        ("GT001", "planned", None, "INCONCLUSIVE"),
        ("GT001", "id", "GT002", "INCONCLUSIVE"),
        ("GT001", "opening_player_exists", False, "FAILED"),
        ("GT001", "player_exists", False, "FAILED"),
        ("GT001", "player_exists", 1, "INCONCLUSIVE"),
        ("GT001", "requests.0.player_id", "player-002", "INCONCLUSIVE"),
        ("GT001", "requests.0.build", "bad", "INCONCLUSIVE"),
        ("GT001", "requests.0.activity_id", "other", "INCONCLUSIVE"),
        ("GT001", "events.0.latency_ms", -1, "INCONCLUSIVE"),
        ("GT001", "requests.0.at", "2026-12-22T11:00:00", "INCONCLUSIVE"),
        ("GT001", "requests.0.latency_ms", float("nan"), "INCONCLUSIVE"),
        ("GT001", "requests.0.request_id", [], "INCONCLUSIVE"),
        ("GT001", "ledger.0.amount", "100", "INCONCLUSIVE"),
        ("GT001", "ledger.0.claim_id", {}, "INCONCLUSIVE"),
        ("GT001", "claims.0.build", "normal", "FAILED"),
        ("GT001", "claims.0.player_id", "player-002", "FAILED"),
        ("GT001", "claims.0.request_id", "second", "FAILED"),
        ("GT001", "requests.0.body.balance", 1200, "FAILED"),
        ("GT001", "requests.0.body.status", "already_granted", "FAILED"),
        ("GT001", "requests.0.body.player_id", "player-002", "FAILED"),
        ("GT001", "events.0.event_type", "reward_rejected", "INCONCLUSIVE"),
        ("GT001", "events.0.release_version", "bad", "INCONCLUSIVE"),
        ("GT001", "events.0.attributes.quest_id", "other", "INCONCLUSIVE"),
        ("GT001", "events.0.attributes.amount", 101, "INCONCLUSIVE"),
        ("GT001", "events.0.attributes.entry_id", "stale", "INCONCLUSIVE"),
        ("GT001", "events.0.attributes.claim_instance_id", "2026-12-23", "INCONCLUSIVE"),
        ("GT001", "events.0.player_hash", "player-002", "INCONCLUSIVE"),
        ("GT001", "events.0.service", "auth", "INCONCLUSIVE"),
        ("GT001", "events.0.timestamp", AFTER, "INCONCLUSIVE"),
        ("GT002", "requests.1.request_id", "other", "NOT_COVERED"),
        ("GT002", "requests.1.body.amount", False, "FAILED"),
        ("GT003", "requests.1.request_id", "first", "NOT_COVERED"),
        ("GT003", "events.1.request_id", "first", "INCONCLUSIVE"),
        ("GT003", "events.1.attributes.decision", "posted", "INCONCLUSIVE"),
        ("GT004", "requests.0.at", T, "NOT_COVERED"),
        ("GT004", "requests.1.at", BEFORE, "NOT_COVERED"),
        ("GT004", "ledger.1.game_day", "2026-12-22", "FAILED"),
        ("GT004", "ledger.1.entry_id", "ledger-2026-12-22", "FAILED"),
        ("GT004", "requests.0.body.entry_id", "ledger-2026-12-23", "FAILED"),
        ("GT005", "requests.0.status", "200", "FAILED"),
        ("GT005", "opening_player_exists", True, "FAILED"),
        ("GT005", "player_exists", True, "FAILED"),
        ("GT005", "player_exists", None, "INCONCLUSIVE"),
        ("GT005", "requests.0.body.detail", "Unknown activity", "FAILED"),
        ("GT005", "events.0.attributes.reason", "Unknown activity", "INCONCLUSIVE"),
        ("GT006", "requests.0.at", T, "NOT_COVERED"),
        ("GT006", "events.0.status_code", 404, "INCONCLUSIVE"),
        ("GT007", "requests.0.fault", "none", "NOT_COVERED"),
        ("GT007", "balance", 1100, "FAILED"),
        ("GT007", "events.0.attributes.balance_before_rollback", 1000, "INCONCLUSIVE"),
        ("GT007", "events.0.attributes.connection_id", False, "INCONCLUSIVE"),
        ("GT007", "events.0.attributes.claim_id_before_rollback", 0, "INCONCLUSIVE"),
        ("GT008", "requests.0.status", "200", "FAILED"),
        ("GT008", "committed_before_retry", True, "INCONCLUSIVE"),
        ("GT008", "committed_before_retry.balance", 1000, "INCONCLUSIVE"),
        ("GT008", "committed_before_retry.player_exists", False, "INCONCLUSIVE"),
        ("GT008", "committed_before_retry.ledger.0.request_id", "second", "INCONCLUSIVE"),
        ("GT008", "committed_before_retry.claims", [], "INCONCLUSIVE"),
        ("GT009", "events.0.attributes.connection_id", 10, "INCONCLUSIVE"),
        ("GT009", "events.1.attributes.prior_seen", True, "INCONCLUSIVE"),
        ("GT009", "events.1.attributes.decision", "prior_read", "INCONCLUSIVE"),
        ("GT009", "requests.1.fault", "none", "NOT_COVERED"),
        ("GT009", "requests.1.race_id", "different", "NOT_COVERED"),
        ("GT010", "requests.2.body.game_day", "2026-12-22", "FAILED"),
        ("GT013", "events", [], "INCONCLUSIVE"),
        ("GT014", "events.1.event_id", "event-0", "INCONCLUSIVE"),
        ("GT014", "events.1.attributes.entry_id", "different", "INCONCLUSIVE"),
        ("GT015", "requests.0.fault", "none", "NOT_COVERED"),
    ],
)
def test_misaligned_or_incomplete_evidence(key, path, value, expected):
    case = trace(key)
    replace_value(case, path, value)
    assert judge(SPECS[key], case)[0] == expected
    assert not trigger_verified(SPECS[key], case)


def replace_value(case, path, value):
    target = case
    *parents, field = path.split(".")
    for part in parents:
        target = target[int(part) if part.isdigit() else part]
    target[field] = value


@pytest.mark.parametrize(
    "key", ["GT002", "GT003", "GT008", "GT009", "GT010", "GT011", "GT012", "GT015"]
)
def test_correlated_evidence_of_injected_fault_can_establish_baseline(key):
    case = trace(key, "bad")
    assert judge(SPECS[key], case)[0] == "FAILED"
    assert trigger_verified(SPECS[key], case)
    case["events"].pop()
    assert judge(SPECS[key], case)[0] == "FAILED"
    assert not trigger_verified(SPECS[key], case)


@pytest.mark.parametrize(
    ("key", "path", "value"),
    [
        ("GT002", "requests.1.status", "503"),
        ("GT002", "requests.1.body.entry_id", "posting-0"),
        ("GT003", "claims.1.request_id", "first"),
        ("GT003", "ledger.1.entry_id", "posting-0"),
        ("GT003", "events.1.attributes.amount", 150),
        ("GT008", "requests.0.status", "200"),
        ("GT008", "committed_before_retry", None),
        ("GT008", "committed_before_retry.ledger.0.entry_id", "posting-1"),
        ("GT008", "committed_before_retry.ledger.0.amount", 100.0),
        ("GT008", "committed_before_retry.claims.0.claim_id", True),
        ("GT008", "committed_before_retry.claims.0.request_id", "second"),
        ("GT008", "committed_before_retry.balance", 1200),
        ("GT008", "events.0.attributes.decision", "prior_read"),
        ("GT009", "events.1.attributes.connection_id", 11),
        ("GT009", "events.0.attributes.prior_seen", True),
        ("GT009", "events.1.attributes.decision", "unique_conflict"),
        ("GT009", "requests.1.body.balance", 1100),
        ("GT009", "requests.0.body.entry_id", "posting-1"),
        ("GT010", "events.2.attributes.claim_instance_id", "2026-12-22"),
        ("GT015", "requests.0.body.amount", 100),
        ("GT015", "events.0.attributes.amount", 100),
    ],
)
def test_incomplete_fault_chain_does_not_verify_trigger(key, path, value):
    case = trace(key, "bad")
    replace_value(case, path, value)
    assert judge(SPECS[key], case)[0] == "FAILED"
    assert not trigger_verified(SPECS[key], case)


def test_timeout_after_retry_snapshot_is_not_first_commit():
    case = trace("GT008", "bad")
    case["committed_before_retry"].update(ledger=case["ledger"], claims=case["claims"])
    assert not trigger_verified(SPECS["GT008"], case)


def test_race_commit_order_can_differ_from_submitted_request_order():
    case = trace("GT009", "bad")
    for index, balance in enumerate([1200, 1100]):
        case["requests"][index]["body"]["balance"] = balance
    assert trigger_verified(SPECS["GT009"], case)


def test_equivalent_utc_clock_is_accepted():
    case = trace("GT004")
    case["requests"][1]["at"] = "2026-12-22T20:00:00Z"
    assert judge(SPECS["GT004"], case)[0] == "PASSED"


def test_two_daily_postings_with_swapped_requests_fail_even_if_claims_match_ledger():
    case = trace("GT004")
    for table in ("ledger", "claims"):
        case[table][0]["request_id"], case[table][1]["request_id"] = "tomorrow", "first"
    assert judge(SPECS["GT004"], case)[0] == "FAILED"
