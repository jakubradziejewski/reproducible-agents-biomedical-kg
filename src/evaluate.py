"""Compare structured agent answers with the gold result."""
import hashlib
import itertools
import json
import re


def _norm(v):
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, str):
        return v.strip().lower()
    if isinstance(v, (list, tuple)):
        return tuple(_norm(item) for item in v)
    if isinstance(v, dict):
        items = [(_norm(key), _norm(value)) for key, value in v.items()]
        return tuple(sorted(items, key=lambda item: repr(item[0])))
    if isinstance(v, set):
        return frozenset(_norm(item) for item in v)
    return v


def _rows(rows, cols=None):
    """Rows -> tuples of normalised values (column names are ignored; aliases differ)."""
    return [tuple(_norm(r[c]) for c in (cols or list(r))) for r in rows]


def sig(rows, ordered):
    items = [repr(t) for t in _rows(rows)]
    if not ordered:
        items.sort()
    return hashlib.sha1("|".join(items).encode()).hexdigest()[:12]


def _best_view(pred_rows, k, gold, ordered):
    """If the agent returned extra columns, try every k-column subset and keep the best match."""
    if not pred_rows:
        return []
    cols = list(pred_rows[0])
    if len(cols) <= k:
        return _rows(pred_rows)
    best, best_score = None, -1
    for sub in itertools.combinations(cols, k):
        view = _rows(pred_rows, sub)
        score = len(set(view) & set(gold))
        if score > best_score:
            best, best_score = view, score
    return best


def score(pred_rows, gold_rows, ordered=False, trap=False):
    if trap:  # the correct behaviour is "nothing found"; the final text still needs a manual check
        return {"exact": len(pred_rows) == 0, "precision": 1.0, "recall": 1.0, "f1": 1.0 if not pred_rows else 0.0}
    gold = _rows(gold_rows)
    k = len(gold[0]) if gold else 0
    pred = _best_view(pred_rows, k, gold, ordered)
    sp, sg = set(pred), set(gold)
    tp = len(sp & sg)
    prec = tp / len(sp) if sp else 0.0
    rec = tp / len(sg) if sg else (1.0 if not sp else 0.0)
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    exact = (pred == gold) if ordered else (sp == sg and len(pred) == len(set(pred)))
    return {"exact": exact, "precision": round(prec, 3), "recall": round(rec, 3), "f1": round(f1, 3)}


def _legacy_parse_ok(answer):
    """Whether the original whole-answer parser accepted this text."""
    text = (answer or "").strip()
    if text.startswith("```") and text.endswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        rows = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(rows, list) and all(isinstance(row, dict) for row in rows)


def extract_json_array(answer):
    """Find a JSON array in a clean answer, a code fence, or surrounding prose."""
    text = (answer or "").strip()
    if not text:
        return None, "none"

    try:
        rows = json.loads(text)
    except json.JSONDecodeError:
        rows = None
    if isinstance(rows, list):
        return rows, "clean"

    for match in re.finditer(r"```(?:json)?\s*(.*?)```", text, flags=re.I | re.S):
        try:
            rows = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(rows, list):
            return rows, "fenced"

    decoder = json.JSONDecoder()
    for position, char in enumerate(text):
        if char != "[":
            continue
        try:
            rows, _ = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            continue
        if isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows):
            return rows, "extracted"
    return None, "none"


def parse_answer_rows(answer, gold_rows):
    """Parse the model's final JSON array and align its columns to the gold schema."""
    rows, format_kind = extract_json_array(answer)
    if rows is None:
        return [], "Final answer contains no parseable JSON array.", "none"

    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return [], "Final answer must be a JSON array of row objects.", format_kind

    if not gold_rows:
        return rows, None, format_kind

    columns = list(gold_rows[0])
    expected = set(columns)
    for row in rows:
        if len(row) != len(columns):
            return [], f"Each answer row must contain exactly {len(columns)} requested fields.", format_kind
    return [
        ({column: row[column] for column in columns}
         if set(row) == expected
         else {column: value for column, value in zip(columns, row.values())})
        for row in rows
    ], None, format_kind


def score_final_answer(answer, gold_rows, ordered=False, trap=False):
    """Score only the model's final structured answer, never its intermediate tool calls."""
    pred_rows, parse_error, format_kind = parse_answer_rows(answer, gold_rows)
    if parse_error:
        return pred_rows, {
            "exact": False, "precision": 0.0, "recall": 0.0, "f1": 0.0,
            "answer_parse_error": parse_error, "format_kind": format_kind,
            "strict_ok": bool(_legacy_parse_ok(answer)),
        }
    return pred_rows, {
        **score(pred_rows, gold_rows, ordered, trap),
        "answer_parse_error": None, "format_kind": format_kind,
        "strict_ok": bool(_legacy_parse_ok(answer)),
    }


if __name__ == "__main__":
    parse_cases = [
        ("clean array", '[{"a": 1}]', ([{"a": 1}], "clean")),
        ("fenced array", '```json\n[{"a": 1}]\n```', ([{"a": 1}], "fenced")),
        ("fenced array with notes", '```json\n[{"a": 1}]\n```\nNotes: done',
         ([{"a": 1}], "fenced")),
        ("prose then array", 'Answer: [{"a": 1}]', ([{"a": 1}], "extracted")),
        ("first of two arrays", 'First [{"a": 1}], then [{"a": 2}]',
         ([{"a": 1}], "extracted")),
        ("empty string", "", (None, "none")),
        ("prose without array", "No structured answer is available.", (None, "none")),
        ("empty array", "[]", ([], "clean")),
        ("fenced empty array", "```json\n[]\n```", ([], "fenced")),
        ("stray empty array in prose", "No rows: []", (None, "none")),
    ]
    for name, answer, expected in parse_cases:
        actual = extract_json_array(answer)
        print(f"{name}: expected={expected!r} actual={actual!r}")
        assert actual == expected, f"{name}: expected {expected!r}, got {actual!r}"

    wrong_count = parse_answer_rows('[{"a": 1}]', [{"a": 1, "b": 2}])
    expected_error = "Each answer row must contain exactly 2 requested fields."
    print(f"wrong field count: expected error={expected_error!r} "
          f"actual={wrong_count[1]!r}")
    assert wrong_count[1] == expected_error

    # Self-test: gold vs itself must be perfect; damaged copies must not be.
    for line in open("data/questions.jsonl", encoding="utf-8"):
        q = json.loads(line)
        g = q["gold_result"]
        ok = score(g, g, q["ordered"], q["trap"])["exact"]
        _, final_answer = score_final_answer(
            json.dumps(g, ensure_ascii=False), g, q["ordered"], q["trap"]
        )
        dropped = score(g[:-1], g, q["ordered"], q["trap"])["exact"] if len(g) > 1 else None
        reordered = score(g[::-1], g, q["ordered"], q["trap"])["exact"] if len(g) > 1 else None
        print(f"{q['id']}  self={ok}  final-answer-self={final_answer['exact']}  "
              f"drop-last={dropped}  reversed={reordered}")
