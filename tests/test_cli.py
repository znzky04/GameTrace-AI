import json
from pathlib import Path

import pytest

from gametrace.cli import main


def test_evaluate_llm_defaults_to_dry_run(tmp_path: Path):
    details = tmp_path / "details.jsonl"
    summary = tmp_path / "summary.json"

    main(
        [
            "evaluate-llm",
            "--dataset",
            "evals/llm_cases.json",
            "--details-output",
            str(details),
            "--summary-output",
            str(summary),
            "--max-cases",
            "2",
        ]
    )

    payload = json.loads(summary.read_text(encoding="utf-8"))
    assert payload["run_mode"] == "dry_run"
    assert payload["selected_case_count"] == 2
    assert payload["attempted_case_count"] == 0
    assert payload["is_publishable"] is False
    assert len(details.read_text(encoding="utf-8").splitlines()) == 2


def test_live_evaluation_requires_explicit_confirmation():
    with pytest.raises(SystemExit):
        main(["evaluate-llm", "--live"])


def test_live_evaluation_rejects_unknown_zero_pricing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GAMETRACE_LLM_API_KEY", "test-key")
    monkeypatch.setenv("GAMETRACE_LLM_BASE_URL", "https://models.example/v1")
    monkeypatch.setenv("GAMETRACE_LLM_MODEL", "test-model")
    monkeypatch.setenv("GAMETRACE_LLM_INPUT_CNY_PER_MILLION_TOKENS", "0")
    monkeypatch.setenv("GAMETRACE_LLM_OUTPUT_CNY_PER_MILLION_TOKENS", "0")

    with pytest.raises(SystemExit):
        main(["evaluate-llm", "--live", "--confirm-live", "--max-cases", "1"])


@pytest.mark.parametrize("option", ["--max-cases", "--max-budget-cny"])
def test_evaluate_llm_rejects_negative_limits(option: str):
    with pytest.raises(SystemExit):
        main(["evaluate-llm", option, "-1"])
