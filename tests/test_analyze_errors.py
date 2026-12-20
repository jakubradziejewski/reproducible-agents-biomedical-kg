"""Tests for src/analyze_errors.py."""
import pandas as pd
import pytest

from analyze_errors import (categorise, error_table, load_questions, load_schema, main,
                            recovered, summary)

QUESTIONS = load_questions()
SCHEMA = load_schema()
Q03_GOLD = QUESTIONS["q03"]["gold_result"]
GOOD_QUERY = ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene)<-[:ASSOCIATES_DaG]-"
              "(d:Disease {name:'endogenous depression'}) RETURN c.name, g.name")


def step(query, rows=None, error=None):
    if error:
        return {"tool": "run_cypher", "cypher": query, "result": {"error": error}}
    columns = list(rows[0]) if rows else []
    return {"tool": "run_cypher", "cypher": query,
            "result": {"columns": columns, "rows": rows, "total_rows": len(rows), "truncated": False}}


def failed_run(**kw):
    rows = [{"c.name": "Bupropion", "g.name": "CYP2D6"}]
    rec = {
        "model": "m", "condition": "baseline", "qid": "q03", "rep": 0, "exact": False,
        "stop_reason": "final_answer", "final_answer": '[{"compound":"Bupropion","gene":"CYP2D6"}]',
        "answer_parse_error": None, "precision": 1.0, "recall": 0.25,
        "pred_rows": [{"compound": "Bupropion", "gene": "CYP2D6"}],
        "final_cypher": GOOD_QUERY, "steps": [step(GOOD_QUERY, rows)],
    }
    rec.update(kw)
    return rec


def cat(run):
    return categorise(run, QUESTIONS[run["qid"]], SCHEMA)


def test_ran_out_of_turns_is_1a():
    run = failed_run(stop_reason="max_model_turns", final_answer=None,
                     answer_parse_error="Final answer contains no parseable JSON array.")
    assert cat(run)[0] == "1a"


def test_1a_stuck_on_cypher_errors_or_kept_exploring():
    errors = [step("MATCH (x) RETURN y", error="Variable `y` not defined")] * 3
    stuck = failed_run(stop_reason="max_model_turns", final_answer=None,
                       answer_parse_error="no array", steps=[step(GOOD_QUERY, [])] + errors)
    exploring = failed_run(stop_reason="max_model_turns", final_answer=None,
                           answer_parse_error="no array", steps=errors[:1] + [step(GOOD_QUERY, [])] * 3)
    assert cat(stuck) == ("1a", "stuck on Cypher errors")
    assert cat(exploring) == ("1a", "kept exploring")


def test_empty_answer_is_1b():
    run = failed_run(stop_reason="empty_model_response", final_answer="",
                     answer_parse_error="Final answer contains no parseable JSON array.")
    assert cat(run)[0] == "1b"


def test_positional_arrays_are_2a():
    run = failed_run(qid="q01", final_answer='[["Ketamine",true,0]]', pred_rows=[],
                     answer_parse_error="Final answer must be a JSON array of row objects.")
    assert cat(run)[0] == "2a"


def test_wrong_field_count_is_2b():
    run = failed_run(final_answer='[{"compound":"Bupropion"}]', pred_rows=[],
                     answer_parse_error="Each answer row must contain exactly 2 requested fields.")
    assert cat(run)[0] == "2b"


def test_prose_is_2b():
    run = failed_run(final_answer="Bupropion binds CYP2D6.", pred_rows=[],
                     answer_parse_error="Final answer contains no parseable JSON array.")
    assert cat(run)[0] == "2b"


def test_invented_relationship_is_3a():
    query = "MATCH (c:Compound)-[:BINDS]->(g:Gene) RETURN c.name, g.name"
    run = failed_run(final_cypher=query, steps=[step(query, [])])
    assert cat(run)[0] == "3a"


def test_relationship_against_schema_direction_is_3a():
    query = "MATCH (c:Compound)<-[:BINDS_CbG]-(g:Gene) RETURN c.name, g.name"
    run = failed_run(final_cypher=query, steps=[step(query, [])])
    assert cat(run)[0] == "3a"


def test_answer_hard_coded_in_the_query_is_3b():
    query = ("MATCH (c:Compound {name: 'Ketamine'}) RETURN c.name AS name, true AS in_graph, "
             "0 AS number_of_direct_edges UNION ALL MATCH (c:Compound {name: 'Esketamine'}) "
             "RETURN c.name AS name, true AS in_graph, 0 AS number_of_direct_edges")
    run = failed_run(qid="q01", final_cypher=query,
                     steps=[step(query, [{"name": "Ketamine", "in_graph": True, "n": 0}])])
    assert cat(run)[0] == "3b"


def test_literal_next_to_a_graph_pattern_is_not_3b():
    query = GOOD_QUERY.replace("RETURN c.name, g.name", "RETURN c.name, g.name, 1 AS one")
    assert cat(failed_run(final_cypher=query))[0] != "3b"


def test_gold_rows_seen_but_not_answered_is_4():
    gold_as_result = [{"c.name": r["compound"], "g.name": r["gene"]} for r in Q03_GOLD]
    run = failed_run(steps=[step(GOOD_QUERY, gold_as_result)])
    assert cat(run)[0] == "4"


def test_first_match_wins():
    query = "MATCH (c:Compound)-[:BINDS]->(g:Gene) RETURN c.name, g.name"
    run = failed_run(stop_reason="max_model_turns", final_answer=None, answer_parse_error="no array",
                     final_cypher=query, steps=[step(query, [])])
    assert cat(run)[0] == "1a"


def test_draft_label_from_precision_and_recall():
    assert cat(failed_run(precision=1.0, recall=0.25)) == ("3c/3d/5", "missing rows")
    assert cat(failed_run(precision=0.5, recall=1.0)) == ("3c/3d/5", "extra rows")
    assert cat(failed_run(precision=0.5, recall=0.5)) == ("3c/3d/5", "extra and missing rows")


def test_recovered_means_a_cypher_error_and_still_exact():
    err = step("MATCH (x) RETURN y", error="Variable `y` not defined")
    assert recovered(failed_run(exact=True, steps=[err, step(GOOD_QUERY, [])]))
    assert not recovered(failed_run(exact=True, steps=[step(GOOD_QUERY, [])]))
    assert not recovered(failed_run(exact=False, steps=[err]))


def test_exact_runs_never_appear():
    runs = [failed_run(rep=0), failed_run(rep=1, exact=True)]
    table = error_table(runs, QUESTIONS, SCHEMA)
    assert list(table["rep"]) == [0]


def test_manual_category_replaces_the_automatic_one():
    runs = [failed_run(rep=0), failed_run(rep=1)]
    table = error_table(runs, QUESTIONS, SCHEMA)
    table.loc[table["rep"] == 1, "manual_category"] = "5"
    counts = summary(table)
    assert counts.loc["3c/3d/5", "m"] == 1
    assert counts.loc["5", "m"] == 1


def test_previous_manual_labels_are_kept():
    runs = [failed_run(rep=0), failed_run(rep=1)]
    previous = error_table(runs, QUESTIONS, SCHEMA)
    previous.loc[previous["rep"] == 1, ["manual_category", "note"]] = ["3c", "used CONTAINS"]
    table = error_table(runs, QUESTIONS, SCHEMA, previous=previous)
    row = table[table["rep"] == 1].iloc[0]
    assert (row["manual_category"], row["note"]) == ("3c", "used CONTAINS")
    assert table[table["rep"] == 0].iloc[0]["manual_category"] == ""


# --- real logs -----------------------------------------------------------------------------

def test_real_logs_one_row_per_failed_run_and_rerun_keeps_manual_work(tmp_path):
    main(["--out-dir", str(tmp_path)])
    path = tmp_path / "errors.csv"
    table = pd.read_csv(path, keep_default_na=False)
    assert len(table) == 153
    first = table.index[0]
    table.loc[first, ["manual_category", "note"]] = ["5", "q02 gold may be ambiguous"]
    table.to_csv(path, index=False)

    main(["--out-dir", str(tmp_path)])
    again = pd.read_csv(path, keep_default_na=False)
    assert len(again) == 153
    key = ["model", "condition", "qid", "rep"]
    row = again.merge(table.loc[[first], key], on=key).iloc[0]
    assert (row["manual_category"], row["note"]) == ("5", "q02 gold may be ambiguous")


def test_a_model_without_failed_runs_gets_a_column_of_zeros():
    runs = [failed_run(rep=0), failed_run(model="perfect", exact=True)]
    counts = summary(error_table(runs, QUESTIONS, SCHEMA), runs)
    assert counts["perfect"].sum() == 0
    assert counts.loc["3c/3d/5", "m"] == 1
