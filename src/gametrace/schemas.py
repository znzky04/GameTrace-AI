import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ServiceName(StrEnum):
    AUTH = "auth"
    MATCHMAKING = "matchmaking"
    INVENTORY = "inventory"
    REWARDS = "rewards"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class RunStatus(StrEnum):
    VALIDATED = "validated"
    ANALYZING = "analyzing"
    COMPLETED = "completed"
    DEGRADED = "degraded"
    FAILED = "failed"


class ReviewStatus(StrEnum):
    UNREVIEWED = "unreviewed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class GameEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=128)
    timestamp: datetime
    request_id: str = Field(min_length=1, max_length=128)
    player_hash: str = Field(min_length=8, max_length=128)
    release_version: str = Field(min_length=1, max_length=64)
    service: ServiceName
    event_type: str = Field(min_length=1, max_length=96)
    severity: Severity = Severity.INFO
    latency_ms: int = Field(ge=0, le=3_600_000)
    status_code: int = Field(ge=100, le=599)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timestamp")
    @classmethod
    def timestamp_must_include_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must include a timezone")
        return value.astimezone(UTC)

    @field_validator("attributes")
    @classmethod
    def attributes_must_be_bounded(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("attributes must be JSON serializable") from exc
        if len(encoded.encode("utf-8")) > 8_192:
            raise ValueError("attributes exceed 8192 UTF-8 bytes")
        return value


class ValidationIssue(BaseModel):
    line: int
    code: str
    message: str


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    field: str
    summary: str


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fault_category: str = Field(min_length=1, max_length=64)
    root_cause: str = Field(min_length=1, max_length=1_000)
    evidence_ids: list[str] = Field(min_length=1, max_length=12)
    confidence: Literal["low", "medium", "high"]
    suggested_tests: list[str] = Field(min_length=1, max_length=5)


class FindingDraft(BaseModel):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    rule_id: str
    category: str
    title: str
    severity: Severity
    evidence: list[EvidenceRef]


class RunRead(BaseModel):
    id: str
    release_version: str
    description: str
    status: RunStatus
    llm_status: str
    event_count: int
    finding_count: int = 0
    created_at: datetime


class FindingRead(BaseModel):
    id: str
    run_id: str
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    rule_id: str
    category: str
    title: str
    severity: Severity
    evidence: list[EvidenceRef]
    diagnosis: Diagnosis | None
    review_status: ReviewStatus
    created_at: datetime


class AnalyzeRequest(BaseModel):
    use_llm: bool = True


class AnalyzeResponse(BaseModel):
    run: RunRead
    findings: list[FindingRead]


class ComparisonRequest(BaseModel):
    baseline_run_id: str
    candidate_run_id: str


class ComparisonEntry(BaseModel):
    fingerprint: str
    finding_id: str
    category: str
    rule_id: str
    title: str
    severity: Severity
    baseline_severity: Severity | None = None
    candidate_severity: Severity | None = None
    severity_changed: bool = False


class ComparisonResponse(BaseModel):
    baseline_run_id: str
    candidate_run_id: str
    new: list[ComparisonEntry]
    resolved: list[ComparisonEntry]
    persistent: list[ComparisonEntry]


class EvidenceTimelineItem(BaseModel):
    event_id: str
    timestamp: datetime
    service: ServiceName
    event_type: str
    request_id: str
    summary: str


class FeedbackRequest(BaseModel):
    review_status: Literal["accepted", "rejected"]


class HealthResponse(BaseModel):
    status: str
    database: str
    llm_configured: bool
    timestamp: datetime
