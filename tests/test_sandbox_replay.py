"""Regression checks for user-supplied action lists and real paired replays."""

import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from unittest.mock import Mock

import pytest

from gametrace.lab_runtime import LabRuntime
from gametrace.reward_sandbox import Sandbox
from gametrace.sandbox_replay import compare_replay, replay, timeline
from tests.test_lab_runtime import PLAY, RESET, RUN, client

REPLAY = PLAY + "/replay"
PLAN = ["claim", "retry"]


@pytest.mark.parametrize(
    "actions",
    [
        [],
        None,
        [None],
        [False],
        [["claim"]],
        [{}],
        "claim",
        ["reset"],
        ["retry"],
        ["next_day"],
        ["claim", "next_day", "retry"],
        ["claim", "race"],
        ["timeout", "rollback"],
        ["wrong_amount", "wrong_amount"],
        ["claim"] * 21,
        ["next_day"] * 10 + ["claim"],
    ],
)
def test_preflight(actions):
    with pytest.raises(ValueError):
        timeline(actions)


def test_max_steps():
    assert timeline(["claim"] * 20) == ["2026-12-22"] * 20
    assert timeline(["next_day"] * 9 + ["rollback", "retry"])[-1] == "2026-12-31"


def test_replay_endpoint_limits(tmp_path):
    payload = {"actions": PLAN}
    runtime = LabRuntime(tmp_path, tmp_path / "unused")
    runtime.replay = Mock()
    with client(tmp_path) as http:
        assert http.post(REPLAY, json=payload).status_code == 403
    with client(tmp_path, runtime, "192.0.2.1") as http:
        assert http.post(REPLAY, json=payload).status_code == 403
    with client(tmp_path, runtime) as http:
        assert http.post(REPLAY, json=payload, headers={"Origin": "null"}).status_code == 403
        assert http.post(REPLAY, json={"x": "a" * 512}).status_code == 413
        for body in ({"actions": ["retry"]}, {**payload, "verdict": "PASSED"}, {}):
            assert http.post(REPLAY, json=body).status_code == 422
        runtime.replay.assert_not_called()


def test_isolation_busy_and_error_recovery(tmp_path):
    runtime = LabRuntime(tmp_path, tmp_path / "unused")
    runtime.snapshot = {"player_id": "original"}
    ready, release = Event(), Event()

    def slow(actions):
        assert actions == PLAN
        ready.set()
        assert release.wait(8)
        raise RuntimeError("private driver error")

    runtime.replay = slow
    data = {"actions": PLAN}
    with client(tmp_path, runtime) as http, ThreadPoolExecutor(max_workers=1) as pool:
        submitted = pool.submit(http.post, REPLAY, json=data)
        try:
            assert ready.wait(5)
            for path, payload in ((REPLAY, data), (PLAY, RESET), (RUN, {})):
                assert http.post(path, json=payload).status_code == 409
        finally:
            release.set()
        result = submitted.result()
        assert result.status_code == 503 and "private" not in result.text
        assert http.get(PLAY).json()["state"] == {"player_id": "original"}
        runtime.replay = lambda actions: {"actions": actions}
        assert http.post(REPLAY, json=data).json() == data


@pytest.fixture(scope="module")
def game():
    dsn = os.environ.get("GAMETRACE_TEST_MYSQL_DSN")
    if not dsn:
        pytest.skip("Use the isolated MySQL lab test command")
    with Sandbox(dsn) as target:
        yield target


@pytest.mark.parametrize(
    ("actions", "first"),
    [
        (PLAN, 2),
        (["rollback", "retry"], None),
        (["claim", "next_day", "claim"], None),
        (["timeout", "retry"], 2),
        (["race", "retry", "next_day", "wrong_amount", "retry"], 1),
        (["claim", "next_day", "wrong_amount", "next_day", "rollback", "retry"], 3),
        (["claim"] * 20, 2),
    ],
)
def test_mysql_replay(game, actions, first):
    result = replay(game, actions)
    assert result["first_difference"] == first
    assert result["status"] == ("VERIFIED" if first else "NO_FAILURE"), result["reason"]
    assert result["bad"]["player_id"] != result["fixed"]["player_id"]
    assert result["fixed"]["verdict"] == "PASSED"


def test_mysql_missing_evidence_cannot_verify_fix(game):
    actions = ["timeout", "retry", "next_day", "race"]
    result = replay(game, actions)
    assert result["status"] == "VERIFIED"
    for build in ("bad", "fixed"):
        for alter in (
            lambda c: c["events"].pop(),
            lambda c: c["actions"].pop(),
            lambda c: c["requests"][1].update(request_id="changed"),
            lambda c: c["requests"][0].update(fault="none"),
            lambda c: c["events"][-1]["attributes"].update(prior_seen=True),
            lambda c: c["snapshots"][0].update(balance=1000),
            lambda c: c["snapshots"][0].pop("balance"),
            lambda c: c["snapshots"][0].pop("player_exists"),
            lambda c: c["snapshots"][0].update(verdict="FAILED"),
            lambda c: c.update(balance=1250),
            lambda c: c["snapshots"].pop(),
        ):
            pair = deepcopy(result)
            alter(pair[build])
            assert compare_replay(actions, pair["bad"], pair["fixed"])["status"] == "INCONCLUSIVE"
    result["fixed"]["verdict"] = "FAILED"
    assert compare_replay(actions, result["bad"], result["fixed"])["status"] == "FAILED"
