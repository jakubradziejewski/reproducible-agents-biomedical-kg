"""Normalise Cypher text in levels, to tell a different approach from the same approach
written differently.

    L0 raw       the text as logged
    L1 cosmetic  whitespace, keyword case, quote style, trailing ';', comments, `Label`
    L2 naming    variables renamed by label in order of first use (c1, d1, g1; unlabelled
                 nodes n1, relationships r1, paths path1, WITH/UNWIND values v1); AS aliases
                 in RETURN dropped and their later uses (ORDER BY) replaced by the expression
    L3 form      WHERE v.p = literal moved into the node's {p: literal} map, paths turned to
                 schema direction, AND conditions of one WHERE sorted, IN [...] lists sorted
                 (never UNWIND lists), ASC dropped
    L4 approach  the multiset of Label-[TYPE]->Label triples (each marked MATCH, OPTIONAL or
                 WHERE), the aggregation functions and the string literals

Each level works on the text of the level before. String literals are never changed. If a
level cannot handle a query (UNION, CALL, list comprehensions and predicates), the text of
the last level that worked is returned and the query counts as not normalised.

    uv run python src/cypher_norm.py --check 100    # original vs L3 on Hetionet
"""
import argparse
import json
import random
import re
import sys

LEVELS = {0: "raw", 1: "cosmetic", 2: "naming", 3: "form", 4: "approach"}
APPROACH_PREFIX = "APPROACH "


class Unsupported(Exception):
    """The query uses something this normaliser does not handle."""


# ---------------------------------------------------------------------------- tokens

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<comment>//[^\n]*|/\*.*?\*/)
  | (?P<str>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
  | (?P<btick>`[^`]*`)
  | (?P<num>\d+\.\d+(?:[eE][-+]?\d+)?|\d+)
  | (?P<id>[A-Za-z_][A-Za-z_0-9]*)
  | (?P<op><-|->|<>|<=|>=|=~|\.\.|[-+*/%^=<>.,:;|()\[\]{}$!])
""", re.X | re.S)

KEYWORDS = {
    "MATCH", "OPTIONAL", "WHERE", "RETURN", "WITH", "UNWIND", "AS", "DISTINCT", "ORDER", "BY",
    "ASC", "ASCENDING", "DESC", "DESCENDING", "SKIP", "LIMIT", "AND", "OR", "XOR", "NOT", "IN",
    "IS", "NULL", "TRUE", "FALSE", "CONTAINS", "STARTS", "ENDS", "CASE", "WHEN", "THEN", "ELSE",
    "END", "UNION", "ALL", "CALL", "YIELD",
}
_CLAUSES = {"MATCH", "OPTIONAL", "WHERE", "WITH", "RETURN", "UNWIND", "ORDER", "SKIP", "LIMIT",
            "UNION", "CALL", "YIELD"}
_MATCHES = ("MATCH", "OPTIONAL MATCH")
_ARROWS = {"-", "->", "<-"}
_LIST_FUNCTIONS = {"any", "all", "none", "single", "reduce", "filter", "extract"}
_AGGREGATES = re.compile(
    r"\b(count|collect|sum|avg|min|max|stdev|stdevp|percentilecont|percentiledisc)\s*\(\s*"
    r"(DISTINCT\b)?", re.I)


def _tokenize(text):
    out, pos = [], 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise Unsupported(f"cannot read {text[pos:pos + 20]!r}")
        if m.lastgroup not in ("ws", "comment"):
            out.append((m.lastgroup, m.group()))
        pos = m.end()
    return out


def _is(tok, *texts):
    return tok is not None and tok[0] in ("op", "id") and (
        tok[1] in texts or (tok[0] == "id" and tok[1].upper() in texts))


def _keyword(tok):
    return tok is not None and tok[0] == "id" and tok[1].upper() in KEYWORDS


def _space(a, b):
    """Whether a space goes between tokens a and b when rendering."""
    (ak, at), (bk, bt) = a, b
    if ak == "op" and at in ("(", "[", "{", ".", "$", ":", "|", ".."):
        return False
    if bk == "op" and bt in (")", "]", "}", ",", ".", ":", "|", ".."):
        return False
    if ak == "op" and at in (")", "]") and bk == "op" and bt in _ARROWS:
        return False
    if ak == "op" and at in _ARROWS and bk == "op" and (bt in ("(", "[") or bt in _ARROWS):
        return False
    if bk == "op" and bt == "*":
        return not _keyword(a)
    if ak == "op" and at == "*":
        return bk not in ("num",) and bt not in (")", "]", "..")
    if bk == "op" and bt == "(" and ak == "id" and not (_keyword(a) and at.upper() != "ALL"):
        return False
    if bk == "op" and bt == "[" and (at == ")" or (ak in ("id", "btick") and not _keyword(a))):
        return False
    return True


def _render(toks):
    parts = []
    for i, tok in enumerate(toks):
        if i and _space(toks[i - 1], tok):
            parts.append(" ")
        parts.append(tok[1])
    return "".join(parts)


def _single_quoted(text):
    """A double-quoted literal written with single quotes; its content is unchanged."""
    body, out, i = text[1:-1], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            out.append('"' if body[i + 1] == '"' else body[i:i + 2])
            i += 2
            continue
        out.append("\\'" if ch == "'" else ch)
        i += 1
    return "'" + "".join(out) + "'"


def string_value(tok):
    """The text a string literal token stands for."""
    return re.sub(r"\\(.)", r"\1", tok[1][1:-1])


# ---------------------------------------------------------------------------- structure

def _depth_step(tok, depth):
    if tok[0] == "op" and tok[1] in "([{":
        return depth + 1
    if tok[0] == "op" and tok[1] in ")]}":
        if depth == 0:
            raise Unsupported("unbalanced brackets")
        return depth - 1
    if _is(tok, "CASE"):
        return depth + 1
    if _is(tok, "END"):
        return depth - 1
    return depth


def _clauses(toks):
    """[(head, body)] with head e.g. 'MATCH', 'OPTIONAL MATCH', 'ORDER BY' ('' before any)."""
    clauses, depth, i = [("", [])], 0, 0
    while i < len(toks):
        tok = toks[i]
        prev = toks[i - 1] if i else None
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if (depth == 0 and tok[0] == "id" and tok[1].upper() in _CLAUSES
                and not _is(prev, ".") and not (_is(tok, "WITH") and _is(prev, "STARTS", "ENDS"))):
            head, step = tok[1].upper(), 1
            if head == "OPTIONAL" and _is(nxt, "MATCH"):
                head, step = "OPTIONAL MATCH", 2
            elif head == "ORDER" and _is(nxt, "BY"):
                head, step = "ORDER BY", 2
            elif head == "UNION" and _is(nxt, "ALL"):
                head, step = "UNION ALL", 2
            clauses.append((head, []))
            i += step
            continue
        depth = _depth_step(tok, depth)
        clauses[-1][1].append(tok)
        i += 1
    if depth != 0:
        raise Unsupported("unbalanced brackets")
    if not clauses[0][1]:
        clauses.pop(0)
    return clauses


def _join(clauses):
    out = []
    for head, body in clauses:
        out += [("id", word) for word in head.split()] + body
    return out


def _split(toks, is_sep):
    """Split at separators that stand at depth 0."""
    parts, depth = [[]], 0
    for tok in toks:
        if depth == 0 and is_sep(tok):
            parts.append([])
            continue
        depth = _depth_step(tok, depth)
        parts[-1].append(tok)
    return parts


def _top_level(toks, *words):
    depth = 0
    for tok in toks:
        if depth == 0 and _is(tok, *words):
            return True
        depth = _depth_step(tok, depth)
    return False


def _close(toks, i):
    """Index of the bracket that closes the one at i."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j][0] == "op" and toks[j][1] in "([{":
            depth += 1
        elif toks[j][0] == "op" and toks[j][1] in ")]}":
            depth -= 1
            if depth == 0:
                return j
    raise Unsupported("unbalanced brackets")


def _pattern_paren(toks, i):
    """Whether the '(' at i opens a node pattern rather than a call or a grouping."""
    prev = toks[i - 1] if i else None
    if prev is None or _keyword(prev):
        return True
    return prev[0] == "op" and prev[1] in (",", "-", "->", "<-", "(", "=")


def _check_supported(toks):
    for i, tok in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        after = toks[i + 2] if i + 2 < len(toks) else None
        if _is(tok, "UNION", "CALL"):
            raise Unsupported(tok[1].upper())
        if tok == ("op", "[") and nxt and (nxt == ("op", "(") or (nxt[0] == "id" and _is(after, "IN"))):
            raise Unsupported("list or pattern comprehension")
        if tok[0] == "id" and tok[1].lower() in _LIST_FUNCTIONS and nxt == ("op", "("):
            raise Unsupported("list predicate")
        if tok == ("op", "{") and (_is(nxt, ".") or _is(toks[i - 1] if i else None, "EXISTS")):
            raise Unsupported("map projection or subquery")


# ---------------------------------------------------------------------------- L1

def _cosmetic(toks):
    out = []
    for i, (kind, text) in enumerate(toks):
        prev = toks[i - 1] if i else None
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if kind == "str" and text[0] == '"':
            text = _single_quoted(text)
        elif (kind == "btick" and re.fullmatch(r"[A-Za-z_]\w*", text[1:-1])
              and text[1:-1].upper() not in KEYWORDS):
            kind, text = "id", text[1:-1]
        elif (kind == "id" and text.upper() in KEYWORDS and not _is(prev, ".", ":", "|")
              and not _is(nxt, ":")):
            text = text.upper()
        out.append((kind, text))
    while out and out[-1] == ("op", ";"):
        out.pop()
    return out


# ---------------------------------------------------------------------------- L2

def _simple(expr):
    if len(expr) == 1 or (len(expr) == 3 and expr[1] == ("op", ".")):
        return True
    return (expr[0][0] == "id" and len(expr) > 2 and expr[1] == ("op", "(")
            and _close(expr, 1) == len(expr) - 1)


def _drop_return_aliases(toks):
    clauses = _clauses(toks)
    at = [i for i, (head, _) in enumerate(clauses) if head == "RETURN"]
    if not at:
        return toks
    r = at[-1]
    body = clauses[r][1]
    lead = body[:1] if _is(body[0] if body else None, "DISTINCT") else []
    aliases, items = {}, []
    for item in _split(body[len(lead):], lambda t: t == ("op", ",")):
        if len(item) >= 3 and _is(item[-2], "AS") and item[-1][0] in ("id", "btick"):
            aliases[item[-1][1]] = item[:-2]
            item = item[:-2]
        items.append(item)
    rendered = [_render(item) for item in items]
    if len(set(rendered)) != len(rendered):
        raise Unsupported("two RETURN columns would get the same name")
    new_body = list(lead)
    for j, item in enumerate(items):
        new_body += ([("op", ",")] if j else []) + item
    clauses[r] = ("RETURN", new_body)
    for c in range(r + 1, len(clauses)):
        head, later = clauses[c]
        out = []
        for j, tok in enumerate(later):
            if tok[0] in ("id", "btick") and tok[1] in aliases and not _is(later[j - 1] if j else None, "."):
                expr = aliases[tok[1]]
                out += expr if _simple(expr) else [("op", "(")] + expr + [("op", ")")]
            else:
                out.append(tok)
        clauses[c] = (head, out)
    return _join(clauses)


def _prefix(label):
    return "".join(ch for ch in label if ch.isupper()).lower() or label[0].lower()


def _node_label(toks, i):
    """Label written right after the variable at i, as in (c:Compound)."""
    if i + 2 < len(toks) and toks[i + 1] == ("op", ":") and toks[i + 2][0] in ("id", "btick"):
        return toks[i + 2][1].strip("`")
    return None


def _variables(toks):
    """Variable name -> name prefix."""
    found = {}

    def define(name, prefix):
        if name not in found or (found[name] in ("n", "v") and prefix not in ("n", "v")):
            found[name] = prefix

    for i, tok in enumerate(toks):
        if tok[0] not in ("id", "btick") or _keyword(tok):
            continue
        prev = toks[i - 1] if i else None
        before = toks[i - 2] if i >= 2 else None
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        after = toks[i + 2] if i + 2 < len(toks) else None
        if prev == ("op", "(") and _is(nxt, ":", ")", "{") and _pattern_paren(toks, i - 1):
            label = _node_label(toks, i)
            define(tok[1], _prefix(label) if label else "n")
        elif prev == ("op", "[") and before and before[0] == "op" and before[1] in ("-", "<-") \
                and _is(nxt, ":", "]", "*", "{"):
            define(tok[1], "r")
        elif nxt == ("op", "=") and after == ("op", "(") and (_is(prev, "MATCH", ",")):
            define(tok[1], "path")
        elif _is(prev, "AS"):
            define(tok[1], "v")
    return found


def _rename(toks):
    names = _variables(toks)
    mapping, counters, out, braces = {}, {}, [], 0
    for i, tok in enumerate(toks):
        prev = toks[i - 1] if i else None
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if tok == ("op", "{"):
            braces += 1
        elif tok == ("op", "}"):
            braces -= 1
        renamable = (
            tok[0] in ("id", "btick") and tok[1] in names
            and not _is(prev, ".", "|", "$")
            and not (_is(prev, ":") and braces == 0)
            and not (_is(nxt, ":") and braces > 0)
            and nxt != ("op", "(")
        )
        if renamable:
            if tok[1] not in mapping:
                prefix = names[tok[1]]
                counters[prefix] = counters.get(prefix, 0) + 1
                mapping[tok[1]] = f"{prefix}{counters[prefix]}"
            tok = ("id", mapping[tok[1]])
        out.append(tok)
    return out


def _naming(toks):
    _check_supported(toks)
    return _rename(_drop_return_aliases(toks))


# ---------------------------------------------------------------------------- L3

def _literal(tok):
    return tok[0] in ("str", "num") or _is(tok, "TRUE", "FALSE")


def _equality(cond):
    """(variable, property, literal) for v.p = literal or literal = v.p, else None."""
    if len(cond) != 5:
        return None
    if (cond[0][0] == "id" and cond[1] == ("op", ".") and cond[2][0] == "id"
            and cond[3] == ("op", "=") and _literal(cond[4])):
        return cond[0][1], cond[2][1], cond[4]
    if (_literal(cond[0]) and cond[1] == ("op", "=") and cond[2][0] == "id"
            and cond[3] == ("op", ".") and cond[4][0] == "id"):
        return cond[2][1], cond[4][1], cond[0]
    return None


def _add_to_map(body, var, prop, lit):
    """Put prop: lit into the map of the first node (var ...) of a pattern; False if not done."""
    for i, tok in enumerate(body):
        if tok != ("op", "(") or i + 2 >= len(body) or body[i + 1] != ("id", var):
            continue
        if not (_pattern_paren(body, i) and _is(body[i + 2], ":", ")", "{")):
            continue
        end = _close(body, i)
        node = body[i:end + 1]
        if ("op", "{") in node:
            start = i + node.index(("op", "{"))
            stop = _close(body, start)
            entries = _split(body[start + 1:stop], lambda t: t == ("op", ","))
            if any(e and e[0][1] == prop for e in entries):
                return False
            sep = [("op", ",")] if body[start + 1:stop] else []
            body[stop:stop] = sep + [("id", prop), ("op", ":"), lit]
        else:
            body[end:end] = [("op", "{"), ("id", prop), ("op", ":"), lit, ("op", "}")]
        return True
    return False


def _join_with(parts, word):
    out = []
    for j, part in enumerate(parts):
        out += ([("id", word)] if j else []) + part
    return out


def _where_into_maps(clauses):
    out = []
    for head, body in clauses:
        prev = out[-1][0] if out else None
        if head == "WHERE" and prev in _MATCHES and not _top_level(body, "OR", "XOR"):
            pattern = list(out[-1][1])
            keep = []
            for cond in _split(body, lambda t: _is(t, "AND")):
                eq = _equality(cond)
                if not (eq and _add_to_map(pattern, *eq)):
                    keep.append(cond)
            out[-1] = (out[-1][0], pattern)
            if keep:
                out.append(("WHERE", _join_with(keep, "AND")))
            continue
        out.append((head, list(body)))
    return out


def _labels(toks):
    found = {}
    for i, tok in enumerate(toks):
        if tok[0] == "id" and i and toks[i - 1] == ("op", "(") and _pattern_paren(toks, i - 1):
            label = _node_label(toks, i)
            if label:
                found.setdefault(tok[1], label)
    return found


def _chain(part):
    """[node, rel, node, ...] token lists, or None if the part is not a plain chain."""
    items, i = [], 0
    while i < len(part):
        if part[i] != ("op", "("):
            return None
        end = _close(part, i)
        items.append(part[i:end + 1])
        i = end + 1
        if i == len(part):
            break
        j = i
        while j < len(part) and part[j] != ("op", "("):
            if part[j] == ("op", "["):
                j = _close(part, j)
            j += 1
        rel = part[i:j]
        if len(rel) < 2 or rel[0][1] not in ("-", "<-") or rel[-1][1] not in ("-", "->"):
            return None
        if len(rel) > 2 and not (rel[1] == ("op", "[") and rel[-2] == ("op", "]")):
            return None
        items.append(rel)
        i = j
    return items if len(items) % 2 == 1 else None


def _rel_parts(rel):
    inner = rel[2:-2] if len(rel) > 2 else None
    return rel[0][1] == "<-", rel[-1][1] == "->", inner


def _make_rel(left, right, inner):
    middle = [("op", "[")] + inner + [("op", "]")] if inner is not None else []
    return [("op", "<-" if left else "-")] + middle + [("op", "->" if right else "-")]


def _orientation_key(items, labels):
    """(number of backward edges, the chain written with labels and without variables)."""
    backward, text = 0, []
    for k, item in enumerate(items):
        inner = item[1:-1] if k % 2 == 0 else (_rel_parts(item)[2] or [])
        var = inner[0][1] if inner and inner[0][0] == "id" and not _keyword(inner[0]) else None
        if var:
            inner = inner[1:]
        if k % 2 == 0:
            label = "" if inner[:1] == [("op", ":")] else ":" + labels.get(var, "")
            text.append(f"({label}{_render(inner)})")
        else:
            left, right, _ = _rel_parts(item)
            backward += left and not right
            text.append(("<" if left else "") + "-" + _render(inner) + "-" + (">" if right else ""))
    return backward, "".join(text)


def _orient(body, labels):
    parts = _split(body, lambda t: t == ("op", ","))
    out = []
    for part in parts:
        items = None if (("op", "*") in part or _top_level(part, "=")) else _chain(part)
        if items and len(items) > 1:
            flipped = []
            for k, item in enumerate(reversed(items)):
                if k % 2 == 0:
                    flipped.append(item)
                else:
                    left, right, inner = _rel_parts(item)
                    flipped.append(_make_rel(right, left, inner))
            if _orientation_key(flipped, labels) < _orientation_key(items, labels):
                part = [tok for item in flipped for tok in item]
        out.append(part)
    return _join_with_comma(out)


def _join_with_comma(parts):
    out = []
    for j, part in enumerate(parts):
        out += ([("op", ",")] if j else []) + part
    return out


def _sort_and(body):
    if _top_level(body, "OR", "XOR"):
        return body
    conds = _split(body, lambda t: _is(t, "AND"))
    return _join_with(sorted(conds, key=_render), "AND")


def _drop_asc(body):
    out, depth = [], 0
    for tok in body:
        if depth == 0 and _is(tok, "ASC", "ASCENDING"):
            continue
        if depth == 0 and _is(tok, "DESCENDING"):
            tok = ("id", "DESC")
        depth = _depth_step(tok, depth)
        out.append(tok)
    return out


def _sort_lists(toks):
    """Sort the literal list after IN and the entries of a map that follows a name."""
    toks = list(toks)
    for i in range(len(toks)):
        tok = toks[i]
        if tok == ("op", "[") and i and _is(toks[i - 1], "IN"):
            end = _close(toks, i)
            items = _split(toks[i + 1:end], lambda t: t == ("op", ","))
            if all(len(item) == 1 and item[0][0] in ("str", "num") for item in items):
                items.sort(key=lambda item: (item[0][0], string_value(item[0])
                                             if item[0][0] == "str" else float(item[0][1])))
                toks[i + 1:end] = _join_with_comma(items)
        elif tok == ("op", "{") and i and toks[i - 1][0] in ("id", "btick") and not _keyword(toks[i - 1]):
            end = _close(toks, i)
            entries = _split(toks[i + 1:end], lambda t: t == ("op", ","))
            if all(len(e) >= 3 and e[1] == ("op", ":") for e in entries):
                entries.sort(key=lambda e: e[0][1])
                toks[i + 1:end] = _join_with_comma(entries)
    return toks


def _form(toks):
    _check_supported(toks)
    labels = _labels(toks)
    clauses = _where_into_maps(_clauses(toks))
    clauses = [(h, _orient(b, labels) if h in _MATCHES else b) for h, b in clauses]
    toks = _sort_lists(_rename(_join(clauses)))
    out = []
    for head, body in _clauses(toks):
        if head == "WHERE":
            body = _sort_and(body)
        elif head == "ORDER BY":
            body = _drop_asc(body)
        out.append((head, body))
    return _join(out)


# ---------------------------------------------------------------------------- L4

def _approach(text):
    from validate import _bindings, _parse  # the regex pattern parser of the CYGNET checks

    toks = _tokenize(text)
    bound = _bindings(_parse(text))
    triples = []
    for head, body in _clauses(toks):
        kind = {"MATCH": "MATCH", "OPTIONAL MATCH": "OPTIONAL", "WHERE": "WHERE"}.get(head)
        if kind is None:
            continue
        tokens = _parse(_render(body))
        for i, rel in enumerate(tokens):
            if rel["kind"] != "rel" or i == 0 or i == len(tokens) - 1:
                continue
            a, b = tokens[i - 1], tokens[i + 1]
            if a["kind"] != "node" or b["kind"] != "node" or not (a.get("in_pattern") and b.get("in_pattern")):
                continue
            la = a["labels"][0] if a["labels"] else bound.get(a["var"], "?")
            lb = b["labels"][0] if b["labels"] else bound.get(b["var"], "?")
            types = "|".join(sorted(rel["types"])) or "*"
            if rel["left"] and not rel["right"]:
                triple = f"{lb}-[{types}]->{la}"
            elif rel["right"] and not rel["left"]:
                triple = f"{la}-[{types}]->{lb}"
            else:
                x, y = sorted((la, lb))
                triple = f"{x}-[{types}]-{y}"
            triples.append(f"{kind} {triple}")
    plain = re.sub(r"'(?:[^'\\]|\\.)*'", "''", text)
    aggregates = [f"{m.group(1).lower()}{' DISTINCT' if m.group(2) else ''}"
                  for m in _AGGREGATES.finditer(plain)]
    literals = sorted({string_value(t) for t in toks if t[0] == "str"})
    return APPROACH_PREFIX + json.dumps(
        {"patterns": sorted(triples), "aggregates": sorted(set(aggregates)), "literals": literals},
        ensure_ascii=False)


# ---------------------------------------------------------------------------- API

def try_normalise(query, level):
    """(text at `level`, True) or (text of the last level that worked, False)."""
    if not query or level <= 0:
        return query, True
    if query.startswith(APPROACH_PREFIX):
        return query, True
    text = query
    steps = [
        lambda t: _render(_cosmetic(_tokenize(t))),
        lambda t: _render(_naming(_tokenize(t))),
        lambda t: _render(_form(_tokenize(t))),
        _approach,
    ]
    for step in steps[:level]:
        try:
            text = step(text)
        except Unsupported:
            return text, False
    return text, True


def normalise(query, level):
    return try_normalise(query, level)[0]


def check_on_hetionet(queries, n=30, seed=0):
    """Run n random (original, L3) pairs whose texts differ; list the pairs whose rows differ."""
    from db import run_cypher
    from evaluate import sig

    pairs = []
    for q in sorted(set(q for q in queries if q)):
        l3, ok = try_normalise(q, 3)
        if ok and l3 != q:
            pairs.append((q, l3))
    sample = random.Random(seed).sample(pairs, min(n, len(pairs)))
    different = []
    for original, l3 in sample:
        a, b = run_cypher(original, None), run_cypher(l3, None)
        ordered = "ORDER BY" in original.upper()
        if "error" in a or "error" in b:
            if a.get("error") != b.get("error"):
                different.append({"query": original, "l3": l3,
                                  "reason": f"error: {a.get('error') or b.get('error')}"})
            continue
        if sig(a["rows"], ordered) != sig(b["rows"], ordered):
            different.append({"query": original, "l3": l3,
                              "reason": f"{a['total_rows']} vs {b['total_rows']} rows"})
    return {"candidates": len(pairs), "checked": len(sample), "different": different}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", type=int, metavar="N", help="check N (original, L3) pairs on Hetionet")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    if not args.check:
        ap.print_help()
        return
    from analyze_repeatability import load_runs

    finals = [r["final_cypher"] for r in load_runs()]
    report = check_on_hetionet(finals, n=args.check, seed=args.seed)
    print(f"{report['checked']} of {report['candidates']} queries whose L3 text differs "
          f"were run on Hetionet; {len(report['different'])} gave different results.")
    for d in report["different"]:
        print(f"\n{d['reason']}\n  original: {d['query']}\n  L3:       {d['l3']}")
    sys.exit(1 if report["different"] else 0)


if __name__ == "__main__":
    main()
