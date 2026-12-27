"""Deterministic triage text for the five GameTrace rules."""

from gametrace.schemas import Diagnosis, FindingDraft, FindingRead

CHECKS = {
    "duplicate_reward": (
        "Replay two requests for the same player, quest, and claim instance. "
        "Check that the ledger posts the reward once for that claim, and posts the next day's "
        "separate claim once."
    ),
    "inventory_inconsistency": (
        "Replay a debit and its commit with the same request ID. Check that the alert clears. "
        "Remove the commit and check that the alert returns."
    ),
    "auth_failure_spike": (
        "Replay three failed and three successful sign-ins. Check the alert at 50 percent. "
        "Add one successful sign-in and check that the alert clears."
    ),
    "matchmaking_timeout": (
        "Replay a completed match with waits of 30,000 and 30,001 ms. "
        "Check that only the second event triggers the alert."
    ),
    "version_anomaly": (
        "Compare each cited event's release_version with the run version. "
        "Replay matching versions and check that the mismatch alert clears."
    ),
}


def template_diagnosis(finding: FindingRead | FindingDraft) -> Diagnosis:
    """Use only the rule result available to the model, without inspecting human labels."""
    return Diagnosis(
        fault_category=finding.category,
        root_cause=f"{finding.title}. The underlying cause requires further evidence.",
        evidence_ids=[ref.event_id for ref in finding.evidence],
        confidence="low",
        suggested_tests=[CHECKS[finding.category]],
    )
