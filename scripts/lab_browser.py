"""Exercise the local reward lab using real browser interactions and persisted reports."""

import argparse
import json
import os
import socket
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import uvicorn
from playwright.sync_api import expect, sync_playwright
from sandbox_browser import visit_sandbox

from gametrace.lab import lab_app
from gametrace.lab_runtime import LabRuntime
from gametrace.reward_acceptance import verify_report


@contextmanager
def serve(workspace, binary, reports):
    runtime = LabRuntime(workspace, binary) if binary else None
    app = lab_app(reports or workspace / "reports", runtime=runtime)
    server = uvicorn.Server(
        uvicorn.Config(app, proxy_headers=False, ws="none", log_level="warning")
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Test UI server failed to start")
                time.sleep(0.05)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(150)
            if thread.is_alive():
                raise RuntimeError("Test UI server failed to stop")


def visit(page, output, binary):
    page.goto("/")
    with page.expect_response("**/api/v1/lab") as initial:
        page.locator('a[href="/lab"]').click()
    data = initial.value.json()
    assert data["enabled"] == bool(binary)
    if data["reports"]:
        expect(page.locator("#history")).to_have_value(data["reports"][0]["id"])
    else:
        expect(page.locator("#history option")).to_have_text("暂无记录")
    page.wait_for_url("**/lab")
    expect(page.locator("#run-state")).not_to_contain_text("正在读取")
    history = page.locator("#history")
    previous = history.input_value()
    if binary:
        with page.expect_response("**/api/v1/lab/run") as started:
            page.locator("#run-suite").click()
        assert started.value.status == 202
        expect(page.locator("#run-suite")).to_be_disabled()
        concurrent = page.evaluate("""async () => (await fetch('/api/v1/lab/run',
            {method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})).status""")
        assert concurrent == 409
        expect(page.locator("#run-suite")).to_be_enabled(timeout=180_000)
        expect(page.locator("#lab-error")).to_be_hidden()
        assert history.input_value() != previous
    else:
        expect(page.locator("#run-suite")).to_be_disabled()
    selected = history.input_value()
    assert selected
    if previous and binary:
        history.select_option(previous)
        expect(page.locator("#export")).to_have_attribute("href", "/api/v1/lab/reports/" + previous)
        history.select_option(selected)
    with page.expect_download() as export:
        page.locator("#export").click()
    dest = output / "download.json"
    export.value.save_as(dest)
    report = json.loads(dest.read_bytes())
    assert report["id"] == selected, (report["id"], selected)
    issues = verify_report(report, functional=not report["performance"])
    assert not issues, issues
    print("Verified full downloaded report", selected, flush=True)
    view = page.locator("#lab-view")

    def snap(name):
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=output / f"{width}-{name}.png", full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), name
        expect(view).not_to_contain_text("无法显示")

    for width, height in ((1440, 960), (390, 844)):
        page.set_viewport_size(dict(width=width, height=height))
        page.locator('a[href="#overview"]').click()
        expect(view.locator(".case-link")).to_have_count(45)
        snap("overview")
        view.locator('a[aria-label*="故障版 GT008"]').click()
        expect(view).to_contain_text("READ_TIMEOUT")
        expect(view).to_contain_text("重试前已提交流水")
        snap("timeout")
        for case_id, build, text in [
            ("GT007", "fixed", "回滚前后"),
            ("GT009", "fixed", "unique_conflict"),
            ("GT015", "bad", "SQL 查重未命中"),
            ("GT012", "fixed", "通过" if report.get("plan_mode") == "complete" else "未覆盖"),
        ]:
            index = next(
                i
                for i, c in enumerate(report["cases"])
                if c["id"] == case_id and c["build"] == build
            )
            view.locator("select").select_option(str(index))
            expect(view).to_contain_text(text)
            if case_id == "GT009":
                snap("race")
        for key, term in [
            ("plan", "实际步骤"),
            ("performance", "19,900" if report["performance"] else "未收录压测"),
            ("compare", "同条件复验通过"),
        ]:
            page.locator(f'a[href="#{key}"]').click()
            expect(view).to_contain_text(term)
            snap(key)
            if key == "performance" and report["performance"]:
                tables = view.locator(".wallet-check tbody tr")
                expect(tables).to_have_count(1)
                expect(tables.locator("td").nth(4)).to_have_text("200")
                expect(tables.locator("td").nth(6)).to_have_text("+19,900")
                view.locator("#burst").select_option(label="修复版 · 同一权益 · 100 用户")
                expect(tables.locator("td").nth(4)).to_have_text("1")
                expect(tables.locator("td").nth(6)).to_have_text("0")
                view.locator("#burst").select_option(label="修复版 · 独立权益 · 100 用户")
                expect(tables).to_have_count(100)
    print("Desktop + mobile viewport, all views, evidence, export and history passed.")

    expect(page.locator("#checked")).to_have_text("报告核验通过")
    if binary:
        expect(page.locator("#candidate")).to_contain_text("HOLD")
        expect(page.locator("#candidate")).to_contain_text("GT011、GT012、GT013")
        assert report["candidate"]["verified_fixes"] == 6
        page.locator("#manual").click()
        page.wait_for_url("**/lab/sandbox")
        sandbox_dir = output / "sandbox"
        sandbox_dir.mkdir()
        visit_sandbox(page, sandbox_dir)
        expect(page.locator("#run-suite")).to_be_enabled()
        page.locator("#mode").select_option("complete")
        page.locator("#load").uncheck()
        for load in (False, True):
            page.locator("#load").set_checked(load)
            with page.expect_response("**/api/v1/lab/run") as started:
                page.locator("#run-suite").click()
            assert started.value.status == 202
            assert started.value.request.post_data_json == {
                "plan_mode": "complete",
                "load_enabled": load,
            }
            expect(page.locator("#run-suite")).to_be_enabled(timeout=180_000)
            expect(page.locator("#lab-error")).to_be_hidden()
            expect(page.locator("#candidate")).to_contain_text("PASS")
            expect(page.locator("#candidate")).to_contain_text("验证修复 8 项")
            with page.expect_download() as exported:
                page.locator("#export").click()
            dest = output / ("complete.json" if load else "functional.json")
            exported.value.save_as(dest)
            report = json.loads(dest.read_bytes())
            assert not verify_report(report, functional=not load)
            assert report["candidate"]["passed"] == 15
            assert report["load_enabled"] is load
            assert report["plan_mode"] == "complete"
        print("Complete retests passed with and without load.", flush=True)
    check = page.locator("#check-result")
    page.locator("#verify-file").set_input_files(dest)
    expect(check).to_contain_text("核验通过")
    altered = json.loads(dest.read_bytes())
    case = next(c for c in altered["cases"] if c["id"] == "GT001" and c["build"] == "fixed")
    case["balance"] += 1
    page.locator("#verify-file").set_input_files(
        {
            "name": "altered.json",
            "mimeType": "application/json",
            "buffer": json.dumps(altered, ensure_ascii=False).encode(),
        }
    )
    expect(check).to_contain_text("核验失败")
    expect(check).to_contain_text("GT001")
    assert json.loads(dest.read_bytes()) == report
    with page.expect_download() as exported:
        page.locator("#offline").click()
    html = output / "GameTrace.html"
    exported.value.save_as(html)
    print("Saved JSON passed, altered wallet rejected, HTML downloaded.", flush=True)
    external = []
    page.on("request", lambda r: external.append(r.url) if r.url.startswith("http") else None)
    page.context.set_offline(True)
    page.goto(html.resolve().as_uri())
    expect(page.locator("#run-suite")).to_be_hidden()
    expect(page.locator("#manual")).to_have_count(0)
    for width in (1440, 390):
        page.set_viewport_size(dict(width=width, height=940))
        for key, term in [
            ("overview", "GT015"),
            ("plan", "实际步骤"),
            ("evidence/22", "重试前已提交流水"),
            ("performance", "19,900" if report["performance"] else "未收录压测"),
            ("compare", "同条件复验通过"),
        ]:
            page.evaluate("key => location.hash=key", key)
            expect(view).to_contain_text(term)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if key == "overview":
                page.screenshot(path=output / f"offline-{width}.png", full_page=True)
    with page.expect_download() as offline:
        page.locator("#export").click()
    assert json.loads(offline.value.path().read_bytes()) == report
    assert not external, external
    print("Offline HTML passed 5 views, 2 sizes, zero HTTP requests and lossless download.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reports", type=Path, help="Separate JSON archive directory")
    parser.add_argument("--mysqld", type=Path, help="Start a new real run through the UI")
    parser.add_argument("--channel", choices=["chrome", "msedge", "chromium"], default="msedge")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with (
        tempfile.TemporaryDirectory(dir=output) as temp,
        serve(args.workspace.resolve(), args.mysqld, args.reports) as url,
    ):
        os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel=args.channel)
            try:
                print(args.channel, browser.version)
                page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 960})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                visit(page, output, args.mysqld)
                assert not errors, errors
            finally:
                browser.close()


if __name__ == "__main__":
    main()
