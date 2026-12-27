from gametrace.evaluation import build_dataset, evaluate_baseline


def test_dataset_has_sixty_balanced_cases():
    cases = build_dataset()
    assert len(cases) == 60
    assert {
        category: sum(case.category == category for case in cases)
        for category in {"normal", "known_failure", "boundary_invalid", "adversarial"}
    } == {
        "normal": 15,
        "known_failure": 15,
        "boundary_invalid": 15,
        "adversarial": 15,
    }


def test_rule_baseline_matches_synthetic_ground_truth():
    result = evaluate_baseline()
    assert result["rule_precision"] == 1.0
    assert result["rule_recall"] == 1.0
    assert result["exact_case_accuracy"] == 1.0
