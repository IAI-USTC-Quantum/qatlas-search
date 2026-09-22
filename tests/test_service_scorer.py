"""Custom scorer HTTP/engine contracts. All sources and LLMs are offline fakes."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from qatlas_search import engine
from qatlas_search.backends import _REGISTRY
from qatlas_search.backends.base import Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorers import capabilities, compile_scorer
from qatlas_search.scorers.schema import MAX_PROGRAM_BYTES, MAX_REQUEST_BYTES
from qatlas_search.service import app as service_app
from qatlas_search.service.app import create_app
from qatlas_search.service.body_limit import SearchBodyLimitMiddleware

AUTH = {"Authorization": "Bearer test-service"}


def program(score="lexical", filter=None):
    data = {"language": "qatlas-expr-v1", "score": score}
    if filter is not None:
        data["filter"] = filter
    return data


class Stub(Backend):
    def __init__(self, name, papers=None, *, error=None, category="academic", identity=False, key=None):
        self.name = name
        self.papers = papers or []
        self.error = error
        self.category = category
        self.supports_identity = identity
        self.key_setting = key
        self.calls = []
        self.on_call = None

    def search(self, query, settings):
        self.calls.append((query, settings))
        if self.on_call:
            return self.on_call(query, settings)
        return self.papers, self.error


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("test must not call the network")
    monkeypatch.setattr(requests, "request", blocked)
    monkeypatch.setattr(requests, "post", blocked)


@pytest.fixture
def setup(monkeypatch):
    a = Stub("a", [
        Paper(title="surface code", doi="10.1/shared", source="a", citations=3, year=2024),
        Paper(title="unrelated classic", doi="10.1/old", source="a", citations=500, year=2000),
    ])
    b = Stub("b", [
        Paper(title="surface code", doi="10.1/shared", source="b", citations=20, year=2024),
    ])
    monkeypatch.setitem(_REGISTRY, "a", a)
    monkeypatch.setitem(_REGISTRY, "b", b)
    monkeypatch.setattr(service_app, "date", SimpleNamespace(today=lambda: SimpleNamespace(year=2026)))
    settings = Settings(service_token="test-service", default_tools="a,b")
    return TestClient(create_app(settings)), a, b, settings


def search(client, scorer=None, **extra):
    return client.post("/v1/search", headers=AUTH, json={
        "query": "surface code", "ranking": "scorer",
        "scorer": scorer if scorer is not None else program(), **extra,
    })


def test_capabilities_authenticated_and_identical_to_local(setup):
    client, *_ = setup
    assert client.get("/v1/scoring/capabilities").status_code == 401
    assert client.get("/v1/scoring/capabilities", headers=AUTH).json() == {
        **capabilities(), "generation_available": False,
    }
    assert "test-service" not in json.dumps(capabilities())


@pytest.mark.parametrize("extra", [
    {"scorer": None},
    {"ranking": None},
    {"ranking": "auto"},
    {"ranking": "other"},
    {"mode": "multi"},
])
def test_invalid_mode_combinations_before_retrieval(setup, extra):
    client, a, b, _ = setup
    payload = {"query": "surface", "ranking": "scorer", "scorer": program(), **extra}
    response = client.post("/v1/search", headers=AUTH, json=payload)
    assert response.status_code == 400
    assert a.calls == b.calls == []


@pytest.mark.parametrize("spec", [
    {}, [], "citations", False,
    {"language": "v9", "score": "1"},
    {"language": "qatlas-expr-v1", "score": "1", "unknown": "do-not-echo"},
    program("citations + 1"), program("score"), program("open('x')"),
    program("lexical", "1"), program("true"), program("1 < 2 < 3"),
    program("exp(1e309)"),
])
def test_bad_program_rejected_before_sources_or_llm(setup, monkeypatch, spec):
    client, a, b, _ = setup
    def forbidden(*args, **kwargs):
        pytest.fail("must validate before selecting backends or asking LLM")
    monkeypatch.setattr(service_app, "select_backends", forbidden)
    monkeypatch.setattr(service_app, "conclude", forbidden)
    monkeypatch.setattr(service_app, "extract_weights", forbidden)
    response = search(client, scorer=spec, agent=True)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], dict)
    assert "do-not-echo" not in response.text
    assert a.calls == b.calls == []


def test_program_byte_limit(setup):
    client, a, b, _ = setup
    response = search(client, program("1" + " " * MAX_PROGRAM_BYTES))
    assert response.status_code == 413
    assert a.calls == b.calls == []


def test_search_auth_still_required(setup):
    client, a, b, _ = setup
    response = client.post("/v1/search", json={"query": "q", "ranking": "scorer", "scorer": program()})
    assert response.status_code == 401
    assert a.calls == b.calls == []


def test_merge_then_custom_filter_and_score(setup, monkeypatch):
    client, a, b, _ = setup
    def no_llm(*args, **kwargs):
        pytest.fail("custom ranking must not ask the intent LLM")
    monkeypatch.setattr(service_app, "extract_weights", no_llm)
    body = search(client, program("coalesce(citations, 0)", "source_count >= 2")).json()
    assert len(body["hits"]) == 1
    hit = body["hits"][0]
    assert hit["score"] == 20
    assert set(hit["source"].split(",")) == {"a", "b"}
    assert hit["score_detail"] is None
    assert "score_explanation" not in hit
    assert body["ranking"]["source"] == "scorer"
    assert body["ranking"]["weights"] is None
    assert body["ranking"]["as_of_year"] == 2026
    assert body["ranking"]["score_scale"] == "custom"
    assert body["ranking"]["scorer"]["filter"] == "source_count >= 2"
    assert body["usage"] == {"llm_tokens": 0}
    assert body["errors"] == {}
    assert a.papers[0].score == b.papers[0].score == 0  # never mutate source records


def test_custom_score_before_final_topk_and_summary_after(setup, monkeypatch):
    monkeypatch.setattr(Settings, "agent_configured", lambda self: True)
    client, a, b, _ = setup
    received = []
    def conclude(query, hits, settings):
        received.extend(hits)
        return "summary", 42
    monkeypatch.setattr(service_app, "conclude", conclude)
    body = search(client, program("coalesce(citations, 0)"), max_results=1, agent=True).json()
    assert body["hits"][0]["title"] == "unrelated classic"
    assert len(received) == 1 and received[0].title == "unrelated classic"
    assert body["conclusion"] == "summary"
    assert body["usage"] == {"llm_tokens": 42}


def test_no_default_ranking_runs_in_custom_mode(setup, monkeypatch):
    client, *_ = setup
    monkeypatch.setattr(engine, "rank", lambda *a, **kw: pytest.fail("default rank ran"))
    assert search(client).status_code == 200


def test_precision_negative_score_and_stable_ties(setup):
    client, *_ = setup
    body = search(client, program("-1 / 3"), explain=True).json()
    assert [h["title"] for h in body["hits"]] == ["surface code", "unrelated classic"]
    for hit in body["hits"]:
        assert hit["score"] == -1 / 3
        assert hit["score_detail"] is None
        assert isinstance(hit["score_explanation"], dict)


def test_request_year_frozen_before_sources(setup):
    client, a, *_ = setup
    def advance_calendar(query, settings):
        service_app.date = SimpleNamespace(today=lambda: SimpleNamespace(year=2099))
        return a.papers, None
    a.on_call = advance_calendar
    body = search(client, program("coalesce(age_years, 0)")).json()
    assert body["ranking"]["as_of_year"] == 2026
    assert {h["score"] for h in body["hits"]} == {2, 26}


def test_empty_filter_is_success_and_does_not_evaluate_score(setup):
    client, *_ = setup
    body = search(client, program("1 / 0", "false")).json()
    assert body["hits"] == []
    assert body["ranking"]["source"] == "scorer"
    assert body["errors"] == {}


def test_empty_candidates_skip_runtime_but_still_compile(setup):
    client, *_ = setup
    assert search(client, program("1 / 0"), sources=[]).json()["hits"] == []
    assert search(client, program("unknown"), sources=[]).status_code == 422


def test_runtime_error_is_not_fallback_or_partial_success(setup, monkeypatch):
    client, a, b, _ = setup
    monkeypatch.setattr(service_app, "conclude", lambda *args: pytest.fail("summary after failure"))
    response = search(client, program("1 / (coalesce(citations, 0) - 500)"), agent=True)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["field"] == "score"
    assert "candidate_index" in detail
    assert "hits" not in response.json()
    assert len(a.calls) == len(b.calls) == 1
    assert all(p.score == 0 for p in a.papers + b.papers)


def test_request_keys_isolated_with_custom_scoring(setup):
    client, a, b, settings = setup
    a.key_setting = "openalex_api_key"
    b.key_setting = "semantic_scholar_api_key"
    settings.openalex_api_key = "server-a"
    settings.semantic_scholar_api_key = "server-b"
    response = search(client, api_keys={"a": "user-a"})
    assert response.status_code == 200
    assert a.calls[0][1].openalex_api_key == "user-a"
    assert b.calls[0][1].semantic_scholar_api_key == "server-b"
    assert b.calls[0][1].openalex_api_key == "server-a"
    assert settings.openalex_api_key == "server-a"
    assert "user-a" not in response.text


def test_backend_failure_remains_separate_from_scorer_errors(setup):
    client, _, b, _ = setup
    b.papers = []
    b.error = "fixture failure"
    body = search(client).json()
    assert body["hits"]
    assert body["errors"] == {"b": "fixture failure"}


def test_identity_query_preserves_routing_and_zero_lexical(setup):
    client, a, b, _ = setup
    a.supports_identity = True
    body = search(client, program("lexical + phrase"), query="", doi="10.1/shared").json()
    assert len(a.calls) == 1 and b.calls == []
    assert a.calls[0][0].identity_only
    assert all(h["score"] == 0 for h in body["hits"])


def test_mixed_web_reinject_scored_against_original_query(setup):
    client, a, b, _ = setup
    b.category = "web"
    b.papers = [Paper(title="Discovered Page Title", source="b")]
    def academic(query, settings):
        if query.text.startswith('"Discovered'):
            return [Paper(title="surface code discovery", doi="10.1/new", source="a", citations=100)], None
        return a.papers, None
    a.on_call = academic
    body = search(client, program("lexical * coalesce(citations, 0)"), max_results=1).json()
    assert body["hits"][0]["title"] == "surface code discovery"
    assert body["hits"][0]["score"] == 100
    assert [call[0].text for call in a.calls] == ["surface code", '"Discovered Page Title"']
    assert len(b.calls) == 1


def test_candidate_limit_after_merge_not_on_raw_duplicates(setup):
    client, a, b, _ = setup
    a.papers = [Paper(title=f"p{i}", doi=f"10.1/{i}", source="a") for i in range(1000)]
    b.papers = [p.model_copy(update={"source": "b"}) for p in a.papers]
    response = search(client, program("source_count"), max_results=1)
    assert response.status_code == 200
    assert response.json()["hits"][0]["score"] == 2
    a.papers.append(Paper(title="extra", doi="10.1/extra", source="a"))
    response = search(client, program("1"))
    assert response.status_code == 422
    assert "hits" not in response.json()


def test_existing_multi_auto_and_default_explain_semantics(setup, monkeypatch):
    client, *_ = setup
    monkeypatch.setattr(service_app, "extract_weights", lambda *args: pytest.fail("multi intent"))
    body = client.post("/v1/search", headers=AUTH, json={
        "query": "q", "mode": "multi", "ranking": "auto", "agent": True, "explain": True,
    }).json()
    assert "results" in body and "ranking" not in body
    assert body["usage"]["llm_tokens"] == 0
    body = client.post("/v1/search", headers=AUTH, json={"query": "q", "explain": True}).json()
    assert body["ranking"] == {"source": "default", "weights": None}
    assert body["hits"][0]["score_detail"] is not None
    assert "score_explanation" not in body["hits"][0]


def test_stage_two_endpoints_not_added(setup):
    client, *_ = setup
    assert client.post("/v1/rank", headers=AUTH, json={}).status_code == 404


def test_search_body_limit_prevents_json_decode_and_retrieval(setup):
    client, a, b, _ = setup
    response = client.post("/v1/search", headers={**AUTH, "Content-Type": "application/json"},
                           content=b"x" * (MAX_REQUEST_BYTES + 1))
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "request_too_large"
    assert a.calls == b.calls == []


@pytest.mark.parametrize("headers", [[], [(b"content-length", b"1")]])
def test_chunked_body_limit_checks_actual_bytes(headers):
    messages = iter([
        {"type": "http.request", "body": b"123", "more_body": True},
        {"type": "http.request", "body": b"456", "more_body": True},
    ])
    sent = []
    async def receive():
        return next(messages)
    async def send(message):
        sent.append(message)
    async def forbidden(scope, receive, send):
        pytest.fail("oversized body must not reach JSON decoder")
    middleware = SearchBodyLimitMiddleware(forbidden, max_bytes=5)
    asyncio.run(middleware({"type": "http", "method": "POST", "path": "/v1/search", "headers": headers}, receive, send))
    assert sent[0]["status"] == 413


def test_body_exact_limit_replayed_once():
    messages = iter([
        {"type": "http.request", "body": b"12", "more_body": True},
        {"type": "http.request", "body": b"345", "more_body": False},
    ])
    observed = []
    async def receive():
        return next(messages)
    async def send(message):
        pass
    async def downstream(scope, receive, send):
        observed.append(await receive())
    asyncio.run(SearchBodyLimitMiddleware(downstream, max_bytes=5)(
        {"type": "http", "method": "POST", "path": "/v1/search", "headers": []}, receive, send,
    ))
    assert observed == [{"type": "http.request", "body": b"12345", "more_body": False}]


def test_deep_json_rejected_before_recursive_decoder(setup):
    client, a, b, _ = setup
    response = client.post(
        "/v1/search", headers={**AUTH, "Content-Type": "application/json"},
        content=b'{"scorer":' + b'[' * 1500 + b'0' + b']' * 1500 + b'}',
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "request_nesting_limit"
    assert a.calls == b.calls == []


def test_json_depth_guard_ignores_brackets_and_escapes_in_strings(setup):
    client, *_ = setup
    body = search(client, program("1"), query=('brackets [ { \\\" \\\\ ' * 100)).json()
    assert body["hits"]
    assert body["ranking"]["source"] == "scorer"


@pytest.mark.parametrize("body, status", [
    ({"query": "q", "padding": "x" * (MAX_REQUEST_BYTES + 1)}, 413),
    ({"query": "q", "ranking": "scorer", "scorer": program("1")}, 200),
])
def test_body_guard_respects_asgi_root_path(setup, body, status):
    _, _, _, settings = setup
    client = TestClient(create_app(settings), root_path="/prefix")
    response = client.post("/prefix/v1/search", headers=AUTH, json=body)
    assert response.status_code == status


def test_nesting_guard_respects_asgi_root_path(setup):
    _, a, b, settings = setup
    client = TestClient(create_app(settings), root_path="/prefix")
    response = client.post("/prefix/v1/search", headers={**AUTH, "Content-Type": "application/json"},
                           content=b'{"scorer":' + b'[' * 1500 + b'0' + b']' * 1500 + b'}')
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "request_nesting_limit"
    assert a.calls == b.calls == []


@pytest.mark.parametrize("explain", ["PRIVATE-KEY-MARKER", {"api_keys": {"a": "PRIVATE-KEY-MARKER"}}, 1, None])
def test_explain_validation_is_safe_and_after_auth(setup, explain):
    client, a, b, _ = setup
    payload = {"query": "q", "ranking": "scorer", "scorer": program(), "explain": explain}
    unauthorized = client.post("/v1/search", json=payload)
    assert unauthorized.status_code == 401
    authorized = client.post("/v1/search", headers=AUTH, json=payload)
    assert authorized.status_code == 422
    assert authorized.json()["detail"]["field"] == "explain"
    assert "PRIVATE-KEY-MARKER" not in authorized.text + unauthorized.text
    assert a.calls == b.calls == []


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32", "utf-32-be"])
def test_search_json_encoding_cannot_bypass_structural_guard(setup, encoding):
    client, a, b, _ = setup
    payload = json.dumps({"query": "q", "ranking": "scorer", "scorer": program()}).encode(encoding)
    response = client.post("/v1/search", headers={**AUTH, "Content-Type": "application/json"}, content=payload)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "request_encoding"
    assert a.calls == b.calls == []


def test_search_auth_before_json_or_byte_limit(setup):
    client, a, b, _ = setup
    response = client.post("/v1/search", content=b"not-json" * MAX_REQUEST_BYTES)
    assert response.status_code == 401
    assert a.calls == b.calls == []


def test_http_and_cli_same_program_inputs_year_and_trace(setup, monkeypatch, tmp_path, capsys):
    from qatlas_search import cli
    client, a, b, settings = setup
    spec = program("lexical * log1p(coalesce(citations, 0))")
    response = search(client, spec, explain=True, max_results=2)
    assert response.status_code == 200
    path = tmp_path / "scorer.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    monkeypatch.setattr(cli, "get_settings", lambda: settings.model_copy())
    monkeypatch.setattr(cli, "date", SimpleNamespace(today=lambda: SimpleNamespace(year=2026)))
    assert cli.main(["--direct", "surface code", "--ranking", "scorer", "--scorer-file", str(path),
                     "--explain", "--top", "2", "--json"]) == 0
    local = json.loads(capsys.readouterr().out)
    remote = response.json()
    assert local["ranking"] == remote["ranking"]
    for http_hit, cli_hit in zip(remote["hits"], local["results"]):
        assert {key: http_hit[key] for key in cli_hit} == cli_hit
    assert len(local["results"]) == len(remote["hits"])


def test_scorer_stage_observability_has_counts_without_private_inputs(setup, caplog):
    import logging
    client, *_ = setup
    caplog.set_level(logging.INFO, logger="qatlas_search")
    response = search(client, program("coalesce(citations, 0)"), query="PRIVATE-QUERY",
                      api_keys={"a": "PRIVATE-KEY"}, max_results=1)
    assert response.status_code == 200
    all_records = [r for r in caplog.records if r.name.startswith("qatlas_search")]
    records = [r for r in all_records if r.msg.startswith("scorer_")]
    assert [r.msg for r in records] == [
        "scorer_compile", "scorer_retrieval", "scorer_merge_score", "scorer_search_returned",
    ]
    assert records[1].raw_candidates == 3
    assert records[2].raw_candidates == 3 and records[2].ranked_candidates == 2
    assert records[3].returned_candidates == 1
    assert any("stage=fanout" in r.getMessage() for r in all_records)
    assert any("search_completed" in r.getMessage() for r in all_records)
    for record in all_records:
        if record.msg.startswith("scorer_"):
            assert record.args == ()
        if hasattr(record, "elapsed_ms"):
            assert isinstance(record.elapsed_ms, float) and record.elapsed_ms >= 0
        logged = repr(record.__dict__)
        assert "PRIVATE-" not in logged and "test-service" not in logged
        assert "coalesce(citations, 0)" not in logged
    caplog.clear()
    assert search(client, program("PRIVATE_EXPRESSION")).status_code == 422
    records = [r for r in caplog.records if r.name.startswith("qatlas_search")]
    assert len(records) == 1 and records[0].result_code == "compile_failed"
    assert "PRIVATE_EXPRESSION" not in repr(records[0].__dict__)
    caplog.clear()
    assert search(client, program("1 / 0")).status_code == 422
    records = [r for r in caplog.records if r.name.startswith("qatlas_search")]
    assert records[-1].msg == "scorer_merge_score"
    assert records[-1].result_code == "scoring_failed"
    assert records[-1].ranked_candidates == 0
    caplog.clear()
    assert client.post("/v1/search", headers=AUTH, json={"query": "q"}).status_code == 200
    assert not [r for r in caplog.records if r.name.startswith("qatlas_search")
                and r.msg.startswith("scorer_")]
    assert any("search_completed" in r.getMessage() for r in caplog.records)


def test_engine_refuses_competing_scorers_before_fanout():
    b = Stub("a")
    with pytest.raises(ValueError, match="mutually exclusive"):
        engine.run_direct(SearchQuery.parse("q"), [b], Settings(), weights_provider=lambda: (None, None),
                          scorer=compile_scorer(program()))
    assert b.calls == []
