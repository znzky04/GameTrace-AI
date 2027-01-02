"""Drive the manual reward sandbox on the same local server as the lab browser test."""

import json
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import Page, expect


def visit_sandbox(page: Page, output: Path) -> None:
    """Exercise real POSTs, compare rendered evidence with SQL snapshots, and save downloads."""
    if any(output.iterdir()):
        raise ValueError("Use an empty sandbox evidence directory")
    api = urljoin(page.url, "/api/v1/lab/sandbox")
    ui = page.locator
    with page.expect_response(api) as initial:
        page.goto(urljoin(page.url, "/lab/sandbox"))
    assert initial.value.ok and initial.value.json()["enabled"]
    expect(ui("#reset")).to_be_enabled()
    players = set()
    state = initial.value.json()["state"]
    if state:
        players.add(state["player_id"])

    def button(action):
        return ui(f'button[data-action="{action}"]')

    def step(action, balance, expected=1100, verdict="PASSED", *, build=None):
        nonlocal state
        if build:
            ui("#build").select_option(build)
            payload = dict(action="reset", build=build)
            control = ui("#reset")
            actions = []
        else:
            payload = dict(action=action, player_id=state["player_id"])
            control = button(action)
            actions = [*state["actions"], action]
        with page.expect_response(api, timeout=150_000) as response:
            control.click()
        result = response.value
        assert result.request.method == "POST" and result.request.post_data_json == payload
        assert result.status == 200, (action, result.status)
        state = result.json()
        if build:
            assert state["build"] == build and state["player_id"] not in players
            players.add(state["player_id"])
            assert not any(state[k] for k in ("requests", "events", "ledger", "claims"))
            expect(button("retry")).to_be_disabled()
        else:
            assert state["player_id"] == payload["player_id"]
            assert state["snapshots"][-1]["ledger"] == state["ledger"]
            assert state["snapshots"][-1]["balance"] == balance
        assert state["actions"] == actions and len(state["snapshots"]) == len(actions)
        assert state["balance"] == balance and state["expected_balance"] == expected
        assert state["verdict"] == verdict, (action, state["reason"])
        assert sum(r["amount"] for r in state["ledger"]) == balance - 1000
        expect(ui("#refresh")).to_be_enabled()
        expect(ui("#error")).to_be_hidden()
        expect(ui("#player")).to_have_text(state["player_id"])
        expect(ui("#day")).to_have_text(state["day"])
        expect(ui("#balance")).to_have_text(str(balance))
        expect(ui("#expected")).to_have_text(str(expected))
        expect(ui("#difference")).to_have_text(
            f"{balance - expected:+}" if balance != expected else "0"
        )
        expect(ui("#verdict")).to_have_attribute("data-result", verdict)
        for key in ("actions", "ledger", "requests", "events"):
            expect(ui(f"#{key} tbody tr")).to_have_count(len(state[key]))

    def reset(build):
        step("reset", 1000, 1000, "INCONCLUSIVE", build=build)

    def save(name):
        with page.expect_download() as download:
            ui("#export").click()
        path = output / f"{name}.json"
        download.value.save_as(path)
        assert json.loads(path.read_bytes()) == state
        page.evaluate("window.scrollTo(0, 0)")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), name
        page.screenshot(path=output / f"{name}.png", full_page=True)

    for build, width, height in (("bad", 1440, 960), ("fixed", 390, 844)):
        page.set_viewport_size(dict(width=width, height=height))
        bad = build == "bad"
        balance, verdict = (1200, "FAILED") if bad else (1100, "PASSED")
        reset(build)
        step("claim", 1100)
        expect(button("race")).to_be_disabled()
        step("retry", balance, verdict=verdict)
        first, retry = state["requests"]
        assert first["request_id"] == retry["request_id"]
        assert retry["body"]["status"] == ("granted" if bad else "already_granted")
        assert len({e["entry_id"] for e in state["ledger"]}) == (2 if bad else 1)
        with page.expect_response(api) as refresh:
            ui("#refresh").click()
        assert refresh.value.request.method == "GET" and refresh.value.json()["state"] == state
        expect(ui("#balance")).to_have_text(str(balance))
        save(f"{width}-{build}-retry")
        if not bad:
            # Load a tampered copy. The server sees only the displayed actions.
            ui("#source").set_input_files(
                {
                    "name": "old.json",
                    "mimeType": "application/json",
                    "buffer": json.dumps({**state, "balance": 9999, "verdict": "FAILED"}).encode(),
                }
            )
            expect(ui("#sequence")).to_contain_text("已载入")
        with page.expect_response(api + "/replay", timeout=150_000) as replayed:
            ui("#replay").click()
        result = replayed.value
        assert result.status == 200 and result.request.post_data_json == {
            "actions": ["claim", "retry"]
        }
        pair = result.json()
        assert pair["first_difference"] == 2 and pair["status"] == "VERIFIED", pair["reason"]
        assert pair["bad"]["balance"] == 1200 and pair["fixed"]["balance"] == 1100
        for new in (pair["bad"], pair["fixed"]):
            assert new["player_id"] not in players
            players.add(new["player_id"])
            assert new["requests"][0]["request_id"] == new["requests"][1]["request_id"]
        assert page.request.get(api).json()["state"] == state
        expect(ui("#comparison")).to_contain_text("第 2 步")
        expect(ui("#diff .first-difference")).to_contain_text("+100")
        expect(ui("#player")).to_have_text(state["player_id"])
        with page.expect_download() as download:
            ui("#save-pair").click()
        path = output / f"{width}-replay.json"
        download.value.save_as(path)
        assert json.loads(path.read_bytes()) == pair
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        ui(".replay").screenshot(path=output / f"{width}-replay.png")
        if not bad:
            ui("#use-current").click()
            expect(ui("#replay-result")).to_be_hidden()
            ui("#source").set_input_files(
                {
                    "name": "invalid.json",
                    "mimeType": "application/json",
                    "buffer": b'{"actions":["retry"]}',
                }
            )
            expect(ui("#sequence")).to_contain_text("已载入")
            with page.expect_response(api + "/replay") as rejected:
                ui("#replay").click()
            assert rejected.value.status == 422
            expect(ui("#error")).to_contain_text("动作顺序不可执行")
            ui("#use-current").click()
            expect(ui("#error")).to_be_hidden()
        with page.expect_download() as log:
            ui("#export-log").click()
        events_path = output / f"{build}-retry.jsonl"
        log.value.save_as(events_path)
        events = [json.loads(line) for line in events_path.read_bytes().splitlines()]
        assert events == state["events"]
        ui('#sandbox a[href="/"]').click()
        page.get_by_label("Release version").fill(build)
        page.get_by_label("JSONL event log").set_input_files(events_path)
        page.get_by_role("button", name="Ingest events").click()
        page.wait_for_url("**/runs/**")
        with page.expect_navigation(wait_until="networkidle"):
            page.get_by_role("button", name="Rules only").click()
        expect(page.get_by_text("completed", exact=True)).to_be_visible()
        expect(ui("article.finding")).to_have_count(int(bad))
        if bad:
            for entry in state["ledger"]:
                expect(ui("article.finding")).to_contain_text(entry["entry_id"])
        page.screenshot(path=output / f"{build}-log.png", full_page=True)
        page.goto(urljoin(page.url, "/lab/sandbox"))
        expect(ui("#player")).to_have_text(state["player_id"])
        expect(ui("#balance")).to_have_text(str(balance))

        previous = state
        step("next_day", balance, verdict=verdict)
        expect(button("retry")).to_be_disabled()
        assert state["day"] == "2026-12-23" and state["requests"] == previous["requests"]
        step("claim", balance + 100, 1200, verdict)
        assert state["ledger"][-1]["game_day"] == state["day"]

        reset(build)
        step("timeout", 1100)
        assert state["requests"][0]["status"] == "READ_TIMEOUT"
        expect(ui("#requests")).to_contain_text("READ_TIMEOUT")
        snapshot = state["snapshots"][0]
        assert len(snapshot["ledger"]) == 1 and snapshot["balance"] == 1100
        step("retry", balance, verdict=verdict)
        assert state["snapshots"][0] == snapshot
        assert state["requests"][0]["request_id"] == state["requests"][1]["request_id"]
        save(f"{width}-{build}-timeout")

        reset(build)
        step("race", balance, verdict=verdict)
        left, right = [e["attributes"] for e in state["events"]]
        assert left["connection_id"] != right["connection_id"]
        assert left["prior_seen"] is right["prior_seen"] is False
        assert sorted([left["decision"], right["decision"]]) == [
            "posted",
            "posted" if bad else "unique_conflict",
        ]
        expect(ui("#events")).to_contain_text("prior_seen=false")
        save(f"{width}-{build}-race")

        reset(build)
        step("wrong_amount", 1150 if bad else 1100, verdict=verdict)
        assert [e["amount"] for e in state["ledger"]] == [150 if bad else 100]
        save(f"{width}-{build}-amount")

    reset("normal")
    step("rollback", 1000, 1000)
    assert state["requests"][0]["status"] == "503" and not state["claims"] and not state["ledger"]
    assert state["events"][0]["attributes"]["balance_before_rollback"] == 1100
    expect(ui("#events")).to_contain_text("回滚前余额 1100")
    save("390-normal-rollback")
    step("retry", 1100)
    ui("#back").click()
    page.wait_for_url("**/lab")
    print("Manual sandbox: 3 builds, 7 actions, paired replay, JSON and JSONL round trips passed.")
