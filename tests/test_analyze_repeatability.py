"""Tests for src/analyze_repeatability.py."""
import json
from collections import Counter

import pytest

from analyze_repeatability import answer_sources, distinct_counts, load_runs


def run(query, sig="s1", model="m", condition="baseline", qid="q01", rep=0, steps=None,
        pred_rows=None, **extra):
    rec = {
        "model": model, "condition": condition, "qid": qid, "rep": rep,
        "final_cypher": query, "result_sig": sig, "exact": True, "answer_parse_error": None,
        "pred_rows": pred_rows if pred_rows is not None else [{"name": "A"}],
        "steps": steps if steps is not None else [
            {"tool": "run_cypher", "cypher": query, "result": {"columns": ["name"],
             "rows": [{"name": "A"}], "total_rows": 1, "truncated": False}}],
    }
    rec.update(extra)
    return rec


def test_made_up_group_gives_the_expected_count_per_level():
    runs = [
        run("MATCH (c:Compound) RETURN c.name AS name", "s1", rep=0),
        run("match (c:Compound)\nreturn c.name as name", "s1", rep=1),
        run("MATCH (x:Compound) RETURN x.name AS compound", "s2", rep=2),
    ]
    row = distinct_counts(runs).iloc[0]
    assert [row[f"L{lv}"] for lv in range(6)] == [3, 2, 1, 1, 1, 2]
    assert row["n_runs"] == 3


def test_groups_never_mix_models_or_conditions():
    q = "MATCH (c:Compound) RETURN c.name"
    runs = [run(q, model=m, condition=c) for m in ("a", "b") for c in ("baseline", "t2css")]
    table = distinct_counts(runs)
    assert len(table) == 4
    assert set(table["n_runs"]) == {1}


def test_runs_with_an_infra_error_are_left_out(tmp_path):
    path = tmp_path / "log.jsonl"
    good = run("MATCH (c:Compound) RETURN c.name")
    bad = run("MATCH (c:Compound) RETURN c.name", rep=1, infra_error="ConnectionError")
    path.write_text(json.dumps(good) + "\n" + json.dumps(bad) + "\n", encoding="utf-8")
    assert [r["rep"] for r in load_runs([path])] == [0]


def test_a_run_without_a_successful_query_is_counted():
    runs = [run("MATCH (c:Compound) RETURN c.name", rep=0), run(None, rep=1, steps=[])]
    row = distinct_counts(runs).iloc[0]
    assert row["n_no_query"] == 1
    assert row["L0"] == 2


def test_answer_from_an_earlier_step_is_flagged():
    first = {"tool": "run_cypher", "cypher": "MATCH (c:Compound) RETURN c.name",
             "result": {"columns": ["c.name"], "rows": [{"c.name": "Ketamine"}, {"c.name": "Bupropion"}],
                        "total_rows": 2, "truncated": False}}
    last = {"tool": "run_cypher", "cypher": "MATCH (d:Disease) RETURN d.name",
            "result": {"columns": ["d.name"], "rows": [{"d.name": "vitiligo"}],
                       "total_rows": 1, "truncated": False}}
    r = run(last["cypher"], steps=[first, last],
            pred_rows=[{"name": "bupropion"}, {"name": "Ketamine"}])
    assert answer_sources(r) == {"final_is_source": False, "any_step_is_source": True}


def test_answer_from_the_last_step_with_columns_in_another_order():
    last = {"tool": "run_cypher", "cypher": "MATCH ... RETURN g.name, c.name",
            "result": {"columns": ["g", "c"], "rows": [{"g": "CYP2D6", "c": "Bupropion"}],
                       "total_rows": 1, "truncated": False}}
    r = run(last["cypher"], steps=[last], pred_rows=[{"compound": "Bupropion", "gene": "CYP2D6"}])
    assert answer_sources(r) == {"final_is_source": True, "any_step_is_source": True}


def test_an_answer_no_query_returned_is_flagged_twice():
    r = run("MATCH (c:Compound) RETURN c.name", pred_rows=[{"name": "Z"}])
    assert answer_sources(r) == {"final_is_source": False, "any_step_is_source": False}


def test_a_failed_query_is_not_a_source():
    err = {"tool": "run_cypher", "cypher": "MATCH (c) RETURN c.nme", "result": {"error": "boom"}}
    r = run(None, steps=[err], pred_rows=[])
    assert answer_sources(r) == {"final_is_source": False, "any_step_is_source": False}


# --- real logs -----------------------------------------------------------------------------

@pytest.fixture(scope="module")
def real_runs():
    return load_runs()


def test_reads_the_main_logs_only(real_runs):
    assert len(real_runs) == 1600
    per_group = Counter((r["model"], r["condition"], r["qid"]) for r in real_runs)
    assert len(per_group) == 160 and set(per_group.values()) == {10}


def test_real_logs_l0_and_l5_as_measured(real_runs):
    table = distinct_counts(real_runs)
    assert round(table["L0"].mean(), 2) == 4.53
    assert round(table["L5"].mean(), 2) == 1.14
