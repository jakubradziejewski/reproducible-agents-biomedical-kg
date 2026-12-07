"""When a run is wrong, where in the pipeline did it go wrong?

Each failed run (exact == False) gets the first category that matches:

  1  No answer       1a ran out of turns (stuck on Cypher errors / kept exploring)
                     1b empty response
  2  Format          2a positional arrays   2b wrong field count / prose
  3  Wrong data      3a invented schema (validate.check_vocabulary / check_direction fail
                        on the final query)
                     3b answer hard-coded in the query (literals in RETURN, no graph pattern)
                     3c wrong entity or filter   3d wrong logic (OPTIONAL, direction,
                        aggregation, DISTINCT, truncation)
  4  Right data, wrong answer: a tool result matched the gold rows, the final answer did not
  5  Different reading of the question (extra or missing rows from a plausible interpretation)

Rules decide 1, 2, 3a, 3b and 4. The rest get the draft label "3c/3d/5" with what went wrong
in the rows; a person sets manual_category (and note) in results/figures/errors.csv, and the
summary uses it where filled. Running again keeps manual_category and note of the same runs.
"Recovered" (a Cypher error and still exact) is counted for the exact runs.

    uv run python src/analyze_errors.py      # writes results/figures/errors*.csv
"""
import argparse
import json
import os
import re

import pandas as pd

from analyze_repeatability import ROOT, load_runs, rows_match, successful_steps
from cypher_norm import Unsupported, _clauses, _split, _tokenize
from evaluate import extract_json_array
from validate import check_direction, check_vocabulary

OUT_DIR = os.path.join(ROOT, "results", "figures")
KEY = ["model", "condition", "qid", "rep"]
DRAFT = "3c/3d/5"
CATEGORIES = ["1a", "1b", "2a", "2b", "3a", "3b", "3c", "3d", "4", "5", DRAFT]
_STRINGS = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_RELATIONSHIP = re.compile(r"\)\s*<?-\s*[\[\-(>]")


def load_questions(path=None):
    path = path or os.path.join(ROOT, "data", "questions.jsonl")
    with open(path, encoding="utf-8") as f:
        return {q["id"]: q for q in map(json.loads, f) if q}


def load_schema(path=None):
    with open(path or os.path.join(ROOT, "data", "schema.json"), encoding="utf-8") as f:
        return json.load(f)


def _cypher_steps(run):
    return [s for s in run.get("steps") or [] if s.get("cypher")]


def _stuck_on_errors(run):
    """At least half of the last three queries failed."""
    last = _cypher_steps(run)[-3:]
    failed = sum("error" in (s.get("result") or {}) for s in last)
    return bool(last) and failed * 2 >= len(last)


def hard_coded(query):
    """A RETURN item that is a bare literal, and no relationship anywhere in the query."""
    if not query or _RELATIONSHIP.search(_STRINGS.sub("''", query)):
        return False
    try:
        clauses = _clauses(_tokenize(query))
    except Unsupported:
        return False
    for head, body in clauses:
        if head != "RETURN":
            continue
        for item in _split(body, lambda t: t == ("op", ",")):
            expr = item[:-2] if len(item) >= 3 and item[-2][1].upper() == "AS" else item
            if expr and expr[0][1].upper() == "DISTINCT":
                expr = expr[1:]
            if len(expr) == 1 and (expr[0][0] in ("num", "str") or expr[0][1].upper() in ("TRUE", "FALSE")):
                return True
    return False


def _row_problem(run):
    precision, recall = run.get("precision") or 0.0, run.get("recall") or 0.0
    if precision < 1 and recall < 1:
        return "extra and missing rows"
    if precision < 1:
        return "extra rows"
    if recall < 1:
        return "missing rows"
    return "same rows, wrong order or duplicates"


def categorise(run, question, schema):
    """(category, detail) for a failed run: the first category that matches."""
    if run.get("stop_reason") == "max_model_turns":
        return "1a", "stuck on Cypher errors" if _stuck_on_errors(run) else "kept exploring"
    answer = run.get("final_answer")
    if run.get("stop_reason") == "empty_model_response" or not (answer or "").strip():
        return "1b", "empty response"
    if run.get("answer_parse_error"):
        rows, _ = extract_json_array(answer)
        if isinstance(rows, list) and any(isinstance(row, list) for row in rows):
            return "2a", "positional arrays"
        return "2b", run["answer_parse_error"]
    query = run.get("final_cypher")
    if query:
        problems = check_vocabulary(query, schema) + check_direction(query, schema)
        if problems:
            return "3a", "; ".join(problems)
        if hard_coded(query):
            return "3b", "literals in RETURN, no graph pattern"
    gold = question["gold_result"]
    for s in successful_steps(run):
        if rows_match(s["result"].get("rows") or [], gold, question.get("ordered", False)):
            return "4", "a query returned the gold rows"
    return DRAFT, _row_problem(run)


def recovered(run):
    """A run that hit a Cypher error and still ended exact."""
    return bool(run.get("exact")) and any("error" in (s.get("result") or {}) for s in _cypher_steps(run))


def error_table(runs, questions, schema, previous=None):
    """One row per failed run; manual_category and note carried over from `previous`."""
    kept = {}
    if previous is not None and len(previous):
        for _, row in previous.iterrows():
            kept[tuple(str(row[k]) for k in KEY)] = (row.get("manual_category", ""), row.get("note", ""))
    rows = []
    for r in runs:
        if r.get("exact"):
            continue
        category, detail = categorise(r, questions[r["qid"]], schema)
        manual, note = kept.get(tuple(str(r[k]) for k in KEY), ("", ""))
        rows.append({
            "model": r["model"], "condition": r["condition"], "qid": r["qid"], "rep": r["rep"],
            "auto_category": category, "auto_detail": detail,
            "manual_category": "" if pd.isna(manual) else manual,
            "note": "" if pd.isna(note) else note,
            "stop_reason": r.get("stop_reason"),
            "precision": r.get("precision"), "recall": r.get("recall"),
            "final_answer": " ".join(str(r.get("final_answer") or "").split())[:500],
            "final_cypher": " ".join(str(r.get("final_cypher") or "").split()),
        })
    columns = KEY + ["auto_category", "auto_detail", "manual_category", "note", "stop_reason",
                     "precision", "recall", "final_answer", "final_cypher"]
    return pd.DataFrame(rows, columns=columns)


def final_category(table):
    manual = table["manual_category"].fillna("").astype(str).str.strip()
    return manual.where(manual != "", table["auto_category"])


def summary(table, runs=None):
    """Counts of category x model (manual label where filled); with runs, a 'recovered' row."""
    cats = final_category(table).rename("category")
    counts = pd.crosstab(cats, table["model"])
    order = [c for c in CATEGORIES if c in counts.index] + [c for c in counts.index if c not in CATEGORIES]
    counts = counts.reindex(order)
    if runs is not None:
        models = list(dict.fromkeys(r["model"] for r in runs))
        counts = counts.reindex(columns=models, fill_value=0)
        rec = pd.Series({m: sum(recovered(r) for r in runs if r["model"] == m) for m in counts.columns})
        counts.loc["recovered (exact runs)"] = rec
    counts["all"] = counts.sum(axis=1)
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default=OUT_DIR)
    args = ap.parse_args(argv)
    os.makedirs(args.out_dir, exist_ok=True)
    path = os.path.join(args.out_dir, "errors.csv")

    previous = pd.read_csv(path, keep_default_na=False) if os.path.exists(path) else None
    runs = load_runs()
    table = error_table(runs, load_questions(), load_schema(), previous=previous)
    table.to_csv(path, index=False)
    counts = summary(table, runs)
    counts.to_csv(os.path.join(args.out_dir, "errors_summary.csv"))

    reviewed = (table["manual_category"].astype(str).str.strip() != "").sum()
    print(f"{len(table)} failed runs of {len(runs)}; {reviewed} reviewed by hand.\n")
    print(counts.to_string())
    left = (final_category(table) == DRAFT).sum()
    if left:
        print(f"\n{left} runs still have the draft label {DRAFT}: set manual_category in {path}")
    notes = table[table["note"].astype(str).str.strip() != ""]
    if len(notes):
        print("\nNotes from the manual pass (check whether the gold answer or question is at fault):")
        for _, row in notes.iterrows():
            print(f"  {row['model']}, {row['condition']}, {row['qid']}, rep {row['rep']}: {row['note']}")
    print(f"\nWrote {path} and errors_summary.csv")


if __name__ == "__main__":
    main()
