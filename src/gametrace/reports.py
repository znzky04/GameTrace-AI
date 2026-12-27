import json

from gametrace.log_models import LOG_LIMIT
from gametrace.rule_template import template_diagnosis
from gametrace.schemas import FindingRead, RunRead


def report_json(run: RunRead, findings: list[FindingRead]) -> dict:
    return {
        "verdict": "INCONCLUSIVE",
        "reason": LOG_LIMIT,
        "run": run.model_dump(mode="json"),
        "findings": [finding.model_dump(mode="json") for finding in findings],
        "rule_templates": {
            finding.id: template_diagnosis(finding).model_dump(mode="json") for finding in findings
        },
    }


def report_markdown(run: RunRead, findings: list[FindingRead]) -> str:
    lines = [
        f"# GameTrace report: {run.release_version}",
        "",
        f"- Run ID: `{run.id}`",
        f"- Status: `{run.status}`",
        f"- LLM status: `{run.llm_status}`",
        f"- Events: {run.event_count}",
        f"- Findings: {len(findings)}",
        "",
        f"**INCONCLUSIVE** · {LOG_LIMIT}",
        "",
    ]
    if not findings:
        if run.status in {"completed", "degraded"}:
            lines.append("No rule findings were detected.")
        else:
            lines.append("Rule analysis is incomplete.")
    for finding in findings:
        lines.extend(
            [
                f"## {finding.title}",
                "",
                f"- Rule: `{finding.rule_id}`",
                f"- Fingerprint: `{finding.fingerprint}`",
                f"- Category: `{finding.category}`",
                f"- Severity: `{finding.severity}`",
                f"- Review: `{finding.review_status}`",
                "",
                "### Evidence",
                "",
            ]
        )
        lines.extend(
            f"- `{item.event_id}` · `{item.field}` — {item.summary}" for item in finding.evidence
        )
        reference = template_diagnosis(finding)
        lines.extend(["", "### Rule template", "", reference.root_cause, ""])
        lines.extend(f"- {test}" for test in reference.suggested_tests)
        if finding.diagnosis:
            lines.extend(
                [
                    "",
                    "### AI diagnosis",
                    "",
                    finding.diagnosis.root_cause,
                    f"Evidence: {', '.join(finding.diagnosis.evidence_ids)}",
                    "",
                    f"Confidence: `{finding.diagnosis.confidence}`",
                    "",
                    "Suggested regression tests:",
                    "",
                ]
            )
            lines.extend(f"- {item}" for item in finding.diagnosis.suggested_tests)
        lines.append("")
    return "\n".join(lines)


def pretty_json_report(run: RunRead, findings: list[FindingRead]) -> str:
    return json.dumps(report_json(run, findings), ensure_ascii=False, indent=2)
