"""Log observations, separate from the frozen v1 evaluation schemas."""

from typing import Literal

from pydantic import BaseModel

from gametrace.schemas import ComparisonEntry, EvidenceTimelineItem

LOG_LIMIT = (
    "Logs alone cannot verify a fix. Check the executed steps and committed ledger "
    "for the same scenario."
)


class LogComparison(BaseModel):
    baseline_run_id: str
    candidate_run_id: str
    baseline_only: list[ComparisonEntry]
    candidate_only: list[ComparisonEntry]
    observed_both: list[ComparisonEntry]
    verdict: Literal["INCONCLUSIVE"] = "INCONCLUSIVE"
    reason: str = LOG_LIMIT


class LogTimelineItem(EvidenceTimelineItem):
    claim_instance_id: str | None = None
    entry_id: str | None = None
    amount: int | None = None
