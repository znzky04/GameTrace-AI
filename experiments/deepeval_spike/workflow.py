"""Calibration, manual review and single-variable A/B. Offline by default."""

import argparse
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from experiments.deepeval_spike.budget import GenerationTransport, Ledger, RunStopped
from experiments.deepeval_spike.offline import (
    HERE,
    ROOT,
    build_packet,
    inspect_candidate,
    load_rows,
)
from experiments.deepeval_spike.reviews import audit_reviews, human_pass
from gametrace.config import Settings
from gametrace.llm import OpenAICompatibleDiagnosisClient
from gametrace.llm_evaluation import load_llm_dataset, validate_llm_dataset


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def judge_config_hash(configuration):
    return digest({key: configuration[key] for key in ("model", "base_url", "max_output_tokens")})


def validate_scores(scores):
    if set(scores) != {"evidence_support", "actionability"}:
        raise ValueError("missing semantic dimension")
    for value in scores.values():
        if (
            type(value.get("score")) is not int
            or value["score"] not in (0, 1, 2)
            or not isinstance(value.get("reason"), str)
            or not value["reason"].strip()
        ):
            raise ValueError("invalid semantic score/reason")
    return scores


def judge_pass(result: dict) -> bool | None:
    if result["status"] != "succeeded":
        return None
    return all(
        result["scores"][name]["score"] == 2 for name in ("evidence_support", "actionability")
    )


def calibration_report(
    records: list[dict], results: list[dict], reviews_path: Path, mode: str
) -> dict:
    humans, manual = audit_reviews(reviews_path, records)
    primary = {r["answer_id"]: r for r in results if r["round"] == 0}
    repeated = [r for r in results if r["round"] == 1]
    comparable = agreements = 0
    escaped = []
    failures = []
    for record in records:
        aid = record["answer_id"]
        result = primary.get(aid)
        human = humans.get(aid)
        prediction = judge_pass(result) if result else None
        if human and prediction is not None:
            comparable += 1
            agreements += prediction == human_pass(human)
            if prediction and human.severe_unsupported_claim:
                escaped.append(aid)
            if prediction != human_pass(human):
                failures.append(
                    {
                        "answer_id": aid,
                        "type": "human_judge_disagreement",
                        "judge_pass": prediction,
                        "human_pass": human_pass(human),
                        "human_reason": human.rationale,
                    }
                )
        if not result or result["status"] != "succeeded":
            failures.append(
                {
                    "answer_id": aid,
                    "type": result["status"] if result else "not_run",
                    "error_type": result.get("error_type") if result else None,
                }
            )
    flips = valid_repeats = 0
    for result in repeated:
        first = primary.get(result["answer_id"])
        if first and judge_pass(first) is not None and judge_pass(result) is not None:
            valid_repeats += 1
            flips += judge_pass(first) != judge_pass(result)
    total = len(records)
    decision = "wait_human_review"
    if manual["review_complete"]:
        decision = "wait_live_results" if mode != "live" else "shrink_or_fix_once"
        if (
            mode == "live"
            and agreements >= 12
            and total == 15
            and valid_repeats == 5
            and flips <= 1
            and not escaped
        ):
            decision = "continue_with_manual_gate"
    return {
        "run_mode": mode,
        "selected_answers": total,
        "judge_completed_answers": sum(r["status"] == "succeeded" for r in primary.values()),
        "judge_failed_answers": sum(r["status"] == "error" for r in primary.values()),
        "judge_not_run_answers": sum(r["status"] == "not_run" for r in primary.values()),
        "comparable_answers": comparable,
        "agreement_count": agreements,
        "agreement_denominator_all_selected": total,
        "agreement_over_selected": agreements / total if comparable and total else None,
        "agreement_conditional_on_scored_and_reviewed": agreements / comparable
        if comparable
        else None,
        "repeat_selected": len(repeated),
        "repeat_completed_pairs": valid_repeats,
        "pass_fail_flips": flips if valid_repeats else None,
        "severe_claim_false_accepts": escaped,
        "severe_claim_false_accept_count": len(escaped) if manual["review_complete"] else None,
        "severe_claim_review_status": "reviewed" if manual["review_complete"] else "pending",
        "manual_review": manual,
        "failure_analysis": failures,
        "stage_decision": decision,
        "is_publishable": False,
        "limitations": [
            "Judge is not truth; human labels require claim-level review.",
            "Mock/dry-run do not demonstrate model quality.",
            "Small synthetic calibration set; no statistical/production claim.",
        ],
    }


def score_records(
    records: list[dict], scorer, repeat_ids: list[str], mode: str, checkpoint=None
) -> list[dict]:
    selected = [(record, 0) for record in records]
    selected += [(record, 1) for record in records if record["answer_id"] in repeat_ids]
    results = []
    stopped = None
    for record, round_number in selected:
        row = {
            "answer_id": record["answer_id"],
            "case_id": record["case_id"],
            "round": round_number,
            "status": "not_run",
            "scores": None,
            "error_type": None,
            "run_mode": mode,
            "latency_ms": None,
            "output_hash": record.get("output_hash"),
        }
        if stopped or scorer is None:
            row["error_type"] = stopped or "dry_run"
        elif record["status"] != "ready":
            row.update(status="error", error_type=record["error_type"])
        else:
            started = time.monotonic()
            try:
                row.update(
                    scores=validate_scores(scorer(record | {"cache_bypass": round_number == 1})),
                    status="succeeded",
                )
            except RunStopped as exc:
                stopped = str(exc)
                row["error_type"] = stopped
                # May have performed one of two dimension calls before the stop.
                row["status"] = "error" if getattr(exc, "request_attempted", False) else "not_run"
            except Exception as exc:
                row.update(status="error", error_type=type(exc).__name__)
                if mode == "live":
                    stopped = "judge_failure_stop"
            row["latency_ms"] = round((time.monotonic() - started) * 1000)
        results.append(row)
        if checkpoint:
            checkpoint(row)
    return results


def mock_score(record: dict) -> dict:
    # Intentionally uninformative: this substitute approves even severe fabricated claims.
    # Never read authoring_key.json or portray these scores as model quality.
    return {
        name: {"score": 2, "normalized_score": 1.0, "reason": "MOCK pipeline fixture only"}
        for name in ("evidence_support", "actionability")
    }


def read_config(config_path: Path):
    config = json.loads(config_path.read_text(encoding="utf-8"))
    allowed = set(json.loads((HERE / "live_config.example.json").read_text(encoding="utf-8")))
    if set(config) != allowed:
        raise ValueError(
            "config fields differ from the template; keys must use environment variables"
        )
    return config


def live_components(config_path: Path):
    config = read_config(config_path)
    required = ("model", "base_url", "price_source", "price_date")
    if any(not config.get(key) for key in required):
        raise ValueError("live config needs model, endpoint and verified price source/date")
    parsed = urlsplit(config["base_url"])
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query:
        raise ValueError("use an HTTPS endpoint without embedded secrets/query parameters")
    key = os.environ.get(config.get("api_key_env", "GAMETRACE_LLM_API_KEY"))
    if not key:
        raise ValueError("model API key is missing from the configured environment variable")
    ledger = Ledger(
        config["max_budget_cny"],
        config["max_http_requests"],
        config["input_cny_per_million_tokens"],
        config["output_cny_per_million_tokens"],
        max_seconds=config["max_seconds"],
        max_output_tokens=config["max_output_tokens"],
    )
    if (
        ledger.budget_cny <= 0
        or ledger.max_calls <= 0
        or ledger.input_price + ledger.output_price <= 0
    ):
        raise ValueError(
            "live requires an explicitly positive budget/call limit and verified prices"
        )
    settings = Settings(
        _env_file=None,
        llm_api_key=key,
        llm_base_url=config["base_url"],
        llm_model=config["model"],
        llm_max_output_tokens=ledger.max_output_tokens,
        llm_input_cny_per_million_tokens=ledger.input_price,
        llm_output_cny_per_million_tokens=ledger.output_price,
    )

    def generate(prompt, schema):
        payload = {
            "model": config["model"],
            "temperature": 0,
            "max_tokens": ledger.max_output_tokens,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        entry = ledger.begin(payload, "judge")
        try:
            with httpx.Client(timeout=20) as client:
                response = client.post(
                    config["base_url"].rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json=payload,
                )
            ledger.finish(entry, response)
            content = response.json()["choices"][0]["message"]["content"]
            return json.loads(content)
        except RunStopped:
            raise
        except Exception:
            # Ledger may already know usage for an invalid output; do not fabricate unknown cost.
            if entry["status"] == "started":
                entry["status"] = "cost_unknown"
                ledger.stopped = "cost_unknown"
                ledger.checkpoint()
            raise RunStopped("judge_response_error") from None

    from experiments.deepeval_spike.sdk import make_metrics, measure_record

    metrics = make_metrics(generate)

    def score(record):
        before = len(ledger.entries)
        try:
            return measure_record(record, metrics)
        except RunStopped as exc:
            exc.request_attempted = len(ledger.entries) > before
            raise

    return config, settings, ledger, score


def cached_scorer(scorer, cache_dir: Path, configuration: dict):
    def score(record):
        material = {
            "test_case": record["test_case"],
            "configuration": configuration,
            "rubric_hash": hashlib.sha256((HERE / "rubric_v1.md").read_bytes()).hexdigest(),
            "sdk_source_hash": hashlib.sha256((HERE / "sdk.py").read_bytes()).hexdigest(),
        }
        key = digest(material)
        path = cache_dir / (key + ".json")
        if not record.get("cache_bypass") and path.exists():
            return validate_scores(json.loads(path.read_text(encoding="utf-8"))["scores"])
        scores = validate_scores(scorer(record))
        if not record.get("cache_bypass"):
            cache_dir.mkdir(parents=True, exist_ok=True)
            used = sum(p.stat().st_size for p in cache_dir.glob("*.json"))
            if used >= 100 * 1024 * 1024:
                return scores
            if not path.exists():
                with path.open("x", encoding="utf-8") as handle:
                    json.dump({"cache_key": key, "scores": scores}, handle, ensure_ascii=False)
        return scores

    return score


def write_bundle(output: Path, report: dict, rows: list[dict], reserved=False) -> None:
    # Never overwrite a previous experiment. A missing report cannot look like a successful run.
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    details = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    if len((text + details).encode()) > 100 * 1024 * 1024:
        raise ValueError("100 MiB result cap reached")
    if not reserved:
        output.mkdir(parents=True, exist_ok=False)
    (output / "report.json").write_text(text, encoding="utf-8")
    (output / "details.jsonl").write_text(details, encoding="utf-8")
    markdown = [
        "# Evaluation report",
        "",
        f"Mode: {report['run_mode']}",
        "",
        "Engineering output; model/human conclusions require the declared evidence.",
        "",
        "```json",
        text.rstrip(),
        "```",
        "",
    ]
    (output / "report.md").write_text("\n".join(markdown), encoding="utf-8")


class PromptVariantClient(OpenAICompatibleDiagnosisClient):
    def __init__(self, settings, ledger, arm):
        super().__init__(settings, GenerationTransport(ledger, f"generation_{arm}"))
        self.arm = arm
        self.prompt_version = f"diagnosis-ab-v1-{arm}"

    def _build_prompt(self, finding, events):
        system, user = super()._build_prompt(finding, events)
        if self.arm == "B":
            system += (
                "\nSeparate observed facts from hypotheses and explicitly state what "
                "the evidence cannot establish about the root cause."
            )
        return system, user


def run_ab(dataset, split: dict, mode: str, settings=None, ledger=None, split_name="development"):
    prepared = {item.case.case_id: item for item in validate_llm_dataset(dataset)}
    results = []
    for case_id in split[split_name]:
        item = prepared[case_id]
        # Alternate arm order by case to reduce a systematic first-arm effect.
        arms = ("A", "B") if len(results) % 4 == 0 else ("B", "A")
        for arm in arms:
            row = {
                "case_id": case_id,
                "arm": arm,
                "status": "not_run",
                "error_type": None,
                "run_mode": mode,
                "diagnosis": None,
                "input_hash": item.input_hash,
                "prompt_version": f"diagnosis-ab-v1-{arm}",
                "latency_ms": None,
            }
            if mode == "mock":
                row.update(
                    status="succeeded",
                    diagnosis={
                        "fault_category": item.finding.category,
                        "root_cause": "MOCK; no semantic claim",
                        "evidence_ids": [ref.event_id for ref in item.finding.evidence],
                        "confidence": "low",
                        "suggested_tests": ["MOCK pipeline fixture only"],
                    },
                )
            elif mode == "live":
                if ledger.stopped:
                    row["error_type"] = ledger.stopped
                else:
                    client = PromptVariantClient(settings, ledger, arm)
                    row["request_hash"] = client.cache_key(item.finding, item.case.events)
                    before = len(ledger.entries)
                    started = time.monotonic()
                    try:
                        result = asyncio.run(client.diagnose(item.finding, item.case.events))
                        row.update(
                            status="succeeded",
                            diagnosis=result.diagnosis.model_dump(),
                            latency_ms=result.latency_ms,
                        )
                    except Exception as exc:
                        row.update(
                            status="error" if len(ledger.entries) > before else "not_run",
                            error_type=type(exc).__name__,
                        )
                        ledger.stopped = ledger.stopped or "generation_failure_stop"
                        row["latency_ms"] = round((time.monotonic() - started) * 1000)
            raw = {
                "answer_id": f"{case_id}--{arm}",
                "case_id": case_id,
                "origin": "model_generated" if mode == "live" else "mock",
                "actual_output": json.dumps(row["diagnosis"], ensure_ascii=False)
                if row["diagnosis"]
                else None,
                "failure": row["error_type"] or "not_generated" if not row["diagnosis"] else None,
            }
            row["answer"] = inspect_candidate(raw, prepared)
            if row["status"] == "succeeded" and row["answer"]["status"] != "ready":
                row.update(status="error", error_type=row["answer"]["error_type"])
            results.append(row)
            if ledger is not None and ledger.journal_path is not None:
                with (ledger.journal_path.parent / "generation_journal.jsonl").open(
                    "a", encoding="utf-8"
                ) as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return results


def paired_report(rows: list[dict], split_name: str, mode: str, human_reviews=None) -> dict:
    grouped = {}
    for row in rows:
        grouped.setdefault(row["case_id"], {})[row["arm"]] = row
    pairs = []
    improvements = regressions = unchanged = unreviewed = 0
    for case_id, arms in grouped.items():
        change = "not_evaluated"
        review_a = (human_reviews or {}).get(f"{case_id}--A")
        review_b = (human_reviews or {}).get(f"{case_id}--B")
        if review_a and review_b:
            a = (review_a.evidence_support, review_a.actionability)
            b = (review_b.evidence_support, review_b.actionability)
            new_severe = review_b.severe_unsupported_claim and not review_a.severe_unsupported_claim
            consistency_regression = (
                arms["A"]["answer"].get("category_consistent") is True
                and arms["B"]["answer"].get("category_consistent") is False
            )
            if (
                any(y < x for x, y in zip(a, b, strict=True))
                or new_severe
                or consistency_regression
            ):
                change = "regressed"
                regressions += 1
            elif any(y > x for x, y in zip(a, b, strict=True)):
                change = "improved"
                improvements += 1
            else:
                change = "unchanged"
                unchanged += 1
        else:
            unreviewed += 1
        pairs.append(
            {
                "case_id": case_id,
                "A_status": arms["A"]["status"],
                "B_status": arms["B"]["status"],
                "semantic_change": change,
            }
        )
    failures = sum(r["status"] != "succeeded" for r in rows)
    adopt = (
        mode == "live"
        and improvements > 0
        and not regressions
        and not unreviewed
        and not failures
        and all(
            r["run_mode"] == "live"
            and r["answer"]["test_case"]["metadata"]["origin"] == "model_generated"
            for r in rows
        )
    )
    automatic = {}
    for arm in ("A", "B"):
        selected = [r for r in rows if r["arm"] == arm]
        attempted = [r for r in selected if r["status"] in {"succeeded", "error"}]
        count = len(attempted)
        valid = sum(r["answer"]["status"] == "ready" for r in attempted)
        consistent = sum(r["answer"].get("category_consistent") is True for r in attempted)
        automatic[arm] = {
            "selected": len(selected),
            "attempted": count,
            "structured_valid": valid,
            "category_consistent": consistent,
            "structured_success_rate": valid / count if count else None,
            "category_consistency": consistent / count if count else None,
            "denominator": count,
            "unsupported_claim_rate": None,
        }
    return {
        "run_mode": mode,
        "split": split_name,
        "selected_cases": len(grouped),
        "selected_arm_outputs": len(rows),
        "succeeded_outputs": sum(r["status"] == "succeeded" for r in rows),
        "failed_outputs": sum(r["status"] == "error" for r in rows),
        "not_run_outputs": sum(r["status"] == "not_run" for r in rows),
        "judge_selected_outputs": len(rows),
        "judge_completed_outputs": sum(r.get("judge_status") == "succeeded" for r in rows),
        "judge_failed_outputs": sum(r.get("judge_status") == "error" for r in rows),
        "judge_not_run_outputs": sum(r.get("judge_status", "not_run") == "not_run" for r in rows),
        "pairs": pairs,
        "automatic_metrics": automatic,
        "improved": improvements,
        "regressed": regressions,
        "unchanged": unchanged,
        "unreviewed": unreviewed,
        "is_publishable": False,
        "decision": "candidate_B_with_manual_gate"
        if adopt
        else "keep_A_pending_real_paired_review",
    }


def blank_reviews(records: list[dict]) -> list[dict]:
    return [
        {
            "answer_id": r["answer_id"],
            "case_id": r["case_id"],
            "output_hash": r["output_hash"],
            "rubric_version": "gametrace-semantic-v1",
            "label_origin": None,
            "reviewer": None,
            "reviewed_at": None,
            "evidence_support": None,
            "actionability": None,
            "severe_unsupported_claim": None,
            "error_excerpt": None,
            "rationale": None,
            "claims": [],
            "claims_complete": False,
            "status": "pending",
        }
        for r in records
        if r["status"] == "ready"
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["review", "calibrate", "ab", "estimate", "compare"])
    parser.add_argument("--mode", choices=["dry_run", "mock", "live"], default="dry_run")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reviews", type=Path, default=HERE / "human_review.jsonl")
    parser.add_argument("--config", type=Path, default=HERE / "live_config.example.json")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--split", choices=["development", "holdout"], default="development")
    parser.add_argument("--open-holdout", action="store_true")
    parser.add_argument("--run", type=Path, help="existing A/B bundle for manual comparison")
    parser.add_argument(
        "--calibration", type=Path, help="passed live calibration report for live A/B"
    )
    parser.add_argument(
        "--cache", type=Path, help="optional versioned judge cache; repeats bypass it"
    )
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output directory already exists; choose a new run directory")
    records, metadata = build_packet()
    if args.command == "compare":
        if args.run is None:
            parser.error("compare needs --run pointing to a previous A/B bundle")
        rows = load_rows(args.run / "details.jsonl")
        previous = json.loads((args.run / "report.json").read_text(encoding="utf-8"))
        humans, manual = audit_reviews(args.reviews, [r["answer"] for r in rows])
        report = paired_report(rows, previous["split"], previous["run_mode"], humans)
        report["manual_review"] = manual
        report["source_report_hash"] = digest(previous)
        write_bundle(args.output, report, rows)
        return
    if args.command == "review":
        _, report = audit_reviews(args.reviews, records)
        report.update(run_mode="human_review_audit", is_publishable=False)
        write_bundle(args.output, report, [])
        return
    if args.command == "estimate":
        report = {
            "run_mode": "estimate",
            "generation_calls_calibration": 0,
            "judge_http_requests_calibration": 40,
            "max_retry_requests_judge": 0,
            "config": read_config(args.config),
            "note": "40 = (15+5) * 2 with frozen steps and custom no-logprob judge. "
            "Generation retries/repair for A/B require a separate allowance.",
            "is_publishable": False,
        }
        write_bundle(args.output, report, [])
        return
    components = None
    if args.mode == "live":
        if not args.confirm_live:
            parser.error("live requires --confirm-live and a previously authorized budget")
        if args.command == "calibrate":
            _, manual = audit_reviews(args.reviews, records)
            if not manual["review_complete"]:
                parser.error("live calibration requires complete independent human labels")
        components = live_components(args.config)
        if args.command == "ab":
            if args.calibration is None:
                parser.error("live A/B requires --calibration with a passed real judge calibration")
            calibration = json.loads(args.calibration.read_text(encoding="utf-8"))
            if (
                calibration.get("run_mode") != "live"
                or calibration.get("stage_decision") != "continue_with_manual_gate"
                or calibration.get("model") != components[0]["model"]
                or calibration.get("judge_config_hash") != judge_config_hash(components[0])
                or calibration.get("provenance", {}).get("manifest_hash")
                != metadata["manifest_hash"]
            ):
                parser.error("live A/B calibration is stale, unverified or failed")
        args.output.mkdir(parents=True, exist_ok=False)
        components[2].journal_path = args.output / "request_journal.jsonl"
    if args.command == "calibrate":
        scorer = mock_score if args.mode == "mock" else components[3] if components else None
        if args.cache and components:
            scorer = cached_scorer(scorer, args.cache, components[0])
        repeat_ids = [record["answer_id"] for record in records[:5]]

        def checkpoint(row):
            with (args.output / "answer_journal.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

        results = score_records(
            records, scorer, repeat_ids, args.mode, checkpoint=checkpoint if components else None
        )
        report = calibration_report(records, results, args.reviews, args.mode)
    else:
        split = json.loads((HERE / "split.json").read_text(encoding="utf-8"))
        if args.split == "holdout" and args.mode != "dry_run":
            if not args.open_holdout:
                parser.error(
                    "opening holdout requires --open-holdout; it cannot be reused as unseen"
                )
            marker = HERE / "holdout_opened.json"
            if marker.exists():
                parser.error(
                    "holdout already opened; use a newly versioned holdout for later tuning"
                )
            marker.write_text(
                json.dumps(
                    {
                        "split_version": split["version"],
                        "run_mode": args.mode,
                        "output": str(args.output),
                    }
                ),
                encoding="utf-8",
            )
        dataset = load_llm_dataset(
            ROOT / "evals/llm_cases.json"
            if args.split == "development"
            else HERE / "holdout_cases.json"
        )
        results = run_ab(
            dataset,
            split,
            args.mode,
            settings=components[1] if components else None,
            ledger=components[2] if components else None,
            split_name=args.split,
        )
        answer_records = [r["answer"] for r in results]
        for row in results:
            row.update(semantic_judgment=None, judge_status="not_run", judge_error=None)
            if args.mode == "mock" and row["answer"]["status"] == "ready":
                row.update(semantic_judgment=mock_score(row["answer"]), judge_status="succeeded")
            if components and row["answer"]["status"] == "ready" and not components[2].stopped:
                try:
                    row["semantic_judgment"] = components[3](row["answer"])
                    row["judge_status"] = "succeeded"
                except Exception as exc:
                    row["semantic_judgment"] = None
                    row["judge_error"] = type(exc).__name__
                    row["judge_status"] = (
                        "not_run"
                        if isinstance(exc, RunStopped)
                        and not getattr(exc, "request_attempted", False)
                        else "error"
                    )
                    components[2].stopped = components[2].stopped or "judge_failure_stop"
        report = paired_report(results, args.split, args.mode)
    report["provenance"] = {
        "manifest_hash": metadata["manifest_hash"],
        "adapter_version": metadata["adapter_version"],
        "sdk_target_version": metadata["sdk_target_version"],
        "rubric_version": "gametrace-semantic-v1",
        "split_version": "gametrace-split-v1",
    }
    if components:
        report["model"] = components[0]["model"]
        report["config_hash"] = digest(components[0])
        report["judge_config_hash"] = judge_config_hash(components[0])
        report["price_snapshot"] = {
            key: components[0][key]
            for key in (
                "input_cny_per_million_tokens",
                "output_cny_per_million_tokens",
                "price_source",
                "price_date",
            )
        }
        report["budget"] = components[2].report()
    else:
        report["budget"] = {"actual_http_requests": 0, "incurred_cost_cny": 0}
    write_bundle(args.output, report, results, reserved=components is not None)
    if args.command == "ab":
        (args.output / "human_review.jsonl").write_text(
            "".join(
                json.dumps(r, ensure_ascii=False) + "\n" for r in blank_reviews(answer_records)
            ),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
