import argparse
import asyncio
import json
import math
from pathlib import Path

import uvicorn

from gametrace.config import Settings
from gametrace.database import build_session_factory, create_schema
from gametrace.evaluation import write_baseline_result
from gametrace.llm import OpenAICompatibleDiagnosisClient
from gametrace.llm_evaluation import (
    dry_run_llm_evaluation,
    evaluate_llm_dataset,
    load_llm_dataset,
    write_llm_evaluation_results,
)
from gametrace.metering import MeteredTransport, reconcile_request, unresolved_requests


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="gametrace")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="run the API and web interface")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    billing = subparsers.add_parser("billing", help="list or reconcile unresolved provider costs")
    billing.add_argument("--request-id", type=int)
    billing.add_argument("--settled-cny", type=_non_negative_float)

    evaluate = subparsers.add_parser("evaluate", help="run the synthetic rule baseline")
    evaluate.add_argument(
        "--output", type=Path, default=Path("evals/results/baseline_summary.json")
    )

    evaluate_llm = subparsers.add_parser(
        "evaluate-llm", help="validate or run the evidence-grounded LLM evaluation"
    )
    evaluate_llm.add_argument("--dataset", type=Path, default=Path("evals/llm_cases.json"))
    evaluate_llm.add_argument(
        "--details-output", type=Path, default=Path("evals/results/llm_details.jsonl")
    )
    evaluate_llm.add_argument(
        "--summary-output", type=Path, default=Path("evals/results/llm_summary.json")
    )
    evaluate_llm.add_argument(
        "--live", action="store_true", help="call the configured model; default is dry-run"
    )
    evaluate_llm.add_argument(
        "--confirm-live",
        action="store_true",
        help="required with --live to acknowledge external calls and cost",
    )
    evaluate_llm.add_argument("--max-cases", type=_non_negative_int)
    evaluate_llm.add_argument("--max-budget-cny", type=_non_negative_float)
    evaluate_llm.add_argument("--fail-fast", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "serve":
        uvicorn.run("gametrace.api:app", host=args.host, port=args.port)
    elif args.command == "billing":
        if (args.request_id is None) != (args.settled_cny is None):
            parser.error("provide both --request-id and --settled-cny to reconcile")
        sessions = build_session_factory(Settings().database_url)
        create_schema(sessions)
        if args.request_id is not None:
            try:
                reconcile_request(sessions, args.request_id, args.settled_cny)
            except ValueError as exc:
                parser.error(str(exc))
        print(json.dumps(unresolved_requests(sessions), indent=2))
    elif args.command == "evaluate":
        result = write_baseline_result(args.output)
        print(
            json.dumps({key: value for key, value in result.items() if key != "details"}, indent=2)
        )
    else:
        dataset = load_llm_dataset(args.dataset)
        if args.live:
            if not args.confirm_live:
                parser.error("evaluate-llm --live requires --confirm-live")
            settings = Settings()
            if not settings.llm_configured:
                parser.error(
                    "live LLM evaluation requires GAMETRACE_LLM_API_KEY, "
                    "GAMETRACE_LLM_BASE_URL, and GAMETRACE_LLM_MODEL"
                )
            if not settings.llm_prices_configured:
                parser.error(
                    "live LLM evaluation requires configured token prices; "
                    "zero defaults cannot support honest cost reporting"
                )
            budget = (
                args.max_budget_cny if args.max_budget_cny is not None else settings.llm_budget_cny
            )
            if budget <= 0:
                parser.error("live LLM evaluation requires a positive approved budget")
            settings.llm_budget_cny = budget
            sessions = build_session_factory(settings.database_url)
            create_schema(sessions)
            report = asyncio.run(
                evaluate_llm_dataset(
                    dataset,
                    OpenAICompatibleDiagnosisClient(settings, MeteredTransport(sessions, settings)),
                    run_mode="live",
                    max_cases=args.max_cases,
                    max_budget_cny=budget,
                    fail_fast=args.fail_fast,
                )
            )
        else:
            report = dry_run_llm_evaluation(dataset, max_cases=args.max_cases)
        write_llm_evaluation_results(
            report,
            jsonl_path=args.details_output,
            summary_path=args.summary_output,
        )
        print(json.dumps(report.summary.model_dump(mode="json"), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
