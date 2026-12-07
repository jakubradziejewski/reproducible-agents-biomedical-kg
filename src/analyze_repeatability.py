"""When a model answers the same question 10 times, does it use a different approach each time,
or the same approach written differently?

For each (model, condition, question) the number of distinct final queries after each level of
src/cypher_norm.py (L0 raw ... L4 approach) and of distinct answers (L5, the logged result_sig).
Also counts how often the final query is not the one the answer came from.

    uv run python src/analyze_repeatability.py     # writes results/figures/repeatability*.csv
"""
import argparse
import glob
import itertools
import json
import os

import pandas as pd

from cypher_norm import normalise, try_normalise
from evaluate import _norm

# The Milestone 5 runs: 8 models x 4 conditions x 5 questions x 10 repetitions. The T2CSS
# variant logs (m5_t2css_*) belong to the top-k study and are left out on purpose.
MAIN_LOGS = ["results/m5_rerun.jsonl", "results/claude_m5_*.jsonl"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEVEL_COLUMNS = [f"L{lv}" for lv in range(6)]
OUT_DIR = "results/figures"


def log_paths():
    paths = []
    for pattern in MAIN_LOGS:
        paths += sorted(glob.glob(os.path.join(ROOT, pattern)))
    return paths


def load_runs(paths=None):
    """All runs of the logs that count: without an infra error and with a score."""
    runs = []
    for path in paths or log_paths():
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("infra_error") or rec.get("exact") is None:
                    continue
                runs.append(rec)
    return runs


def via_claude_code(model):
    return str(model).startswith("claude")


def rows_match(result_rows, answer_rows, ordered=False):
    """Whether a query result holds the answer rows, in any choice and order of its columns."""
    if not answer_rows:
        return not result_rows
    if not result_rows:
        return False
    k = len(answer_rows[0])
    columns = list(result_rows[0])
    if len(columns) < k or len(columns) > 6:
        return False
    target = [tuple(_norm(v) for v in row.values()) for row in answer_rows]
    if not ordered:
        target = sorted(map(repr, target))
    for chosen in itertools.permutations(columns, k):
        view = [tuple(_norm(row.get(c)) for c in chosen) for row in result_rows]
        if (view if ordered else sorted(map(repr, view))) == target:
            return True
    return False


def successful_steps(run):
    return [s for s in run.get("steps") or []
            if s.get("cypher") and isinstance(s.get("result"), dict) and "error" not in s["result"]]


def answer_sources(run):
    """Whether the answer rows are the rows of the final query, or of any successful query."""
    steps = successful_steps(run)
    if run.get("answer_parse_error") or not steps:
        return {"final_is_source": False, "any_step_is_source": False}
    answer = run.get("pred_rows") or []
    matches = [rows_match(s["result"].get("rows") or [], answer) for s in steps]
    return {"final_is_source": matches[-1], "any_step_is_source": any(matches)}


def distinct_counts(runs):
    """One row per (model, condition, question): distinct final queries per level and more."""
    cache = {}

    def level(query, lv):
        if (query, lv) not in cache:
            cache[(query, lv)] = normalise(query, lv)
        return cache[(query, lv)]

    groups = {}
    for r in runs:
        groups.setdefault((r["model"], r["condition"], r["qid"]), []).append(r)
    rows = []
    for (model, condition, qid), group in sorted(groups.items()):
        queries = [r["final_cypher"] for r in group]
        sources = [answer_sources(r) for r in group]
        row = {
            "model": model, "condition": condition, "qid": qid,
            "via_claude_code": via_claude_code(model),
            "n_runs": len(group),
            "n_no_query": sum(q is None for q in queries),
            "n_not_normalised": sum(q is not None and not try_normalise(q, 4)[1] for q in queries),
            "n_final_not_source": sum(not s["final_is_source"] for s in sources),
            "n_no_step_source": sum(not s["any_step_is_source"] for s in sources),
        }
        for lv in range(5):
            row[f"L{lv}"] = len({level(q, lv) for q in queries})
        row["L5"] = len({r["result_sig"] for r in group})
        rows.append(row)
    return pd.DataFrame(rows)


def by_model(table):
    """Mean distinct count per group for each model, plus how often the final query is not the
    source of the answer (share of runs)."""
    def summarise(part):
        out = {col: round(part[col].mean(), 2) for col in LEVEL_COLUMNS}
        out["runs"] = int(part["n_runs"].sum())
        out["final_not_source_pct"] = round(100 * part["n_final_not_source"].sum() / out["runs"], 1)
        out["no_step_source_pct"] = round(100 * part["n_no_step_source"].sum() / out["runs"], 1)
        out["not_normalised_pct"] = round(100 * part["n_not_normalised"].sum() / out["runs"], 1)
        return out

    rows = [{"model": m, "via_claude_code": via_claude_code(m), **summarise(part)}
            for m, part in table.groupby("model", sort=False)]
    rows.append({"model": "all", "via_claude_code": None, **summarise(table)})
    return pd.DataFrame(rows)


def example(runs, model="claude-sonnet", qid="q03"):
    """The approach `model` used most often on `qid` (all conditions), with every text it was
    written in, as printed lines."""
    texts = {}
    for r in runs:
        if r["model"] == model and r["qid"] == qid and r["final_cypher"]:
            approach = normalise(r["final_cypher"], 4)
            texts.setdefault(approach, {}).setdefault(r["final_cypher"], 0)
            texts[approach][r["final_cypher"]] += 1
    if not texts:
        return []
    approach, counts = max(texts.items(), key=lambda kv: (len(kv[1]), sum(kv[1].values())))
    forms = {normalise(q, 3) for q in counts}
    lines = [f"Example: {model} on {qid}, all conditions: {sum(counts.values())} runs share one "
             f"approach, written as {len(counts)} texts ({len(forms)} after L3):"]
    for query, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        lines.append(f"  {n:>2}x  {' '.join(query.split())}")
    lines.append("  after L3:")
    lines += [f"        {form}" for form in sorted(forms)]
    lines.append(f"  L4: {approach}")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default=OUT_DIR)
    args = ap.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)

    runs = load_runs()
    table = distinct_counts(runs)
    summary = by_model(table)
    table.to_csv(os.path.join(args.out_dir, "repeatability.csv"), index=False)
    summary.to_csv(os.path.join(args.out_dir, "repeatability_by_model.csv"), index=False)

    print(f"{len(runs)} runs in {len(table)} groups of (model, condition, question).")
    print("Mean number of distinct final queries per group of 10 runs, after each level")
    print("(L0 raw, L1 cosmetic, L2 naming, L3 form, L4 approach, L5 distinct answers):\n")
    print(summary.to_string(index=False))
    print()
    print("\n".join(example(runs)))
    print(f"\nWrote {args.out_dir}/repeatability.csv and repeatability_by_model.csv")


if __name__ == "__main__":
    main()
