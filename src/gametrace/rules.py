import json
from collections import defaultdict

from gametrace.fingerprints import finding_fingerprint
from gametrace.schemas import EvidenceRef, FindingDraft, GameEvent, Severity


def _evidence(event: GameEvent, field: str, summary: str) -> EvidenceRef:
    return EvidenceRef(event_id=event.event_id, field=field, summary=summary)


def detect_duplicate_rewards(events: list[GameEvent]) -> list[FindingDraft]:
    groups: dict[tuple[str, str, str], list[GameEvent]] = defaultdict(list)
    for event in events:
        quest_id = event.attributes.get("quest_id")
        if event.service == "rewards" and event.event_type == "reward_granted" and quest_id:
            claim = event.attributes.get("claim_instance_id")
            claim_id = claim if isinstance(claim, str) and claim.strip() else ""
            groups[(event.player_hash, str(quest_id), claim_id)].append(event)

    findings = []
    for (player_hash, quest_id, claim_id), matched in sorted(groups.items()):
        if len(matched) < 2:
            continue
        instance_key = f"{player_hash}\x1f{quest_id}"
        field = "attributes.quest_id"
        title = f"Quest {quest_id} granted {len(matched)} times"
        summary = f"reward_granted for player {player_hash} and quest {quest_id}"
        if claim_id:
            instance_key = json.dumps([player_hash, quest_id, claim_id], separators=(",", ":"))
            field = "attributes.claim_instance_id"
            title += f" for claim {claim_id}"
            summary += f", claim {claim_id}"
        findings.append(
            FindingDraft(
                fingerprint=finding_fingerprint("R001_DUPLICATE_REWARD", instance_key),
                rule_id="R001_DUPLICATE_REWARD",
                category="duplicate_reward",
                title=title,
                severity=Severity.CRITICAL,
                evidence=[
                    _evidence(
                        event,
                        field,
                        summary,
                    )
                    for event in matched[:12]
                ],
            )
        )
    return findings


def detect_inventory_inconsistency(events: list[GameEvent]) -> list[FindingDraft]:
    by_request: dict[str, list[GameEvent]] = defaultdict(list)
    for event in events:
        if event.service == "inventory":
            by_request[event.request_id].append(event)

    findings = []
    for request_id, chain in sorted(by_request.items()):
        debits = [event for event in chain if event.event_type == "inventory_debit"]
        commits = [event for event in chain if event.event_type == "inventory_commit"]
        if debits and not commits:
            findings.append(
                FindingDraft(
                    fingerprint=finding_fingerprint("R002_INVENTORY_INCONSISTENCY", request_id),
                    rule_id="R002_INVENTORY_INCONSISTENCY",
                    category="inventory_inconsistency",
                    title=f"Inventory debit has no commit for request {request_id}",
                    severity=Severity.ERROR,
                    evidence=[
                        _evidence(
                            event,
                            "request_id",
                            "inventory_debit exists without a matching inventory_commit",
                        )
                        for event in debits[:12]
                    ],
                )
            )
    return findings


def detect_auth_failure_spike(events: list[GameEvent]) -> list[FindingDraft]:
    auth_events = [
        event
        for event in events
        if event.service == "auth" and event.event_type in {"auth_succeeded", "auth_failed"}
    ]
    failures = [event for event in auth_events if event.event_type == "auth_failed"]
    if len(auth_events) < 3 or len(failures) < 3 or len(failures) / len(auth_events) < 0.5:
        return []
    ratio = len(failures) / len(auth_events)
    return [
        FindingDraft(
            fingerprint=finding_fingerprint("R003_AUTH_FAILURE_SPIKE", "global"),
            rule_id="R003_AUTH_FAILURE_SPIKE",
            category="auth_failure_spike",
            title=f"Authentication failure ratio is {ratio:.0%}",
            severity=Severity.ERROR,
            evidence=[
                _evidence(
                    event,
                    "event_type",
                    f"auth_failed with status {event.status_code}",
                )
                for event in failures[:12]
            ],
        )
    ]


def detect_matchmaking_timeout(events: list[GameEvent]) -> list[FindingDraft]:
    findings = []
    for event in events:
        wait_ms = event.attributes.get("wait_ms", event.latency_ms)
        if event.service != "matchmaking":
            continue
        if event.event_type != "matchmaking_completed" and event.status_code != 504:
            continue
        if not isinstance(wait_ms, (int, float)) or wait_ms <= 30_000:
            continue
        findings.append(
            FindingDraft(
                fingerprint=finding_fingerprint("R004_MATCHMAKING_TIMEOUT", event.request_id),
                rule_id="R004_MATCHMAKING_TIMEOUT",
                category="matchmaking_timeout",
                title=f"Matchmaking exceeded 30 seconds for request {event.request_id}",
                severity=Severity.WARNING,
                evidence=[
                    _evidence(event, "attributes.wait_ms", f"observed wait time: {wait_ms} ms")
                ],
            )
        )
    return findings


def detect_version_anomaly(
    events: list[GameEvent], expected_release_version: str
) -> list[FindingDraft]:
    mismatches = [event for event in events if event.release_version != expected_release_version]
    if not mismatches:
        return []
    return [
        FindingDraft(
            fingerprint=finding_fingerprint("R005_VERSION_MISMATCH", "run-version-mismatch"),
            rule_id="R005_VERSION_MISMATCH",
            category="version_anomaly",
            title=f"{len(mismatches)} events do not match run version {expected_release_version}",
            severity=Severity.WARNING,
            evidence=[
                _evidence(
                    event,
                    "release_version",
                    (
                        f"event version {event.release_version} differs from "
                        f"{expected_release_version}"
                    ),
                )
                for event in mismatches[:12]
            ],
        )
    ]


def analyze_rules(events: list[GameEvent], expected_release_version: str) -> list[FindingDraft]:
    findings = [
        *detect_duplicate_rewards(events),
        *detect_inventory_inconsistency(events),
        *detect_auth_failure_spike(events),
        *detect_matchmaking_timeout(events),
        *detect_version_anomaly(events, expected_release_version),
    ]
    return sorted(findings, key=lambda item: (item.rule_id, item.title))
