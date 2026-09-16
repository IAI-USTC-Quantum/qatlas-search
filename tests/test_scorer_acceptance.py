"""Acceptance CLI contracts; all model calls use an in-memory mock transport."""
from __future__ import annotations

import builtins
import json
import runpy
import socket
import sys

import httpx
import pytest

from qatlas_search import __version__, scorer_acceptance as acceptance
from qatlas_search import config, scorer_generation as generation
from qatlas_search.models import SearchQuery
from qatlas_search.scorers import compile_scorer, rank_candidates

PRIVATE = "PRIVATE-fixture-key https://private-model.invalid/v1 Authorization PRIVATE-response"
REAL_CLIENT = httpx.AsyncClient


def _report(capsys):
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "PRIVATE" not in captured.out
    assert "private-model.invalid" not in captured.out
    assert "Authorization" not in captured.out
    assert "Traceback" not in captured.out
    return json.loads(captured.out)


def test_good_program_is_pure_and_checks_all_fixtures():
    program = dict(acceptance.EXPECTED_PROGRAM)
    report = acceptance.validate_generated_program(program)
    assert program == acceptance.EXPECTED_PROGRAM
    assert report["fixtures_checked"] == 168
    assert report["retained"] == 96
    assert report["excluded"] == 72
    assert "not a universal semantic proof" in report["verification_scope"]
    assert acceptance.validate_generated_program(compile_scorer(program)) == report


def test_fixtures_have_real_lexical_variation_and_independent_perturbations():
    fixtures = acceptance.synthetic_papers()
    snapshot = [p.model_dump() for p in fixtures]
    batch = rank_candidates(
        SearchQuery.parse(acceptance.QUERY), fixtures,
        compile_scorer(acceptance.EXPECTED_PROGRAM), as_of_year=acceptance.AS_OF_YEAR,
    ).papers
    assert len({p.identity_key() for p in fixtures}) == len(fixtures)
    assert {p.year for p in fixtures} >= {None, 2019, 2020, 2021, 2024}
    assert all(p.year > 2020 for p in batch)
    scores = {p.score for p in batch}
    assert 0 in scores and 1 in scores and any(0 < s < 1 for s in scores)
    assert [p.score for p in batch] == sorted((p.score for p in batch), reverse=True)
    for title in {p.title for p in batch}:
        group = [p for p in batch if p.title == title]
        assert len({p.score for p in group}) == 1
        assert {p.citations for p in group} == {0, 99999, None}
        assert {p.year for p in group} >= {2021, 2024}
    assert [p.model_dump() for p in fixtures] == snapshot


@pytest.mark.parametrize("overrides", [
    {"score": "lexical * 2"},
    {"score": "1"},
    {"score": "0"},
    {"filter": "coalesce(year, 0) >= 2020"},
    {"filter": "true"},
    {"score": "lexical + coalesce(citations, 0)"},
    {"score": "lexical + coalesce(year, 0) - 2021"},
    {"score": "lexical + source_count"},
    # These only alter low/zero-score fixtures, not the top-ranked results.
    {"score": "where(lexical == 0, 0.01, lexical)"},
    {"filter": "coalesce(year, 0) > 2020 and lexical > 0"},
    {"filter": "coalesce(year, 0) > 2021"},
    {"filter": "coalesce(year, 0) > 2020 and coalesce(year, 0) < 2030"},
])
def test_wrong_semantics_rejected(overrides):
    with pytest.raises(acceptance.AcceptanceError, match="semantic_mismatch"):
        acceptance.validate_generated_program({**acceptance.EXPECTED_PROGRAM, **overrides})


def test_all_ranked_identities_and_titles_compared(monkeypatch):
    real_rank = acceptance.rank_candidates

    def altered(query, papers, scorer, **kwargs):
        result = real_rank(query, papers, scorer, **kwargs)
        if len(papers) > 1 and scorer.score == "lexical + 0":
            # Swap equal-score identities: scores alone cannot detect this.
            result.papers[0], result.papers[1] = result.papers[1], result.papers[0]
        return result

    monkeypatch.setattr(acceptance, "rank_candidates", altered)
    with pytest.raises(acceptance.AcceptanceError, match="ranking_mismatch"):
        acceptance.validate_generated_program({**acceptance.EXPECTED_PROGRAM, "score": "lexical + 0"})


def test_default_module_neither_loads_config_nor_imports_model_transport(monkeypatch, capsys):
    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        assert name not in {"qatlas_search.config", "qatlas_search.scorer_generation"}
        return real_import(name, *args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("offline acceptance attempted configuration or network access")

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(config, "get_settings", forbidden)
    monkeypatch.setattr(generation, "generate_scorer", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(sys, "argv", ["scorer_acceptance"])
    # Execute the module entry point, not just its helper.
    with pytest.warns(RuntimeWarning, match="found in sys.modules"):
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("qatlas_search.scorer_acceptance", run_name="__main__")
    assert exc.value.code == 0
    body = _report(capsys)
    assert body["mode"] == "offline" and body["model_called"] is False
    assert body["passed"] is True and body["code"] == "ok"
    assert body["usage"] == {"llm_tokens": 0}
    assert body["scorer"] == acceptance.EXPECTED_PROGRAM
    assert body["version"] == __version__


@pytest.mark.parametrize("argv", [["--liv"], ["--unknown", PRIVATE], ["--live", "--key", PRIVATE], [PRIVATE]])
def test_unknown_arguments_are_strict_and_private(monkeypatch, capsys, argv):
    monkeypatch.setattr(config, "get_settings", lambda: pytest.fail("must not load config"))
    assert acceptance.main(argv) != 0
    assert _report(capsys)["code"] == "invalid_arguments"


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    async def __aiter__(self):
        yield self.payload


def _envelope(scorer=None, *, refusal=None, tokens=17):
    content = (
        {"unsupported": refusal, "message": PRIVATE} if refusal else
        {"scorer": scorer or acceptance.EXPECTED_PROGRAM, "summary": PRIVATE, "warnings": [PRIVATE]}
    )
    return {"choices": [{"message": {"content": json.dumps(content)}}], "usage": {"total_tokens": tokens}}


@pytest.fixture
def live(monkeypatch):
    calls = []

    def install(responses, **overrides):
        settings = config.Settings(**{
            "scorer_generation_enabled": True,
            "agent_api_key": "PRIVATE-fixture-key", "agent_model": "fixture-model",
            "agent_base_url": "https://private-model.invalid/v1", **overrides,
        })
        monkeypatch.setattr(config, "get_settings", lambda: settings)

        async def handle(request):
            calls.append(json.loads(request.content))
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return httpx.Response(200, stream=_Bytes(item))

        monkeypatch.setattr(generation.httpx, "AsyncClient", lambda **kwargs: REAL_CLIENT(
            transport=httpx.MockTransport(handle), **kwargs,
        ))
        return calls

    return install


def test_live_success_uses_fixed_request_and_reports_only_safe_fields(live, capsys):
    calls = live([_envelope()])
    assert acceptance.main(["--live"]) == 0
    body = _report(capsys)
    assert body["mode"] == "live" and body["generation_attempted"] is True
    assert body["passed"] is True and body["fixtures_checked"] == 168
    assert body["usage"] == {"llm_tokens": 17}
    assert body["scorer"] == acceptance.EXPECTED_PROGRAM
    assert "summary" not in body and "warnings" not in body
    assert len(calls) == 1
    assert json.loads(calls[0]["messages"][1]["content"]) == {
        "query": "quantum error correction",
        "requirements": "只要2020年之后，最终分数直接使用系统已有的 lexical 特征，按分数降序排序，不加入引用数或其他加分项。",
    }


@pytest.mark.parametrize("code", ["unsupported_requirements", "clarification"])
def test_live_refusal_never_falls_back_and_retains_usage(live, capsys, code):
    calls = live([_envelope(refusal=code, tokens=31)])
    assert acceptance.main(["--live"]) != 0
    body = _report(capsys)
    assert body["passed"] is False and body["code"] == code
    assert body["usage"] == {"llm_tokens": 31}
    assert "scorer" not in body and len(calls) == 1


def test_live_semantic_mismatch_does_not_retry_or_fall_back(live, capsys):
    calls = live([_envelope({**acceptance.EXPECTED_PROGRAM, "score": "lexical * 2"})])
    assert acceptance.main(["--live"]) != 0
    body = _report(capsys)
    assert body["code"] == "semantic_mismatch" and body["passed"] is False
    assert body["usage"] == {"llm_tokens": 17}
    assert len(calls) == 1 and "scorer" not in body


@pytest.mark.parametrize("outcome,code,tokens", [
    (_envelope(), "ok", 34),
    (httpx.ReadTimeout(PRIVATE), "generation_timeout", 17),
    (httpx.ConnectError(PRIVATE), "model_unavailable", 17),
    (_envelope({**acceptance.EXPECTED_PROGRAM, "score": "unknown"}), "generation_invalid", 34),
])
def test_live_uses_only_generator_repair_and_preserves_known_usage(live, capsys, outcome, code, tokens):
    calls = live([
        _envelope({**acceptance.EXPECTED_PROGRAM, "score": "unknown"}), outcome,
    ])
    assert acceptance.main(["--live"]) == (0 if code == "ok" else 1)
    body = _report(capsys)
    assert body["code"] == code and body["usage"] == {"llm_tokens": tokens}
    assert len(calls) == 2


@pytest.mark.parametrize("overrides", [
    {"scorer_generation_enabled": False}, {"agent_api_key": None}, {"agent_model": None},
])
def test_live_not_configured_does_not_call_model(live, capsys, overrides):
    calls = live([], **overrides)
    assert acceptance.main(["--live"]) != 0
    body = _report(capsys)
    assert body["code"] == "generation_unavailable" and body["passed"] is False
    assert body["generation_attempted"] is False and body["usage"] == {"llm_tokens": 0}
    assert not calls


def test_live_existing_token_budget_not_overridden(live, capsys):
    calls = live([], scorer_generation_total_tokens=1024)
    assert acceptance.main(["--live"]) != 0
    body = _report(capsys)
    assert body["code"] == "token_budget_exceeded"
    assert body["usage"] == {"llm_tokens": 0} and not calls


def test_private_unexpected_config_exception_is_redacted(monkeypatch, capsys):
    def broken():
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(config, "get_settings", broken)
    assert acceptance.main(["--live"]) != 0
    body = _report(capsys)
    assert body["code"] == "acceptance_error" and body["passed"] is False
    assert body["usage"] == {"llm_tokens": 0}
