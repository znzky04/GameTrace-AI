import json
from collections import defaultdict, deque
from datetime import UTC
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from gametrace.database import EventRecord, FindingRecord, LLMCacheRecord, RunRecord
from gametrace.fingerprints import finding_fingerprint
from gametrace.log_analysis import TIMEOUT_RULE, reward_amount, reward_id, timeout_fingerprint
from gametrace.log_models import LogTimelineItem
from gametrace.schemas import (
    Diagnosis,
    EvidenceRef,
    FindingDraft,
    FindingRead,
    GameEvent,
    ReviewStatus,
    RunRead,
    RunStatus,
    Severity,
)


class NotFoundError(LookupError):
    pass


class Repository:
    def __init__(self, session: Session):
        self.session = session

    def create_run(
        self, release_version: str, description: str, events: list[GameEvent]
    ) -> RunRead:
        run_id = str(uuid4())
        record = RunRecord(
            id=run_id,
            release_version=release_version,
            description=description,
            status=RunStatus.VALIDATED,
            llm_status="not_requested",
            event_count=len(events),
        )
        record.events = [
            EventRecord(
                event_id=event.event_id,
                timestamp=event.timestamp,
                request_id=event.request_id,
                player_hash=event.player_hash,
                release_version=event.release_version,
                service=event.service,
                event_type=event.event_type,
                severity=event.severity,
                latency_ms=event.latency_ms,
                status_code=event.status_code,
                attributes_json=json.dumps(event.attributes, ensure_ascii=False),
            )
            for event in events
        ]
        self.session.add(record)
        self.session.commit()
        return self._run_to_schema(record, 0)

    def list_runs(self, limit: int = 50) -> list[RunRead]:
        records = self.session.scalars(
            select(RunRecord).order_by(RunRecord.created_at.desc()).limit(limit)
        ).all()
        return [self._run_to_schema(record, len(record.findings)) for record in records]

    def get_run_record(self, run_id: str) -> RunRecord:
        record = self.session.get(RunRecord, run_id)
        if record is None:
            raise NotFoundError(f"run {run_id} not found")
        return record

    def get_run(self, run_id: str) -> RunRead:
        record = self.get_run_record(run_id)
        return self._run_to_schema(record, len(record.findings))

    def get_events(self, run_id: str) -> list[GameEvent]:
        self.get_run_record(run_id)
        records = self.session.scalars(
            select(EventRecord)
            .where(EventRecord.run_id == run_id)
            .order_by(EventRecord.timestamp, EventRecord.event_id)
        ).all()
        return [
            GameEvent(
                event_id=record.event_id,
                timestamp=(
                    record.timestamp.replace(tzinfo=UTC)
                    if record.timestamp.tzinfo is None
                    else record.timestamp
                ),
                request_id=record.request_id,
                player_hash=record.player_hash,
                release_version=record.release_version,
                service=record.service,
                event_type=record.event_type,
                severity=record.severity,
                latency_ms=record.latency_ms,
                status_code=record.status_code,
                attributes=json.loads(record.attributes_json),
            )
            for record in records
        ]

    def replace_findings(
        self, run_id: str, drafts: list[FindingDraft], *, clear_diagnoses: bool = False
    ) -> list[FindingRead]:
        run = self.get_run_record(run_id)
        # Legacy R004 fingerprints only identified the request. Reuse a link
        # only when the new draft cites that old event in the same run.
        timeout_keys = {
            ref.event_id: draft.fingerprint
            for draft in drafts
            if draft.rule_id == TIMEOUT_RULE
            for ref in draft.evidence
        }
        existing: dict[str, deque[FindingRecord]] = defaultdict(deque)
        for record in sorted(run.findings, key=lambda item: (item.created_at, item.id)):
            key = record.fingerprint or self._legacy_fingerprint(record)
            if record.rule_id == TIMEOUT_RULE:
                refs = json.loads(record.evidence_json)
                if len(refs) == 1:
                    key = timeout_keys.get(refs[0]["event_id"], record.id)
            existing[key].append(record)

        for draft in drafts:
            matches = existing.get(draft.fingerprint)
            if not matches and draft.rule_id != TIMEOUT_RULE:
                # Older rows predate fingerprints. Reuse the ID when their rule and title match.
                matches = existing.get(self._legacy_fingerprint(draft))
            evidence = [item.model_dump(mode="json") for item in draft.evidence]
            if matches:
                record = matches.popleft()
                # A thirteenth posting can change the conclusion while all twelve
                # displayed references remain identical. Revisit that decision too.
                changed = (
                    evidence != json.loads(record.evidence_json)
                    or record.title != draft.title
                    or record.category != draft.category
                    or record.severity != draft.severity
                )
                if changed:
                    record.review_status = ReviewStatus.UNREVIEWED
                if changed or clear_diagnoses:
                    # A new analysis may skip the model or use a different one.
                    # The service restores only a matching cache hit or fresh answer.
                    record.diagnosis_json = None
            else:
                record = FindingRecord(id=str(uuid4()), review_status=ReviewStatus.UNREVIEWED)
                run.findings.append(record)
            record.fingerprint = draft.fingerprint
            record.rule_id = draft.rule_id
            record.category = draft.category
            record.title = draft.title
            record.severity = draft.severity
            record.evidence_json = json.dumps(evidence, ensure_ascii=False)

        for unmatched in existing.values():
            for record in unmatched:
                run.findings.remove(record)
        self.session.commit()
        return self.list_findings(run_id)

    def comparison_inputs(
        self, baseline_id: str, candidate_id: str
    ) -> dict[str, tuple[RunStatus, list[FindingRead]]]:
        # Fetch both statuses and their findings in one database snapshot.
        statement = (
            select(RunRecord)
            .where(RunRecord.id.in_([baseline_id, candidate_id]))
            .options(joinedload(RunRecord.findings))
            .execution_options(populate_existing=True)
            .order_by(RunRecord.id)
        )
        runs = self.session.scalars(statement).unique()
        inputs = {
            run.id: (RunStatus(run.status), [self._finding_to_schema(row) for row in run.findings])
            for run in runs
        }
        for run_id in (baseline_id, candidate_id):
            if run_id not in inputs:
                raise NotFoundError(f"run {run_id} not found")
        self._normalize_timeouts(
            [
                item
                for _, findings in inputs.values()
                for item in findings
                if item.rule_id == TIMEOUT_RULE
            ]
        )
        return inputs

    def _normalize_timeouts(self, findings: list[FindingRead]) -> None:
        """Read old and new R004 findings against immutable events without rewriting history."""
        if not findings:
            return
        statement = select(
            EventRecord.run_id,
            EventRecord.event_id,
            EventRecord.player_hash,
            EventRecord.request_id,
        ).where(
            EventRecord.run_id.in_({item.run_id for item in findings}),
            EventRecord.service == "matchmaking",
        )
        keys: dict[tuple[str, str], set[str]] = {
            (item.run_id, ref.event_id): set() for item in findings for ref in item.evidence
        }
        for run_id, event_id, player, request in self.session.execute(statement):
            if (run_id, event_id) in keys:
                keys[run_id, event_id].add(timeout_fingerprint(player, request))
        for item in findings:
            groups = [keys[item.run_id, ref.event_id] for ref in item.evidence]
            if groups and all(len(group) == 1 and group == groups[0] for group in groups):
                item.fingerprint = next(iter(groups[0]))
            else:
                # Missing or conflicting evidence cannot establish a cross-run identity.
                item.fingerprint = finding_fingerprint(TIMEOUT_RULE, f"unverified:{item.id}")

    def list_findings(self, run_id: str) -> list[FindingRead]:
        self.get_run_record(run_id)
        records = self.session.scalars(
            select(FindingRecord)
            .where(FindingRecord.run_id == run_id)
            .order_by(FindingRecord.rule_id, FindingRecord.created_at)
        ).all()
        return [self._finding_to_schema(record) for record in records]

    def get_evidence_timeline(self, finding_id: str) -> list[LogTimelineItem]:
        finding = self.session.get(FindingRecord, finding_id)
        if finding is None:
            raise NotFoundError(f"finding {finding_id} not found")
        evidence = [EvidenceRef.model_validate(item) for item in json.loads(finding.evidence_json)]
        summaries = {item.event_id: item.summary for item in evidence}
        records = self.session.scalars(
            select(EventRecord)
            .where(
                EventRecord.run_id == finding.run_id,
                EventRecord.event_id.in_(summaries),
            )
            .order_by(EventRecord.timestamp, EventRecord.event_id)
        ).all()
        timeline = []
        for record in records:
            attrs = json.loads(record.attributes_json) if record.service == "rewards" else {}
            timeline.append(
                LogTimelineItem(
                    event_id=record.event_id,
                    timestamp=(
                        record.timestamp.replace(tzinfo=UTC)
                        if record.timestamp.tzinfo is None
                        else record.timestamp
                    ),
                    service=record.service,
                    event_type=record.event_type,
                    request_id=record.request_id,
                    summary=summaries[record.event_id],
                    claim_instance_id=reward_id(attrs.get("claim_instance_id")),
                    entry_id=reward_id(attrs.get("entry_id")),
                    amount=reward_amount(attrs.get("amount")),
                )
            )
        return timeline

    def update_diagnosis(self, finding_id: str, diagnosis: Diagnosis) -> FindingRead:
        record = self.session.get(FindingRecord, finding_id)
        if record is None:
            raise NotFoundError(f"finding {finding_id} not found")
        record.diagnosis_json = diagnosis.model_dump_json()
        self.session.commit()
        return self._finding_to_schema(record)

    def update_feedback(self, finding_id: str, status: ReviewStatus) -> FindingRead:
        record = self.session.get(FindingRecord, finding_id)
        if record is None:
            raise NotFoundError(f"finding {finding_id} not found")
        record.review_status = status
        self.session.commit()
        return self._finding_to_schema(record)

    def update_run_status(self, run_id: str, status: RunStatus, llm_status: str) -> RunRead:
        record = self.get_run_record(run_id)
        record.status = status
        record.llm_status = llm_status
        self.session.commit()
        return self._run_to_schema(record, len(record.findings))

    def get_cache(self, cache_key: str) -> Diagnosis | None:
        record = self.session.get(LLMCacheRecord, cache_key)
        return Diagnosis.model_validate_json(record.response_json) if record else None

    def put_cache(
        self,
        *,
        cache_key: str,
        model: str,
        prompt_version: str,
        diagnosis: Diagnosis,
        latency_ms: int,
        input_tokens: int,
        output_tokens: int,
        estimated_cost_cny: float,
    ) -> None:
        self.session.merge(
            LLMCacheRecord(
                cache_key=cache_key,
                model=model,
                prompt_version=prompt_version,
                response_json=diagnosis.model_dump_json(),
                latency_ms=latency_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost_cny=estimated_cost_cny,
            )
        )
        self.session.commit()

    @staticmethod
    def _run_to_schema(record: RunRecord, finding_count: int) -> RunRead:
        created_at = record.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return RunRead(
            id=record.id,
            release_version=record.release_version,
            description=record.description,
            status=record.status,
            llm_status=record.llm_status,
            event_count=record.event_count,
            finding_count=finding_count,
            created_at=created_at,
        )

    @staticmethod
    def _legacy_fingerprint(record: FindingRecord | FindingDraft) -> str:
        return finding_fingerprint(record.rule_id, f"legacy\x1f{record.category}\x1f{record.title}")

    @staticmethod
    def _finding_to_schema(record: FindingRecord) -> FindingRead:
        created_at = record.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return FindingRead(
            id=record.id,
            run_id=record.run_id,
            fingerprint=record.fingerprint or Repository._legacy_fingerprint(record),
            rule_id=record.rule_id,
            category=record.category,
            title=record.title,
            severity=Severity(record.severity),
            evidence=[
                EvidenceRef.model_validate(item) for item in json.loads(record.evidence_json)
            ],
            diagnosis=(
                Diagnosis.model_validate_json(record.diagnosis_json)
                if record.diagnosis_json
                else None
            ),
            review_status=ReviewStatus(record.review_status),
            created_at=created_at,
        )
