# Milestone 5 analysis: query variation, error hierarchy, tokens

## Intent

Analysis of the runs we already have, as input for the Milestone 5 presentation. It answers
three questions:

1. When a model is asked the same question 10 times, does it use a different approach each time,
   or the same approach written differently?
2. When a run is wrong, where in the pipeline did it go wrong?
3. Do T2CSS and CYGNET cost more tokens, and does spending more buy accuracy?

## Scope

- In: the three analyses above, as scripts that write tables (CSV) and plots (PNG) to
  `results/figures/`.
- In: running those scripts on the existing logs and producing the final tables and plots
  (including the Hetionet check of the normaliser), so the outputs are ready to use, not just
  the code.
- Out: making the slides. The outputs here are their input; the slides are made separately.
- Out: a gate that renames query variables before they reach Hetionet. Measurements showed that
  renaming reduces the distinct final queries only from 4.53 to 4.41 per 10 runs, so a gate adds
  nothing that the normaliser below does not already show.
- Out, postponed: worked end-to-end examples comparing baseline, T2CSS and CYGNET on one
  question.
- No LLM rerun. Everything is computed from the existing logs. Hetionet is contacted only to
  check the normaliser (below).

## Inputs

`results/m5_rerun.jsonl` and `results/claude_m5_*.jsonl`: 8 models x 4 conditions x 5 questions
x 10 repetitions = 1,600 runs. The T2CSS variant logs (`m5_t2css_k10/k24/s4_schema_rules`) are
left out: they belong to the top-k study, and mixing them in would put two configurations under
one condition name. Claude runs went through Claude Code (cached prompt tokens, a different
agent loop), so wherever tokens are compared they are shown separately or marked.

## Approaches considered

- Normaliser: a real openCypher parser (exact, but a heavy dependency for 5 questions) vs. the
  regex parser already in `src/validate.py` plus a check against Hetionet. Picked: the regex
  parser plus the check.
- Error analysis: fully manual labelling of the 153 failed runs vs. automatic rules plus a manual
  pass. Picked: rules decide what they can, a person reviews the rest in a CSV that the table
  reads back.
- Token plots: a stacked breakdown of where the tokens go and an arrow plot (too detailed for this
  question) vs. two simple charts. Picked: two simple charts.

## Design

### `src/cypher_norm.py`

`normalise(query, level)` for these levels. Each level includes the ones before it:

| Level | What it does |
|---|---|
| L0 raw | nothing |
| L1 cosmetic | collapse whitespace, upper-case keywords, one quote style, drop trailing `;` |
| L2 naming | rename variables by label in order of first use (`c1`, `d1`, `g1`; unlabelled `n1`, relationships `r1`), drop `AS` aliases in `RETURN` and replace every later use of an alias (e.g. in `ORDER BY`) with the expression it named |
| L3 form | sort `AND` conditions within one `WHERE`, sort `IN [...]` lists (never `UNWIND` lists: their order sets the order of the output rows), write `{name:'x'}` and `WHERE v.name = 'x'` the same way, write `<-` patterns in schema direction |
| L4 approach | multiset of `Label-[TYPE]->Label` triples, each marked as from `MATCH` or `OPTIONAL MATCH` (the two give different rows), + aggregation functions + string literals used |

L5 is the answer itself, the logged `result_sig`.

Rules that keep it safe:
- Never change string literals (Hetionet names are case-sensitive).
- Never drop `DISTINCT`.
- Sort only within one clause, never across `MATCH`/`WITH` stages.
- If the parser cannot handle a query (`UNION`, `WITH x AS y`, comprehensions), return it at the
  last level that worked and count it as "not normalised", rather than guess.

Check: `--check N` runs N random (original, L3) pairs on Hetionet and reports how many give
different results. It must be 0.

### `src/analyze_repeatability.py`

- For each (model, condition, question): the number of distinct `final_cypher` values after each
  level, L0 to L5.
- Writes `results/figures/repeatability.csv` (per group) and a per-model summary table.
- Also reports how often `final_cypher` is not the query the answer came from: no tool result has
  the same signature as the final answer.
- Prints one real example next to the table: the Sonnet q03 queries, four texts with one
  approach.

### `src/analyze_errors.py`

Each failed run (`exact == False`) gets the first category that matches:

```
1  No answer        1a ran out of turns (sub-tag: stuck on Cypher errors / kept exploring)
                    1b empty response
2  Format           2a positional arrays   2b wrong field count / prose
3  Wrong data       3a invented schema (validate.check_vocabulary / check_direction fail)
                    3b answer hard-coded in the query (literals in RETURN, no graph pattern)
                    3c wrong entity or filter      3d wrong logic (OPTIONAL, direction,
                       aggregation, DISTINCT, truncation)
4  Right data, wrong answer   a tool result matched the gold rows, the final answer did not
5  Different reading of the question (extra or missing rows from a plausible interpretation)
```

Another tag cuts across these: "recovered", a run that hit a Cypher error and still ended exact.

- Rules assign 1, 2, 3a, 3b and 4 automatically. 3c, 3d and 5 get a draft label from simple rules
  (precision < 1 means extra rows, recall < 1 means missing rows).
- Writes `results/figures/errors.csv`, one row per failed run, with `auto_category`, an empty
  `manual_category` and `note`. The table uses `manual_category` where it is filled.
- Running the script again keeps the manual work: it reads the existing `errors.csv` first and
  carries `manual_category` and `note` over to the same runs (matched by model, condition,
  question and repetition).
- Summary table: category x model, as counts.
- If the manual pass suggests a gold answer or question is ambiguous (e.g. q02: 4 compounds
  asked, 3 gold rows), it is noted in `note` and raised, not silently counted as a model error.

### `src/analyze_tokens.py`

Two plots, saved as PNG in `results/figures/`:

1. **Tokens per run:** grouped bars, x = model, one bar per condition, y = median total tokens.
   Claude Code models are separated by a gap and labelled "via Claude Code".
2. **Does spending more help?** One dot per (model, method), x = % change in median tokens vs.
   that model's baseline, y = change in exact rate (percentage points), colour = method, quadrant
   lines at 0. Up-left is cheaper and better; down-right is costlier and worse. Comparing only
   within a model avoids comparing tokenizers.

Also writes `results/figures/tokens.csv`, with the numbers behind both plots.

## Dependencies and tests

- Add `matplotlib`. It is not installed yet.
Tests live in `tests/`. Items marked (fix) check one of the four design fixes above
(`OPTIONAL MATCH` in L4, aliases in `ORDER BY`, `UNWIND` lists, keeping manual labels).

`test_cypher_norm.py`, pairs that must count as the same:
- L1: different line breaks, indentation, keyword case, trailing `;`; `"x"` vs `'x'` quotes.
- L2: `(drug:Compound)` vs `(c:Compound)`; `RETURN c.name AS compound` vs `... AS name`.
- L3: `WHERE a AND b` vs `WHERE b AND a`; `IN ['B','A']` vs `IN ['A','B']`;
  `(c:Compound {name:'X'})` vs `(c:Compound) WHERE c.name = 'X'`; the same path written in
  either direction (the real Sonnet q03 pair).

Pairs that must stay different, at every level:
- `'Vitiligo'` vs `'vitiligo'`; `RETURN c.name` vs `RETURN DISTINCT c.name`.
- `CONTAINS 'depress'` vs `CONTAINS 'endogenous depression'`; `BINDS_CbG` vs `UPREGULATES_CuG`.
- `a OR b AND c` vs `b AND c OR a` (only all-`AND` conditions are sorted).
- Two `Compound` variables whose names are swapped while they are used differently.
- An undirected `-[:INTERACTS_GiG]-` gets no direction; conditions are not sorted across
  `MATCH ... WITH ... MATCH` stages.
- `MATCH` vs `OPTIONAL MATCH` of the same path, also at L4 (fix).
- `UNWIND ['B','A']` vs `UNWIND ['A','B']` (fix).

Edge cases:
- Text inside quotes is never renamed or upper-cased: `{name:'c'}` with a variable `c`, a disease
  named `'set'`.
- Variable names that are part of other names: `c` vs `c2`, `count(c)`.
- `RETURN c.name AS n ORDER BY n` is still a valid query after L2 (fix).
- `UNION`, `WITH c AS drug`, list comprehensions, `// comments`, `` :`Compound` ``, `*1..2`,
  patterns inside `WHERE`: normalised or flagged "not normalised", never an exception.
- `None` and an empty string.

Checks on all logged queries:
- No query raises an exception.
- Normalising twice gives the same result as normalising once.
- Equal at one level means equal at every higher level; per group the distinct counts never go
  up from L0 to L4.
- The string literals of each query are the same from L0 to L3.
- Slow, marked, skipped when Hetionet is offline: about 30 logged queries, original vs L3, give the
  same `result_sig` on Hetionet.

`test_analyze_repeatability.py`:
- A made-up group of 3 runs with known queries gives the expected count at each level.
- Groups never mix models or conditions; T2CSS variant logs are not read; runs with
  `infra_error` are left out.
- A run without a successful query (`final_cypher` is `None`) is counted explicitly.
- A run whose answer matches step 1 but not the last step is flagged as "final query is not the
  source of the answer".
- On the real logs: L0 gives 4.53 and L5 gives 1.14 distinct per group, as measured.

`test_analyze_errors.py`:
- One minimal made-up run per automatic category gives that label: `max_model_turns` -> 1a, empty
  answer -> 1b, `[["Ketamine",true,0]]` -> 2a, wrong field count -> 2b, `-[:BINDS]->` -> 3a, the
  real qwen query `RETURN ... true AS in_graph, 0 AS ...` -> 3b, a tool result equal to the gold
  rows with a different answer -> 4.
- First match wins: a run that ran out of turns and used an invented relationship is 1a only.
- Exact runs never appear: the CSV has one row per failed run (153 on the real logs).
- A run with a Cypher error that still ended exact is tagged "recovered".
- A filled-in `manual_category` replaces the automatic one in the table.
- Running the script again keeps filled-in `manual_category` and `note` (fix).

`test_analyze_tokens.py`:
- Made-up data gives the expected median per model x condition.
- Exact rate 0.90 -> 0.96 is +6 points; tokens 1,000 -> 1,500 is +50%.
- A model without one condition has no dot for it; a baseline of 0 tokens does not crash.
- The numbers in `tokens.csv` are the plotted ones; Claude rows are flagged.
- Both PNG files are written (no checks on the image itself).

## Left to the builder

The exact regexes, the plot styling, and the column names in the CSVs.
