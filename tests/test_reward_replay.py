import asyncio
import json
from collections import Counter
from pathlib import Path

import pytest

from gametrace.fingerprints import finding_fingerprint
from gametrace.log_analysis import analyze_logs
from gametrace.parser import parse_jsonl
from gametrace.reward_replay import RELEASES, simulate_reward, write_replay


@pytest.mark.parametrize(
    ("release", "balances", "expected_findings"),
    [("normal", [100, 100], 0), ("bad", [200, 100], 1), ("fixed", [100, 100], 0)],
)
def test_ledger_and_detector_agree_on_same_requests(release, balances, expected_findings):
    raw, ledger = simulate_reward(release)
    events = parse_jsonl(raw, max_upload_bytes=10_000, max_events=3)
    assert [event.request_id for event in events] == [
        "request-first",
        "request-retry",
        "request-next-day",
    ]
    assert events[2].timestamp.date() > events[1].timestamp.date()
    posted = Counter()
    for entry in ledger["entries"]:
        posted[entry["claim_instance_id"]] += entry["amount"]
    assert posted == {"day-1": balances[0], "day-2": balances[1]}
    assert ledger["closing_balance"] == sum(balances)
    assert ledger["entitlements"] == {"day-1": 100, "day-2": 100}
    findings = analyze_logs(events, RELEASES[release])
    assert len(findings) == expected_findings
    if expected_findings:
        assert [(ref.event_id, ref.field) for ref in findings[0].evidence] == [
            ("evt-request-first", "attributes.entry_id"),
            ("evt-request-retry", "attributes.entry_id"),
        ]


def test_mixed_claim_metadata_separates_identified_and_legacy_events():
    raw, _ = simulate_reward("bad")
    events = parse_jsonl(raw, max_upload_bytes=10_000, max_events=3)
    events[0].attributes.pop("claim_instance_id")
    missing = analyze_logs(events, RELEASES["bad"])
    assert len(missing) == 1 and missing[0].severity == "warning"
    assert missing[0].evidence[0].event_id == "evt-request-first"
    events[1].attributes.pop("claim_instance_id")
    legacy = analyze_logs(events, RELEASES["bad"])
    assert len(legacy) == 1
    assert legacy[0].fingerprint == finding_fingerprint(
        "R001_DUPLICATE_REWARD", "player-replay-01\x1fdaily-login"
    )
    assert legacy[0].severity == "warning"
    assert all(ref.field == "attributes.claim_instance_id" for ref in legacy[0].evidence)


def test_replay_report_and_checked_in_examples_are_reproducible(tmp_path):
    report = asyncio.run(write_replay(tmp_path))
    text = report.read_text(encoding="utf-8")
    assert "| normal → bad | candidate_only | 1 | R001_DUPLICATE_REWARD" in text
    assert "| bad → fixed | baseline_only | 1 | R001_DUPLICATE_REWARD" in text
    assert "| bad → fixed | candidate_only | 0 |" in text
    assert "INCONCLUSIVE" in text and "resolved" not in text
    assert "entry entry-2 · amount 100" in text
    assert "evt-request-first" in text and "evt-request-retry" in text
    assert asyncio.run(write_replay(tmp_path / "second")).read_bytes() == report.read_bytes()
    examples = Path(__file__).resolve().parents[1] / "examples" / "reward_replay"
    # The old report is preserved as evidence of the original false-resolution wording.
    for filename in (f"{s}.{ext}" for s in RELEASES for ext in ("jsonl", "ledger.json")):
        assert (examples / filename).read_text(encoding="utf-8") == (tmp_path / filename).read_text(
            encoding="utf-8"
        )


def test_replay_preserves_unrelated_existing_output(tmp_path):
    manual_log = tmp_path / "bad.jsonl"
    manual_log.write_text(json.dumps({"source": "manual"}), encoding="utf-8")
    with pytest.raises(FileExistsError, match="bad.jsonl"):
        asyncio.run(write_replay(tmp_path))
    assert json.loads(manual_log.read_bytes()) == {"source": "manual"}
    assert list(tmp_path.iterdir()) == [manual_log]
