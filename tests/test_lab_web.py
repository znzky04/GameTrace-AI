import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from gametrace import lab_web

ORIGIN = "http://127.0.0.1:8021"
LAB = "/api/v1/lab"
RUN = LAB + "/run"


def browser(workspace, runner=None, ip="127.0.0.1"):
    package = Path(lab_web.__file__).parent
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=package / "static"), name="static")
    templates = Jinja2Templates(directory=package / "templates")
    lab_web.attach_lab(app, templates, workspace, runner)
    return TestClient(app, base_url=ORIGIN, client=(ip, 45555), headers={"Origin": ORIGIN})


def sample():
    return {"id": uuid4().hex, "source": "独立测试样例", "cases": []}


def test_lab_page_read_only_by_default(tmp_path):
    workspace = tmp_path / "no-write"
    with browser(workspace) as client:
        page = client.get("/lab")
        assert page.status_code == 200
        assert "奖励回归测试台" in page.text and "lab.js" in page.text
        assert client.get(LAB).json() == {
            "enabled": False,
            "running": False,
            "reports": [],
            "error": None,
        }
        assert client.post(RUN, json={}).status_code == 403
        assert not workspace.exists()


def test_lab_immutable_history_and_safe_download(tmp_path, monkeypatch):
    report = sample()
    path = lab_web.save_report(tmp_path, report)
    with pytest.raises(FileExistsError):
        lab_web.save_report(tmp_path, {**report, "source": "changed"})
    assert json.loads(path.read_bytes()) == report
    assert not list(tmp_path.glob("*.tmp"))
    with pytest.raises(ValueError):
        lab_web.save_report(tmp_path, {"id": "../outside"})
    (tmp_path / "other.json").write_text("{}", encoding="utf-8")
    (tmp_path / f"{uuid4().hex}.json").write_text("not JSON", encoding="utf-8")
    mismatched = uuid4().hex
    (tmp_path / f"{mismatched}.json").write_bytes(path.read_bytes())
    with browser(tmp_path) as client:
        assert client.get(LAB).json()["reports"] == [report]
        url = LAB + "/reports/"
        assert client.get(url + mismatched).status_code == 404
        assert client.get(url + "other").status_code == 404
        response = client.get(url + report["id"])
        assert "attachment" in response.headers["content-disposition"]
        assert response.json() == report
    monkeypatch.setattr(lab_web, "MAX_HISTORY_BYTES", path.stat().st_size)
    with pytest.raises(ValueError, match="archive full"):
        lab_web.save_report(tmp_path, sample())
    monkeypatch.setattr(lab_web, "MAX_REPORT_BYTES", 1)
    with pytest.raises(ValueError, match="single-file"):
        lab_web.save_report(tmp_path, sample())


def test_lab_recent_limit_and_order(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(lab_web, "HISTORY_LIMIT", 2)
    rows = [sample() for _ in range(3)]
    for index, row in enumerate(rows):
        path = lab_web.save_report(tmp_path, row)
        t = 1700000000 + index
        os.utime(path, (t, t))
    with browser(tmp_path) as client:
        assert client.get(LAB).json()["reports"] == rows[:0:-1]


def test_lab_enforces_local_origin_and_empty_input(tmp_path):
    with browser(tmp_path, sample) as client:
        for headers in (
            {"Origin": "https://outside.invalid"},
            {"Host": "outside.invalid", "Origin": "http://outside.invalid"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert client.post(RUN, json={}, headers=headers).status_code == 403
        client.headers.pop("Origin")
        assert client.post(RUN, json={}).status_code == 403
        client.headers["Origin"] = ORIGIN
        assert client.post(RUN, data={"test": "any"}).status_code == 415
        assert client.post(RUN, json={"bad": "input"}).status_code == 422
        assert client.post(RUN, json=["x" * 200]).status_code == 413
        assert not list(tmp_path.iterdir())
    report = sample()
    lab_web.save_report(tmp_path, report)
    with browser(tmp_path, sample, ip="192.0.2.1") as remote:
        state = remote.get(LAB).json()
        assert not state["enabled"] and not state["reports"]
        assert remote.post(RUN, json={}).status_code == 403
        assert remote.get(LAB + "/reports/" + report["id"]).status_code == 404


def test_lab_run_conflict_and_recovery(tmp_path):
    entered, release = Event(), Event()
    report = sample()

    def runner():
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            raise RuntimeError("private driver detail")
        return report

    with browser(tmp_path, runner) as client, ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, RUN, json={})
        try:
            assert entered.wait(5)
            assert client.get(LAB).json()["running"]
            assert client.post(RUN, json={}).status_code == 409
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 202
        failed = client.get(LAB).json()
        assert failed["error"] == "execution_failed"
        assert not failed["running"] and failed["reports"] == []
        assert client.post(RUN, json={}).status_code == 202
        assert client.get(LAB).json() == {
            "enabled": True,
            "running": False,
            "reports": [report],
            "error": None,
        }
