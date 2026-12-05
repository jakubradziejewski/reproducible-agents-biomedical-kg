"""Check that experiment logs have every run, e.g. 10 reps per combination (no API calls).

Takes the log(s) and the options --models, --conditions, --only, --reps, --t2css-file and
--t2css-variant of run_experiments.py. Defaults are the Milestone 5 rerun: 4 models x
4 conditions x all questions x 10 reps. A run counts when it has a score and no infra error.
Exit code 0 only when every combination has exactly --reps runs that count.

    uv run python src/check_complete.py results/m5_rerun.jsonl
    uv run python src/check_complete.py results/pilot_20261125_202806.jsonl --reps 3
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict

MAIN_MODELS = "qwen3.8-27b,mimo-v2.6-flash-mopd,glm-5.3-flash,qwen3-vl-235b"
ALL_CONDITIONS = "baseline,t2css,cygnet,t2css_cygnet"
SHOW = 20  # longest list printed per section


def failure(rec):
    """The infra error that keeps a run from counting, or None."""
    if rec.get("infra_error"):
        return str(rec["infra_error"])
    return None


def t2css_setting(path, variant):
    # same rule as load_t2css_prompts in run_experiments.py: k only changes s4_filtered
    if variant != "s4_filtered":
        return variant, None
    with open(path, encoding="utf-8") as file:
        return variant, json.loads(file.readline())["k"]


def name(key):
    model, condition, variant, k, qid = key
    setting = f" ({variant}, k={k})" if variant else ""
    return f"{model}, {condition}{setting}, {qid}"


def show(title, lines):
    print("\n" + title)
    for line in lines[:SHOW]:
        print("  " + line)
    if len(lines) > SHOW:
        print(f"  ... and {len(lines) - SHOW} more")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("logs", nargs="+", help="one or more .jsonl logs")
    ap.add_argument("--reps", type=int, default=10)
    ap.add_argument("--models", default=MAIN_MODELS)
    ap.add_argument("--conditions", default=ALL_CONDITIONS)
    ap.add_argument("--only", default="", help="question ids; default: all in data/questions.jsonl")
    ap.add_argument("--t2css-file", default="data/t2css_context.jsonl")
    ap.add_argument("--t2css-variant", default="s4_filtered")
    args = ap.parse_args()
    if not os.path.exists("data/questions.jsonl"):
        sys.exit("Run this from the repo root (data/questions.jsonl not found).")

    models = args.models.split(",")
    conditions = args.conditions.split(",")
    if args.only:
        qids = args.only.split(",")
    else:
        qids = [json.loads(line)["id"] for line in open("data/questions.jsonl", encoding="utf-8")]
    setting = (None, None)
    if any(c.startswith("t2css") for c in conditions):
        setting = t2css_setting(args.t2css_file, args.t2css_variant)

    records, broken = [], []
    for path in args.logs:
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except FileNotFoundError:
            print(f"{path}: file not found, nothing logged yet")
            continue
        lines = text.split("\n")
        if lines[-1]:
            broken.append(f"{path}, line {len(lines)}: cut off (no newline at the end); "
                          "the runner removes it when resumed with --out")
        for number, line in enumerate(lines[:-1], 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                rec = None
            if isinstance(rec, dict):
                records.append(rec)
            else:
                broken.append(f"{path}, line {number}: not a JSON object")

    counted = defaultdict(list)  # (model, condition, t2css variant, t2css k, qid) -> reps
    failed, old_log, scored_without_db = [], False, 0
    for rec in records:
        condition = str(rec.get("condition", "baseline"))
        if "condition" not in rec or (condition.startswith("t2css") and "t2css_variant" not in rec):
            old_log = True  # logs before Milestone 5 have no t2css fields (or no condition)
        if condition.startswith("t2css") and "t2css_variant" not in rec:
            rec_setting = setting
        else:
            rec_setting = (rec.get("t2css_variant"), rec.get("t2css_k"))
        key = (rec.get("model"), condition, *rec_setting, rec.get("qid"))
        reason = failure(rec)
        if reason is None and rec.get("exact") is None:
            reason = "no score (field exact) in the record"
        if reason is None and "Neo4j server unreachable" in json.dumps(rec.get("steps"), default=str):
            scored_without_db += 1  # older logs: the runner did not mark these yet
        if reason:
            failed.append((key, rec.get("rep"), reason))
        else:
            counted[key].append(rec.get("rep"))

    expected = [(m, c, *(setting if c.startswith("t2css") else (None, None)), q)
                for m in models for c in conditions for q in qids]
    gaps, problems = [], []
    for key in expected:
        reps = counted.get(key, [])
        missing = [r for r in range(args.reps) if r not in reps]
        extra = sorted({r for r in reps if reps.count(r) > 1 or r not in range(args.reps)}, key=str)
        if missing:
            gaps.append(key)
            problems.append(f"{name(key)}: {len(reps)} of {args.reps} runs, "
                            f"missing rep {', '.join(map(str, missing))}")
        if extra:
            problems.append(f"{name(key)}: {len(reps)} of {args.reps} runs, "
                            f"rep {', '.join(map(str, extra))} duplicated or out of range")
    for key in sorted(set(counted) - set(expected), key=str):
        problems.append(f"{name(key)}: {len(counted[key])} runs that are not in the expected "
                        "models, conditions, T2CSS setting or questions")

    n_counted = sum(len(reps) for reps in counted.values())
    print(f"Logs: {', '.join(args.logs)}")
    print(f"Records: {len(records)} ({n_counted} count, {len(failed)} not counted), "
          f"broken lines: {len(broken)}")
    print(f"Expected: {len(models)} models x {len(conditions)} conditions x {len(qids)} questions "
          f"x {args.reps} reps = {len(expected) * args.reps} runs")
    not_redone = {(key, rep) for key, rep, _ in failed if rep not in counted.get(key, [])}
    reasons = Counter(" ".join(reason.split())[:120] for _, _, reason in failed)
    show(f"Not counted: {len(failed)} records with an infra error or no score "
         f"({len(not_redone)} not redone yet)",
         [f"{n} x {reason}" for reason, n in reasons.most_common()])
    if scored_without_db:
        print(f"Warning: {scored_without_db} runs were scored although Hetionet was unreachable "
              "(log written before the runner marked them as infra errors)")
    show(f"Broken lines: {len(broken)}", broken)
    show(f"Combinations with missing, duplicated or unexpected runs: {len(problems)}", problems)

    if gaps and old_log:
        print("\nLog from before Milestone 5 (no condition or t2css fields): "
              "do not append new runs to it.")
    elif gaps and len(args.logs) == 1:
        gap_models = ",".join(m for m in models if any(key[0] == m for key in gaps))
        gap_conditions = ",".join(c for c in conditions if any(key[1] == c for key in gaps))
        gap_qids = ",".join(q for q in qids if any(key[4] == q for key in gaps))
        command = (f"uv run python src/run_experiments.py --models {gap_models} "
                   f"--conditions {gap_conditions} --only {gap_qids} "
                   f'--reps {args.reps} --out "{args.logs[0]}"')
        if args.t2css_file != "data/t2css_context.jsonl":
            command += f" --t2css-file {args.t2css_file}"
        if args.t2css_variant != "s4_filtered":
            command += f" --t2css-variant {args.t2css_variant}"
        print("\nTo run only what is missing (runs already in the log are skipped; "
              "for a log from another runner use that runner with the same options):")
        print("  " + command)

    complete = not problems and not broken
    print(f"\nComplete: {'yes' if complete else 'no'}")
    sys.exit(0 if complete else 1)


if __name__ == "__main__":
    main()
