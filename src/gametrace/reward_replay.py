"""Replay three local releases of a two-day reward scenario and compare their runs."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gametrace.config import Settings
from gametrace.database import build_session_factory, create_schema
from gametrace.log_models import LOG_LIMIT
from gametrace.parser import parse_jsonl
from gametrace.repository import Repository
from gametrace.service import AnalysisService

RELEASES = {"normal": "1.0.0", "bad": "1.1.0", "fixed": "1.1.1"}
PLAYER = "player-replay-01"
QUEST = "daily-login"
AWARD = 100
START = datetime(2026, 10, 3, 9, tzinfo=UTC)
# One entitlement per day, with a second request for the first entitlement.
ATTEMPTS = (
    ("request-first", START, "day-1"),
    ("request-retry", START + timedelta(seconds=1), "day-1"),
    ("request-next-day", START + timedelta(days=1), "day-2"),
)


def simulate_reward(release: str) -> tuple[bytes, dict]:
    version = RELEASES[release]
    entries = []
    credited_claims: set[str] = set()
    event_lines = []
    for request, timestamp, claim in ATTEMPTS:
        attributes = {"quest_id": QUEST, "claim_instance_id": claim}
        event_type = "reward_already_granted"
        # In the faulty fixture only, the second write is explicitly injected at commit.
        inject_post = release == "bad" and request == "request-retry"
        if claim not in credited_claims or inject_post:
            credited_claims.add(claim)
            entry_id = f"entry-{len(entries) + 1}"
            entries.append(
                {
                    "entry_id": entry_id,
                    "request_id": request,
                    "claim_instance_id": claim,
                    "amount": AWARD,
                }
            )
            event_type = "reward_granted"
            attributes.update(entry_id=entry_id, amount=AWARD)
        event_lines.append(
            json.dumps(
                {
                    "event_id": f"evt-{request}",
                    "timestamp": timestamp.isoformat(),
                    "request_id": request,
                    "player_hash": PLAYER,
                    "release_version": version,
                    "service": "rewards",
                    "event_type": event_type,
                    "severity": "info",
                    "latency_ms": 1,
                    "status_code": 200,
                    "attributes": attributes,
                },
                separators=(",", ":"),
            )
        )
    ledger = {
        "release_version": version,
        "player_hash": PLAYER,
        "quest_id": QUEST,
        "entitlements": {"day-1": AWARD, "day-2": AWARD},
        "opening_balance": 0,
        "entries": entries,
        "closing_balance": sum(entry["amount"] for entry in entries),
    }
    return ("\n".join(event_lines) + "\n").encode(), ledger


async def write_replay(output: Path) -> Path:
    """Analyze the generated JSONL with the product, comparing against the separate ledger."""
    settings = Settings(_env_file=None, database_url="sqlite://", llm_budget_cny=0)
    factory = build_session_factory(settings.database_url)
    create_schema(factory)
    files: dict[str, bytes] = {}
    run_ids: dict[str, str] = {}
    rows = []
    evidence = []
    comparisons = []
    with factory() as session:
        repository = Repository(session)
        service = AnalysisService(repository, settings, llm_client=None)
        for name, version in RELEASES.items():
            log, ledger = simulate_reward(name)
            files[f"{name}.jsonl"] = log
            files[f"{name}.ledger.json"] = (json.dumps(ledger, indent=2) + "\n").encode()
            events = parse_jsonl(
                log,
                max_upload_bytes=settings.max_upload_bytes,
                max_events=settings.max_events_per_run,
            )
            run = repository.create_run(version, name, events)
            run_ids[name] = run.id
            analysis = await service.analyze(run.id, use_llm=False)
            expected = ledger["opening_balance"] + sum(ledger["entitlements"].values())
            actual = ledger["closing_balance"]
            rows.append(
                f"| [{name}]({name}.jsonl) ({version}) | "
                f"[{len(ledger['entries'])}]({name}.ledger.json) | {expected} | "
                f"{actual} | {actual - expected} | {len(analysis.findings)} |"
            )
            for finding in analysis.findings:
                evidence.append(f"- {name} / {finding.rule_id} — {finding.title}")
                for item in repository.get_evidence_timeline(finding.id):
                    evidence.append(
                        f"  - {item.timestamp.isoformat()} · {item.event_id} · {item.summary}"
                    )
        for before, after in (("normal", "bad"), ("bad", "fixed")):
            result = service.compare(run_ids[before], run_ids[after])
            for bucket in ("candidate_only", "baseline_only", "observed_both"):
                matches = getattr(result, bucket)
                incidents = ", ".join(f"{item.rule_id} ({item.fingerprint})" for item in matches)
                comparisons.append(
                    f"| {before} → {after} | {bucket} | {len(matches)} | {incidents} |"
                )

    report = [
        "# Daily reward replay",
        "",
        "One synthetic player earns 100 coins on each of two days. The first claim has two "
        "requests with different IDs. The bad build injects an extra ledger posting on the retry. "
        "The fixed build enforces one posting per claim again.",
        "",
        "| Log and release | Ledger postings | Expected balance | Posted balance | "
        "Excess | Findings |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        *rows,
        "",
        "The same simulator generates the events and ledger. Totals describe synthetic "
        "postings, with no external database transaction. Only the log enters the detector.",
        "",
        "## Event evidence",
        "",
        *evidence,
        "",
        "## Log observations across versions",
        "",
        f"**INCONCLUSIVE** · {LOG_LIMIT}",
        "",
        "| Releases | Observation | Count | Rule and incident fingerprint |",
        "| --- | --- | ---: | --- |",
        *comparisons,
        "",
        "The second day has its own claim instance even though the quest and player repeat. "
        "Each event uses a fixed timestamp and synthetic latency. These results describe this "
        "single deterministic scenario.",
        "",
        "To reproduce from the installed project, run",
        "`python -m gametrace.reward_replay --output artifacts/reward-replay`.",
        "Compare the first-day ledger entries with the two cited events, then verify that the "
        "fixed ledger still includes a posting for the next day.",
        "",
    ]
    files["report.md"] = "\n".join(report).encode()
    output.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = output / name
        if path.exists() and path.read_bytes() != content:
            raise FileExistsError(
                f"Different content already exists at {path}. Choose a fresh output."
            )
    for name, content in files.items():
        path = output / name
        if not path.exists():
            with path.open("xb") as handle:
                handle.write(content)
    return output / "report.md"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="Directory for the replay files."
    )
    args = parser.parse_args()
    try:
        report = asyncio.run(write_replay(args.output))
    except OSError as exc:
        parser.exit(1, f"{exc}\n")
    print(report)
    return None


if __name__ == "__main__":
    main()
