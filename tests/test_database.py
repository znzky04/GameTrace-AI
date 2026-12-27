import sqlite3

from sqlalchemy import inspect

from gametrace.database import FindingRecord, RunRecord, build_session_factory, create_schema
from gametrace.log_analysis import analyze_logs
from gametrace.repository import Repository
from gametrace.reward_replay import RELEASES, simulate_reward
from gametrace.rule_template import template_diagnosis
from gametrace.rules import detect_duplicate_rewards as legacy_rewards
from gametrace.schemas import EvidenceRef, FindingDraft, GameEvent, ReviewStatus, RunStatus


def test_legacy_sqlite_database_gets_additive_fingerprint_migration(tmp_path):
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE findings (
                id VARCHAR(36) PRIMARY KEY,
                run_id VARCHAR(36) NOT NULL,
                rule_id VARCHAR(64) NOT NULL,
                category VARCHAR(64) NOT NULL,
                title VARCHAR(200) NOT NULL,
                severity VARCHAR(16) NOT NULL,
                evidence_json TEXT NOT NULL,
                diagnosis_json TEXT,
                review_status VARCHAR(16) NOT NULL,
                created_at DATETIME NOT NULL
            )
            """
        )

    session_factory = build_session_factory(f"sqlite:///{database_path}")
    create_schema(session_factory)
    columns = {
        column["name"] for column in inspect(session_factory.kw["bind"]).get_columns("findings")
    }
    assert "fingerprint" in columns

    with session_factory() as session:
        session.add(
            RunRecord(
                id="legacy-run",
                release_version="1.0.0",
                description="legacy data",
                status=RunStatus.COMPLETED,
                llm_status="skipped",
                event_count=0,
            )
        )
        session.add(
            FindingRecord(
                id="legacy-finding",
                run_id="legacy-run",
                fingerprint=None,
                rule_id="R005_VERSION_MISMATCH",
                category="version_anomaly",
                title="Legacy version anomaly",
                severity="warning",
                evidence_json="[]",
                diagnosis_json=None,
                review_status="unreviewed",
            )
        )
        session.commit()
        finding = Repository(session).list_findings("legacy-run")[0]
        assert len(finding.fingerprint) == 64
        repo = Repository(session)
        repo.update_feedback(finding.id, ReviewStatus.ACCEPTED)
        draft = FindingDraft.model_validate(
            {**finding.model_dump(include=set(FindingDraft.model_fields)), "fingerprint": "b" * 64}
        )
        reconciled = repo.replace_findings("legacy-run", [draft])[0]
        assert reconciled.id == finding.id
        assert reconciled.fingerprint == draft.fingerprint
        assert reconciled.review_status == ReviewStatus.ACCEPTED


def test_updated_evidence_keeps_finding_link_and_requires_review(tmp_path):
    factory = build_session_factory(f"sqlite:///{tmp_path / 'test.db'}")
    create_schema(factory)
    evidence = EvidenceRef(event_id="evt-1", field="quest_id", summary="one reward on record")
    draft = FindingDraft(
        fingerprint="a" * 64,
        rule_id="R001_DUPLICATE_REWARD",
        title="Repeated reward",
        category="duplicate_reward",
        severity="critical",
        evidence=[evidence],
    )
    with factory() as session:
        repo = Repository(session)
        run = repo.create_run("1.0.0", "", [])
        old = repo.replace_findings(run.id, [draft])[0]
        repo.update_feedback(old.id, ReviewStatus.ACCEPTED)
        updated_draft = draft.model_copy(
            update={"evidence": [evidence.model_copy(update={"event_id": "evt-2"})]}
        )
        updated = repo.replace_findings(run.id, [updated_draft])[0]
        assert updated.id == old.id
        assert updated.review_status == ReviewStatus.UNREVIEWED
        assert updated.evidence[0].event_id == "evt-2"
        repo.update_feedback(updated.id, ReviewStatus.ACCEPTED)
        changed = updated_draft.model_copy(update={"title": "Conflicting posting evidence"})
        assert repo.replace_findings(run.id, [changed])[0].review_status == ReviewStatus.UNREVIEWED
        assert not repo.replace_findings(run.id, [])


def test_reanalyzing_legacy_reward_keeps_link_but_invalidates_review_and_diagnosis():
    factory = build_session_factory("sqlite://")
    create_schema(factory)
    raw, _ = simulate_reward("bad")
    events = [GameEvent.model_validate_json(line) for line in raw.splitlines()]
    with factory() as session:
        repo = Repository(session)
        run = repo.create_run(RELEASES["bad"], "legacy", events)
        (old,) = repo.replace_findings(run.id, legacy_rewards(events))
        repo.update_feedback(old.id, ReviewStatus.ACCEPTED)
        repo.update_diagnosis(old.id, template_diagnosis(old))

        drafts = analyze_logs(events, run.release_version)
        (current,) = repo.replace_findings(run.id, drafts)
        assert (current.id, current.fingerprint) == (old.id, old.fingerprint)
        assert current.review_status == ReviewStatus.UNREVIEWED
        assert current.diagnosis is None
        assert "entry-1" in current.evidence[0].summary

        repo.update_feedback(current.id, ReviewStatus.REJECTED)
        diagnosis = template_diagnosis(current)
        repo.update_diagnosis(current.id, diagnosis)
        (unchanged,) = repo.replace_findings(run.id, drafts)
        assert unchanged.review_status == ReviewStatus.REJECTED
        assert unchanged.diagnosis == diagnosis
