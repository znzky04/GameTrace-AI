"""Verify the reward-replay workflow in Chromium using an isolated, offline local server."""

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
from playwright.sync_api import Page, expect, sync_playwright

from gametrace.api import create_app
from gametrace.config import Settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "reward_replay"


@contextmanager
def offline_server():
    settings = Settings(
        _env_file=None,
        database_url="sqlite://",
        llm_api_key=None,
        llm_base_url=None,
        llm_model=None,
        llm_budget_cny=0,
    )
    server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("The isolated server failed to start.")
                time.sleep(0.05)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("The isolated server failed to shut down.")


def upload(page: Page, release: str, build: str) -> str:
    page.goto("/", wait_until="networkidle")
    page.get_by_label("Release version").fill(release)
    page.get_by_label("Run note").fill(f"{build} reward replay")
    page.get_by_label("JSONL event log").set_input_files(EXAMPLES / f"{build}.jsonl")
    page.get_by_role("button", name="Ingest events").click()
    page.wait_for_url("**/runs/**")
    return page.url.rsplit("/", 1)[-1]


def analyze(page: Page, *, rules_only: bool = True) -> None:
    label = "Rules only" if rules_only else "Analyze with available systems"
    with page.expect_navigation(wait_until="networkidle"):
        page.get_by_role("button", name=label).click()


def compare(page: Page, before: str, after: str, expected: str) -> None:
    page.goto("/comparisons")
    page.get_by_label("Baseline release").select_option(before)
    page.get_by_label("Candidate release").select_option(after)
    page.get_by_role("button", name="Compare fingerprints").click()
    page.wait_for_url("**/comparisons?**")
    expect(page.get_by_role("status")).to_contain_text("INCONCLUSIVE")
    expect(page.locator(".comparison-resolved")).to_have_count(0)
    for group in ("baseline", "both", "new"):
        expect(page.locator(f".comparison-{group} .comparison-card")).to_have_count(
            1 if group == expected else 0
        )


def verify(page: Page, output: Path) -> None:
    normal = upload(page, "1.0.0", "normal")
    analyze(page)
    expect(page.get_by_text("completed", exact=True)).to_be_visible()
    expect(page.locator("article.finding")).to_have_count(0)

    bad = upload(page, "1.1.0", "bad")
    comparison = page.goto(f"/comparisons?baseline_run_id={normal}&candidate_run_id={bad}")
    assert comparison is not None and comparison.status == 409
    error = page.get_by_role("alert")
    expect(error).to_contain_text("candidate run is validated")
    expect(page.locator(".comparison-board")).to_have_count(0)
    page.screenshot(path=output / "incomplete-comparison.png", full_page=True)
    error.get_by_role("link", name="Open run").click()
    analyze(page)
    finding = page.locator("article.finding")
    expect(finding).to_have_count(1)
    finding_anchor = finding.get_attribute("id")
    expect(finding.get_by_text("Rule template", exact=True)).to_be_visible()
    expect(
        finding.get_by_text("underlying cause requires further evidence", exact=False)
    ).to_be_visible()
    postings = [f"claim day-1 · entry entry-{i} · amount 100" for i in (1, 2)]
    expect(finding.locator(".timeline-event code")).to_have_text(
        ["request-first", postings[0], "request-retry", postings[1]]
    )
    with page.expect_navigation(wait_until="networkidle"):
        finding.get_by_role("button", name="Accept", exact=True).click()
    analyze(page, rules_only=False)
    expect(page.get_by_text("degraded", exact=True)).to_be_visible()
    expect(finding).to_have_attribute("id", finding_anchor)
    expect(finding.get_by_text("accepted", exact=True)).to_be_visible()
    expect(finding.get_by_text("Rule template", exact=True)).to_be_visible()
    page.screenshot(path=output / "evidence-and-review.png", full_page=True)

    for extension in ("md", "json"):
        with page.expect_download() as download:
            page.get_by_role("link", name=f"Export .{extension}").click()
        download.value.save_as(output / f"candidate-report.{extension}")
    report = json.loads((output / "candidate-report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "INCONCLUSIVE" and "committed ledger" in report["reason"]
    (entry,) = report["findings"]
    assert finding_anchor == f"finding-{entry['id']}"
    assert entry["review_status"] == "accepted" and entry["diagnosis"] is None
    evidence = ["evt-request-first", "evt-request-retry"]
    assert [ref["event_id"] for ref in entry["evidence"]] == evidence
    for ref, posting in zip(entry["evidence"], postings, strict=True):
        assert posting in ref["summary"]
    assert report["rule_templates"][entry["id"]]["evidence_ids"] == evidence
    markdown = (output / "candidate-report.md").read_text(encoding="utf-8")
    assert all(
        token in markdown
        for token in [
            *evidence,
            *postings,
            entry["fingerprint"],
            "### Rule template",
            "INCONCLUSIVE",
        ]
    )

    fixed = upload(page, "1.1.1", "fixed")
    analyze(page)
    expect(page.locator("article.finding")).to_have_count(0)
    compare(page, normal, bad, "new")
    page.screenshot(path=output / "new-incident.png", full_page=True)
    compare(page, bad, fixed, "baseline")
    page.screenshot(path=output / "baseline-only.png", full_page=True)
    link = page.locator(".comparison-baseline .comparison-card")
    expect(link).to_have_attribute("href", f"/runs/{bad}#{finding_anchor}")
    link.click()
    expect(page.locator(f"#{finding_anchor}")).to_be_visible()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts" / "browser-smoke")
    parser.add_argument(
        "--channel",
        choices=["chromium", "msedge", "chrome"],
        help="Use an installed Chromium channel instead of Playwright's bundled shell.",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("Choose an empty --output directory to preserve previous evidence.")
    with tempfile.TemporaryDirectory(dir=output) as scratch, offline_server() as url:
        os.environ.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel=args.channel)
            try:
                page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 1000})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                verify(page, output)
                assert not errors, errors
                print(
                    f"Chromium {browser.version}: three releases, 409, review, template, "
                    "evidence, Markdown/JSON downloads and both comparisons passed."
                )
            finally:
                browser.close()


if __name__ == "__main__":
    main()
