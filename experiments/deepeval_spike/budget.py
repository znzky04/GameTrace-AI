"""Shared request-level ledger for generation, judge calls, retries and repairs."""

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from gametrace.usage import billable_tokens


class RunStopped(RuntimeError):
    pass


@dataclass
class Ledger:
    budget_cny: float
    max_calls: int
    input_price: float
    output_price: float
    max_seconds: float = 3600
    max_output_tokens: int = 1000
    entries: list[dict] = field(default_factory=list)
    stopped: str | None = None
    started: float = field(default_factory=time.monotonic)
    journal_path: Path | None = None

    def __post_init__(self):
        numbers = [self.budget_cny, self.input_price, self.output_price, self.max_seconds]
        if not all(math.isfinite(value) and value >= 0 for value in numbers):
            raise ValueError("budget, prices and duration must be finite and non-negative")
        if (
            type(self.max_calls) is not int
            or type(self.max_output_tokens) is not int
            or self.max_calls < 0
            or self.max_output_tokens < 1
        ):
            raise ValueError("invalid request/token limits")

    @property
    def cost(self) -> float:
        return sum(entry.get("cost_cny") or 0 for entry in self.entries)

    def checkpoint(self):
        if self.journal_path is not None:
            with self.journal_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(self.report()) + "\n")

    def begin(self, payload: dict, stage: str) -> dict:
        if self.stopped:
            raise RunStopped(self.stopped)
        # Byte count is a conservative planning proxy, not a tokenizer/price guarantee.
        reserve = (
            len(json.dumps(payload).encode()) * self.input_price
            + self.max_output_tokens * self.output_price
        ) / 1_000_000
        reason = None
        if len(self.entries) >= self.max_calls:
            reason = "request_limit"
        elif time.monotonic() - self.started >= self.max_seconds:
            reason = "wall_clock_limit"
        elif self.cost + reserve > self.budget_cny or self.cost >= self.budget_cny:
            reason = "budget_reserve"
        if reason:
            self.stopped = reason
            self.checkpoint()
            raise RunStopped(reason)
        entry = {
            "request_number": len(self.entries) + 1,
            "stage": stage,
            "status": "started",
            "cost_cny": None,
        }
        self.entries.append(entry)
        self.checkpoint()
        return entry

    def finish(self, entry: dict, response: httpx.Response) -> None:
        try:
            if response.status_code >= 400:
                raise ValueError("HTTP failure has unknown cost")
            input_tokens, output_tokens = billable_tokens(response.json())
            cost = (input_tokens * self.input_price + output_tokens * self.output_price) / 1_000_000
            entry.update(
                status="completed",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_cny=cost,
            )
            if self.cost >= self.budget_cny:
                self.stopped = "budget_exhausted"
            self.checkpoint()
        except (KeyError, ValueError, TypeError):
            entry["status"] = "cost_unknown"
            self.stopped = "cost_unknown"
            self.checkpoint()
            raise RunStopped("cost_unknown") from None

    def report(self) -> dict:
        return {
            "actual_http_requests": len(self.entries),
            "known_cost_cny": self.cost,
            "cost_incomplete": any(e["cost_cny"] is None for e in self.entries),
            "stopped": self.stopped,
            "max_budget_cny": self.budget_cny,
            "max_calls": self.max_calls,
            "requests": self.entries,
            "budget_limit_type": "soft; preflight byte reserve is only an estimate",
        }


class GenerationTransport(httpx.AsyncBaseTransport):
    def __init__(self, ledger: Ledger, stage: str):
        self.ledger = ledger
        self.stage = stage

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        entry = self.ledger.begin(json.loads(request.content), self.stage)
        try:
            async with httpx.AsyncHTTPTransport() as transport:
                response = await transport.handle_async_request(request)
                await response.aread()
            self.ledger.finish(entry, response)
            return response
        except RunStopped:
            raise
        except Exception:
            entry["status"] = "cost_unknown"
            self.ledger.stopped = "cost_unknown"
            self.ledger.checkpoint()
            raise RunStopped("transport_failure_cost_unknown") from None
