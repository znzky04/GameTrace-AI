"""Instance-level challenge set. The labels never come from a rule or its fingerprints."""

import sqlite3
from collections import Counter
from datetime import UTC, datetime

from gametrace.log_analysis import detect_duplicate_rewards
from gametrace.schemas import GameEvent

# (player, entitlement, actual postings, projected log entries, visible entitlement?)
# All six players/days coexist in each run. Letters identify distinct postings.
TRUTH = (
    ("a", "day-1", "ab", "ab", True),
    ("a", "day-2", "c", "c", True),
    ("b", "day-1", "de", "de", False),  # first identity missing
    ("b", "day-2", "f", "ff", True),  # redelivered telemetry
    ("c", "day-1", "gh", "hgg", True),
    ("c", "day-2", "i", "i", True),
)


def measure(labels, predictions):
    """Multiset matching penalizes duplicates, wrong identities and missing instances."""
    targets, found = Counter(labels), Counter(predictions)
    tp = sum((targets & found).values())
    fp, fn = sum((found - targets).values()), sum((targets - found).values())
    return dict(
        tp=tp,
        fp=fp,
        fn=fn,
        precision=tp / (tp + fp) if tp + fp else None,
        recall=tp / (tp + fn) if tp + fn else None,
    )


def evaluate_instances():
    truth, found, sql, gaps, audit = [], [], [], [], []
    for n in range(6):
        rows = []
        expected = []
        quest = f"login-{n}"
        for owner, day, postings, observed, complete in TRUTH:
            player = f"player-{n}-{owner}"
            key = (n, player, quest, day)
            if len(postings) > 1:
                expected.append(key)
            for j, entry in enumerate(observed):
                attrs = {"quest_id": quest, "amount": 100, "entry_id": entry}
                if complete or j:
                    attrs["claim_instance_id"] = day
                rows.append(
                    GameEvent(
                        event_id=f"event-{n}-{len(rows)}",
                        request_id=f"req-{n}-{entry}",
                        timestamp=datetime(2026, 12, 22, tzinfo=UTC),
                        player_hash=player,
                        release_version="challenge",
                        service="rewards",
                        event_type="reward_granted",
                        latency_ms=1,
                        status_code=200,
                        attributes=attrs,
                    )
                )
        if n % 2:
            rows.reverse()
        lookup = {e.event_id: e for e in rows}
        predictions = []
        for alert in detect_duplicate_rewards(rows):
            refs = [lookup[x.event_id] for x in alert.evidence]
            event = refs[0]
            if alert.severity == "warning":
                gaps.append([n, event.player_hash, quest, event.event_id])
                continue
            predictions.append((n, event.player_hash, quest, event.attributes["claim_instance_id"]))
        with sqlite3.connect(":memory:") as db:
            db.execute("create table logs(player, quest, claim, entry)")
            db.executemany(
                "insert into logs values (?,?,?,?)",
                [
                    (
                        e.player_hash,
                        quest,
                        e.attributes.get("claim_instance_id"),
                        e.attributes["entry_id"],
                    )
                    for e in rows
                ],
            )
            baseline = [
                (n, *row)
                for row in db.execute(
                    "SELECT player,quest,claim FROM logs "
                    "WHERE claim IS NOT NULL AND entry IS NOT NULL "
                    "GROUP BY player,quest,claim HAVING COUNT(DISTINCT entry)>1"
                )
            ]
        db.close()
        truth.extend(expected)
        found.extend(predictions)
        sql.extend(baseline)
        audit.append(dict(batch=n, expected=expected, detected=predictions, sql=baseline))
    return dict(
        **measure(truth, found),
        abstain=len(gaps),
        missing_evidence=gaps,
        instances=6 * len(TRUTH),
        sql=measure(truth, sql),
        details=audit,
        scope="Six deterministic variants of six synthetic cases, not a blind evaluation. "
        "Missing positive evidence is still a miss in end-to-end recall.",
    )
