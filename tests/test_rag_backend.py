"""Offline tests for the qatlas-rag backend: parse, request shape, failure
isolation, healthz readiness, and the disabled-by-default behaviour."""

from __future__ import annotations

from fastapi.testclient import TestClient

from qatlas_search.backends.rag import RagBackend
from qatlas_search.config import Settings
from qatlas_search.engine import run_direct
from qatlas_search.models import SearchQuery
from qatlas_search.service.app import create_app

_HITS = {
    "hits": [
        {
            "title": "Surface code thresholds from local corpus",
            "authors": ["Ada Lovelace", "Alan Turing"],
            "year": 2024,
            "doi": "10.1/sc",
            "arxiv_id": "2501.00010",
            "url": "https://arxiv.org/abs/2501.00010",
            "venue": "PRX Quantum",
            "citations": 42,
            "source": "rag",
            "score": 0.87,
        },
        {"title": "Sparse lattice note", "source": "rag", "score": 0.31},
        {"authors": ["No Title"], "source": "rag"},  # dropped: no title
    ],
    "errors": {},
}


def _settings(**kw) -> Settings:
    return Settings(
        rag_enabled=True,
        rag_url="http://rag:8700/",
        rag_token="rag-tok",
        **kw,
    )


def test_rag_parse_maps_hits_to_papers() -> None:
    papers = RagBackend()._parse(_HITS)
    assert len(papers) == 2  # the title-less hit is dropped
    p = papers[0]
    assert p.source == "rag"
    assert p.title == "Surface code thresholds from local corpus"
    assert p.authors == ["Ada Lovelace", "Alan Turing"]
    assert p.year == 2024
    assert p.doi == "10.1/sc"
    assert p.arxiv_id == "2501.00010"
    assert p.venue == "PRX Quantum"
    assert p.citations == 42
    assert p.raw_rank == 1
    assert p.raw_score == 0.87
    # Optional fields absent from a hit stay unset, not faked.
    assert papers[1].authors == []
    assert papers[1].year is None


def test_rag_unavailable_unless_enabled_and_configured() -> None:
    b = RagBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(rag_enabled=True)) is False
    assert (
        b.available(Settings(rag_enabled=True, rag_url="http://rag", rag_token=None))
        is False
    )
    assert b.available(_settings()) is True


def test_rag_search_calls_retrieve_endpoint(monkeypatch) -> None:
    """The request hits {rag_url}/v1/retrieve with query/max_results + bearer."""
    from qatlas_search.backends import base

    captured: dict = {}

    class _Resp:
        status_code = 200
        headers: dict = {}

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return _HITS

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        captured["headers"] = kwargs.get("headers")
        captured["timeout"] = kwargs.get("timeout")
        return _Resp()

    monkeypatch.setattr(base.requests, "request", fake_request)
    s = _settings(rag_timeout=5.0)
    papers, err = RagBackend().search(SearchQuery.parse("surface code", max_results=5), s)
    assert err is None
    assert len(papers) == 2
    assert captured["method"] == "POST"
    assert captured["url"] == "http://rag:8700/v1/retrieve"
    assert captured["json"] == {"query": "surface code", "max_results": 5}
    assert captured["headers"]["Authorization"] == "Bearer rag-tok"
    assert captured["timeout"] == 5.0


def test_rag_timeout_falls_back_to_request_timeout(monkeypatch) -> None:
    from qatlas_search.backends import base

    captured: dict = {}

    class _Resp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"hits": [], "errors": {}}

    def fake_request(method, url, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return _Resp()

    monkeypatch.setattr(base.requests, "request", fake_request)
    s = _settings(request_timeout=7.5)
    RagBackend().search(SearchQuery.parse("x"), s)
    assert captured["timeout"] == 7.5


def test_rag_disabled_never_calls_network(monkeypatch) -> None:
    from qatlas_search.backends import base

    def fail(method, url, **kwargs):
        raise AssertionError("rag must not be called when not enabled/configured")

    monkeypatch.setattr(base.requests, "request", fail)
    b = RagBackend()
    assert b.search(SearchQuery.parse("x"), Settings()) == ([], None)


def test_rag_failure_returns_error(monkeypatch) -> None:
    from qatlas_search.backends import base

    def boom(method, url, **kwargs):
        raise ConnectionError("down")

    monkeypatch.setattr(base.requests, "request", boom)
    b = RagBackend()
    s = _settings(request_timeout=0.01)
    papers, err = b.search(SearchQuery.parse("x"), s)
    assert papers == []
    assert err and "down" in err


def test_rag_failure_isolated_from_other_backends(monkeypatch) -> None:
    """A failing rag records errors['rag']; other sources still return hits."""
    from qatlas_search.backends import base
    from qatlas_search.backends.arxiv import ArxivBackend

    class _Resp:
        status_code = 200
        headers: dict = {}

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            raise AssertionError("rag POST must not parse arXiv XML")

        @property
        def text(self) -> str:
            return """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2501.00010v2</id>
    <published>2025-01-03T00:00:00Z</published>
    <title>Surface code threshold improvements</title>
    <summary>We study the surface code.</summary>
    <author><name>Ada Lovelace</name></author>
  </entry>
</feed>"""

    def fake_request(method, url, **kwargs):
        if url.startswith("http://rag"):
            raise ConnectionError("rag down")
        return _Resp()

    monkeypatch.setattr(base.requests, "request", fake_request)
    s = _settings(request_timeout=0.01)
    outcome = run_direct(
        SearchQuery.parse("surface code", max_results=5),
        [ArxivBackend(), RagBackend()],
        s,
    )
    assert "rag" in outcome.errors
    assert "arxiv" not in outcome.errors
    assert outcome.per_backend_counts["rag"] == 0
    assert outcome.per_backend_counts["arxiv"] == 1
    assert [p.source for p in outcome.papers] == ["arxiv"]


def test_healthz_reports_rag_readiness() -> None:
    resp = TestClient(create_app(Settings())).get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["backends"]["rag"] is False

    resp = TestClient(create_app(_settings())).get("/healthz")
    assert resp.json()["backends"]["rag"] is True


def test_search_endpoint_skips_rag_when_disabled(monkeypatch) -> None:
    """sources=['rag'] with rag unconfigured selects nothing and calls
    nothing; the dropped backend is surfaced in errors (not silently)."""
    from qatlas_search.backends import base

    def fail(method, url, **kwargs):
        raise AssertionError("rag must not be called when not enabled/configured")

    monkeypatch.setattr(base.requests, "request", fail)
    client = TestClient(create_app(Settings()))
    resp = client.post("/v1/search", json={"query": "q", "sources": ["rag"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["hits"] == []
    assert "unavailable" in body["errors"]["rag"]
