"""Local CLI for reproducing the reward experiment without project settings or live data."""

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from threading import Thread

import uvicorn

from gametrace.api import create_app
from gametrace.config import Settings
from gametrace.lab_mysql import ephemeral_mysql
from gametrace.lab_runtime import LabRuntime, run_lab
from gametrace.lab_web import read_report, save_report


def lab_app(reports, runner=None, *, runtime=None):
    settings = Settings(
        _env_file=None,
        database_url="sqlite://",
        llm_api_key=None,
        llm_model=None,
        llm_base_url=None,
        llm_budget_cny=0,
    )
    return create_app(settings, lab_workspace=reports, lab_runner=runner, lab_runtime=runtime)


def serve(app, port, *, open_browser=False):
    server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, ws="none"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/lab"

        def launch():
            for _ in range(300):
                if server.started:
                    webbrowser.open(url)
                    return
                time.sleep(0.05)

        print(f"GameTrace {url}   (Ctrl+C to stop)", flush=True)
        if open_browser:
            Thread(target=launch, daemon=True).start()
        server.run(sockets=[listener])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["serve", "run", "test", "verify"])
    parser.add_argument("--workspace", type=Path, default=Path("artifacts/reward-lab"))
    parser.add_argument(
        "--mysqld", type=Path, help="Explicitly enable the local, disposable MySQL fixture"
    )
    parser.add_argument("--port", type=int, default=8765, help="Use 0 for a free loopback port")
    parser.add_argument("--reports", type=Path, help="Separate JSON archive directory")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--complete", action="store_true", help="Repeat all candidate steps")
    parser.add_argument("--functional", action="store_true", help="Skip all load tests")
    parser.add_argument("--report", type=Path, help="Full JSON report to verify offline")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    reports = args.reports.resolve() if args.reports else workspace / "reports"
    if args.command == "verify":
        from gametrace.reward_acceptance import verify_report

        if not args.report:
            parser.error("verify requires --report")
        try:
            data = read_report(args.report)
        except (OSError, ValueError, RecursionError):
            parser.error("Cannot read a valid report object up to 4 MiB")
        errors = verify_report(data, functional=args.functional)
        if args.complete and data.get("plan_mode") != "complete":
            errors.append("Expected a complete retest")
        if errors:
            raise SystemExit("\n".join(errors))
        print("Experiment controls verified. No release approval is implied.")
        return
    if not args.mysqld and args.command != "serve":
        parser.error("run and test require --mysqld")
    if args.command == "test":
        workspace.mkdir(parents=True, exist_ok=True)
        root = Path(__file__).resolve().parents[2]
        # Run historical relative fixtures without exposing the project .env to tests.

        with (
            ephemeral_mysql(args.mysqld, workspace) as dsn,
            tempfile.TemporaryDirectory(dir=workspace) as scratch,
        ):
            for name in ("evals/llm_cases.json", "examples/candidate_duplicate_reward.jsonl"):
                dest = Path(scratch) / name
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(root / name, dest)
            if not (root / "tests").is_dir():
                parser.error("The test command needs an editable installation from the project")
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GAMETRACE_")}
            env.update(
                GAMETRACE_TEST_MYSQL_DSN=dsn,
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONUTF8="1",
                PYTHONPATH=os.pathsep.join([str(root / "src"), str(root)]),
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    str(root / "tests"),
                    "-p",
                    "no:cacheprovider",
                    "--tb=short",
                    "-ra",
                ],
                cwd=scratch,
                env=env,
            )
            raise SystemExit(result.returncode)

    if args.command == "run":
        from gametrace.reward_acceptance import verify_report

        report = run_lab(workspace, args.mysqld, functional=args.functional, complete=args.complete)
        path = save_report(reports, report)
        print(path)
        print(report["counts"])
        print(report["candidate"])
        errors = verify_report(report, functional=args.functional)
        if errors:
            raise SystemExit("\n".join(errors))
        print("Experiment controls verified. No release approval is implied.")
        return
    if not 0 <= args.port <= 65535:
        parser.error("Invalid TCP port")
    runtime = None
    if args.mysqld:
        runtime = LabRuntime(
            workspace, args.mysqld, functional=args.functional, complete=args.complete
        )
    serve(lab_app(reports, runtime=runtime), args.port, open_browser=args.open_browser)


if __name__ == "__main__":
    main()
