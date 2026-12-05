"""Point 9: does the T2CSS top-k (k=6) make sense? No API calls, prints markdown tables.

Without logs: for every k from 1 to 24, does the s4_filtered prompt list every relationship
type the gold query uses ("coverage"), and how long is the prompt. Needs the local embedding
model of src/t2css.py:
    HF_HUB_OFFLINE=1 uv run python src/t2css_coverage.py

With logs: exact answers, tokens and get_graph_schema calls per T2CSS prompt variant:
    uv run python src/t2css_coverage.py results/pilot_20261125_202806.jsonl
    uv run python src/t2css_coverage.py results/m5_rerun.jsonl results/m5_t2css_*.jsonl --by-model
"""
import argparse
import json
import re
import sys
from collections import defaultdict, namedtuple
from statistics import mean

import t2css
from check_complete import failure
from prompt import SYSTEM_PROMPT

QUESTIONS = "data/questions.jsonl"
CONTEXT = "data/t2css_context.jsonl"  # k=6; the triple ranking itself does not depend on k
CONTEXT_K10 = "data/t2css_context_k10.jsonl"
VARIANT_K = (6, 10, 24)  # k values shown for s4_filtered in the variant table
# string literals and comments, blanked before looking for relationship types
NOT_CODE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|//[^\n]*|/\*.*?\*/", re.S)
# what follows the colon in [r:TYPE], [:A|B], [ :`A` | :B ], up to ], { or *
REL_PATTERN = re.compile(r"\[\s*\w*\s*:([^\]{*]*)")
Group = namedtuple("Group", "old condition model variant k")


def read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def gold_relations(qid, cypher, types):
    """Schema relationship types in a gold query; warns about other names that look like one."""
    found = set()
    for group in REL_PATTERN.findall(NOT_CODE.sub(" ", cypher)):
        for name in group.split("|"):
            name = name.strip(" \t\n:`")
            if name in types:
                found.add(name)
            elif re.fullmatch(r"[A-Za-z_]\w*", name):
                print(f"Warning: {qid}: {name!r} in the gold query is not a type in the schema")
    return found


def relations_in_prompt(prompt, types):
    """Relationship types the prompt lists as schema lines, e.g. -[:BINDS_CbG]->."""
    return {t for t in types if f"-[:{t}]->" in prompt}


def spread(values):
    """Mean over the questions, with the range when they differ: 261 (259-265)."""
    avg = round(mean(values))
    low, high = min(values), max(values)
    return f"{avg}" if low == high else f"{avg} ({low}-{high})"


def coverage_report():
    schema, rules = t2css.load_schema(), t2css.load_rules()
    types = [t["type"] for t in schema["triples"]]
    questions = read_jsonl(QUESTIONS)
    needed = {q["id"]: gold_relations(q["id"], q["gold_cypher"], types) for q in questions}
    stored = {6: {c["id"]: c for c in read_jsonl(CONTEXT)},
              10: {c["id"]: c for c in read_jsonl(CONTEXT_K10)}}

    per_k = defaultdict(list)  # k -> one dict per question
    rank_of, smallest_k, mismatches, same_as_file = {}, {}, 0, 0
    for q in questions:
        qid = q["id"]
        ranking = [t["type"] for t in t2css.rank_triples(q["question"], schema)]
        if ranking != [t["type"] for t in stored[6][qid]["triple_ranking"]]:
            print(f"Warning: ranking for {qid} differs from {CONTEXT}")
        rank_of[qid] = {rel: ranking.index(rel) + 1 for rel in needed[qid]}
        for k in range(1, len(types) + 1):
            prompt = t2css.build_system_prompt(q["question"], schema, rules, k=k,
                                               **t2css.VARIANTS["s4_filtered"])
            in_prompt = relations_in_prompt(prompt, types)
            mismatches += in_prompt != set(ranking[:k])  # the text and the ranking agree?
            if k in stored:
                same_as_file += prompt == stored[k][qid]["system_prompts"]["s4_filtered"]
            has_all = needed[qid] <= in_prompt
            if has_all:
                smallest_k.setdefault(qid, k)
            per_k[k].append({"has_all": has_all, "found": len(needed[qid] & in_prompt),
                             "words": len(prompt.split()), "chars": len(prompt)})

    n_needed = sum(len(rels) for rels in needed.values())
    print("## s4_filtered prompt for each k (top-k schema triples, 2 fixed + 3 selected rules)\n")
    print(f"Words and characters of the whole system prompt; the base prompt alone has "
          f"{len(SYSTEM_PROMPT.split())} words, {len(SYSTEM_PROMPT)} characters.\n")
    print(f"| k | questions with all needed relations | needed relations in prompt "
          f"(of {n_needed}) | words | characters |")
    print("|---|---|---|---|---|")
    for k, rows in per_k.items():
        print(f"| {k} | {sum(r['has_all'] for r in rows)}/{len(rows)} "
              f"| {sum(r['found'] for r in rows)} | {spread([r['words'] for r in rows])} "
              f"| {spread([r['chars'] for r in rows])} |")

    print("\n## Per question\n")
    print("| question | relations in gold query (rank) | smallest k with all | missing at k=6 |")
    print("|---|---|---|---|")
    for qid, ranks in rank_of.items():
        by_rank = sorted(ranks, key=ranks.get)
        rels = ", ".join(f"{rel} ({ranks[rel]})" for rel in by_rank)
        missing = ", ".join(rel for rel in by_rank if ranks[rel] > 6) or "-"
        print(f"| {qid} | {rels} | {smallest_k[qid]} | {missing} |")

    print("\n## Prompt variants\n")
    print("| variant | k | schema triples | rules | name hint | words | characters "
          "| questions with all needed relations |")
    print("|---|---|---|---|---|---|---|---|")
    for variant, options in t2css.VARIANTS.items():
        for k in VARIANT_K if variant == "s4_filtered" else [None]:
            texts = [t2css.build_system_prompt(q["question"], schema, rules, k=k or 6, **options)
                     for q in questions]
            triples = [len(relations_in_prompt(p, types)) for p in texts]
            n_rules = [sum(r["text"] in p for r in rules) for p in texts]
            covered = sum(needed[q["id"]] <= relations_in_prompt(p, types)
                          for q, p in zip(questions, texts))
            hint = "yes" if t2css.NAME_HINT in texts[0] else "no"
            print(f"| {variant} | {k or '-'} | {spread(triples)} | {spread(n_rules)} | {hint} "
                  f"| {spread([len(p.split()) for p in texts])} "
                  f"| {spread([len(p) for p in texts])} | {covered}/{len(questions)} |")

    n_prompts = len(questions) * len(types)
    print(f"\nChecks: the prompt text and the top-k of the ranking give the same relations in "
          f"{n_prompts - mismatches} of {n_prompts} prompts; prompts rebuilt for k=6 and k=10 "
          f"equal to {CONTEXT} and {CONTEXT_K10}: {same_as_file} of {2 * len(questions)}.")


def read_log(path):
    """(line number, record) pairs of one run log; stops at a broken line in the middle."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except FileNotFoundError:
        print(f"{path}: file not found, left out")
        return []
    if lines[-1].strip():
        print(f"{path}, line {len(lines)}: cut off (no newline at the end), left out")
    records = []
    for number, line in enumerate(lines[:-1], 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rec = None
        if not isinstance(rec, dict):
            sys.exit(f"{path}, line {number}: not a JSON record; fix or remove this line")
        records.append((number, rec))
    return records


def results_report(paths, by_model):
    schema = t2css.load_schema()
    types = [t["type"] for t in schema["triples"]]
    ranking = {c["id"]: [t["type"] for t in c["triple_ranking"]] for c in read_jsonl(CONTEXT)}
    needed = {q["id"]: gold_relations(q["id"], q["gold_cypher"], types)
              for q in read_jsonl(QUESTIONS)}

    def coverage(variant, k):
        """Questions whose needed relations are all in the prompt of this variant."""
        use_schema = t2css.VARIANTS[variant]["use_schema"]
        covered = 0
        for qid, rels in needed.items():
            in_prompt = {"full": types, "filtered": ranking[qid][:k], "none": []}[use_schema]
            covered += rels <= set(in_prompt)
        return f"{covered}/{len(needed)}"

    groups, seen, errors = defaultdict(list), {}, []
    n_records = n_left_out = 0
    for path in paths:
        records = read_log(path)
        # a log from before Milestone 5 has T2CSS runs without t2css fields and a shorter base
        # prompt, so all its rows are shown apart (a log with no T2CSS runs is not recognised)
        old = any(str(rec.get("condition")).startswith("t2css") and "t2css_variant" not in rec
                  for _, rec in records)
        for number, rec in records:
            n_records += 1
            if failure(rec) or rec.get("exact") is None:  # same rule as src/check_complete.py
                n_left_out += 1
                continue
            where = f"{path}, line {number}"
            condition = str(rec.get("condition", "baseline"))
            variant = k = None
            if condition.startswith("t2css"):
                variant = rec.get("t2css_variant", "s4_filtered")
                k = 6 if old else rec.get("t2css_k")
                if variant not in t2css.VARIANTS:
                    errors.append(f"{where}: unknown T2CSS variant {variant!r}")
                elif variant == "s4_filtered" and k is None:
                    errors.append(f"{where}: s4_filtered run without t2css_k")
            run = (old, condition, rec.get("model"), variant, k, rec.get("qid"), rec.get("rep"))
            if run in seen:
                errors.append(f"{where}: the same run as {seen[run]}")
            seen[run] = where
            model = rec.get("model") if by_model else ""
            groups[Group(old, condition, model, variant, k)].append(rec)
    if errors:
        print("\n".join(errors[:20]))
        sys.exit(f"No table: {len(errors)} problems in the logs (at most 20 listed above); "
                 "a log given twice shows up as one problem per run.")

    def row_order(group):
        """Per model: the condition without T2CSS first, then the variants and k, old logs last."""
        position = list(t2css.VARIANTS).index(group.variant) if group.variant else -1
        return group.model, position, group.k or 0, group.old

    print(f"Logs: {', '.join(paths)}")
    print(f"Records: {n_records}, left out (infra error or no score): {n_left_out}")
    for condition, reference in (("t2css", "baseline"), ("t2css_cygnet", "cygnet")):
        keys = sorted((g for g in groups if g.condition in (condition, reference)), key=row_order)
        if not keys:
            continue
        missing = "" if any(g.condition == condition for g in keys) else ": no runs in these logs"
        print(f"\n### {condition}{missing}\n")
        if any(g.condition == reference for g in keys):
            print(f"Rows '{reference}': the same runs without T2CSS, for comparison.\n")
        print(f"| {'model | ' if by_model else ''}prompt variant | k | coverage | runs | exact "
              "| mean tokens | runs with get_graph_schema |")
        print("|---" * (7 + by_model) + "|")
        for group in keys:
            runs = groups[group]
            name = (group.variant or group.condition) + (" (old base prompt)" if group.old else "")
            exact = sum(bool(r["exact"]) for r in runs)
            schema_calls = sum(any(s.get("tool") == "get_graph_schema"
                                   for s in r.get("steps", [])) for r in runs)
            tokens = mean(r.get("tokens", 0) for r in runs)
            print(f"| {group.model + ' | ' if by_model else ''}{name} | {group.k or '-'} "
                  f"| {coverage(group.variant, group.k) if group.variant else '-'} | {len(runs)} "
                  f"| {exact} ({exact / len(runs):.0%}) | {tokens:.0f} "
                  f"| {schema_calls} ({schema_calls / len(runs):.0%}) |")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("logs", nargs="*", help="run logs; without them: coverage for k = 1..24")
    ap.add_argument("--by-model", action="store_true", help="one row per model in the table")
    args = ap.parse_args()
    if args.logs:
        results_report(args.logs, args.by_model)
    else:
        coverage_report()
