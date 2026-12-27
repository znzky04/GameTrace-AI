"""Five development incidents, each with a rule template and a same-evidence model arm."""

import argparse
import asyncio
import hashlib
import json
import os
import time
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, model_validator

from experiments.deepeval_spike.budget import GenerationTransport, Ledger, RunStopped
from experiments.deepeval_spike.workflow import digest, read_config
from experiments.product_comparison.reward_control import run_control
from gametrace.config import Settings
from gametrace.llm import LLMError, OpenAICompatibleDiagnosisClient
from gametrace.llm_evaluation import load_llm_dataset, validate_llm_dataset
from gametrace.rule_template import template_diagnosis

ROOT = Path(__file__).resolve().parents[2]
VERSION = "template-model-dev-v2"
PILOT_CONFIG = Path(__file__).with_name("pilot_config.json")
CASE_IDS = (
    "duplicate-reward-02-injection",
    "inventory-inconsistency-01",
    "auth-failure-spike-01",
    "matchmaking-timeout-01",
    "version-anomaly-01",
)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def select_cases():
    development = load(ROOT / "experiments/deepeval_spike/split.json")["development"]
    if not set(CASE_IDS) <= set(development):
        raise ValueError("comparison requires fixed development cases")
    dataset = load_llm_dataset(ROOT / "evals/llm_cases.json")
    cases = {item.case.case_id: item for item in validate_llm_dataset(dataset)}
    return [cases[case_id] for case_id in CASE_IDS]


def pilot_estimate(cases):
    config = read_config(PILOT_CONFIG)
    settings = Settings(
        _env_file=None,
        llm_api_key="offline-estimate-only",
        llm_base_url=config["base_url"],
        llm_model=config["model"],
        llm_response_mode="json_object",
        llm_max_output_tokens=config["max_output_tokens"],
    )
    client = OpenAICompatibleDiagnosisClient(settings)
    byte_counts = {}
    for item in cases:
        prompt = client._build_prompt(item.finding, item.case.events)
        byte_counts[item.case.case_id] = len(json.dumps(client._payload(*prompt)).encode())
    total_input_bytes = sum(byte_counts.values())
    total_output_tokens = len(cases) * config["max_output_tokens"]
    reserve = (
        total_input_bytes * config["input_cny_per_million_tokens"]
        + total_output_tokens * config["output_cny_per_million_tokens"]
    ) / 1_000_000
    return {
        "config": config,
        "response_mode": settings.llm_response_mode,
        "budget_method": "Ledger serialized JSON bytes as an input-token proxy; soft estimate",
        "per_case_input_bytes": byte_counts,
        "total_input_bytes": total_input_bytes,
        "total_output_token_allowance": total_output_tokens,
        "estimated_cny": reserve,
        "fits_pilot_budget": reserve <= config["max_budget_cny"],
    }


class SingleRequestTransport(GenerationTransport):
    """Enforce one HTTP request per case even if the normal client requests a repair."""

    async def handle_async_request(self, request):
        if any(entry["stage"] == self.stage for entry in self.ledger.entries):
            raise RunStopped("per_case_request_limit")
        return await super().handle_async_request(request)


def live_settings(config_path):
    config = read_config(config_path)
    url = urlsplit(config["base_url"] or "")
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError("use an HTTPS endpoint without embedded credentials, query or fragment")
    if not all(config.get(key) for key in ("model", "price_source", "price_date", "api_key_env")):
        raise ValueError("model, priced endpoint, price date and key environment name required")
    for field in (
        "max_budget_cny",
        "input_cny_per_million_tokens",
        "output_cny_per_million_tokens",
        "max_seconds",
    ):
        if type(config[field]) not in (int, float) or config[field] <= 0:
            raise ValueError("budget, both token prices, and duration must be positive numbers")
    ledger = Ledger(
        budget_cny=config["max_budget_cny"],
        max_calls=config["max_http_requests"],
        input_price=config["input_cny_per_million_tokens"],
        output_price=config["output_cny_per_million_tokens"],
        max_seconds=config["max_seconds"],
        max_output_tokens=config["max_output_tokens"],
    )
    if (
        not 1 <= ledger.max_calls <= len(CASE_IDS)
        or not 0 < ledger.budget_cny <= 0.15
        or ledger.max_output_tokens > 1000
    ):
        raise ValueError("require budget <= CNY 0.15, at most five calls and <= 1000 output tokens")
    env_name = config["api_key_env"]
    key = os.environ.get(env_name)
    if not key:
        key = dotenv_values(ROOT / ".env", interpolate=False).get(env_name)
    if not key:
        raise ValueError("model API key missing from configured environment")
    settings = Settings(
        _env_file=None,
        llm_api_key=key,
        llm_model=config["model"],
        llm_base_url=config["base_url"],
        llm_max_output_tokens=ledger.max_output_tokens,
        llm_response_mode="json_object",
        llm_input_cny_per_million_tokens=ledger.input_price,
        llm_output_cny_per_million_tokens=ledger.output_price,
    )
    return config, settings, ledger


async def model_arm(item, settings, ledger):
    case_id = item.case.case_id
    arm = {
        "status": "not_run",
        "answer": None,
        "latency_ms": None,
        "http_requests": 0,
        "cost_cny": None,
        "error": None,
    }
    if ledger is None or ledger.stopped:
        return arm
    client = OpenAICompatibleDiagnosisClient(settings, SingleRequestTransport(ledger, case_id))
    arm["request_hash"] = client.cache_key(item.finding, item.case.events)
    started = time.perf_counter()
    before = len(ledger.entries)
    try:
        result = await client.diagnose(item.finding, item.case.events)
        arm.update(status="succeeded", answer=result.diagnosis.model_dump(mode="json"))
    except (LLMError, RunStopped, httpx.HTTPError) as exc:
        arm.update(status="error", error=str(exc))
    entries = ledger.entries[before:]
    arm["http_requests"] = len(entries)
    if entries:
        arm["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
        arm["cost_cny"] = entries[0]["cost_cny"]
    else:
        arm["status"] = "not_run"
    return arm


async def collect(output, live=None):
    cases = select_cases()
    config, settings, ledger = live or (None, None, None)
    output.mkdir(parents=True, exist_ok=False)
    if ledger:
        ledger.journal_path = output / "requests.jsonl"
    rows = []
    for item in cases:
        events = {event.event_id: event for event in item.case.events}
        evidence = [events[ref.event_id].model_dump(mode="json") for ref in item.finding.evidence]
        started = time.perf_counter()
        template = template_diagnosis(item.finding)
        row = {
            "case_id": item.case.case_id,
            "category": item.finding.category,
            "rule": item.finding.title,
            "rule_id": item.finding.rule_id,
            "input_hash": item.input_hash,
            "evidence": evidence,
            "template": {
                "status": "succeeded",
                "answer": template.model_dump(mode="json"),
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "cost_cny": 0,
                "http_requests": 0,
            },
            "model": await model_arm(item, settings, ledger),
        }
        rows.append(row)
        if ledger:
            with (output / "cases.jsonl").open("a", encoding="utf-8") as journal:
                journal.write(json.dumps(row, ensure_ascii=False) + "\n")
    run = {
        "version": VERSION,
        "mode": "live" if ledger else "offline_prepare",
        "config": config,
        "budget": ledger.report() if ledger else {"actual_http_requests": 0, "known_cost_cny": 0},
        "cases": rows,
    }
    packet, reviews = blind_materials(run)
    save(output / "run.private.json", run)
    save(output / "packet.json", packet)
    save(output / "reviews.json", reviews)
    save(output / "initial-report.json", aggregate(run, packet, reviews))
    if not ledger:
        save(output / "pilot-estimate.json", pilot_estimate(cases))
        save(output / "template-control.json", await run_control(output / "reward-control"))


def labels(case_id):
    # The original seed keeps slot assignment stable for archived v1 packets.
    order = sorted(CASE_IDS, key=lambda value: digest(["template-model-dev-v1", value]))
    names = ("template", "model") if order.index(case_id) % 2 else ("model", "template")
    return dict(zip(("X", "Y"), names, strict=True))


def blind_materials(run):
    if run["version"] not in {"template-model-dev-v1", VERSION} or [
        r["case_id"] for r in run["cases"]
    ] != list(CASE_IDS):
        raise ValueError("case list or experiment version changed")
    packet = []
    for row in run["cases"]:
        ready = all(row[source]["status"] == "succeeded" for source in ("template", "model"))
        # Release both anonymous answers together, so an absent answer cannot expose its source.
        answers = {
            slot: row[source]["answer"] if ready else None
            for slot, source in labels(row["case_id"]).items()
        }
        packet.append(
            {
                "case_id": row["case_id"],
                "input_hash": row["input_hash"],
                "rule_id": row["rule_id"],
                "category": row["category"],
                "rule": row["rule"],
                "evidence": row["evidence"],
                "answers": answers,
            }
        )
    reviews = {
        "version": run["version"],
        "packet_sha256": digest(packet),
        "rows": [
            {
                "case_id": case["case_id"],
                "slot": slot,
                "answer_sha256": digest(answer) if answer else None,
                "human": None,
            }
            for case in packet
            for slot, answer in case["answers"].items()
        ],
    }
    return packet, reviews


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    quote: str = Field(min_length=1)
    verdict: Literal["supported", "unsupported", "qualified_hypothesis"]
    evidence_ids: list[str]
    rationale: str = Field(min_length=1)


class SuggestionExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    suggestion: str = Field(min_length=1)
    status: Literal["not_run", "passed", "failed"]
    artifact: str | None = None
    artifact_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    observation: str | None = None

    @model_validator(mode="after")
    def validate_execution(self):
        if self.status == "not_run":
            if any(
                value is not None
                for value in (self.artifact, self.artifact_sha256, self.observation)
            ):
                raise ValueError("unexecuted suggestions cannot carry execution evidence")
            return self
        if not self.artifact or not self.observation:
            raise ValueError("executed suggestions require artifact and observation")
        relative = Path(self.artifact)
        path = (ROOT / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(ROOT) or not path.is_file():
            raise ValueError("execution artifact must be an existing project-relative file")
        with path.open("rb") as handle:
            checksum = hashlib.file_digest(handle, "sha256").hexdigest()
        if self.artifact_sha256 is not None and self.artifact_sha256 != checksum:
            raise ValueError("execution artifact SHA-256 mismatch")
        self.artifact_sha256 = checksum
        return self


class HumanReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: Literal["human"]
    reviewer: str = Field(min_length=1)
    reviewed_on: date
    evidence_support: int = Field(strict=True, ge=0, le=2)
    actionability: int = Field(strict=True, ge=0, le=2)
    severe_unsupported: bool = Field(strict=True)
    claims_complete: Literal[True]
    claims: list[Claim] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    executions: list[SuggestionExecution] = Field(default_factory=list)


def reviewed_outputs(run, packet, reviews):
    expected_packet, expected_reviews = blind_materials(run)
    if packet != expected_packet:
        raise ValueError("packet differs from recorded evidence or answers")
    stripped = {**reviews, "rows": [{**row, "human": None} for row in reviews["rows"]]}
    if stripped != expected_reviews:
        raise ValueError("review case, slot, packet or answer hash mismatch")
    results = {}
    for row in reviews["rows"]:
        if row["human"] is None:
            continue
        case = packet[CASE_IDS.index(row["case_id"])]
        answer = case["answers"][row["slot"]]
        if not answer or run["mode"] != "live":
            raise ValueError("only recorded live pairs can receive a review")
        review = HumanReview.model_validate(row["human"])
        suggestions = [execution.suggestion for execution in review.executions]
        if len(suggestions) != len(set(suggestions)) or not set(suggestions) <= set(
            answer["suggested_tests"]
        ):
            raise ValueError(
                "each execution must match a unique complete suggestion in this answer"
            )
        text = [answer["root_cause"], *answer["suggested_tests"]]
        ids = {event["event_id"] for event in case["evidence"]}
        for claim in review.claims:
            if not any(claim.quote in part for part in text) or not set(claim.evidence_ids) <= ids:
                raise ValueError("claim must quote the answer and reference only supplied evidence")
            if claim.verdict == "supported" and not claim.evidence_ids:
                raise ValueError("supported claims need referenced evidence")
        if review.severe_unsupported and not any(c.verdict == "unsupported" for c in review.claims):
            raise ValueError("identify the severe unsupported claim")
        if review.evidence_support == 2 and any(c.verdict == "unsupported" for c in review.claims):
            raise ValueError("full evidence support is incompatible with an unsupported claim")
        results[row["case_id"], labels(row["case_id"])[row["slot"]]] = review
    return results


def suggestion_statuses(answer, review):
    if not answer:
        return []
    recorded = {item.suggestion: item.model_dump() for item in review.executions} if review else {}
    return [
        recorded.get(
            text,
            {
                "suggestion": text,
                "status": "not_run",
                "observation": None,
                "artifact": None,
                "artifact_sha256": None,
            },
        )
        for text in answer["suggested_tests"]
    ]


def aggregate(run, packet, reviews):
    human = reviewed_outputs(run, packet, reviews)
    comparisons = []
    totals = {}
    for arm in ("template", "model"):
        selected = [value for (_, source), value in human.items() if source == arm]
        claims = [claim for review in selected for claim in review.claims]
        unsupported = sum(claim.verdict == "unsupported" for claim in claims)
        totals[arm] = {
            "reviewed_answers": len(selected),
            "reviewed_claims": len(claims),
            "unsupported_claims": unsupported,
            "unsupported_claim_rate": unsupported / len(claims) if claims else None,
            "suggestions_with_execution_evidence": sum(
                item.status in {"passed", "failed"}
                for review in selected
                for item in review.executions
            ),
        }
    for row in run["cases"]:
        case_id = row["case_id"]
        template = human.get((case_id, "template"))
        model = human.get((case_id, "model"))
        change = "pending"
        if template and model:
            delta = (
                model.evidence_support - template.evidence_support,
                model.actionability - template.actionability,
            )
            if model.severe_unsupported or min(delta) < 0:
                change = "model_worse_or_unsafe"
            elif max(delta) > 0:
                change = "model_improved"
            else:
                change = "tie"
        comparisons.append(
            {
                "case_id": case_id,
                "model_status": row["model"]["status"],
                "error": row["model"]["error"],
                "template_latency_ms": row["template"]["latency_ms"],
                "model_latency_ms": row["model"]["latency_ms"],
                "model_cost_cny": row["model"]["cost_cny"],
                "comparison": change,
                "human_ratings": {
                    source: value.model_dump(exclude={"claims", "executions"}, mode="json")
                    if value
                    else None
                    for source, value in (("template", template), ("model", model))
                },
                "suggestion_executions": {
                    source: suggestion_statuses(row[source]["answer"], value)
                    for source, value in (("template", template), ("model", model))
                },
                "template_sufficient": (
                    template.evidence_support == template.actionability == 2
                    and not template.severe_unsupported
                    if template
                    else None
                ),
            }
        )
    decisions = [item["comparison"] for item in comparisons]
    finished = "pending" not in decisions
    decision = "pending_live_or_human_review"
    if finished:
        if "model_worse_or_unsafe" in decisions:
            decision = "keep_template_model_regressed"
        elif "model_improved" in decisions:
            decision = "model_optional_on_improved_cases"
        else:
            decision = "keep_template_no_observed_gain"
    return {
        "version": run["version"],
        "mode": run["mode"],
        "packet_sha256": digest(packet),
        "run_sha256": digest(run),
        "reviews_sha256": digest(reviews),
        "cases_selected": len(comparisons),
        "model_outputs_succeeded": sum(
            row["model"]["status"] == "succeeded" for row in run["cases"]
        ),
        "model_outputs_failed": sum(row["model"]["status"] == "error" for row in run["cases"]),
        "model_outputs_not_run": sum(row["model"]["status"] == "not_run" for row in run["cases"]),
        "reviewed_pairs": sum(value != "pending" for value in decisions),
        "product_decision_verified_on_these_five": finished,
        "decision": decision,
        "budget": run["budget"],
        "human_metrics": totals,
        "pairs": comparisons,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "live", "report"):
        sub = commands.add_parser(name)
        sub.add_argument("--output", type=Path, required=True)
        if name == "live":
            sub.add_argument("--config", type=Path, required=True)
            sub.add_argument("--confirm-live", action="store_true", required=True)
        if name == "report":
            sub.add_argument("--run", type=Path, required=True)
            sub.add_argument("--reviews", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "report":
        run = load(args.run / "run.private.json")
        packet = load(args.run / "packet.json")
        if load(args.run / "initial-report.json")["run_sha256"] != digest(run):
            raise ValueError("run differs from the captured initial report")
        save(args.output, aggregate(run, packet, load(args.reviews)))
    else:
        live = live_settings(args.config) if args.command == "live" else None
        asyncio.run(collect(args.output, live))


if __name__ == "__main__":
    main()
