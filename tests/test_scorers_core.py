"""Purely offline language/security contract tests (no engine or API needed)."""
from __future__ import annotations

import ast
import dataclasses
import json
import random
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scoring import _lexical_parts
from qatlas_search.scorers import (
    CompiledScorer, ScorerError, capabilities, compile_scorer,
    rank_candidates, ranking_metadata,
)
from qatlas_search.scorers import compiler, features
from qatlas_search.scorers.schema import (
    LANGUAGE, MAX_AST_DEPTH, MAX_AST_NODES, MAX_CANDIDATES,
    MAX_EXPLANATION_BYTES, MAX_PROGRAM_BYTES, MAX_REQUEST_BYTES,
)


QUERY = SearchQuery.parse('"surface code" threshold')


def program(score="1", filter=None):
    raw = {"language": LANGUAGE, "score": score}
    if filter is not None:
        raw["filter"] = filter
    return compile_scorer(raw)


def run(score="1", *, filter=None, papers=None, explain=False, explain_top=100, query=QUERY):
    return rank_candidates(query, [Paper(title="surface code")] if papers is None else papers,
                           program(score, filter), as_of_year=2026,
                           explain=explain, explain_top=explain_top)


@pytest.mark.parametrize("raw,field", [
    (None, "scorer"), ([], "scorer"), ("1", "scorer"), (True, "scorer"),
    ({}, "language"), ({"score": "1"}, "language"), ({"language": LANGUAGE}, "score"),
    ({"language": "unknown", "score": "1"}, "language"),
    ({"language": LANGUAGE, "score": 1}, "score"),
    ({"language": LANGUAGE, "score": True}, "score"),
    ({"language": LANGUAGE, "score": None}, "score"),
    ({"language": LANGUAGE, "score": "1", "filter": False}, "filter"),
    ({"language": LANGUAGE, "score": "1", "filter": None}, "filter"),
    ({"language": LANGUAGE, "score": "1", "api_key": "secret-dont-echo"}, "scorer"),
])
def test_strict_schema_and_safe_error(raw, field):
    with pytest.raises(ScorerError) as caught:
        compile_scorer(raw)
    error = caught.value
    assert error.status_code == 422
    assert error.detail["field"] == field
    assert str(error) == error.detail["message"]
    assert "secret-dont-echo" not in json.dumps(error.detail)
    assert "input" not in error.detail


def test_cyclic_and_arbitrary_objects_never_serialized():
    cyclic = {}
    cyclic["score"] = cyclic
    with pytest.raises(ScorerError):
        compile_scorer(cyclic)
    class Hostile:
        def __str__(self):
            raise AssertionError("Must not stringify input")
    with pytest.raises(ScorerError):
        compile_scorer({"language": LANGUAGE, "score": Hostile()})
    with pytest.raises(ScorerError):
        compile_scorer({"language": LANGUAGE, "score": "\ud800"})


@pytest.mark.parametrize("payload", [
    "__import__('os').system('false')", "open('secret')", "getattr(lexical, 'x')",
    "lexical.__class__", "(1).__class__.__mro__", "lexical[0]", "[1, 2]", "{1:2}",
    "{1,2}", "(1,2)", "[x for x in (1,2)]", "(x for x in ())", "lambda: 1",
    "(x := 1)", "1 if true else 2", "2 ** 100000000", "1 // 2", "1 % 2", "1 << 2",
    "1 | 2", "~1", "1 < lexical < 3", "lexical is lexical", "lexical in []",
    "True", "False", "None", "null", "'text'", 'f"{lexical}"', "b'x'", "1j",
    "nan", "inf", "1e999", "0xff", "0b10", "1_000", "ℓexical", "# comment\n1",
    "min(1, b=2)", "min(*(1,2))", "min(**{})", "min(1)", "abs(1,2)",
    "sum(1,2)", "math.sqrt(1)", "where(true, 1)", "1; 2", "", "\x00",
    "import os", "for x in y: 1", "await lexical", "yield 1",
])
def test_attack_and_unsupported_syntax(payload):
    with pytest.raises(ScorerError) as caught:
        program(payload)
    assert caught.value.status_code == 422
    assert caught.value.detail["field"] == "score"
    assert "position" in caught.value.detail


@pytest.mark.parametrize("score,filter", [
    ("citations + 1", None), ("log1p(citations)", None), ("citations", None),
    ("year / 2", None), ("age_years > 1", None), ("true", None), ("1 + true", None),
    ("abs(false)", None), ("where(1, 2, 3)", None), ("where(true, 1, false)", None),
    ("coalesce(citations, year)", None), ("coalesce(citations, false)", None),
    ("where(true, citations, 0)", None), ("1", "citations == 0"), ("1", "true == 1"),
    ("1", "true < false"), ("1", "lexical and true"), ("1", "not lexical"),
    ("1", "lexical"), ("citations + 1", "not is_missing(citations)"),
    ("where(is_missing(citations), 0, citations + 1)", None),
])
def test_strict_types_and_no_null_branch_inference(score, filter):
    with pytest.raises(ScorerError) as caught:
        program(score, filter)
    assert caught.value.detail["code"] == "type"


@pytest.mark.parametrize("expr,expected", [
    ("1 + 2 * 3", 7), ("(1 + 2) * 3", 9), ("8 / 2 / 2", 2), ("3 - 2 - 1", 0),
    ("-2 * +3", -6), (".5 + 1e1", 10.5), ("min(3, 2)", 2), ("max(3,2)", 3),
    ("abs(-3)", 3), ("clamp(4, 0, 2)", 2), ("clamp(-1, 0, 2)", 0),
    ("sqrt(9)", 3), ("log1p(0)", 0), ("exp(0)", 1), ("exp(-1000)", 0),
    ("where(not false and false or true, 3, 9)", 3),
    ("where(true == not false, 1, 2)", None),
    ("where(true == (not false), 1, 2)", 1),
    ("coalesce(1, 9)", 1), ("where(coalesce(true, false), 1, 2)", 1),
])
def test_operators_and_fixed_functions(expr, expected):
    if expected is None:
        with pytest.raises(ScorerError):
            program(expr)
    else:
        assert run(expr).papers[0].score == pytest.approx(expected)


@pytest.mark.parametrize("score,filter,kept", [
    ("where(true, 7, 1 / 0)", None, True),
    ("where(false, sqrt(-1), 7)", None, True),
    ("7", "false and 1 / 0 > 0", False),
    ("7", "true or exp(10000) > 0", True),
    ("1 / 0", "false", False),
    ("7", "false and true and sqrt(-1) > 0", False),
    ("coalesce(7, 1 / 0)", None, True),
])
def test_short_circuit(score, filter, kept):
    batch = run(score, filter=filter)
    assert bool(batch.papers) is kept
    if kept:
        assert batch.papers[0].score == 7


@pytest.mark.parametrize("score", ["1 / 0", "sqrt(-1)", "log1p(-1)", "exp(10000)", "1e308 * 2", "clamp(1, 3, 2)"])
def test_executed_numeric_errors_and_empty_set(score):
    compiled = program(score)
    assert rank_candidates(QUERY, [], compiled, as_of_year=2026).papers == []
    with pytest.raises(ScorerError) as caught:
        run(score)
    assert caught.value.detail["field"] == "score"
    assert caught.value.detail["candidate_index"] == 0
    assert caught.value.detail["position"]["column"] == 1


def test_runtime_filter_position_and_second_candidate_no_partial_mutation():
    papers = [Paper(title="a", citations=1, score=42, score_detail={"lexical": 42}),
              Paper(title="b", citations=0, score=43)]
    before = [p.model_dump() for p in papers]
    with pytest.raises(ScorerError) as caught:
        run("1", filter="1 / coalesce(citations, 0) > 0", papers=papers)
    assert caught.value.detail["field"] == "filter"
    assert caught.value.detail["candidate_index"] == 1
    assert [p.model_dump() for p in papers] == before
    with pytest.raises(ScorerError) as caught:
        program("(1 +\n sqrt(-1))") and run("(1 +\n sqrt(-1))")
    assert caught.value.detail["position"]["line"] == 2
    assert caught.value.detail["position"]["column"] == 2


@pytest.mark.parametrize("citations,year,expected_citations,expected_year,expected_age", [
    (None, None, -1, -1, -1), (-1, 0, -1, -1, -1), (0, -99, 0, -1, -1),
    (30, 2020, 30, 2020, 6), (1, 2030, 1, 2030, 0),
])
def test_nullable_feature_mapping(citations, year, expected_citations, expected_year, expected_age):
    paper = Paper(title="", citations=citations, year=year)
    for name, expected in [("citations", expected_citations), ("year", expected_year), ("age_years", expected_age)]:
        assert run(f"coalesce({name}, -1)", papers=[paper]).papers[0].score == expected
    assert bool(run("1", filter="is_missing(citations)", papers=[paper]).papers) == (expected_citations == -1)


def test_lexical_phrase_identity_and_source_mapping():
    papers = [Paper(title="surface code", abstract="threshold", source=" arxiv, ,arxiv,openalex, openalex ")]
    base, phrase = _lexical_parts(QUERY, papers[0])
    assert run("lexical", papers=papers).papers[0].score == base
    assert run("phrase", papers=papers).papers[0].score == phrase
    assert run("source_count", papers=papers).papers[0].score == 2
    assert run("source_count", papers=[Paper(title="")]).papers[0].score == 0
    identity = SearchQuery(text="", doi="10.1/x", required_phrases=["surface code"])
    assert run("lexical + phrase", papers=papers, query=identity).papers[0].score == 0
    multiple = SearchQuery.parse('"surface code" "surface code" "surface code"')
    assert run("phrase", papers=papers, query=multiple).papers[0].score == 1.5


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True, "3", 10**400])
def test_only_used_bad_numeric_features_fail(bad):
    paper = Paper.model_construct(title="surface code", citations=bad, year=bad)
    assert run("1", papers=[paper]).papers[0].score == 1
    assert run("where(true, 2, coalesce(citations, 0))", papers=[paper]).papers[0].score == 2
    assert run("1", filter="false", papers=[paper]).papers == []
    for score in ("coalesce(citations, 0)", "coalesce(year, 0)", "coalesce(age_years, 0)"):
        with pytest.raises(ScorerError) as caught:
            run(score, papers=[paper])
        assert caught.value.detail["candidate_index"] == 0


def test_unused_lexical_half_is_not_validated(monkeypatch):
    monkeypatch.setattr(features, "_lexical_parts", lambda *args: (0.5, float("nan")))
    assert run("lexical").papers[0].score == 0.5
    with pytest.raises(ScorerError):
        run("phrase")


def test_stable_descending_exact_scores_no_input_mutation_or_extra_paper_fields():
    papers = [Paper(title=str(i), citations=n, score=99, score_detail={"lexical": 99}, raw_score=0.4)
              for i, n in enumerate([2, 3, 2, 0])]
    batch = run("coalesce(citations, 0) - 3", papers=papers)
    assert [p.title for p in batch.papers] == ["1", "0", "2", "3"]
    assert [p.score for p in batch.papers] == [0, -1, -1, -3]
    assert all(p.score_detail is None and p.raw_score == 0.4 for p in batch.papers)
    assert all(p.score == 99 and p.score_detail == {"lexical": 99} for p in papers)
    assert all(p is not original for p in batch.papers for original in papers)
    assert "score_explanation" not in batch.papers[0].model_dump()
    precise = run("coalesce(citations, 0) * 1e-10", papers=papers)
    assert precise.papers[0].score == pytest.approx(3e-10)
    assert precise.papers[0].score != 0
    assert batch.explanations is None


def balanced_terms(n):
    if n == 1:
        return "1"
    return f"({balanced_terms(n // 2)} + {balanced_terms(n - n // 2)})"


def test_byte_limit_at_boundary_and_utf8_encoded_size():
    raw = {"language": LANGUAGE, "score": "1"}
    base = len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode())
    raw["score"] += " " * (MAX_PROGRAM_BYTES - base)
    assert program().scorer_hash == compile_scorer(raw).scorer_hash
    raw["score"] += " "
    with pytest.raises(ScorerError) as caught:
        compile_scorer(raw)
    assert caught.value.status_code == 413
    with pytest.raises(ScorerError) as caught:
        compile_scorer({"language": LANGUAGE, "score": "1" + "\u3000" * 1500})
    assert caught.value.status_code == 413
    with pytest.raises(ScorerError) as caught:
        program(" " * 1000000)
    assert caught.value.status_code == 413


def test_combined_node_limit_and_ast_depth_boundary():
    assert MAX_AST_NODES == 256 and MAX_AST_DEPTH == 32
    assert run(balanced_terms(84)).papers[0].score == 84
    with pytest.raises(ScorerError) as caught:
        program(balanced_terms(85))
    assert caught.value.detail["code"] == "node_limit"
    with pytest.raises(ScorerError) as caught:
        program(balanced_terms(50), f"{balanced_terms(50)} > 0")
    assert caught.value.detail["code"] == "node_limit"
    assert run("+" * 30 + "1").papers[0].score == 1
    with pytest.raises(ScorerError) as caught:
        program("+" * 31 + "1")
    assert caught.value.detail["code"] == "depth_limit"


def test_parser_preflight_before_ast_and_recursion_safety(monkeypatch):
    parse = Mock(wraps=ast.parse)
    monkeypatch.setattr(compiler.ast, "parse", parse)
    for payload in ["(" * 1000 + "1" + ")" * 1000, "9" * 3900]:
        parse.reset_mock()
        with pytest.raises(ScorerError):
            program(payload)
        # The default true filter is parsed; the hostile score is not.
        assert parse.call_count == 1
    monkeypatch.setattr(compiler.ast, "parse", Mock(side_effect=RecursionError))
    with pytest.raises(ScorerError):
        program("1")


def test_seeded_malformed_inputs_never_leak_parser_exceptions():
    rng = random.Random(17)
    parts = ['(', ')', '[', ']', '{', '}', ':', ',', '.', '+', '-', '*', '/', '**',
             'true', 'false', 'True', 'None', 'lexical', 'citations', 'coalesce',
             'where', '1', '1e999', '"x"', '\\', '\n', '\x00', ' ', 'and', 'or', 'not']
    for _ in range(5000):
        payload = ''.join(rng.choice(parts) for _ in range(rng.randrange(1, 60)))
        try:
            program(payload)
        except ScorerError as error:
            assert error.status_code == 422


def test_tokenizer_system_error_is_safe(monkeypatch):
    monkeypatch.setattr(compiler.tokenize, "generate_tokens", Mock(side_effect=SystemError))
    with pytest.raises(ScorerError) as caught:
        program("1")
    assert caught.value.detail["code"] == "syntax"


def test_candidate_limit_includes_filtered_and_does_not_execute():
    papers = [Paper(title=str(i)) for i in range(MAX_CANDIDATES)]
    assert len(run("1", papers=papers).papers) == MAX_CANDIDATES
    with pytest.raises(ScorerError) as caught:
        run("1 / 0", filter="false", papers=papers + [Paper(title="extra")])
    assert caught.value.detail["code"] == "candidate_limit"
    assert caught.value.detail["limit"] == 1000
    assert caught.value.detail["actual"] == 1001


def test_hash_canonical_stable_versioned_and_context_free():
    a = program("lexical + 1")
    b = program(" ( lexical + 1.0 ) ", "true")
    assert isinstance(a, CompiledScorer)
    assert a.scorer_hash == b.scorer_hash
    assert len(a.scorer_hash) == 64
    assert a.scorer_hash != program("lexical + 2").scorer_hash
    assert a.scorer_hash != program("lexical + 1", "false").scorer_hash
    metadata = ranking_metadata(a, 2026)
    assert metadata == {"source": "scorer", "weights": None, "language": LANGUAGE,
                        "feature_version": "v1", "scorer_hash": a.scorer_hash, "as_of_year": 2026,
                        "score_scale": "custom", "scorer": {"language": LANGUAGE, "filter": "true", "score": "lexical + 1"}}
    assert ranking_metadata(a, 1900)["scorer_hash"] == metadata["scorer_hash"]
    metadata["scorer"]["score"] = "9"
    assert a.score == "lexical + 1"
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.scorer_hash = "bad"
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.score_plan.op = "bad"
    with pytest.raises(ValidationError):
        a.program.score = "bad"
    with pytest.raises(TypeError):
        compiler.FUNCTION_ARITY["open"] = 1


def test_explanations_same_execution_only_used_features_and_chosen_branches(monkeypatch):
    original = features._lexical_parts
    calls = Mock(wraps=original)
    monkeypatch.setattr(features, "_lexical_parts", calls)
    batch = run("where(true, lexical + phrase + coalesce(citations, 4), 1 / 0)",
                filter="true or sqrt(-1) > 0", explain=True)
    assert calls.call_count == 1
    explanation = batch.explanations[0]
    assert explanation["score"] == batch.papers[0].score
    assert explanation["filter"] is True and not explanation["truncated"]
    assert set(explanation["features"]) == {"lexical", "phrase", "citations"}
    steps = explanation["steps"]
    assert any(step.get("used_fallback") is True for step in steps)
    assert any(step.get("branch") == "then" for step in steps)
    assert any(step.get("skipped_operands") == 1 for step in steps)
    assert not any(step["op"] in ("/", "sqrt") for step in steps)


@pytest.mark.parametrize("count,top", [(100, 10), (1000, 100), (1000, 1000)])
def test_bounded_explanations_for_full_candidates_and_stable_top_alignment(count, top):
    papers = [Paper(title=str(i), citations=i // 2) for i in range(count)]
    score = "coalesce(citations, 0) + " + balanced_terms(75)
    batch = run(score, papers=papers, explain=True, explain_top=top)
    assert len(batch.papers) == count and len(batch.explanations) == top
    assert len(json.dumps(batch.explanations, allow_nan=False).encode()) <= MAX_EXPLANATION_BYTES
    assert any(item["truncated"] for item in batch.explanations)
    for paper, explanation in zip(batch.papers, batch.explanations):
        if "candidate_index" in explanation:
            assert explanation["candidate_index"] == int(paper.title)
            assert explanation["score"] == paper.score
    assert [p.title for p in batch.papers[:2]] == [str(count - 2), str(count - 1)]


def test_explanation_empty_filtered_zero_count_and_late_winner():
    assert run(papers=[], explain=True).explanations == []
    assert run(filter="false", explain=True).explanations == []
    assert run(explain=True, explain_top=0).explanations == []
    papers = [Paper(title=str(i), citations=i) for i in range(1000)]
    batch = run("coalesce(citations, 0)", papers=papers, explain=True, explain_top=1)
    assert batch.papers[0].title == "999"
    assert batch.explanations[0]["candidate_index"] == 999
    assert not batch.explanations[0]["truncated"]


def test_capabilities_json_schema_limits_examples_and_fresh_objects():
    caps = capabilities()
    json.dumps(caps, allow_nan=False)
    assert set(caps["features"]) == {"lexical", "phrase", "citations", "year", "age_years", "source_count"}
    assert caps["schema"]["required"] == ["language", "score"]
    assert caps["schema"]["additionalProperties"] is False
    assert caps["schema"]["properties"]["filter"]["default"] == "true"
    assert MAX_REQUEST_BYTES == MAX_EXPLANATION_BYTES == 65536
    assert caps["limits"]["max_program_bytes"] == 4096
    assert set(caps["functions"]) == set(compiler.FUNCTION_ARITY)
    for example in caps["examples"]:
        compiled = compile_scorer(example)
        rank_candidates(QUERY, [Paper(title="surface code", citations=10, year=2025)], compiled, as_of_year=2026)
    caps["features"].clear()
    assert len(capabilities()["features"]) == 6
