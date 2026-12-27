"""Human review import with answer binding; AI authoring keys are never consulted."""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from experiments.deepeval_spike.offline import load_rows


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    field: Literal["root_cause", "suggested_tests"]
    evidence_ids: list[str]
    judgment: Literal["supported", "unsupported", "hypothesis", "disputed"]
    rationale: str = Field(min_length=1)


class HumanReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer_id: str
    case_id: str
    output_hash: str
    rubric_version: Literal["gametrace-semantic-v1"]
    label_origin: Literal["human"] | None = None
    reviewer: str | None
    reviewed_at: datetime | None
    evidence_support: int | None = Field(default=None, ge=0, le=2, strict=True)
    actionability: int | None = Field(default=None, ge=0, le=2, strict=True)
    severe_unsupported_claim: bool | None = Field(default=None, strict=True)
    error_excerpt: str | None
    rationale: str | None
    claims: list[Claim]
    claims_complete: bool
    status: Literal["pending", "completed"]

    @model_validator(mode="after")
    def completed_requires_human_evidence(self):
        if self.status != "completed":
            return self
        if (
            self.label_origin != "human"
            or not self.reviewer
            or not self.reviewer.strip()
            or self.reviewed_at is None
            or self.reviewed_at.utcoffset() is None
            or self.evidence_support is None
            or self.actionability is None
            or self.severe_unsupported_claim is None
            or not self.rationale
            or not self.rationale.strip()
            or not self.claims_complete
            or not self.claims
            or any(claim.judgment == "disputed" for claim in self.claims)
        ):
            raise ValueError("completed review needs explicit human provenance and complete claims")
        if self.severe_unsupported_claim or self.evidence_support < 2 or self.actionability < 2:
            if not self.error_excerpt or not self.error_excerpt.strip():
                raise ValueError("non-passing review requires an error excerpt")
        return self


def audit_reviews(path: Path, records: list[dict]) -> tuple[dict, dict]:
    expected = {record["answer_id"]: record for record in records}
    rows = load_rows(path)
    ids = [row.get("answer_id") for row in rows if isinstance(row.get("answer_id"), str)]
    duplicate_ids = {aid for aid in ids if ids.count(aid) > 1}
    completed = {}
    errors = []
    for index, raw in enumerate(rows, 1):
        try:
            review = HumanReview.model_validate(raw)
            if review.answer_id in duplicate_ids:
                raise ValueError("duplicate review ID")
            record = expected.get(review.answer_id)
            if record is None:
                raise ValueError("unknown answer ID")
            if record["status"] != "ready":
                raise ValueError("cannot review an invalid output as a valid diagnosis")
            if review.case_id != record["case_id"] or review.output_hash != record["output_hash"]:
                raise ValueError("review is stale: case/output hash does not match")
            if review.status == "completed":
                answer = json.loads(record["test_case"]["actual_output"])
                allowed = set(json.loads(record["test_case"]["input"])["allowed_evidence_ids"])
                all_text = answer["root_cause"] + "\n" + "\n".join(answer["suggested_tests"])
                if review.error_excerpt and review.error_excerpt not in all_text:
                    raise ValueError("error excerpt is not present in this answer")
                for claim in review.claims:
                    text = (
                        answer["root_cause"]
                        if claim.field == "root_cause"
                        else "\n".join(answer["suggested_tests"])
                    )
                    if claim.text not in text or not set(claim.evidence_ids).issubset(allowed):
                        raise ValueError("claim quote or evidence IDs do not match the answer")
                completed[review.answer_id] = review
        except (ValidationError, ValueError) as exc:
            # Store location/type only; arbitrary imported review text is not echoed into errors.
            errors.append(
                {"row": index, "answer_id": raw.get("answer_id"), "error": type(exc).__name__}
            )
    unsupported = sum(
        claim.judgment == "unsupported" for review in completed.values() for claim in review.claims
    )
    claims = sum(len(review.claims) for review in completed.values())
    complete = len(completed) == len(expected) and not errors and bool(expected)
    return completed, {
        "selected_answers": len(expected),
        "review_rows": len(rows),
        "human_reviewed_answers": len(completed),
        "human_pending_answers": len(expected) - len(completed),
        "review_errors": errors,
        "reviewed_claim_count": claims,
        "unsupported_claim_count": unsupported,
        "unsupported_claim_rate": unsupported / claims if complete and claims else None,
        "review_complete": complete,
    }


def human_pass(review: HumanReview) -> bool:
    return (
        review.evidence_support == 2
        and review.actionability == 2
        and review.severe_unsupported_claim is False
    )
