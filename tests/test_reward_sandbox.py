"""Manual play boundaries offline and evidence checks against disposable MySQL."""

import json
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gametrace import reward_sandbox as sandbox


@pytest.fixture
def offline(monkeypatch):
    engine = Mock()
    client = Mock()
    client.post.return_value.status_code = 201
    target = SimpleNamespace(events=[])
    monkeypatch.setattr(sandbox, "reward_engine", lambda dsn: engine)
    monkeypatch.setattr(sandbox, "live_target", lambda dsn: nullcontext((client, target)))
    monkeypatch.setattr(
        sandbox,
        "read_state",
        lambda engine, player: dict(player_exists=True, balance=1000, claims=[], ledger=[]),
    )
    game = sandbox.Sandbox("offline")
    with game:
        yield game
    engine.dispose.assert_called_once()
    with pytest.raises(ValueError):
        game.state()


def test_reset_and_clock_boundaries(offline):
    with pytest.raises(ValueError):
        offline.state()
    with pytest.raises(ValueError):
        offline.reset("other")
    state = offline.reset("bad")
    assert state["verdict"] == "INCONCLUSIVE" and not state["can_retry"]
    for action in ("retry", "reset", "", None, ["claim"]):
        with pytest.raises(ValueError):
            offline.act(action)
    assert offline.state() == state
    for day in range(23, 32):
        state = offline.act("next_day")
        assert state["day"] == f"2026-12-{day}"
        assert state["verdict"] == "INCONCLUSIVE"
        assert state["expected_balance"] == state["balance"] == 1000
        assert not state["requests"] and not state["events"]
    assert "next_day" not in state["available_actions"]
    with pytest.raises(ValueError):
        offline.act("next_day")
    assert offline.reset("bad")["player_id"] != state["player_id"]


def test_missing_rollback_event_is_inconclusive(offline, monkeypatch):
    def send(client, player, build, request_id, step, *, at):
        return dict(
            request_id=request_id,
            step=step,
            at=at,
            status="503",
            body={"detail": "Injected rollback after wallet update"},
        )

    monkeypatch.setattr(sandbox, "_send", send)
    offline.reset("normal")
    state = offline.act("rollback")
    assert state["verdict"] == "INCONCLUSIVE" and state["events"] == []
    assert offline.act("next_day")["verdict"] == "INCONCLUSIVE"


def test_unknown_commit_requires_fresh_player(offline, monkeypatch):
    monkeypatch.setattr(sandbox, "_send", Mock(side_effect=OSError("lost connection")))
    original = offline.reset("fixed")
    with pytest.raises(OSError):
        offline.act("claim")
    with pytest.raises(ValueError):
        offline.state()
    assert offline.reset("fixed")["player_id"] != original["player_id"]


@pytest.fixture(scope="module")
def game():
    dsn = os.environ.get("GAMETRACE_TEST_MYSQL_DSN")
    if not dsn:
        pytest.skip("Use the isolated MySQL lab test command")
    with sandbox.Sandbox(dsn) as target:
        yield target


@pytest.mark.parametrize("build", ["normal", "bad", "fixed"])
def test_mysql_retry_and_daily_history(game, build):
    initial = game.reset(build)
    first = game.act("claim")
    assert first["verdict"] == "PASSED" and first["can_retry"]
    first["ledger"][0]["amount"] = 0
    assert game.state()["ledger"][0]["amount"] == 100
    for action in ("rollback", "wrong_amount", "race"):
        with pytest.raises(ValueError):
            game.act(action)
    again = game.act("retry")
    assert again["requests"][0]["request_id"] == again["requests"][1]["request_id"]
    verdict = "FAILED" if build == "bad" else "PASSED"
    assert again["verdict"] == verdict
    assert again["expected_balance"] == 1100
    assert again["balance"] == (1200 if build == "bad" else 1100)
    changed = game.act("next_day")
    assert not changed["can_retry"] and changed["verdict"] == verdict
    assert changed["ledger"] == again["ledger"]
    with pytest.raises(ValueError):
        game.act("retry")
    result = game.act("claim")
    assert result["verdict"] == verdict and result["expected_balance"] == 1200
    assert result["balance"] == again["balance"] + 100
    assert result["ledger"][-1]["game_day"] == "2026-12-23"
    assert result["requests"][-1]["request_id"] != again["requests"][1]["request_id"]
    assert result["actions"] == ["claim", "retry", "next_day", "claim"]
    assert [r["action_index"] for r in result["requests"]] == [1, 2, 4]
    assert result["snapshots"][1]["ledger"] == again["ledger"]
    assert os.environ["GAMETRACE_TEST_MYSQL_DSN"] not in json.dumps(result)
    reset = game.reset(build)
    assert reset["player_id"] != initial["player_id"]
    assert reset["events"] == reset["ledger"] == reset["actions"] == []


@pytest.mark.parametrize("build", ["normal", "bad", "fixed"])
def test_mysql_race_and_amount(game, build):
    game.reset(build)
    race = game.act("race")
    assert race["verdict"] == ("FAILED" if build == "bad" else "PASSED")
    assert race["actions"] == ["race"]
    assert len({e["attributes"]["connection_id"] for e in race["events"]}) == 2
    assert all(not e["attributes"]["prior_seen"] for e in race["events"])
    assert len(race["ledger"]) == (2 if build == "bad" else 1)
    assert len(set(race["snapshots"][0]["request_ids"])) == 2
    game.reset(build)
    amount = game.act("wrong_amount")
    assert amount["expected_balance"] == 1100
    assert amount["balance"] == (1150 if build == "bad" else 1100)
    assert amount["verdict"] == ("FAILED" if build == "bad" else "PASSED")


@pytest.mark.parametrize("build", ["bad", "fixed"])
def test_mysql_timeout_snapshot_precedes_retry(game, build):
    game.reset(build)
    timeout = game.act("timeout")
    assert timeout["requests"][0]["status"] == "READ_TIMEOUT"
    assert timeout["requests"][0]["body"] is None
    assert timeout["verdict"] == "PASSED" and timeout["balance"] == 1100
    retry = game.act("retry")
    assert retry["snapshots"][0]["balance"] == 1100
    assert len(retry["snapshots"][0]["ledger"]) == 1
    assert retry["balance"] == (1200 if build == "bad" else 1100)
    assert retry["verdict"] == ("FAILED" if build == "bad" else "PASSED")


def test_mysql_rollback_after_previous_day_and_same_id_retry(game):
    game.reset("fixed")
    game.act("claim")
    game.act("next_day")
    interrupted = game.act("rollback")
    assert interrupted["verdict"] == "PASSED"
    assert interrupted["balance"] == interrupted["expected_balance"] == 1100
    attrs = interrupted["events"][-1]["attributes"]
    assert attrs["balance_before_rollback"] == 1200
    assert attrs["claim_id_before_rollback"] not in {c["claim_id"] for c in interrupted["claims"]}
    result = game.act("retry")
    assert result["requests"][-1]["request_id"] == interrupted["requests"][-1]["request_id"]
    assert result["verdict"] == "PASSED" and result["balance"] == 1200


def test_mysql_twenty_steps_and_cap(game):
    game.reset("normal")
    for _ in range(20):
        result = game.act("claim")
    assert result["verdict"] == "PASSED" and result["balance"] == 1100
    assert not result["available_actions"] and not result["can_retry"]
    assert len({r["request_id"] for r in result["requests"]}) == 20
    with pytest.raises(ValueError):
        game.act("next_day")
    assert game.state() == result
