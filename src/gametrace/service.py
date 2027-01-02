from gametrace.config import Settings
from gametrace.llm import DiagnosisClient, LLMError
from gametrace.log_analysis import analyze_logs
from gametrace.log_models import LogComparison
from gametrace.metering import BillingStop
from gametrace.repository import Repository
from gametrace.schemas import (
    AnalyzeResponse,
    ComparisonEntry,
    FindingRead,
    ReviewStatus,
    RunStatus,
)

COMPARABLE_STATES = frozenset({RunStatus.COMPLETED, RunStatus.DEGRADED})


class ComparisonNotReadyError(ValueError):
    def __init__(self, role: str, run_id: str, state: RunStatus):
        self.run_id = run_id
        super().__init__(f"The {role} run is {state.value}. Finish its rule analysis to compare.")


class AnalysisService:
    def __init__(
        self,
        repository: Repository,
        settings: Settings,
        llm_client: DiagnosisClient | None,
    ):
        self.repository = repository
        self.settings = settings
        self.llm_client = llm_client

    async def analyze(self, run_id: str, *, use_llm: bool) -> AnalyzeResponse:
        run = self.repository.get_run(run_id)
        self.repository.update_run_status(run_id, RunStatus.ANALYZING, "pending")
        events = self.repository.get_events(run_id)
        drafts = analyze_logs(events, run.release_version)
        findings = self.repository.replace_findings(run_id, drafts, clear_diagnoses=True)

        if not use_llm:
            updated = self.repository.update_run_status(run_id, RunStatus.COMPLETED, "skipped")
            return AnalyzeResponse(run=updated, findings=findings)
        if not findings:
            updated = self.repository.update_run_status(run_id, RunStatus.COMPLETED, "no_findings")
            return AnalyzeResponse(run=updated, findings=[])
        if self.llm_client is None:
            updated = self.repository.update_run_status(
                run_id, RunStatus.DEGRADED, "not_configured"
            )
            return AnalyzeResponse(run=updated, findings=findings)

        llm_status = "completed"
        for finding in findings:
            cache_key = self.llm_client.cache_key(finding, events)
            diagnosis = self.repository.get_cache(cache_key)
            if diagnosis is None:
                if self.settings.llm_budget_cny <= 0:
                    llm_status = "budget_exhausted"
                    continue
                if not self.settings.llm_prices_configured:
                    llm_status = "prices_missing"
                    continue
                if llm_status != "completed":
                    continue
                try:
                    result = await self.llm_client.diagnose(finding, events)
                except BillingStop as exc:
                    llm_status = str(exc)
                    continue
                except LLMError as exc:
                    llm_status = f"degraded:{exc.__class__.__name__}"
                    continue
                if result.estimated_cost_cny is None or not result.usage_complete:
                    llm_status = "cost_unknown"
                    continue
                diagnosis = result.diagnosis
                self.repository.put_cache(
                    cache_key=cache_key,
                    model=self.llm_client.model,
                    prompt_version=self.llm_client.prompt_version,
                    diagnosis=diagnosis,
                    latency_ms=result.latency_ms,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    estimated_cost_cny=result.estimated_cost_cny,
                )
            self.repository.update_diagnosis(finding.id, diagnosis)

        final_status = RunStatus.COMPLETED if llm_status == "completed" else RunStatus.DEGRADED
        updated = self.repository.update_run_status(run_id, final_status, llm_status)
        return AnalyzeResponse(run=updated, findings=self.repository.list_findings(run_id))

    def compare(self, baseline_run_id: str, candidate_run_id: str) -> LogComparison:
        inputs = self.repository.comparison_inputs(baseline_run_id, candidate_run_id)
        for role, run_id in (("baseline", baseline_run_id), ("candidate", candidate_run_id)):
            state, _ = inputs[run_id]
            if state not in COMPARABLE_STATES:
                raise ComparisonNotReadyError(role, run_id, state)
        _, baseline = inputs[baseline_run_id]
        _, candidate = inputs[candidate_run_id]
        baseline_map = {item.fingerprint: item for item in baseline}
        candidate_map = {item.fingerprint: item for item in candidate}
        baseline_keys = set(baseline_map)
        candidate_keys = set(candidate_map)

        return LogComparison(
            baseline_run_id=baseline_run_id,
            candidate_run_id=candidate_run_id,
            candidate_only=[
                self._comparison_entry(None, candidate_map[key])
                for key in sorted(candidate_keys - baseline_keys)
            ],
            baseline_only=[
                self._comparison_entry(baseline_map[key], None)
                for key in sorted(baseline_keys - candidate_keys)
            ],
            observed_both=[
                self._comparison_entry(baseline_map[key], candidate_map[key])
                for key in sorted(baseline_keys & candidate_keys)
            ],
        )

    @staticmethod
    def _comparison_entry(
        baseline: FindingRead | None, candidate: FindingRead | None
    ) -> ComparisonEntry:
        current = candidate or baseline
        assert current is not None
        return ComparisonEntry(
            fingerprint=current.fingerprint,
            finding_id=current.id,
            category=current.category,
            rule_id=current.rule_id,
            title=current.title,
            severity=current.severity,
            baseline_severity=baseline.severity if baseline else None,
            candidate_severity=candidate.severity if candidate else None,
            severity_changed=(
                baseline is not None
                and candidate is not None
                and baseline.severity != candidate.severity
            ),
        )

    def set_feedback(self, finding_id: str, status: str) -> FindingRead:
        return self.repository.update_feedback(finding_id, ReviewStatus(status))
