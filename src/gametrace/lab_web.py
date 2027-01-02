"""Local reward-lab UI, bounded history and one execution per application process."""

import json
import os
import re
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from threading import Lock

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from gametrace.lab_runtime import LabRuntime

REPORT_ID = re.compile(r"[0-9a-f]{32}")
MAX_REPORT_BYTES = 4 * 1024**2
MAX_HISTORY_BYTES = 100 * 1024**2
HISTORY_LIMIT = 10


def save_report(workspace: Path, report: dict) -> Path:
    """Publish one complete JSON file, refusing collisions instead of replacing past evidence."""
    report_id = report.get("id")
    if not isinstance(report_id, str) or not REPORT_ID.fullmatch(report_id):
        raise ValueError("Expected a lowercase UUID hex report ID")
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    if len(payload) > MAX_REPORT_BYTES:
        raise ValueError("Report exceeds the single-file limit")
    workspace.mkdir(parents=True, exist_ok=True)
    target = workspace / f"{report_id}.json"
    used = sum(path.stat().st_size for path in workspace.glob("*.json") if not path.is_symlink())
    if used + len(payload) > MAX_HISTORY_BYTES:
        raise ValueError("Report archive full. Choose a fresh workspace.")
    tmp = tempfile.NamedTemporaryFile(dir=workspace, suffix=".tmp", delete=False)
    try:
        with tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        # Link only after closing the writer. A simultaneous writer cannot replace this ID.
        os.link(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return target


def _read(path: Path) -> dict | None:
    if not REPORT_ID.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
        return None
    try:
        report = read_report(path)
        if report.get("id") == path.stem:
            return report
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _recent(workspace: Path | None) -> list[dict]:
    if not workspace:
        return []
    files = []
    for path in workspace.glob("*.json"):
        if REPORT_ID.fullmatch(path.stem) and not path.is_symlink():
            try:
                files.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    reports = []
    for _, path in sorted(files, reverse=True)[: HISTORY_LIMIT * 2]:
        report = _read(path)
        if report is not None:
            reports.append(report)
            if len(reports) == HISTORY_LIMIT:
                break
    return reports


def _local(request: Request) -> bool:
    return (
        request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"127.0.0.1", "::1", "localhost"}
    )


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def _decode(payload):
    data = json.loads(payload, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    # Reject non-finite numbers and invalid Unicode at all report entry points.
    json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
    return data


def read_report(path: Path):
    with path.open("rb") as file:
        payload = file.read(MAX_REPORT_BYTES + 1)
    if len(payload) > MAX_REPORT_BYTES:
        raise ValueError("Report exceeds the single-file limit")
    return _decode(payload)


async def _body(request: Request, enabled: bool, limit: int = 128):
    if (
        not enabled
        or not _local(request)
        or request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}"
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
    ):
        raise HTTPException(403, "Local lab execution unavailable")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Expected application/json")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > limit:
            raise HTTPException(413, "Request too large")
        payload.extend(chunk)
    try:
        return await run_in_threadpool(_decode, payload)
    except (ValueError, RecursionError):
        raise HTTPException(422, "Invalid JSON object") from None


def _verify(report):
    from gametrace.lab_export import check_report

    try:
        issues = check_report(report)
    except (RecursionError, OverflowError, ValueError):
        issues = ["Malformed report"]
    # Only disclose known lab identifiers, never driver details or arbitrary uploaded fields.
    cases = {m[0] for issue in issues if (m := re.match(r"GT0(?:0[1-9]|1[0-5])\b", issue))}
    return {"valid": not issues, "cases": sorted(cases)}


def attach_lab(
    app: FastAPI,
    templates: Jinja2Templates,
    workspace: Path | None = None,
    runner: Callable[[], dict] | None = None,
    runtime: LabRuntime | None = None,
) -> None:
    """Only an explicit local runner or runtime can execute experiments."""
    execution = Lock()
    error = None
    enabled = (runner is not None or runtime is not None) and workspace is not None

    def execute(options):
        nonlocal error
        try:
            assert workspace is not None
            if runtime is not None:
                report = runtime.run(**options)
            else:
                assert runner is not None
                report = runner()
            save_report(workspace, report)
        except Exception:
            # Drivers can include DSNs or credentials. Never send their errors to the browser.
            error = "execution_failed"
        finally:
            execution.release()

    @app.get("/lab", response_class=HTMLResponse, include_in_schema=False)
    def page(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="lab.html",
            context={
                "interactive": enabled and runtime is not None and _local(request),
                "functional": runtime is not None and runtime.functional,
                "complete": runtime is not None and runtime.complete,
                "local_reports": workspace is not None and _local(request),
            },
        )

    @app.get("/lab/sandbox", response_class=HTMLResponse, include_in_schema=False)
    def sandbox_page(request: Request):
        return templates.TemplateResponse(request=request, name="sandbox.html", context={})

    @app.get("/api/v1/lab")
    def history(request: Request, response: Response, status_only: bool = False):
        response.headers["Cache-Control"] = "no-store"
        local = _local(request)
        return {
            "enabled": enabled and local,
            "running": execution.locked() and local,
            "reports": _recent(workspace) if local and not status_only else [],
            "error": error if local else None,
        }

    @app.get("/api/v1/lab/reports/{report_id}")
    def download(request: Request, report_id: str, html: bool = False, verify: bool = False):
        if not _local(request) or not workspace or not REPORT_ID.fullmatch(report_id):
            raise HTTPException(404, "Report not found")
        report = _read(workspace / f"{report_id}.json")
        if report is None:
            raise HTTPException(404, "Report not found")
        if verify:
            return JSONResponse(_verify(report), headers={"Cache-Control": "no-store"})
        suffix = "html" if html else "json"
        headers = {
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="gametrace-{report_id}.{suffix}"',
        }
        if html:
            from gametrace.lab_export import render_html

            try:
                return HTMLResponse(render_html(report), headers=headers)
            except (ValueError, RecursionError, OverflowError):
                raise HTTPException(422, "Report verification failed") from None
        return Response(
            json.dumps(report, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers=headers,
        )

    @app.post("/api/v1/lab/verify")
    async def verify(request: Request):
        report = await _body(request, workspace is not None, MAX_REPORT_BYTES)
        return await run_in_threadpool(_verify, report)

    @app.post("/api/v1/lab/run", status_code=202)
    async def start(request: Request, tasks: BackgroundTasks):
        nonlocal error
        data = await _body(request, enabled)
        options = {}
        if runtime is None:
            if data:
                raise HTTPException(422, "Expected an empty JSON object")
        else:
            mode = data.get("plan_mode", "complete" if runtime.complete else "controls")
            load = data.get("load_enabled", not runtime.functional)
            if (
                data.keys() - {"plan_mode", "load_enabled"}
                or mode not in ("controls", "complete")
                or type(load) is not bool
                or (runtime.functional and load)
            ):
                raise HTTPException(422, "Invalid lab options")
            options = dict(complete=mode == "complete", load_enabled=load)
        if not execution.acquire(blocking=False):
            raise HTTPException(409, "Lab already running")
        error = None
        tasks.add_task(execute, options)
        return {"running": True}

    @app.get("/api/v1/lab/sandbox")
    def state(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        active = enabled and runtime is not None and _local(request)
        return {
            "enabled": active,
            "state": runtime.snapshot if active else None,
            "running": active and execution.locked(),
        }

    def step(data):
        assert runtime is not None
        action = data.get("action")
        if action == "reset":
            if data.keys() != {"action", "build"} or data["build"] not in (
                "bad",
                "normal",
                "fixed",
            ):
                raise HTTPException(422, "Invalid build")
            return runtime.reset(data["build"])
        if data.keys() != {"action", "player_id"} or not isinstance(action, str):
            raise HTTPException(422, "Invalid manual action")
        snapshot = runtime.snapshot
        if not snapshot or snapshot["player_id"] != data["player_id"]:
            raise HTTPException(409, "Stale player")
        if action not in snapshot["available_actions"]:
            raise HTTPException(422, "Action unavailable")
        return runtime.act(action)

    @app.post("/api/v1/lab/sandbox/replay")
    async def replay(request: Request):
        from gametrace.sandbox_replay import timeline

        data = await _body(request, enabled and runtime is not None, 512)
        if data.keys() != {"actions"}:
            raise HTTPException(422, "Expected only actions")
        try:
            timeline(data["actions"])
        except ValueError:
            raise HTTPException(422, "Invalid replay sequence") from None
        if not execution.acquire(blocking=False):
            raise HTTPException(409, "Lab already running")
        try:
            result = await run_in_threadpool(runtime.replay, data["actions"])
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except Exception:
            raise HTTPException(503, "Replay unavailable") from None
        finally:
            execution.release()

    @app.post("/api/v1/lab/sandbox")
    async def play(request: Request):
        data = await _body(request, enabled and runtime is not None, 256)
        if not execution.acquire(blocking=False):
            raise HTTPException(409, "Lab already running")
        try:
            return await run_in_threadpool(step, data)
        except HTTPException:
            raise
        except Exception:
            # SQL might have committed without a client response. Invalidate the session.
            with suppress(Exception):
                await run_in_threadpool(runtime.close)
            raise HTTPException(503, "Sandbox unavailable") from None
        finally:
            execution.release()
