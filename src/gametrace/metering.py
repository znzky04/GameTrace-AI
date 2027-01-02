"""Durable cost accounting around each outbound Web or CLI provider request."""

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from gametrace.config import Settings
from gametrace.database import LLMCacheRecord, ModelRequestRecord
from gametrace.llm import LLMError, LLMOutputError
from gametrace.usage import billable_tokens


class BillingStop(LLMError):
    pass


def unresolved_requests(sessions: sessionmaker[Session]) -> list[dict]:
    with sessions() as session:
        rows = session.scalars(
            select(ModelRequestRecord)
            .where(ModelRequestRecord.cost_cny.is_(None))
            .order_by(ModelRequestRecord.id)
        )
        return [
            {"id": row.id, "status": row.status, "created_at": row.created_at.isoformat()}
            for row in rows
        ]


def reconcile_request(sessions: sessionmaker[Session], request_id: int, cost: float) -> None:
    """Operator supplies the settled amount after checking the provider's usage record."""
    with sessions.begin() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        row = session.get(ModelRequestRecord, request_id)
        if row is None or row.cost_cny is not None:
            raise ValueError("The request does not exist or is already settled.")
        row.status = "reconciled"
        row.cost_cny = cost


class MeteredTransport(httpx.AsyncBaseTransport):
    """Serialize paid requests per portfolio SQLite database, including retries and repairs."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        settings: Settings,
        upstream: httpx.AsyncBaseTransport | None = None,
    ):
        self.sessions = sessions
        self.settings = settings
        self.upstream = upstream

    def _reserve(self, size: int) -> int:
        if not self.settings.llm_configured:
            raise BillingStop("not_configured")
        if not self.settings.llm_prices_configured:
            raise BillingStop("prices_missing")
        with self.sessions.begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if session.scalar(select(ModelRequestRecord.id).limit(1)) is None:
                # Carry over recorded costs from installations predating the request ledger.
                old = session.scalar(select(func.sum(LLMCacheRecord.estimated_cost_cny)))
                session.add(ModelRequestRecord(status="legacy_recorded", cost_cny=old or 0.0))
                session.flush()
            pending = session.scalar(
                select(ModelRequestRecord.status)
                .where(ModelRequestRecord.cost_cny.is_(None))
                .limit(1)
            )
            if pending:
                raise BillingStop("request_pending" if pending == "started" else "cost_unknown")
            spent = session.scalar(select(func.sum(ModelRequestRecord.cost_cny))) or 0.0
            reserve = (
                size * self.settings.llm_input_cny_per_million_tokens
                + self.settings.llm_max_output_tokens
                * self.settings.llm_output_cny_per_million_tokens
            ) / 1_000_000
            if (
                spent >= self.settings.llm_budget_cny
                or spent + reserve > self.settings.llm_budget_cny
            ):
                raise BillingStop("budget_exhausted")
            row = ModelRequestRecord(status="started", cost_cny=None)
            session.add(row)
            session.flush()
            return row.id

    def _finish(self, request_id: int, cost: float | None) -> None:
        with self.sessions.begin() as session:
            row = session.get(ModelRequestRecord, request_id)
            row.status = "cost_unknown" if cost is None else "completed"
            row.cost_cny = cost

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request_id = self._reserve(len(request.content))
        try:
            if self.upstream is None:
                async with httpx.AsyncHTTPTransport() as transport:
                    response = await transport.handle_async_request(request)
                    await response.aread()
                    await response.aclose()
            else:
                response = await self.upstream.handle_async_request(request)
                await response.aread()
            payload = response.json()
            sent, received = billable_tokens(payload)
            cost = (
                sent * self.settings.llm_input_cny_per_million_tokens
                + received * self.settings.llm_output_cny_per_million_tokens
            ) / 1_000_000
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            self._finish(request_id, None)
            raise BillingStop("cost_unknown") from None
        self._finish(request_id, cost)
        # A malformed message can still incur a known charge. Only validate
        # successful responses here so the client can retry HTTP 429 and 5xx.
        if response.is_success:
            choices = payload.get("choices")
            if (
                not isinstance(choices, list)
                or not choices
                or not isinstance(choices[0], dict)
                or not isinstance(choices[0].get("message"), dict)
            ):
                raise LLMOutputError("schema_invalid: expected a chat completion message")
        return response
