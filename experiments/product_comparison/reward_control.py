"""Execute the reward template on the separate, controlled release replay."""

import hashlib
import json
from collections import Counter

from gametrace.reward_replay import RELEASES, write_replay
from gametrace.rule_template import CHECKS


async def run_control(directory):
    await write_replay(directory)
    results = {}
    expected = {
        "normal": {"day-1": 1, "day-2": 1},
        "bad": {"day-1": 2, "day-2": 1},
        "fixed": {"day-1": 1, "day-2": 1},
    }
    for name in RELEASES:
        artifact = directory / f"{name}.ledger.json"
        ledger = json.loads(artifact.read_text(encoding="utf-8"))
        observed = dict(Counter(entry["claim_instance_id"] for entry in ledger["entries"]))
        results[name] = {
            "postings_by_claim": observed,
            "assert_once_per_claim": "passed" if observed == {"day-1": 1, "day-2": 1} else "failed",
            "artifact": f"{directory.name}/{artifact.name}",
            "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }
    return {
        "scenario": "reward_replay (separate controlled fixture)",
        "source": "automated_execution",
        "suggestion": CHECKS["duplicate_reward"],
        "status": "passed"
        if all(results[k]["postings_by_claim"] == expected[k] for k in RELEASES)
        else "failed",
        "results": results,
        "observation": "Counts are measured from independent ledger postings for the retried first "
        "claim and the legitimate next-day claim.",
        "contributes_to_human_review_counts": False,
    }
