"""Regression guard: engine vs injected ground truth on generated months."""
import pytest

from evaluation.evaluate import evaluate_dir
from generator.generate import generate


@pytest.mark.parametrize("seed", [7, 21, 42])
def test_recall_and_no_invented_amount_issues(tmp_path, seed):
    generate(seed, "2026-11", tmp_path)
    r = evaluate_dir(tmp_path)
    assert r["recall_pct"] >= 95
    assert r["invented_amount_issues"] == 0
