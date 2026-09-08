"""Offline survey/scorer coexistence regression: security first, then business.

Only transports/backends are faked in successful HTTP tests: SurveyRequest,
handler sanitization, planner, fan-out, rules and ranking remain real.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient
from pydantic import ValidationError

from qatlas_search import engine, survey
from qatlas_search.backends import _REGISTRY
from qatlas_search.backends import base
from qatlas_search.backends.base import Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorers import compile_scorer
from qatlas_search.scorers.schema import MAX_JSON_DEPTH, MAX_REQUEST_BYTES
from qatlas_search.service import app as service_app
from qatlas_search.service.app import create_app
from qatlas_search.service.body_limit import SearchBodyLimitMiddleware

AUTH = {"Authorization": "Bearer survey-test-token"}
SECRET = "fake-key-PRIVATE-never-echo"
SURVEY = "/v1/survey-search"
STATIC_LOC = {
    "body", "goal", "queries", "rules", "authors", "venues", "year_from",
    "year_to", "min_citations", "sort", "sources", "max_results", "agentic",
    "api_keys", "[key]",
}


@pytest.fixture(autouse=True)
def no_real_requests(monkeypatch):
    """Block convenience functions AND explicitly constructed Sessions."""
    blocked = Mock(side_effect=AssertionError("real requests network is forbidden"))
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)
    monkeypatch.setattr(requests.sessions.Session, "send", blocked)
    yield blocked
    # Planner/backend exception handling must not conceal attempted networking.
    assert blocked.call_count == 0


class FakeBackend(Backend):
    def __init__(self, name, key_setting):
        self.name = name
        self.key_setting = key_setting
        self.calls = []
        self.papers = [
            Paper(title="surface code recent", authors=["Ada Lovelace"],
                  venue="PRX Quantum", year=2025, citations=12,
                  doi="10.1/recent", source=name),
            Paper(title="surface code classic", authors=["Ada Lovelace"],
                  venue="PRX Quantum", year=2020, citations=300,
                  doi="10.1/classic", source=name),
            Paper(title="surface code missing metadata", doi="10.1/missing", source=name),
        ]

    def search(self, query, settings):
        self.calls.append((query, settings))
        return self.papers, None


@pytest.fixture
def setup(monkeypatch):
    a = FakeBackend("survey_a", "openalex_api_key")
    b = FakeBackend("survey_b", "semantic_scholar_api_key")
    monkeypatch.setitem(_REGISTRY, a.name, a)
    monkeypatch.setitem(_REGISTRY, b.name, b)
    settings = Settings(service_token="survey-test-token", default_tools=a.name,
                        openalex_api_key="server-a", semantic_scholar_api_key="server-b",
                        agent_enabled=False)
    with TestClient(create_app(settings)) as client:
        yield SimpleNamespace(client=client, a=a, b=b, settings=settings)


@pytest.fixture
def no_pipeline(monkeypatch):
    spies = []
    for module, names in [
        (service_app, ["survey_search", "_sanitize_keys"]),
        (survey, ["make_plan", "select_backends", "run_multi"]),
    ]:
        for name in names:
            spy = Mock(side_effect=AssertionError(f"invalid input reached {name}"))
            monkeypatch.setattr(module, name, spy)
            spies.append(spy)
    yield
    assert all(spy.call_count == 0 for spy in spies)


def post(setup, payload):
    return setup.client.post(SURVEY, headers=AUTH, json=payload)


def assert_safe_422(response, *, truncated=False):
    assert response.status_code == 422, response.text
    assert SECRET not in response.text
    detail = response.json()["detail"]
    assert set(detail) == {"code", "message", "errors", "truncated"}
    assert detail["code"] == "invalid_survey_request"
    assert detail["message"] == "Invalid survey request; check the reported fields."
    assert detail["truncated"] is truncated
    assert 1 <= len(detail["errors"]) <= 20
    for error in detail["errors"]:
        assert set(error) == {"type", "loc"}  # no input, ctx, msg or raw body
        assert isinstance(error["type"], str)
        assert isinstance(error["loc"], list)
        assert all(type(part) is int or part in STATIC_LOC for part in error["loc"])
    return detail


def probe(body, *, path=SURVEY, root_path="", headers=None, chunks=None, token="survey-test-token"):
    """ASGI boundary probe counts reads and downstream entry without a decoder."""
    state = SimpleNamespace(reads=0, reached=0, replay=[], sent=[])
    chunks = [body] if chunks is None else chunks
    messages = iter({"type": "http.request", "body": chunk,
                     "more_body": i < len(chunks) - 1} for i, chunk in enumerate(chunks))

    async def receive():
        state.reads += 1
        return next(messages)

    async def send(message):
        state.sent.append(message)

    async def downstream(scope, receive, send):
        state.reached += 1
        state.replay.append(await receive())

    asyncio.run(SearchBodyLimitMiddleware(downstream, service_token=token)(
        {"type": "http", "method": "POST", "path": path, "root_path": root_path,
         "headers": headers if headers is not None else [(b"authorization", b"Bearer survey-test-token")]},
        receive, send,
    ))
    state.status = next((m["status"] for m in state.sent if m["type"] == "http.response.start"), None)
    raw = b"".join(m.get("body", b"") for m in state.sent if m["type"] == "http.response.body")
    state.response = json.loads(raw) if raw else None
    return state


# Security: reject before body consumption / handler / planner / source selection.
@pytest.mark.parametrize("authorization", [None, "Bearer wrong-token"])
@pytest.mark.parametrize("body", [
    b'{"api_keys":{"a":"' + SECRET.encode() + b'"},',
    SECRET.encode() * (MAX_REQUEST_BYTES // len(SECRET) + 1),
    json.dumps({"goal": {SECRET: SECRET}, "api_keys": {"a": SECRET}}).encode(),
], ids=["invalid-json", "oversized", "invalid-goal"])
def test_auth_precedes_body_reads_and_validation(setup, no_pipeline, authorization, body):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = setup.client.post(SURVEY, headers={**headers, "Content-Type": "application/json"}, content=body)
    assert response.status_code == 401
    assert SECRET not in response.text
    asgi_headers = [(b"content-length", str(len(body)).encode())]
    if authorization is not None:
        asgi_headers.append((b"authorization", authorization.encode()))
    state = probe(body, headers=asgi_headers)
    assert state.status == 401
    assert state.reads == state.reached == 0
    assert SECRET not in json.dumps(state.response)
    assert setup.a.calls == setup.b.calls == []


@pytest.mark.parametrize("payload", [
    None, False, 3, SECRET, [], [SECRET], {},
    {"goal": ""}, {"goal": " \t\n"}, {"goal": {SECRET: SECRET}},
    {"goal": "q", "queries": ["q"] * 7},
    {"goal": "q", "queries": [SECRET, {SECRET: SECRET}]},
    {"goal": "q", "queries": [" "]},
    {"goal": "q", "sources": ["a"] * 33},
    {"goal": "q", "rules": {"authors": ["a"] * 21}},
    {"goal": "q", "rules": {"year_from": 2026, "year_to": 2020}},
    {"goal": "q", "rules": {"min_citations": -1}},
    {"goal": "q", "rules": {"sort": SECRET}},
    {"goal": "q", "max_results": 101},
    {"goal": "q", "agentic": {SECRET: SECRET}},
], ids=["null", "boolean", "number", "string", "array", "nonempty-array", "missing-goal",
        "empty-goal", "blank-goal", "goal-object", "queries-long", "query-type", "blank-query",
        "sources-long", "authors-long", "year-interval", "negative-citations", "invalid-sort",
        "results-cap", "agentic-type"])
def test_invalid_survey_has_safe_422(setup, no_pipeline, payload):
    # Explicit bytes make JSON null a real body rather than TestClient's no-body shorthand.
    response = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"},
                                 content=json.dumps(payload).encode())
    detail = assert_safe_422(response)
    baseline = assert_safe_422(post(setup, {"goal": {"another-private-marker": 1}}))
    assert detail["message"] == baseline["message"]  # fixed, independent of failure/input


def test_malformed_json_and_custom_key_locations_are_redacted(setup, no_pipeline):
    response = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"},
                                 content=b'{"api_keys":{"' + SECRET.encode() + b'":')
    assert_safe_422(response)
    for key in [SECRET, "goal", "rules", "sources"]:
        detail = assert_safe_422(post(setup, {"goal": "q", "api_keys": {key: {SECRET: SECRET}}}))
        assert detail["errors"][0]["loc"] == ["body", "api_keys", "[key]"]
    detail = assert_safe_422(post(setup, {"goal": "q", "queries": ["valid", {SECRET: SECRET}]}))
    assert detail["errors"][0]["loc"] == ["body", "queries", 1]


def test_validation_errors_are_capped_and_truncation_is_exact(setup, no_pipeline):
    for count in [20, 21, 40]:
        payload = {"goal": "q", "api_keys": {f"{SECRET}-{i}": [SECRET] for i in range(count)}}
        detail = assert_safe_422(post(setup, payload), truncated=count > 20)
        assert len(detail["errors"]) == min(count, 20)
        assert all(e["loc"] == ["body", "api_keys", "[key]"] for e in detail["errors"])


@pytest.mark.parametrize("field", ["ranking", "scorer", "explain"])
@pytest.mark.parametrize("value", ["auto", None, False, {SECRET: {"score": "999"}}],
                         ids=["auto", "null", "false", "malformed-object"])
def test_top_level_scorer_parameters_always_rejected(setup, no_pipeline, field, value):
    payload = {"goal": "q", field: value, "api_keys": {"survey_a": SECRET}}
    response = post(setup, payload)
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert set(detail) == {"code", "field", "message"}
    assert detail["code"] == "unsupported_survey_parameter"
    assert detail["field"] == field
    assert detail["message"] == f"survey-search does not support {field}; use /v1/search"
    assert SECRET not in response.text
    # Presence check is a model pre-validator, not only an HTTP handler policy.
    with pytest.raises(ValidationError) as caught:
        survey.SurveyRequest.model_validate(payload)
    assert caught.value.errors()[0]["type"] == "unsupported_survey_parameter"
    # It must precede other validation failures, including invalid API-key values.
    malformed = post(setup, {field: value, "goal": {SECRET: SECRET}, "api_keys": {SECRET: None}})
    assert malformed.status_code == 400
    assert malformed.json() == response.json()


def test_other_routes_keep_fastapi_validation_contract(setup):
    response = setup.client.post("/v1/search", headers=AUTH, json={"query": []})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert response.json()["detail"][0]["loc"] == ["body", "query"]
    assert "input" in response.json()["detail"][0]


# Security: shared middleware wire limits, exact boundaries, path and encoding.
@pytest.mark.parametrize("path", ["/v1/search", SURVEY])
@pytest.mark.parametrize("declared", [None, b"1"])
def test_actual_64k_limit_in_chunked_or_underreported_body(path, declared):
    headers = [(b"authorization", b"Bearer survey-test-token")]
    if declared is not None:
        headers.append((b"content-length", declared))
    state = probe(b"", path=path, headers=headers,
                  chunks=[b" " * (MAX_REQUEST_BYTES // 2), b" " * (MAX_REQUEST_BYTES // 2 + 1)])
    assert MAX_REQUEST_BYTES == 64 * 1024
    assert state.status == 413 and state.reached == 0
    assert state.reads == 2
    assert state.response["detail"]["code"] == "request_too_large"


def test_exact_body_limit_replayed_and_valid_survey_runs(setup):
    raw = json.dumps({"goal": "surface code", "sources": [setup.a.name]}).encode()
    body = raw + b" " * (MAX_REQUEST_BYTES - len(raw))
    state = probe(body, chunks=[body[:100], body[100:]])
    assert state.status is None and state.reached == 1 and state.reads == 2
    assert state.replay == [{"type": "http.request", "body": body, "more_body": False}]
    response = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"}, content=body)
    assert response.status_code == 200 and response.json()["hits"]
    oversized = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"}, content=body + b" ")
    assert oversized.status_code == 413
    assert len(setup.a.calls) == 1


@pytest.mark.parametrize("path,root", [
    (SURVEY, ""), (SURVEY + "/", ""),
    ("/prefix" + SURVEY, "/prefix"), ("/prefix" + SURVEY + "/", "/prefix/"),
    (SURVEY, "/prefix"), ("/prefix/v1/search/", "/prefix"),
])
def test_guarded_paths_authenticate_before_read(path, root):
    state = probe(SECRET.encode(), path=path, root_path=root, headers=[])
    assert state.status == 401 and state.reads == state.reached == 0


@pytest.mark.parametrize("path,root", [
    ("/prefix-other" + SURVEY, "/prefix"),
    ("/prefix" + SURVEY + "-extra", "/prefix"),
    ("/v1/survey-searching", ""), ("/v1/search-extra", ""),
])
def test_full_segment_nonmatches_are_not_guarded(path, root):
    state = probe(b"not-json", path=path, root_path=root, headers=[])
    assert state.status is None and state.reached == state.reads == 1


@pytest.mark.parametrize("depth", [64, 65, 1500])
def test_json_depth_boundary_before_decoder(setup, depth):
    assert MAX_JSON_DEPTH == 64
    body = b'{"goal":"q","sources":[],"ignored":' + b'[' * (depth - 1) + b'0' + b']' * (depth - 1) + b'}'
    state = probe(body)
    if depth > 64:
        assert state.status == 422 and state.reached == 0
        assert state.response["detail"]["code"] == "request_nesting_limit"
    else:
        assert state.reached == 1
    response = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"}, content=body)
    assert response.status_code == (200 if depth == 64 else 422)
    if depth > 64:
        assert response.json()["detail"]["code"] == "request_nesting_limit"


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32", "utf-32-be"])
def test_non_utf8_json_is_rejected_before_decoder(setup, no_pipeline, encoding):
    body = json.dumps({"goal": "q", "api_keys": {"a": SECRET}}).encode(encoding)
    state = probe(body)
    assert state.status == 400 and state.reached == 0
    response = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"}, content=body)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "request_encoding"
    assert SECRET not in response.text


@pytest.mark.parametrize("bad_byte", [b"\xff", b"\x00"], ids=["invalid-utf8", "literal-nul"])
def test_invalid_utf8_or_literal_nul_never_reaches_decoder(setup, no_pipeline, bad_byte):
    body = b'{"goal":"' + SECRET.encode() + bad_byte + b'"}'
    state = probe(body)
    assert state.status == 400 and state.reached == 0
    response = setup.client.post(SURVEY, headers={**AUTH, "Content-Type": "application/json"}, content=body)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "request_encoding"
    assert SECRET not in response.text


def test_root_path_http_validation_and_body_limits(setup, no_pipeline):
    with TestClient(create_app(setup.settings), root_path="/prefix") as client:
        for path in ["/prefix" + SURVEY, SURVEY]:
            invalid = client.post(path, headers=AUTH, json={"goal": {SECRET: SECRET}})
            assert_safe_422(invalid)
            unsupported = client.post(path, headers=AUTH, json={"goal": "q", "scorer": None})
            assert unsupported.status_code == 400
            large = client.post(path, headers=AUTH, content=b" " * (MAX_REQUEST_BYTES + 1))
            assert large.status_code == 413
        # Do not depend on redirect-following to protect trailing-slash bodies.
        response = client.post("/prefix" + SURVEY + "/", content=b"bad-json", follow_redirects=False)
        assert response.status_code == 401


# Business: real survey pipeline, no DSL, stable rules/schema/planner/key isolation.
def test_authenticated_survey_rules_sources_and_response_schema(setup):
    response = post(setup, {"goal": "surface code", "queries": ["surface code", "code threshold"],
                            "sources": [setup.a.name], "rules": {"authors": ["Ada Lovelace"],
                            "venues": ["PRX Quantum"], "year_from": 2024, "min_citations": 10,
                            "sort": "newest"}})
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"plan", "usage", "hits", "queries", "errors", "coverage"}
    assert body["plan"]["planner"] == "explicit"
    assert body["plan"]["queries"] == ["surface code", "code threshold"]
    assert body["plan"]["weights"] is None
    assert body["usage"] == {"llm_tokens": 0} and body["errors"] == {}
    assert [h["title"] for h in body["hits"]] == ["surface code recent"]
    assert all(q["retrieved"] == 3 and q["accepted"] == 1 for q in body["queries"])
    assert body["coverage"]["filter_mode"] == "post_filter_bounded"
    assert body["coverage"]["exhaustive"] is False and body["coverage"]["query_count"] == 2
    assert len(setup.a.calls) == 2 and setup.b.calls == []
    assert [q.text for q, _ in setup.a.calls] == body["plan"]["queries"]


def test_unknown_fields_and_nested_scorer_names_still_ignored(setup):
    payload = {"goal": 'surface [ { \\" \\\\ 中文 ' * 80, "sources": [setup.a.name],
               "ordinary_unknown": {"ranking": "scorer", "scorer": {"score": "999"}},
               "rules": {"ranking": "auto", "scorer": None, "explain": False}}
    response = post(setup, payload)
    assert response.status_code == 200 and response.json()["hits"]
    assert "ordinary_unknown" not in response.json()["plan"]
    assert not {"ranking", "scorer", "explain"} & response.json()["plan"]["rules"].keys()


def test_api_keys_enter_handler_then_sanitize_and_stay_isolated(setup, monkeypatch):
    sanitize = Mock(wraps=service_app._sanitize_keys)
    planner = Mock(wraps=survey.make_plan)
    monkeypatch.setattr(service_app, "_sanitize_keys", sanitize)
    monkeypatch.setattr(survey, "make_plan", planner)
    raw_keys = {setup.a.name: "  " + SECRET + "x" * 600 + "  ", setup.b.name: "   "}
    raw_keys.update({f"unused-{i}": "unused-private-value" for i in range(35)})
    response = post(setup, {"goal": "surface code", "sources": [setup.a.name, setup.b.name], "api_keys": raw_keys})
    assert response.status_code == 200
    sanitize.assert_called_once_with(raw_keys)
    sanitized = planner.call_args.args[0].api_keys
    assert list(sanitized) == [setup.a.name] + [f"unused-{i}" for i in range(30)]
    assert len(sanitized[setup.a.name]) == 512
    a_settings, b_settings = setup.a.calls[0][1], setup.b.calls[0][1]
    assert a_settings.openalex_api_key == raw_keys[setup.a.name].strip()[:512]
    assert b_settings.semantic_scholar_api_key == "server-b"
    assert b_settings.openalex_api_key == setup.settings.openalex_api_key == "server-a"
    assert a_settings.semantic_scholar_api_key == setup.settings.semantic_scholar_api_key == "server-b"
    assert SECRET not in response.text and "unused-private-value" not in response.text
    assert "api_keys" not in survey.SurveyRequest(goal="q", api_keys=raw_keys).model_dump()
    assert post(setup, {"goal": "q", "sources": [setup.a.name]}).status_code == 200
    assert setup.a.calls[-1][1].openalex_api_key == "server-a"


def test_agentic_planner_preserves_rules_and_reports_tokens(setup, monkeypatch):
    setup.settings.agent_enabled = True
    setup.settings.agent_base_url = "https://planner.invalid/v1"
    setup.settings.agent_model = "offline-model"
    setup.settings.agent_api_key = "planner-private-key"
    payload = {"queries": ["expanded quantum query"], "rules": {"authors": ["Wrong Person"]},
               "weights": {"weight_lexical": -100, "weight_citation": 99, "weight_recency": 1}}
    llm = Mock(return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
        "choices": [{"message": {"content": json.dumps(payload)}}], "usage": {"total_tokens": 17},
    }))
    monkeypatch.setattr(survey.requests, "post", llm)
    response = post(setup, {"goal": "surface code", "agentic": True, "sources": [setup.a.name],
                            "rules": {"authors": ["Ada Lovelace"], "year_from": 2024},
                            "api_keys": {setup.a.name: SECRET}})
    assert response.status_code == 200
    body = response.json()
    assert body["plan"]["planner"] == "llm" and body["usage"] == {"llm_tokens": 17}
    assert body["plan"]["queries"] == ["surface code", "Ada Lovelace surface code", "expanded quantum query"]
    assert body["plan"]["rules"]["authors"] == ["Ada Lovelace"]
    assert body["plan"]["rules"]["year_from"] == 2024
    assert body["plan"]["weights"]["weight_lexical"] == 0.3
    assert body["plan"]["weights"]["weight_citation"] == 2
    assert [h["title"] for h in body["hits"]] == ["surface code recent"]
    assert len(setup.a.calls) == 3 and setup.b.calls == []
    llm.assert_called_once()
    args, kwargs = llm.call_args
    assert args == ("https://planner.invalid/v1/chat/completions",)
    assert kwargs["headers"] == {"Authorization": "Bearer planner-private-key"}
    assert kwargs["json"]["max_tokens"] == setup.settings.agent_max_tokens
    assert kwargs["timeout"] == setup.settings.request_timeout
    planned_input = json.loads(kwargs["json"]["messages"][1]["content"])
    assert planned_input == {"goal": "surface code", "rules": body["plan"]["rules"]}
    assert SECRET not in json.dumps(kwargs)
    assert SECRET not in response.text and "planner-private-key" not in response.text


def test_custom_search_still_scores_999_but_survey_rejects_dsl(setup):
    dsl = {"language": "qatlas-expr-v1", "score": "999"}
    local = engine.run_direct(SearchQuery.parse("surface code"), [setup.a], setup.settings,
                              scorer=compile_scorer(dsl))
    assert local.papers and all(p.score == 999 for p in local.papers)
    response = setup.client.post("/v1/search", headers=AUTH, json={
        "query": "surface code", "sources": [setup.a.name], "ranking": "scorer", "scorer": dsl,
    })
    assert response.status_code == 200
    assert response.json()["ranking"]["source"] == "scorer"
    assert response.json()["hits"] and all(h["score"] == 999 for h in response.json()["hits"])
    before = len(setup.a.calls)
    response = post(setup, {"goal": "surface code", "sources": [setup.a.name], "scorer": dsl})
    assert response.status_code == 400
    assert response.json()["detail"]["field"] == "scorer"
    assert len(setup.a.calls) == before


@pytest.mark.parametrize("url", ["https://api.openalex.org/works", "https://export.arxiv.org/api/query",
                                 "https://api.semanticscholar.org.invalid/graph/v1/paper/search"])
def test_other_sources_do_not_enter_existing_s2_gate(monkeypatch, url):
    gate = Mock(side_effect=AssertionError("non-S2 source entered S2 gate"))
    monkeypatch.setattr(base, "_S2_SLOTS", SimpleNamespace(wait=gate))
    response = SimpleNamespace(status_code=200, headers={}, raise_for_status=lambda: None)
    transport = Mock(return_value=response)
    monkeypatch.setattr(base.requests, "request", transport)
    assert base.request_with_retry("GET", url, settings=Settings()) is response
    transport.assert_called_once()
    gate.assert_not_called()
