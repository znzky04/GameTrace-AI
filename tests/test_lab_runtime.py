"""Browser boundaries and resource ownership, independent of a local MySQL installation."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from gametrace import lab_runtime, reward_sandbox
from gametrace.lab import lab_app
from gametrace.lab_runtime import LabRuntime
from gametrace.lab_web import read_report, save_report
from tests import test_reward_runner

_matrix = test_reward_runner.matrix

ORIGIN = "http://127.0.0.1:9123"
LAB = "/api/v1/lab"
PLAY = LAB + "/sandbox"
RUN = LAB + "/run"
VERIFY = LAB + "/verify"
RESET = {"action": "reset", "build": "bad"}


def client(path, runtime=None, ip="127.0.0.1"):
    return TestClient(
        lab_app(path, runtime=runtime),
        base_url=ORIGIN,
        client=(ip, 5000),
        headers={"Origin": ORIGIN},
    )


@pytest.fixture
def game(tmp_path, monkeypatch):
    opened = []

    @contextmanager
    def database(binary, workspace):
        opened.append("started")
        try:
            yield "isolated"
        finally:
            opened.append("stopped")

    @contextmanager
    def sandbox(dsn):
        assert dsn == "isolated"
        target = Mock()
        target.reset.side_effect = lambda build: dict(
            build=build, player_id=uuid4().hex, available_actions=["claim"]
        )
        target.act.return_value = dict(player_id="updated", available_actions=[])
        try:
            yield target
        finally:
            opened.append("disposed")

    monkeypatch.setattr(lab_runtime, "ephemeral_mysql", database)
    monkeypatch.setattr(reward_sandbox, "Sandbox", sandbox)
    runtime = LabRuntime(tmp_path, tmp_path / "mysqld")
    runtime.run = Mock(side_effect=lambda **options: {"id": uuid4().hex, **options})
    return runtime, opened


def test_disabled_or_nonlocal_clients_cannot_play_or_inspect(tmp_path, game):
    runtime, opened = game
    for instance, host in ((None, "127.0.0.1"), (runtime, "192.0.2.1")):
        with client(tmp_path, instance, host) as http:
            assert 'id="manual"' not in http.get("/lab").text
            assert http.get(PLAY).json() == dict(enabled=False, state=None, running=False)
            assert http.post(PLAY, json=RESET).status_code == 403
            assert http.post(RUN, json={}).status_code == 403
            if instance:
                assert http.post(VERIFY, json={}).status_code == 403
    assert not opened


def test_lifecycle_stale_player_and_available_actions(tmp_path, game):
    runtime, opened = game
    with client(tmp_path, runtime) as http:
        assert 'id="manual"' in http.get("/lab").text
        assert "手动领奖" in http.get("/lab/sandbox").text
        assert http.get(PLAY).json()["state"] is None
        assert http.post(PLAY, json={"action": "reset", "build": "other"}).status_code == 422
        assert http.post(PLAY, json={**RESET, "extra": True}).status_code == 422
        assert not opened
        first = http.post(PLAY, json=RESET).json()
        assert http.get(PLAY).json()["state"] == first
        second = http.post(PLAY, json=RESET).json()
        assert opened == ["started"]
        assert (
            http.post(PLAY, json=dict(action="claim", player_id=first["player_id"])).status_code
            == 409
        )
        data = {"player_id": second["player_id"]}
        assert http.post(PLAY, json={**data, "action": "retry"}).status_code == 422
        assert http.post(PLAY, json={**data, "action": "claim"}).json()["player_id"] == "updated"
    assert opened == ["started", "disposed", "stopped"]
    assert runtime.snapshot is None


def test_rollover_and_error_recovery(tmp_path, game, monkeypatch):
    runtime, opened = game
    with client(tmp_path, runtime) as http:
        for _ in range(51):
            runtime.reset("normal")
        assert opened == ["started", "disposed", "stopped", "started"]
        monkeypatch.setattr(runtime, "act", Mock(side_effect=RuntimeError("private driver data")))
        failed = http.post(PLAY, json=dict(action="claim", player_id=runtime.snapshot["player_id"]))
        assert failed.status_code == 503 and "private" not in failed.text
        assert http.get(PLAY).json() == dict(enabled=True, running=False, state=None)
        assert http.post(PLAY, json=RESET).status_code == 200
    assert opened == ["started", "disposed", "stopped"] * 3


@pytest.mark.parametrize("endpoint", [RUN, PLAY, VERIFY])
def test_local_post_contract(tmp_path, game, endpoint):
    runtime, opened = game
    with client(tmp_path, runtime) as http:
        for header in ({"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
            assert http.post(endpoint, json={}, headers=header).status_code == 403
        assert http.post(endpoint, content=b"{}").status_code == 415
        for body in (b"[]", b"{", b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}'):
            response = http.post(
                endpoint, content=body, headers={"Content-Type": "application/json"}
            )
            assert response.status_code == 422
        limit = {RUN: 128, PLAY: 256, VERIFY: 4 * 1024**2}[endpoint]
        assert http.post(endpoint, json={"x": "x" * limit}).status_code == 413
    assert not opened


def test_single_writer_sandbox_and_suite(tmp_path, game):
    runtime, _ = game
    ready, release = Event(), Event()

    def slow(build):
        ready.set()
        assert release.wait(8)
        return {"build": build}

    runtime.reset = slow
    with client(tmp_path, runtime) as http, ThreadPoolExecutor(max_workers=1) as pool:
        call = pool.submit(http.post, PLAY, json=RESET)
        try:
            assert ready.wait(5)
            assert http.get(PLAY).json()["running"]
            assert http.post(PLAY, json=RESET).status_code == 409
            assert http.post(RUN, json={}).status_code == 409
        finally:
            release.set()
        assert call.result().status_code == 200
        assert http.post(RUN, json={}).status_code == 202
        runtime.run.assert_called_once_with(complete=False, load_enabled=True)
        assert http.get(LAB + "?status_only=true").json()["reports"] == []
        assert len(http.get(LAB).json()["reports"]) == 1


def test_run_options_and_functional_limit(tmp_path, game):
    runtime, _ = game
    runtime.functional = runtime.complete = True
    with client(tmp_path, runtime) as http:
        for bad in (
            {"load_enabled": True},
            {"load_enabled": 0},
            {"plan_mode": "extra"},
            {"plan_mode": []},
            {"other": False},
        ):
            assert http.post(RUN, json=bad).status_code == 422
        assert http.post(RUN, json={}).status_code == 202
        runtime.run.assert_called_once_with(complete=True, load_enabled=False)
        assert http.post(RUN, json={"plan_mode": "controls"}).status_code == 202
        runtime.run.assert_called_with(complete=False, load_enabled=False)


@pytest.mark.parametrize("bad", [b'{"x":2,"x":3}', b'{"x":Infinity}', b"null", b"["])
def test_report_file_and_history_reject_ambiguous_json(tmp_path, bad):
    path = tmp_path / (uuid4().hex + ".json")
    path.write_bytes(bad)
    with pytest.raises(ValueError):
        read_report(path)
    with client(tmp_path) as http:
        assert not http.get(LAB).json()["reports"]


def test_replay_download_and_rejection(tmp_path, _matrix):
    report = json.loads(json.dumps(_matrix))
    path = save_report(tmp_path, report)
    raw = path.read_bytes()
    link = LAB + "/reports/" + report["id"]
    with client(tmp_path) as http:
        assert http.post(VERIFY, json=report).json() == {"valid": True, "cases": []}
        assert http.get(link + "?verify=true").json()["valid"]
        html = http.get(link + "?html=true")
        assert html.status_code == 200 and "lab-archive" in html.text
        assert "attachment" in html.headers["content-disposition"]
        assert 'id="manual"' not in html.text and 'id="open-file"' not in html.text
        report["cases"][0]["balance"] += 1
        check = http.post(VERIFY, json=report)
        assert check.json() == {"valid": False, "cases": ["GT001"]}
        assert path.read_bytes() == raw
        path.write_text(json.dumps(report), encoding="utf8")
        assert http.get(link + "?html=true").status_code == 422
        assert http.get(link).json() == report
