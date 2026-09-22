"""Offline tests for the FastAPI service (TestClient + fake backends)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from qatlas_search.backends.base import COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.service import app as service_app
from qatlas_search.service.app import create_app


class FakeBackend(Backend):
    """Returns two fixed hits; never touches the network."""

    name = "fake"
    requires_key = False
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> tuple[list[Paper], str | None]:
        return [
            Paper(
                title="Surface code thresholds",
                authors=["Ada Lovelace"],
                year=2024,
                citations=42,
                doi="10.1/sc",
                url="http://x/1",
                venue="PRX Quantum",
                source=self.name,
                score=1.5,
            ),
            Paper(title="Lattice surgery primer", source=self.name, score=0.5),
        ], None


@pytest.fixture()
def settings() -> Settings:
    return Settings(service_token="secret", default_tools="fake")


@pytest.fixture()
def client(settings, monkeypatch) -> TestClient:
    monkeypatch.setattr(
        service_app, "select_backends", lambda names, s, **kw: [FakeBackend()]
    )
    monkeypatch.setattr(service_app, "all_backends", lambda: [FakeBackend()])
    return TestClient(create_app(settings))


_AUTH = {"Authorization": "Bearer secret"}


def test_healthz_open_and_reports_backends(client) -> None:
    # No Authorization header — /healthz is unauthenticated by design.
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["agent_configured"] is False
    assert body["backends"] == {"fake": True}


def test_search_requires_bearer_token(client) -> None:
    payload = {"query": "surface code"}
    assert client.post("/v1/search", json=payload).status_code == 401
    assert (
        client.post("/v1/search", json=payload, headers={"Authorization": "Bearer wrong"})
        .status_code
        == 401
    )
    assert client.post("/v1/search", json=payload, headers=_AUTH).status_code == 200


def test_search_without_token_configured_is_open(monkeypatch) -> None:
    monkeypatch.setattr(
        service_app, "select_backends", lambda names, s, **kw: [FakeBackend()]
    )
    client = TestClient(create_app(Settings(default_tools="fake")))
    resp = client.post("/v1/search", json={"query": "surface code"})
    assert resp.status_code == 200


def test_search_hit_shape_and_defaults(client) -> None:
    resp = client.post("/v1/search", json={"query": "surface code"}, headers=_AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"hits", "conclusion", "ranking", "usage", "errors"}
    assert body["conclusion"] is None
    assert body["usage"] == {"llm_tokens": 0}
    assert body["errors"] == {}
    # Without ranking:"auto" the code-default weights scored the hits.
    assert body["ranking"] == {"source": "default", "weights": None}
    hit = body["hits"][0]
    assert set(hit) == {
        "title",
        "abstract",
        "authors",
        "year",
        "doi",
        "arxiv_id",
        "url",
        "venue",
        "citations",
        "source",
        "score",
        "score_detail",
        "raw_rank",
        "raw_score",
    }
    assert hit["title"] == "Surface code thresholds"
    assert hit["source"] == "fake"
    # The explainability bill sums back to the score at wire precision.
    assert abs(sum(hit["score_detail"].values()) - hit["score"]) < 1e-9
    assert set(hit["score_detail"]) == {
        "lexical",
        "phrase",
        "citation",
        "recency",
        "agreement",
    }


def test_search_ranking_auto_falls_back_without_llm(client) -> None:
    # ranking:"auto" with no LLM endpoint configured: the intent extraction
    # reason lands in errors and the code-default weights scored the hits.
    resp = client.post(
        "/v1/search", json={"query": "q", "ranking": "auto"}, headers=_AUTH
    )
    body = resp.json()
    assert resp.status_code == 200
    assert body["ranking"] == {"source": "default", "weights": None}
    assert "intent" in body["errors"]
    assert body["hits"]  # the search itself is unaffected


def test_search_ranking_rejects_unknown_value(client) -> None:
    resp = client.post(
        "/v1/search", json={"query": "q", "ranking": "fast"}, headers=_AUTH
    )
    assert resp.status_code == 400


def test_max_results_is_clamped(client) -> None:
    resp = client.post(
        "/v1/search", json={"query": "q", "max_results": 1}, headers=_AUTH
    )
    assert len(resp.json()["hits"]) == 1
    # 0 and absurd values are clamped into 1..100, not 422s.
    resp = client.post(
        "/v1/search", json={"query": "q", "max_results": 0}, headers=_AUTH
    )
    assert len(resp.json()["hits"]) == 1
    resp = client.post(
        "/v1/search", json={"query": "q", "max_results": 10_000}, headers=_AUTH
    )
    assert resp.status_code == 200


def test_agent_off_never_calls_conclude(client, monkeypatch) -> None:
    def fail(*a, **kw):
        raise AssertionError("conclude() must not run when agent is false")

    monkeypatch.setattr(service_app, "conclude", fail)
    resp = client.post("/v1/search", json={"query": "q"}, headers=_AUTH)
    assert resp.json()["conclusion"] is None


def test_agent_on_returns_conclusion_and_tokens(client, monkeypatch, settings) -> None:
    monkeypatch.setattr(Settings, "agent_configured", lambda self: True)
    monkeypatch.setattr(service_app, "conclude", lambda q, papers, s: ("总结：…", 321))
    resp = client.post(
        "/v1/search", json={"query": "q", "agent": True}, headers=_AUTH
    )
    body = resp.json()
    assert body["conclusion"] == "总结：…"
    assert body["usage"] == {"llm_tokens": 321}


def test_agent_failure_is_recorded_in_errors(client, monkeypatch, settings) -> None:
    # conclude() returned nothing although the agent is configured.
    monkeypatch.setattr(service_app, "conclude", lambda q, papers, s: (None, 0))
    monkeypatch.setattr(
        Settings, "agent_configured", lambda self: True, raising=False
    )
    resp = client.post(
        "/v1/search", json={"query": "q", "agent": True}, headers=_AUTH
    )
    body = resp.json()
    assert body["conclusion"] is None
    assert "agent" in body["errors"]


# --- multi mode + backend catalog -------------------------------------------


def test_multi_mode_returns_per_backend_results(client) -> None:
    resp = client.post(
        "/v1/search",
        json={"query": "surface code", "mode": "multi"},
        headers=_AUTH,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"results", "conclusion", "usage", "errors"}
    assert body["conclusion"] is None
    assert body["usage"] == {"llm_tokens": 0}
    # Every selected backend gets its own raw list, in its own order.
    assert [h["title"] for h in body["results"]["fake"]] == [
        "Surface code thresholds",
        "Lattice surgery primer",
    ]


def test_multi_mode_rejects_bogus_mode(client) -> None:
    resp = client.post(
        "/v1/search", json={"query": "q", "mode": "turbo"}, headers=_AUTH
    )
    assert resp.status_code == 400


def test_requested_but_unavailable_backend_surfaces_in_errors(
    client, monkeypatch
) -> None:
    monkeypatch.setattr(service_app, "select_backends", lambda names, s, **kw: [])
    resp = client.post(
        "/v1/search",
        json={"query": "q", "mode": "multi", "sources": ["ieee"]},
        headers=_AUTH,
    )
    body = resp.json()
    assert body["results"] == {}
    assert "ieee" in body["errors"]
    assert "unavailable" in body["errors"]["ieee"]


def test_backends_endpoint_lists_catalog(client) -> None:
    assert client.get("/v1/backends").status_code == 401
    resp = client.get("/v1/backends", headers=_AUTH)
    assert resp.status_code == 200
    backends = resp.json()["backends"]
    names = [b["name"] for b in backends]
    assert "fake" in names
    fake = next(b for b in backends if b["name"] == "fake")
    assert set(fake) == {
        "name",
        "label",
        "category",
        "requires_key",
        "user_key",
        "available",
    }
    assert fake["category"] == "academic"
    assert fake["user_key"] is False
    assert fake["available"] is True
