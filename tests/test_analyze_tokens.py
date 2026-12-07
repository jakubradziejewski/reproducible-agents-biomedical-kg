"""Tests for src/analyze_tokens.py."""
import math

import pandas as pd
import pytest

from analyze_tokens import main, plot_tokens, plot_tradeoff, token_table


def runs_for(model, condition, tokens, exact):
    return [{"model": model, "condition": condition, "qid": "q01", "rep": i,
             "tokens": t, "exact": e} for i, (t, e) in enumerate(zip(tokens, exact))]


def row(table, model, condition):
    return table[(table["model"] == model) & (table["condition"] == condition)].iloc[0]


def test_median_tokens_per_model_and_condition():
    runs = (runs_for("a", "baseline", [100, 300, 200], [True] * 3)
            + runs_for("a", "t2css", [1000, 10, 400, 500], [True] * 4)
            + runs_for("b", "baseline", [7], [False]))
    table = token_table(runs)
    assert row(table, "a", "baseline")["median_tokens"] == 200
    assert row(table, "a", "t2css")["median_tokens"] == 450
    assert row(table, "b", "baseline")["median_tokens"] == 7


def test_changes_against_the_same_models_baseline():
    runs = (runs_for("a", "baseline", [1000] * 50, [True] * 45 + [False] * 5)
            + runs_for("a", "cygnet", [1500] * 50, [True] * 48 + [False] * 2))
    r = row(token_table(runs), "a", "cygnet")
    assert r["token_change_pct"] == pytest.approx(50.0)
    assert r["exact_change_pp"] == pytest.approx(6.0)
    assert math.isnan(row(token_table(runs), "a", "baseline")["token_change_pct"])


def test_missing_condition_has_no_dot_and_zero_baseline_does_not_crash(tmp_path):
    runs = (runs_for("a", "baseline", [1000], [True]) + runs_for("a", "t2css", [2000], [True])
            + runs_for("z", "baseline", [0], [True]) + runs_for("z", "cygnet", [10], [False]))
    table = token_table(runs)
    dots = plot_tradeoff(table, tmp_path / "t.png")
    assert set(dots) == {("a", "t2css")}
    assert math.isnan(row(table, "z", "cygnet")["token_change_pct"])


def test_written_numbers_are_the_plotted_ones_and_claude_is_flagged(tmp_path):
    runs = (runs_for("qwen", "baseline", [1000, 1200], [True, False])
            + runs_for("qwen", "t2css", [900, 1100], [True, True])
            + runs_for("claude-opus", "baseline", [20000], [True])
            + runs_for("claude-opus", "cygnet", [30000], [True]))
    table = token_table(runs)
    bars = plot_tokens(table, tmp_path / "a.png")
    dots = plot_tradeoff(table, tmp_path / "b.png")
    for _, r in table.iterrows():
        assert bars[(r["model"], r["condition"])] == r["median_tokens"]
    assert dots[("qwen", "t2css")] == (row(table, "qwen", "t2css")["token_change_pct"],
                                       row(table, "qwen", "t2css")["exact_change_pp"])
    flags = dict(zip(table["model"], table["via_claude_code"]))
    assert flags == {"qwen": False, "claude-opus": True}


def test_main_writes_both_pngs_and_the_csv(tmp_path):
    main(["--out-dir", str(tmp_path)])
    for name in ("tokens_per_run.png", "tokens_vs_accuracy.png", "tokens.csv"):
        assert (tmp_path / name).stat().st_size > 0
    table = pd.read_csv(tmp_path / "tokens.csv")
    assert len(table) == 32
