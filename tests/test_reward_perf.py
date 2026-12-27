"""Offline checks for the burst coordinator. No server, MySQL or Locust required."""

import json
from subprocess import CompletedProcess

import httpx
import pytest

from gametrace import reward_perf as perf


def state(player, build, count):
    claims = [
        {
            "player_id": player,
            "claim_id": index,
            "request_id": f"r-{index}",
            "activity_id": "daily_login",
            "game_day": "2026-12-22",
            "build": build,
        }
        for index in range(count)
    ]
    return {
        "balance": 1000 + 100 * count,
        "claims": claims,
        "ledger": [{**c, "entry_id": str(c["claim_id"]), "amount": 100} for c in claims],
    }


def test_burst_matrix_reconciles_players_individually(monkeypatch):
    wallets = {}
    engine = object()

    def register(request):
        assert request.method == "POST" and request.url.path == "/players"
        player = json.loads(request.content)["player_id"]
        assert player not in wallets
        wallets[player] = state(player, "fixed", 0)
        return httpx.Response(201)

    def read(db, player):
        assert db is engine
        return wallets[player]

    def worker(cmd, *, env, input, **kwargs):
        assert "GAMETRACE_TEST_MYSQL_DSN" not in env
        spec = json.loads(input)
        assert spec["url"].rstrip("/") == "http://127.0.0.1:8090"
        assert len(spec["jobs"]) == 16 and len(wallets) == 330
        rows = []
        for job in spec["jobs"]:
            players, n, build, mode = job["players"], job["users"], job["build"], job["mode"]
            for i, player in enumerate(players):
                # Even when two players' errors cancel in aggregate, both must fail.
                count = 1 if build == "fixed" else (2 * n if mode == "hot" else 2)
                if n == 10 and build == "bad" and mode == "individual":
                    count = 2 if i % 2 else 0
                wallets[player] = state(player, build, count)
            rows.append(
                dict(users=n, build=build, mode=mode, requests=2 * n, http_failures=0, p95_ms=5)
            )
        return CompletedProcess(cmd, 0, json.dumps(rows).encode())

    monkeypatch.setenv("GAMETRACE_TEST_MYSQL_DSN", "unused")
    monkeypatch.setattr(perf, "read_state", read)
    monkeypatch.setattr(perf.subprocess, "run", worker)
    with httpx.Client(
        base_url="http://127.0.0.1:8090", transport=httpx.MockTransport(register)
    ) as client:
        rows = perf.run_bursts(client, engine, users=(100, 1, 50, 10))
    assert [r["users"] for r in rows] == [1] * 4 + [10] * 4 + [50] * 4 + [100] * 4
    assert sum(r["requests"] for r in rows) == 1288
    for row in rows:
        hot, bad = row["mode"] == "hot", row["build"] == "bad"
        players = 1 if hot else row["users"]
        assert row["players_count"] == len(row["reconciliation"]) == players
        assert row["business_errors"] == (players if bad else 0)
        assert row["http_failures"] == 0 and row["p95_ms"] == 5
        if row["users"] == 10 and bad and not hot:
            assert row["overpaid"] == 500 and row["ledger_count"] == 10
        else:
            assert row["ledger_count"] == (row["requests"] if bad else players)
            assert row["overpaid"] == (row["ledger_count"] - players) * 100
    assert len({d["player_id"] for row in rows for d in row["reconciliation"]}) == 330


@pytest.mark.parametrize("users", [(), (True,), (0,), (101,), (10, 10), (1, 2, 3, 4, 5)])
def test_invalid_bursts_do_not_send_requests(users):
    with pytest.raises(ValueError, match="burst sizes"):
        perf.run_bursts(None, None, users)


def test_reject_remote_and_redirected_targets():
    def redirect(request):
        assert request.url.host == "127.0.0.1"
        return httpx.Response(307, headers={"location": "https://example.org/players"})

    for url, error in (
        ("https://example.org", ValueError),
        ("http://127.0.0.1:8090", RuntimeError),
    ):
        with (
            httpx.Client(
                base_url=url, transport=httpx.MockTransport(redirect), follow_redirects=True
            ) as client,
            pytest.raises(error),
        ):
            perf.run_bursts(client, None, users=(1,))


def test_correct_wallet_cannot_mask_wrong_ledger():
    data = state("qa-player", "fixed", 1)
    data["ledger"][0].update(request_id="other", game_day="2026-12-23", amount=150)
    result = perf._reconcile("qa-player", "fixed", 1000, data)
    assert set(result["errors"]) == {
        "posting_amount",
        "ledger_balance",
        "entitlement",
        "claim_link",
    }
    assert result["overpaid"] == 0


@pytest.mark.parametrize(
    "result",
    [[], [{"users": 1, "build": "fixed", "mode": "hot", "requests": 1}]],
)
def test_incomplete_worker_results_are_rejected(monkeypatch, result):
    monkeypatch.setattr(
        perf.subprocess, "run", lambda *args, **kwargs: CompletedProcess([], 0, json.dumps(result))
    )
    with pytest.raises(RuntimeError, match="Locust burst"):
        perf._locust({"jobs": [{"users": 1, "build": "fixed", "mode": "hot"}]})
