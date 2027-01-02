"""Production log rules. rules.py remains pinned by the frozen DeepEval v3 packet."""

import json
from collections import defaultdict

from gametrace.fingerprints import finding_fingerprint
from gametrace.rules import (
    detect_auth_failure_spike,
    detect_inventory_inconsistency,
    detect_version_anomaly,
)
from gametrace.schemas import EvidenceRef, FindingDraft, GameEvent, Severity

REWARD_RULE = "R001_DUPLICATE_REWARD"
TIMEOUT_RULE = "R004_MATCHMAKING_TIMEOUT"


def reward_id(value: object) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        return None
    return value


def reward_amount(value: object) -> int | None:
    return value if type(value) is int else None


def _reward_evidence(event: GameEvent, field: str) -> EvidenceRef:
    attrs = event.attributes
    amount = reward_amount(attrs.get("amount"))
    return EvidenceRef(
        event_id=event.event_id,
        field=field,
        summary=(
            f"player {event.player_hash} · request {event.request_id} · "
            f"quest {reward_id(attrs.get('quest_id')) or '?'} · "
            f"claim {reward_id(attrs.get('claim_instance_id')) or '?'} · "
            f"entry {reward_id(attrs.get('entry_id')) or '?'} · "
            f"amount {amount if amount is not None else '?'} · status {event.status_code}"
        ),
    )


def detect_duplicate_rewards(events: list[GameEvent]) -> list[FindingDraft]:
    """Count distinct posting IDs per entitlement within one run, never event rows."""
    groups: dict[tuple[str, str, str], list[GameEvent]] = defaultdict(list)
    for event in events:
        if event.service == "rewards" and event.event_type == "reward_granted":
            quest = reward_id(event.attributes.get("quest_id")) or ""
            claim = reward_id(event.attributes.get("claim_instance_id")) or ""
            groups[event.player_hash, quest, claim].append(event)

    results = []
    for (player, quest, claim), group in sorted(groups.items()):
        postings: dict[str, GameEvent] = {}
        gaps: list[GameEvent] = []
        for event in group:
            entry = reward_id(event.attributes.get("entry_id"))
            if entry is None or not 200 <= event.status_code < 300:
                gaps.append(event)
            elif entry not in postings:
                postings[entry] = event
            elif reward_amount(postings[entry].attributes.get("amount")) != reward_amount(
                event.attributes.get("amount")
            ):
                gaps.append(event)

        # Legacy logs cannot establish cross-day identity. Preserve their original
        # fingerprint for review links, but never count them as strong duplicate hits.
        if not quest or not claim:
            field = "quest_id" if not quest else "claim_instance_id"
            title = f"Incomplete reward evidence for {player} · missing {field}"
            evidence = group
            severity = Severity.WARNING
        elif len(postings) >= 2:
            field = "entry_id"
            title = f"{len(postings)} distinct entry IDs in logs · claim {claim} for {quest}"
            evidence = [*postings.values(), *gaps]
            severity = Severity.CRITICAL
        elif gaps:
            field = "entry_id"
            title = f"Missing or conflicting posting evidence · claim {claim} for {quest}"
            evidence = [*postings.values(), *gaps]
            severity = Severity.WARNING
        else:
            continue

        instance = (
            json.dumps([player, quest, claim], separators=(",", ":"))
            if claim or not quest
            else f"{player}\x1f{quest}"
        )
        results.append(
            FindingDraft(
                fingerprint=finding_fingerprint(REWARD_RULE, instance),
                rule_id=REWARD_RULE,
                category="duplicate_reward",
                # Keep the stored title within its column and the diagnosis schema.
                # Matching and evidence retain the full identities.
                title=title if len(title) <= 200 else title[:199] + "…",
                severity=severity,
                evidence=[_reward_evidence(e, f"attributes.{field}") for e in evidence[:12]],
            )
        )
    return results


def timeout_fingerprint(player: str, request: str) -> str:
    return finding_fingerprint(TIMEOUT_RULE, json.dumps([player, request], separators=(",", ":")))


def detect_matchmaking_timeout(events: list[GameEvent]) -> list[FindingDraft]:
    """One incident per player and request in this run, with bounded evidence."""
    groups: dict[tuple[str, str], list[EvidenceRef]] = defaultdict(list)
    matches = (event for event in events if event.service == "matchmaking")
    for event in sorted(matches, key=lambda item: (item.timestamp, item.event_id)):
        if event.event_type != "matchmaking_completed" and event.status_code != 504:
            continue
        wait_ms = event.attributes.get("wait_ms", event.latency_ms)
        if not isinstance(wait_ms, (int, float)) or not wait_ms > 30_000:
            continue
        refs = groups[event.player_hash, event.request_id]
        if len(refs) < 12:
            refs.append(
                EvidenceRef(
                    event_id=event.event_id,
                    field="attributes.wait_ms" if "wait_ms" in event.attributes else "latency_ms",
                    summary=f"observed wait time: {wait_ms} ms",
                )
            )

    return [
        FindingDraft(
            fingerprint=timeout_fingerprint(player, request),
            rule_id=TIMEOUT_RULE,
            category="matchmaking_timeout",
            title=f"Matchmaking exceeded 30 seconds for request {request}",
            severity=Severity.WARNING,
            evidence=refs,
        )
        for (player, request), refs in sorted(groups.items())
    ]


def analyze_logs(events: list[GameEvent], expected_release_version: str) -> list[FindingDraft]:
    findings = [
        *detect_duplicate_rewards(events),
        *detect_inventory_inconsistency(events),
        *detect_auth_failure_spike(events),
        *detect_matchmaking_timeout(events),
        *detect_version_anomaly(events, expected_release_version),
    ]
    return sorted(findings, key=lambda item: (item.rule_id, item.title))
