"""Offline CLI scorer wiring, safety and legacy auto regression tests."""
from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from qatlas_search import cli
from qatlas_search.backends.base import Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper
from qatlas_search.scoring import ScoringWeights


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(default_tools="fixture"))


@pytest.fixture
def program_file(tmp_path):
    def write(score="-1.23456789", **extra):
        path = tmp_path / "scorer.json"
        path.write_text(json.dumps({"language": "qatlas-expr-v1", "score": score, **extra}), encoding="utf-8")
        return str(path)
    return write


def detail(capsys):
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" not in captured.err
    error = json.loads(captured.err)["detail"]
    assert isinstance(error, dict)
    assert error["code"] and error["message"]
    return error


class FixtureBackend(Backend):
    name = "fixture"
    key_setting = "openalex_api_key"  # exposes the old function-as-api_keys .get bug
    supports_identity = True

    def __init__(self, papers=None, error=None):
        self.papers = papers if papers is not None else [Paper(title="quantum test", year=2020, citations=5, source="fixture")]
        self.error = error
        self.calls = 0

    def search(self, query, settings):
        self.calls += 1
        return self.papers, self.error


@pytest.fixture
def backend(monkeypatch):
    result = FixtureBackend()
    monkeypatch.setattr(cli, "select_backends", lambda *a, **kw: [result])
    return result


def test_custom_json_does_not_expand_bounded_explanations(backend, program_file, capsys):
    from qatlas_search.scorers.schema import MAX_EXPLANATION_BYTES
    backend.papers = [Paper(title=f"quantum test {i}", source="fixture") for i in range(10)]
    path = program_file(" + ".join(["lexical"] * 20))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", path,
                     "--explain", "--top", "10", "--json"]) == 0
    output = capsys.readouterr().out.strip()
    assert "\n" not in output  # pretty printing can nearly double the trace budget
    explanations = [hit["score_explanation"] for hit in json.loads(output)["results"]]
    assert len(json.dumps(explanations).encode()) <= MAX_EXPLANATION_BYTES


def test_capabilities_without_query_settings_or_network(monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", Mock(side_effect=AssertionError("read settings")))
    monkeypatch.setattr(cli, "_resolve_server", Mock(side_effect=AssertionError("resolve auth")))
    assert cli.main(["--list-scoring-capabilities"]) == 0
    from qatlas_search.scorers import capabilities
    assert json.loads(capsys.readouterr().out) == capabilities()


@pytest.mark.parametrize("flags", [
    ["--ranking", "scorer"],
    ["--scorer-file", "secret-path"],
    ["--ranking", "auto", "--scorer-file", "secret-path"],
    ["--explain"],
    ["--ranking", "auto", "--explain"],
])
def test_server_scorer_rejected_before_auth_config_and_network(flags, monkeypatch, capsys):
    auth = Mock(side_effect=AssertionError("resolve auth"))
    settings = Mock(side_effect=AssertionError("read settings"))
    monkeypatch.setattr(cli, "_resolve_server", auth)
    monkeypatch.setattr(cli, "get_settings", settings)
    assert cli.main(["quantum", *flags]) != 0
    error = detail(capsys)
    assert "--direct" in error["message"]
    auth.assert_not_called()
    settings.assert_not_called()


@pytest.mark.parametrize("flags", [
    ["--ranking", "scorer"],
    ["--scorer-file", "secret-path"],
    ["--ranking", "auto", "--scorer-file", "secret-path"],
])
def test_direct_argument_conflicts(flags, monkeypatch, capsys):
    selection = Mock(side_effect=AssertionError("select backends"))
    monkeypatch.setattr(cli, "select_backends", selection)
    assert cli.main(["--direct", "quantum", *flags]) != 0
    detail(capsys)
    selection.assert_not_called()


@pytest.mark.parametrize("flag,value", [("--top", "0"), ("--top", "-1"), ("--max-results", "0"), ("--max-results", "-1")])
def test_scorer_positive_budgets(flag, value, program_file, monkeypatch, capsys):
    monkeypatch.setattr(cli, "select_backends", Mock(side_effect=AssertionError("select backends")))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file(), flag, value]) != 0
    detail(capsys)


@pytest.mark.parametrize("contents", [b"\xff", b'{"score": SECRET}', b"[" * 3000, b"null", b"[]", b'{}'])
def test_invalid_encoding_json_or_program(contents, tmp_path, monkeypatch, capsys):
    path = tmp_path / "secret-filename.json"
    path.write_bytes(contents)
    monkeypatch.setattr(cli, "select_backends", Mock(side_effect=AssertionError("select backends")))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", str(path)]) != 0
    error = detail(capsys)
    assert "SECRET" not in json.dumps(error)
    assert str(path) not in json.dumps(error)


@pytest.mark.parametrize("kind", ["missing", "directory", "permission"])
def test_scorer_file_errors_are_safe(kind, tmp_path, monkeypatch, capsys):
    path = tmp_path / "SECRET"
    if kind == "directory":
        path.mkdir()
    elif kind == "permission":
        monkeypatch.setattr(Path, "open", Mock(side_effect=PermissionError("SECRET key")))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", str(path)]) != 0
    error = detail(capsys)
    assert "SECRET" not in json.dumps(error)


def test_byte_limit_is_bounded_before_json(monkeypatch, capsys):
    from qatlas_search.scorers.schema import MAX_PROGRAM_BYTES
    reads = []
    class Stream(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            assert size == MAX_PROGRAM_BYTES + 1
            return super().read(size)
    monkeypatch.setattr(Path, "open", lambda *a, **kw: Stream(b" " * (MAX_PROGRAM_BYTES + 10000)))
    decoder = Mock(side_effect=AssertionError("decoded oversized JSON"))
    with monkeypatch.context() as patch:
        patch.setattr(cli.json, "loads", decoder)
        assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", "large.json"]) != 0
    detail(capsys)
    assert reads == [MAX_PROGRAM_BYTES + 1]
    decoder.assert_not_called()


def test_limit_counts_utf8_bytes_not_characters(tmp_path, monkeypatch, capsys):
    from qatlas_search.scorers.schema import MAX_PROGRAM_BYTES
    text = json.dumps({"language": "qatlas-expr-v1", "score": "1", "extra": "量" * 1500}, ensure_ascii=False)
    assert len(text) < MAX_PROGRAM_BYTES < len(text.encode("utf-8"))
    path = tmp_path / "multibyte.json"
    path.write_text(text, encoding="utf-8")
    compiler = Mock(side_effect=AssertionError("compiled oversized program"))
    monkeypatch.setattr(cli, "compile_scorer", compiler)
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", str(path)]) != 0
    detail(capsys)
    compiler.assert_not_called()


def test_exact_byte_limit_is_accepted(tmp_path, backend, capsys):
    from qatlas_search.scorers.schema import MAX_PROGRAM_BYTES
    raw = json.dumps({"language": "qatlas-expr-v1", "score": "1"}).encode()
    path = tmp_path / "limit.json"
    path.write_bytes(raw + b" " * (MAX_PROGRAM_BYTES - len(raw)))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["score"] == 1


@pytest.mark.parametrize("score", ["citations + 1", "unknown_feature", "__import__('os')", "sqrt(", "true"])
def test_static_compile_failure_before_selection(score, program_file, monkeypatch, capsys):
    selection = Mock(side_effect=AssertionError("select backends"))
    monkeypatch.setattr(cli, "select_backends", selection)
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file(score)]) != 0
    detail(capsys)
    selection.assert_not_called()


@pytest.mark.parametrize("explain", [False, True])
def test_custom_precision_null_bill_metadata_and_explanation(explain, program_file, backend, monkeypatch, capsys):
    import qatlas_search.engine as engine
    from qatlas_search.scorers import compile_scorer
    from qatlas_search.scorers import ranking_metadata
    fixed_year = 2042
    class FixedDate:
        @staticmethod
        def today():
            return date(fixed_year, 12, 31)
    monkeypatch.setattr(cli, "date", FixedDate)
    call = Mock(wraps=engine.run_direct)
    monkeypatch.setattr(cli, "run_direct", call)
    monkeypatch.setattr(cli, "extract_weights", Mock(side_effect=AssertionError("scorer used LLM")))
    backend.papers[0].score_detail = {"lexical": 0.9}  # stale legacy detail must not override score
    flags = ["--explain"] if explain else []
    path = program_file()
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", path, "--top", "1", "--json", *flags]) == 0
    output = json.loads(capsys.readouterr().out)
    assert set(output) == {"query", "results", "ranking", "errors",
                           "per_backend_counts", "reinject_counts"}
    assert output["errors"] == {}
    assert output["per_backend_counts"] == {"fixture": 1}
    hit = output["results"][0]
    assert hit["score"] == -1.23456789
    assert hit["score_detail"] is None
    assert ("score_explanation" in hit) is explain
    if explain:
        assert isinstance(hit["score_explanation"], dict)
    assert call.call_args.kwargs["as_of_year"] == fixed_year
    assert call.call_args.kwargs["explain_top"] == 1
    assert call.call_args.kwargs["explain"] is explain
    compiled = compile_scorer(json.loads(Path(path).read_text(encoding="utf-8")))
    assert output["ranking"] == ranking_metadata(compiled, fixed_year)


def test_custom_human_explanation_is_visible(program_file, backend, capsys):
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file(), "--explain"]) == 0
    output = capsys.readouterr().out
    assert "quantum test" in output
    assert "-1.23456789" in output
    explanation_lines = [line.strip() for line in output.splitlines() if line.strip().startswith("{")]
    assert explanation_lines
    assert "score_explanation" in json.loads(explanation_lines[0])


def test_custom_serializer_ignores_stale_bill_and_preserves_explanation():
    paper = Paper(title="fixture", score=-0.123456789, score_detail={"lexical": 0.9})
    explanation = {"features": {"citations": None}, "score": {"value": paper.score}}
    result = cli._paper_dict(paper, custom=True, explanation=explanation)
    assert result["score"] == paper.score
    assert result["score_detail"] is None
    assert result["score_explanation"] == explanation
    assert paper.score_detail == {"lexical": 0.9}


def test_compiler_error_detail_is_forwarded_unchanged(program_file, monkeypatch, capsys):
    from qatlas_search.scorers import ScorerError, compile_scorer
    with pytest.raises(ScorerError) as caught:
        compile_scorer({"language": "qatlas-expr-v1", "score": "unknown_feature"})
    monkeypatch.setattr(cli, "compile_scorer", Mock(side_effect=caught.value))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file()]) != 0
    assert detail(capsys) == caught.value.detail


def test_custom_top_explanations_follow_final_sort(program_file, backend, monkeypatch, capsys):
    import qatlas_search.engine as engine
    outcomes = []
    def capture(*args, **kwargs):
        outcome = engine.run_direct(*args, **kwargs)
        outcomes.append(outcome)
        return outcome
    monkeypatch.setattr(cli, "run_direct", capture)
    backend.papers = [
        Paper(title="first low", citations=1, source="fixture"),
        Paper(title="second high", citations=20, source="fixture"),
        Paper(title="third middle", citations=10, source="fixture"),
    ]
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file("coalesce(citations, 0)"), "--top", "2", "--explain", "--json"]) == 0
    hits = json.loads(capsys.readouterr().out)["results"]
    assert [hit["title"] for hit in hits] == ["second high", "third middle"]
    assert [hit["score_explanation"] for hit in hits] == outcomes[0].score_explanations
    assert len(outcomes[0].score_explanations) == 2


def test_runtime_error_detail_no_partial_results(program_file, backend, capsys):
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file("1 / (lexical - lexical)"), "--json"]) != 0
    detail(capsys)
    assert backend.calls == 1


def test_partial_backend_failure_keeps_original_stderr(program_file, backend, capsys):
    backend.error = "fixture source failed"
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file(), "--json"]) == 0
    captured = capsys.readouterr()
    assert "# warning: 1 backend(s) failed: fixture" in captured.err
    assert json.loads(captured.out)["results"]


def test_auto_actually_calls_provider_and_preserves_legacy_json(backend, monkeypatch, capsys):
    weights = ScoringWeights()
    provider = Mock(return_value=(weights, None))
    monkeypatch.setattr(cli, "extract_weights", provider)
    assert cli.main(["--direct", "quantum", "--ranking", "auto", "--json"]) == 0
    provider.assert_called_once()
    assert backend.calls == 1
    captured = capsys.readouterr()
    assert "ERROR" not in captured.err and "failed" not in captured.err
    output = json.loads(captured.out)
    assert output["ranking"] == {"source": "llm", "weights": weights.model_dump()}
    hit = output["results"][0]
    assert hit["score"] == round(sum(hit["score_detail"].values()), 4)
    assert "score_explanation" not in hit


def test_scorer_rejects_nonpositive_config_budget(program_file, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(max_results_per_tool=0))
    monkeypatch.setattr(cli, "select_backends", Mock(side_effect=AssertionError("select backends")))
    assert cli.main(["--direct", "quantum", "--ranking", "scorer", "--scorer-file", program_file()]) != 0
    detail(capsys)


def test_direct_default_explain_does_not_change_output(backend, capsys):
    assert cli.main(["--direct", "quantum", "--json", "--explain"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert "ranking" not in output
    assert "score_explanation" not in output["results"][0]


def test_default_json_top_zero_preserves_diagnostics(backend, capsys):
    assert cli.main(["--direct", "quantum", "--json", "--top", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "query": "quantum", "results": [], "errors": {},
        "per_backend_counts": {"fixture": 1}, "reinject_counts": {},
    }


def test_server_auto_keeps_original_warning(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("https://local.invalid", "local-token"))
    response = Mock()
    response.status_code = 200
    response.json.return_value = {"results": []}
    post = Mock(return_value=response)
    monkeypatch.setattr(cli.requests, "post", post)
    assert cli.main(["quantum", "--ranking", "auto", "--json"]) == 0
    assert "--ranking is ignored in server mode" in capsys.readouterr().err
    assert "ranking" not in post.call_args.kwargs["json"]
