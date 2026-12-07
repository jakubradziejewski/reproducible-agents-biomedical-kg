"""Tests for src/cypher_norm.py: which query texts count as the same at which level."""
import glob
import json
import random
import re
from collections import defaultdict

import pytest

from cypher_norm import normalise, try_normalise

LEVELS = (0, 1, 2, 3, 4)
LOGS = ["results/m5_rerun.jsonl", *sorted(glob.glob("results/claude_m5_*.jsonl"))]


def same(a, b, level):
    return normalise(a, level) == normalise(b, level)


def assert_same_from(a, b, level):
    """Different as raw text, the same at `level` and every level above it."""
    assert not same(a, b, 0)
    for lv in range(level, 5):
        assert same(a, b, lv), f"level {lv}:\n{normalise(a, lv)}\n{normalise(b, lv)}"


def assert_never_same(a, b, levels=(0, 1, 2, 3)):
    """L4 keeps only the approach, so most of these pairs are meant to meet there."""
    for lv in levels:
        assert not same(a, b, lv), f"level {lv}: both became\n{normalise(a, lv)}"


# --- L1 cosmetic ---------------------------------------------------------------------------

def test_l1_line_breaks_and_indentation():
    a = "MATCH (c:Compound)\n  WHERE c.name = 'X'\nRETURN c.name"
    b = "MATCH (c:Compound) WHERE c.name = 'X'   RETURN c.name"
    assert_same_from(a, b, 1)


def test_l1_keyword_case():
    assert_same_from("match (c:Compound) return distinct c.name",
                     "MATCH (c:Compound) RETURN DISTINCT c.name", 1)


def test_l1_trailing_semicolon():
    assert_same_from("MATCH (c:Compound) RETURN c.name;", "MATCH (c:Compound) RETURN c.name", 1)


def test_l1_quote_style():
    assert_same_from('MATCH (c:Compound {name: "Ketamine"}) RETURN c.name',
                     "MATCH (c:Compound {name:'Ketamine'}) RETURN c.name", 1)


def test_l1_space_inside_map_and_after_comma():
    assert_same_from("MATCH (c:Compound {name: 'X'}) RETURN c.name,c.id",
                     "MATCH (c:Compound {name:'X'}) RETURN c.name, c.id", 1)


# --- L2 naming -----------------------------------------------------------------------------

def test_l2_variable_names():
    a = "MATCH (drug:Compound)-[:BINDS_CbG]->(target:Gene) RETURN drug.name, target.name"
    b = "MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN c.name, g.name"
    assert not same(a, b, 1)
    assert_same_from(a, b, 2)


def test_l2_return_alias():
    a = "MATCH (c:Compound) RETURN c.name AS compound"
    b = "MATCH (c:Compound) RETURN c.name AS name"
    assert not same(a, b, 1)
    assert_same_from(a, b, 2)


def test_l2_alias_in_order_by_is_replaced_by_its_expression():
    a = "MATCH (c:Compound) RETURN c.name AS n ORDER BY n"
    b = "MATCH (x:Compound) RETURN x.name AS name ORDER BY name"
    assert_same_from(a, b, 2)
    assert normalise(a, 2) == "MATCH (c1:Compound) RETURN c1.name ORDER BY c1.name"


def test_l2_aggregate_alias_in_order_by():
    a = ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN c.name AS name, count(g) AS n "
         "ORDER BY n DESC, name")
    assert normalise(a, 2) == ("MATCH (c1:Compound)-[:BINDS_CbG]->(g1:Gene) "
                               "RETURN c1.name, count(g1) ORDER BY count(g1) DESC, c1.name")


def test_l2_relationship_and_unlabelled_names():
    a = "MATCH (x)-[rel:TREATS_CtD]->(y:Disease) RETURN x, type(rel)"
    assert normalise(a, 2) == "MATCH (n1)-[r1:TREATS_CtD]->(d1:Disease) RETURN n1, type(r1)"


def test_l2_backticked_alias_in_order_by():
    a = ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN g.name AS `bound gene`, "
         "count(c) AS `n c` ORDER BY `n c` DESC, `bound gene` ASC")
    b = ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN g.name AS gene, "
         "count(c) AS n ORDER BY count(c) DESC, g.name ASC")
    assert_same_from(a, b, 2)


# --- L3 form -------------------------------------------------------------------------------

def test_l3_and_order():
    a = "MATCH (c:Compound) WHERE c.id > 1 AND c.name CONTAINS 'a' RETURN c.name"
    b = "MATCH (c:Compound) WHERE c.name CONTAINS 'a' AND c.id > 1 RETURN c.name"
    assert not same(a, b, 2)
    assert_same_from(a, b, 3)


def test_l3_in_list_order():
    a = "MATCH (c:Compound) WHERE c.name IN ['B','A'] RETURN c.name"
    b = "MATCH (c:Compound) WHERE c.name IN ['A','B'] RETURN c.name"
    assert not same(a, b, 2)
    assert_same_from(a, b, 3)


def test_l3_inline_map_and_where_equality():
    a = "MATCH (c:Compound {name:'X'}) RETURN c.name"
    b = "MATCH (c:Compound) WHERE c.name = 'X' RETURN c.name"
    assert not same(a, b, 2)
    assert_same_from(a, b, 3)


def test_l3_where_equality_with_literal_first():
    assert_same_from("MATCH (c:Compound {name:'X'}) RETURN c.name",
                     "MATCH (c:Compound) WHERE 'X' = c.name RETURN c.name", 3)


def test_l3_path_direction_sonnet_q03():
    a = ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene)<-[:ASSOCIATES_DaG]-(d:Disease "
         "{name:'endogenous depression'}) WHERE c.name IN ['Dextromethorphan','Bupropion',"
         "'Pramipexole','Ketamine'] RETURN DISTINCT c.name AS compound, g.name AS gene")
    b = ("MATCH (d:Disease {name:'endogenous depression'})-[:ASSOCIATES_DaG]->(g:Gene)"
         "<-[:BINDS_CbG]-(c:Compound) WHERE c.name IN ['Dextromethorphan','Bupropion',"
         "'Pramipexole','Ketamine'] RETURN DISTINCT c.name AS compound, g.name AS gene")
    assert not same(a, b, 2)
    assert_same_from(a, b, 3)


def test_l3_single_backward_edge_written_forward():
    assert_same_from("MATCH (g:Gene)<-[:BINDS_CbG]-(c:Compound) RETURN c.name, g.name",
                     "MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN c.name, g.name", 3)


def test_l3_asc_is_the_default():
    assert_same_from("MATCH (c:Compound) RETURN c.name ORDER BY c.name ASC",
                     "MATCH (c:Compound) RETURN c.name ORDER BY c.name", 3)


# --- pairs that must stay different --------------------------------------------------------

@pytest.mark.parametrize("a, b", [
    ("MATCH (d:Disease {name:'Vitiligo'}) RETURN d.name",
     "MATCH (d:Disease {name:'vitiligo'}) RETURN d.name"),
    ("MATCH (c:Compound) RETURN c.name", "MATCH (c:Compound) RETURN DISTINCT c.name"),
    ("MATCH (d:Disease) WHERE d.name CONTAINS 'depress' RETURN d.name",
     "MATCH (d:Disease) WHERE d.name CONTAINS 'endogenous depression' RETURN d.name"),
    ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN g.name",
     "MATCH (c:Compound)-[:UPREGULATES_CuG]->(g:Gene) RETURN g.name"),
    ("MATCH (c:Compound) WHERE c.id = 1 OR c.id = 2 AND c.name = 'X' RETURN c.name",
     "MATCH (c:Compound) WHERE c.id = 2 AND c.name = 'X' OR c.id = 1 RETURN c.name"),
    # the same two Compound variables, used the other way round
    ("MATCH (a:Compound {name:'X'})-[:RESEMBLES_CrC]->(b:Compound) RETURN b.name",
     "MATCH (b:Compound {name:'X'})-[:RESEMBLES_CrC]->(a:Compound) RETURN b.name"),
    ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN c.name, g.name",
     "MATCH (c:Compound) OPTIONAL MATCH (c)-[:BINDS_CbG]->(g:Gene) RETURN c.name, g.name"),
    ("UNWIND ['B','A'] AS n MATCH (c:Compound {name:n}) RETURN c.name",
     "UNWIND ['A','B'] AS n MATCH (c:Compound {name:n}) RETURN c.name"),
])
def test_stays_different(a, b):
    assert_never_same(a, b)


@pytest.mark.parametrize("a, b", [
    ("MATCH (d:Disease {name:'Vitiligo'}) RETURN d.name",
     "MATCH (d:Disease {name:'vitiligo'}) RETURN d.name"),
    ("MATCH (d:Disease) WHERE d.name CONTAINS 'depress' RETURN d.name",
     "MATCH (d:Disease) WHERE d.name CONTAINS 'endogenous depression' RETURN d.name"),
    ("MATCH (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN g.name",
     "MATCH (c:Compound)-[:UPREGULATES_CuG]->(g:Gene) RETURN g.name"),
])
def test_different_literals_and_types_stay_different_at_l4(a, b):
    assert_never_same(a, b, LEVELS)


def test_match_vs_optional_match_of_the_same_path_differ_at_l4():
    a = "MATCH (c:Compound {name:'X'}) MATCH (c)-[:BINDS_CbG]->(g:Gene) RETURN c.name, g.name"
    b = ("MATCH (c:Compound {name:'X'}) OPTIONAL MATCH (c)-[:BINDS_CbG]->(g:Gene) "
         "RETURN c.name, g.name")
    assert normalise(a, 4) != normalise(b, 4)


def test_undirected_relationship_gets_no_direction():
    a = "MATCH (g:Gene)-[:INTERACTS_GiG]-(h:Gene) RETURN g.name"
    assert normalise(a, 3) == "MATCH (g1:Gene)-[:INTERACTS_GiG]-(g2:Gene) RETURN g1.name"
    assert normalise(a, 4) != normalise(a.replace("]-(h", "]->(h"), 4)


def test_conditions_not_sorted_across_with_stages():
    a = ("MATCH (c:Compound) WHERE c.id > 1 WITH c MATCH (c)-[:BINDS_CbG]->(g:Gene) "
         "WHERE g.id > 2 RETURN g.name")
    b = ("MATCH (c:Compound) WHERE g.id > 2 WITH c MATCH (c)-[:BINDS_CbG]->(g:Gene) "
         "WHERE c.id > 1 RETURN g.name")
    for lv in (0, 1, 2, 3):
        assert not same(a, b, lv)


def test_unwind_list_keeps_its_order():
    a = "UNWIND ['B','A'] AS n RETURN n"
    assert "['B','A']" in normalise(a, 3).replace(" ", "")


# --- edge cases ----------------------------------------------------------------------------

def test_text_inside_quotes_is_never_renamed_or_upper_cased():
    a = "match (c:Compound {name:'c'}) where c.name <> 'match c' return c.name"
    out = normalise(a, 3)
    assert "'c'" in out and "'match c'" in out
    assert "c1" in out and "MATCH" in out


def test_disease_named_set_is_left_alone():
    out = normalise("MATCH (d:Disease {name:'set'}) RETURN d.name", 3)
    assert "'set'" in out


def test_variable_names_that_are_part_of_other_names():
    a = "MATCH (c:Compound)-[:RESEMBLES_CrC]->(c2:Compound) RETURN c.name, c2.name, count(c)"
    assert normalise(a, 2) == ("MATCH (c1:Compound)-[:RESEMBLES_CrC]->(c2:Compound) "
                               "RETURN c1.name, c2.name, count(c1)")
    b = "MATCH (c2:Compound)-[:RESEMBLES_CrC]->(c:Compound) RETURN c2.name, c.name, count(c2)"
    assert same(a, b, 2)


@pytest.mark.parametrize("query", [
    "MATCH (c:Compound) RETURN c.name AS name UNION MATCH (d:Disease) RETURN d.name AS name",
    "MATCH (c:Compound) WITH c AS drug RETURN drug.name",
    "MATCH (c:Compound) RETURN [x IN ['a','b'] WHERE x = c.name] AS hits",
    "MATCH (c:Compound) // the drugs\nRETURN c.name",
    "MATCH (c:`Compound`) RETURN c.name",
    "MATCH (g:Gene)-[:INTERACTS_GiG*1..2]-(h:Gene) RETURN h.name",
    "MATCH (c:Compound) WHERE (c)-[:TREATS_CtD]->(:Disease) RETURN c.name",
    "MATCH (c:Compound) WHERE any(x IN ['a'] WHERE x = c.name) RETURN c.name",
    "MATCH p = (c:Compound)-[:BINDS_CbG]->(g:Gene) RETURN p",
    "MATCH (d:Disease) WHERE d.name STARTS WITH 'a' RETURN d.name",
    "this is not cypher ' at all",
])
def test_hard_queries_never_raise(query):
    for lv in LEVELS:
        text, ok = try_normalise(query, lv)
        assert isinstance(text, str) and isinstance(ok, bool)


def test_union_is_flagged_not_normalised():
    q = "MATCH (c:Compound) RETURN c.name AS name UNION MATCH (d:Disease) RETURN d.name AS name"
    text, ok = try_normalise(q, 3)
    assert ok is False
    assert text == normalise(q, 1)


def test_comprehension_is_flagged_not_normalised():
    q = "MATCH (c:Compound) RETURN [x IN ['b','a'] WHERE x = c.name] AS hits"
    assert try_normalise(q, 2)[1] is False


def test_comment_and_backtick_label_are_cosmetic():
    assert same("MATCH (c:`Compound`) // the drugs\nRETURN c.name",
                "MATCH (c:Compound) RETURN c.name", 1)


def test_with_alias_is_renamed_consistently():
    a = "MATCH (c:Compound) WITH c AS drug RETURN drug.name"
    b = "MATCH (x:Compound) WITH x AS y RETURN y.name"
    assert same(a, b, 2)


def test_starts_with_is_not_a_with_clause():
    a = "MATCH (d:Disease) WHERE d.name STARTS WITH 'a' AND d.id > 1 RETURN d.name"
    b = "MATCH (d:Disease) WHERE d.id > 1 AND d.name STARTS WITH 'a' RETURN d.name"
    assert same(a, b, 3)


@pytest.mark.parametrize("query", [None, ""])
def test_none_and_empty(query):
    for lv in LEVELS:
        assert normalise(query, lv) == query


# --- checks on all logged queries ----------------------------------------------------------

def _logged():
    runs = []
    for path in LOGS:
        with open(path, encoding="utf-8") as f:
            runs += [json.loads(line) for line in f]
    return runs


@pytest.fixture(scope="module")
def logged_runs():
    return _logged()


@pytest.fixture(scope="module")
def logged_queries(logged_runs):
    queries = set()
    for r in logged_runs:
        for s in r["steps"]:
            if s.get("cypher"):
                queries.add(s["cypher"])
    return sorted(queries)


def test_no_logged_query_raises(logged_queries):
    for q in logged_queries:
        for lv in LEVELS:
            try_normalise(q, lv)


def test_normalising_twice_is_normalising_once(logged_queries):
    for q in logged_queries:
        for lv in LEVELS:
            once = normalise(q, lv)
            assert normalise(once, lv) == once, f"level {lv}:\n{q}\n{once}"


def test_distinct_counts_never_go_up(logged_runs):
    groups = defaultdict(list)
    for r in logged_runs:
        groups[(r["model"], r["condition"], r["qid"])].append(r["final_cypher"])
    for key, queries in groups.items():
        counts = [len({normalise(q, lv) for q in queries}) for lv in LEVELS]
        assert counts == sorted(counts, reverse=True), (key, counts)


def _literals(query):
    out = []
    for m in re.finditer(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"", query):
        text = m.group(1) if m.group(1) is not None else m.group(2)
        out.append(re.sub(r"\\(.)", r"\1", text))
    return sorted(out)


def test_string_literals_survive_up_to_l3(logged_queries):
    for q in logged_queries:
        want = _literals(q)
        for lv in (1, 2, 3):
            assert _literals(normalise(q, lv)) == want, f"level {lv}:\n{q}"


def test_most_logged_final_queries_are_normalised(logged_runs):
    finals = {r["final_cypher"] for r in logged_runs if r["final_cypher"]}
    ok = sum(try_normalise(q, 3)[1] for q in finals)
    assert ok / len(finals) > 0.9


@pytest.mark.slow
def test_l3_gives_the_same_rows_on_hetionet(logged_runs):
    from cypher_norm import check_on_hetionet
    finals = sorted({r["final_cypher"] for r in logged_runs if r["final_cypher"]})
    try:
        report = check_on_hetionet(finals, n=30, seed=0)
    except ConnectionError:
        pytest.skip("Hetionet is offline")
    assert report["checked"] > 0
    assert report["different"] == [], report["different"]
