"""Run bounded local Locust bursts and reconcile each fresh player's SQL state."""

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from gametrace.reward_checks import DAY, read_state
from gametrace.reward_load import _validate


def _locust(spec: dict) -> list[dict]:
    # The worker only needs its interpreter and HTTP target. Never pass a DSN.
    inherited = {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "LANG"}
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).with_name("reward_load.py"))],
        env={key: value for key, value in os.environ.items() if key.upper() in inherited},
        input=json.dumps(spec).encode(),
        capture_output=True,
        timeout=30 * len(spec["jobs"]) + 15,
    )
    if result.returncode:
        raise RuntimeError(
            f"Locust worker failed (exit {result.returncode}). Check lab dependencies."
        )
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != len(spec["jobs"]):
        raise RuntimeError("Missing Locust burst results")
    for row, job in zip(rows, spec["jobs"], strict=True):
        if (
            any(row[key] != job[key] for key in ("build", "users", "mode"))
            or row["requests"] != 2 * job["users"]
        ):
            raise RuntimeError("Mismatched Locust burst results")
    return rows


def _reconcile(player, build, opening, state):
    balance, claims, ledger = state["balance"], state["claims"], state["ledger"]
    if balance is None:
        raise RuntimeError("Missing SQL wallet after burst")
    errors = []
    if balance - opening != 100:
        errors.append("wallet_delta")
    if len(claims) != 1 or len(ledger) != 1:
        errors.append("posting_count")
    if any(entry["amount"] != 100 for entry in ledger):
        errors.append("posting_amount")
    if sum(entry["amount"] for entry in ledger) != balance - opening:
        errors.append("ledger_balance")
    if any(
        row["player_id"] != player or row["activity_id"] != "daily_login" or row["game_day"] != DAY
        for row in claims + ledger
    ) or any(row["build"] != build for row in claims):
        errors.append("entitlement")
    if [(c["claim_id"], c["request_id"]) for c in claims] != [
        (e["claim_id"], e["request_id"]) for e in ledger
    ]:
        errors.append("claim_link")
    return {
        "player_id": player,
        "opening": opening,
        "expected_balance": opening + 100,
        **state,
        "overpaid": max(0, balance - opening - 100),
        "errors": errors,
    }


def run_bursts(client, engine, users=(1, 10, 50, 100)) -> list[dict]:
    """Two claims per virtual user. SQL checks and player setup are outside timing.

    A hot burst shares one player. Individual bursts assign one player per user.
    Business errors count affected players once, independent of HTTP errors.
    Overpaid is the sum of positive excess wallet deltas, without netting losses.
    """
    if (
        not 1 <= len(users) <= 4
        or any(type(n) is not int or not 1 <= n <= 100 for n in users)
        or len(users) != len(set(users))
    ):
        raise ValueError("Choose one to four distinct burst sizes in 1–100")
    jobs = [
        {
            "users": n,
            "build": build,
            "mode": mode,
            "players": ["perf-" + uuid4().hex for _ in range(n if mode == "individual" else 1)],
        }
        for n in sorted(users)
        for mode in ("individual", "hot")
        for build in ("bad", "fixed")
    ]
    spec = {"url": str(client.base_url), "jobs": jobs}
    _validate(spec)  # Reject non-loopback URLs before issuing even a setup request.
    openings = {}
    for job in jobs:
        for player in job["players"]:
            response = client.post("/players", json={"player_id": player}, follow_redirects=False)
            if response.status_code != 201:
                raise RuntimeError(f"Player registration failed (HTTP {response.status_code})")
            initial = read_state(engine, player)
            if initial["balance"] != 1000 or initial["claims"] or initial["ledger"]:
                raise RuntimeError("Expected a fresh SQL wallet with 1000 coins and no postings")
            openings[player] = initial["balance"]

    rows = _locust(spec)
    for job, row in zip(jobs, rows, strict=True):
        details = [
            _reconcile(player, job["build"], openings[player], read_state(engine, player))
            for player in job["players"]
        ]
        row.update(
            players_count=len(details),
            business_errors=sum(bool(d["errors"]) for d in details),
            overpaid=sum(d["overpaid"] for d in details),
            ledger_count=sum(len(d["ledger"]) for d in details),
            reconciliation=details,
        )
    return rows
