"""Identity-aware search: empty text + arXiv id / DOI resolves the paper.

qatlasd forwards ``arxiv_id`` / ``doi`` / ``title`` on POST /v1/search when a
search entry carries an identity instead of text. These tests pin the three
identity-capable backends' request shapes, the silent skip of the rest, and
the app-layer guard — all offline (``requests.request`` mocked / fakes).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from qatlas_search.backends import base
from qatlas_search.backends.arxiv import ArxivBackend, _ARXIV_API
from qatlas_search.backends.base import COST_FAST, Backend
from qatlas_search.backends.openalex import OpenAlexBackend, _OPENALEX_WORKS
from qatlas_search.backends.semantic_scholar import (
    SemanticScholarBackend,
    _S2_BASE,
)
from qatlas_search.config import Settings
from qatlas_search.engine import run_direct, run_multi
from qatlas_search.models import Paper, SearchQuery, normalize_doi
from qatlas_search.service import app as service_app
from qatlas_search.service.app import create_app

# --- models ------------------------------------------------------------------


def test_parse_carries_identity() -> None:
    q = SearchQuery.parse("", arxiv_id=" quant-ph/9508027 ", doi="  ")
    assert q.text == ""
    assert q.arxiv_id == "quant-ph/9508027"
    assert q.doi is None
    assert q.identity_only is True

    q = SearchQuery.parse("surface code", arxiv_id="2501.00010", doi="10.1/x")
    assert q.identity_only is False  # text present: plain lexical search

    assert SearchQuery.parse("", arxiv_id=None, doi=None).identity_only is False


def test_normalize_doi() -> None:
    assert normalize_doi("https://doi.org/10.1038/Nature12373") == "10.1038/nature12373"
    assert normalize_doi("http://dx.doi.org/10.1/x") == "10.1/x"
    assert normalize_doi("doi:10.1/x") == "10.1/x"
    assert normalize_doi(" 10.1/X ") == "10.1/x"


# --- shared HTTP mock ----------------------------------------------------------


class _Resp:
    def __init__(self, *, text: str = "", payload: dict | None = None):
        self.status_code = 200
        self.text = text
        self._payload = payload or {}

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


@pytest.fixture()
def capture(monkeypatch):
    """Mock every backend HTTP call; record (method, url, kwargs) per call."""
    calls: list[dict] = []

    def fake_request(method, url, **kwargs):
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp()

    monkeypatch.setattr(base.requests, "request", fake_request)
    return calls


@pytest.fixture()
def no_http(monkeypatch):
    def boom(method, url, **kwargs):
        raise AssertionError("identity skip must not touch the network")

    monkeypatch.setattr(base.requests, "request", boom)


# --- arxiv: id_list ------------------------------------------------------------

_ARXIV_ENTRY = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/quant-ph/9508027v1</id>
    <published>1995-08-00T00:00:00Z</published>
    <title>Quantum theory, the Church-Turing principle</title>
    <summary>Universal quantum computation.</summary>
    <author><name>David Deutsch</name></author>
  </entry>
</feed>"""


@pytest.mark.parametrize("identifier", ["2501.00010", "quant-ph/9508027"])
def test_arxiv_identity_lookup_uses_id_list(capture, monkeypatch, identifier) -> None:
    monkeypatch.setattr(
        ArxivBackend, "_parse", lambda self, xml: [Paper(title="t", source="arxiv")]
    )
    b = ArxivBackend()
    q = SearchQuery.parse("", arxiv_id=identifier, max_results=5)
    papers, err = b.search(q, Settings())
    assert err is None
    assert len(papers) == 1
    (call,) = capture
    assert call["method"] == "GET"
    assert call["url"] == _ARXIV_API
    assert "search_query" not in call["url"]  # no all: fan-out query
    assert call["params"]["id_list"] == identifier
    assert call["params"]["max_results"] == 5
    # sortBy/sortOrder are search_query-only parameters.
    assert "sortBy" not in call["params"]


def test_arxiv_identity_parses_the_entry(monkeypatch) -> None:
    papers = ArxivBackend()._parse(_ARXIV_ENTRY)
    assert len(papers) == 1
    assert papers[0].arxiv_id == "quant-ph/9508027"
    assert papers[0].title.startswith("Quantum theory")
    assert papers[0].authors == ["David Deutsch"]


def test_arxiv_doi_only_identity_skips_http(no_http) -> None:
    b = ArxivBackend()
    assert b.search(SearchQuery.parse("", doi="10.1/x"), Settings()) == ([], None)  # a skip is not a failure


# --- openalex: filter=doi: -----------------------------------------------------


def test_openalex_identity_lookup_filters_by_doi(capture, monkeypatch) -> None:
    monkeypatch.setattr(
        OpenAlexBackend, "_parse", lambda self, data: [Paper(title="t", source="openalex")]
    )
    b = OpenAlexBackend()
    q = SearchQuery.parse(
        "", doi="https://doi.org/10.1038/Nature12373", max_results=5
    )
    papers, err = b.search(q, Settings())
    assert err is None
    assert len(papers) == 1
    (call,) = capture
    assert call["url"] == _OPENALEX_WORKS
    assert call["params"]["filter"] == "doi:10.1038/nature12373"
    assert "search" not in call["params"]  # no empty-text search fan-out
    assert "sort" not in call["params"]  # relevance sort is search-only
    assert call["params"]["per_page"] == 5


def test_openalex_arxiv_only_identity_skips_http(no_http) -> None:
    b = OpenAlexBackend()
    assert b.search(SearchQuery.parse("", arxiv_id="2501.00010"), Settings()) == ([], None)  # a skip is not a failure


# --- semantic scholar: paper/{arXiv|DOI} ---------------------------------------


def test_s2_identity_by_arxiv_id(capture, monkeypatch) -> None:
    monkeypatch.setattr(
        SemanticScholarBackend,
        "_parse_one",
        lambda self, p, rank=None: Paper(title="t", source="semantic_scholar"),
    )
    b = SemanticScholarBackend()
    papers, err = b.search(SearchQuery.parse("", arxiv_id="2501.00010"), Settings())
    assert err is None
    assert len(papers) == 1
    (call,) = capture
    assert call["url"] == f"{_S2_BASE}/paper/arXiv:2501.00010"
    assert "query" not in call["params"]
    assert call["params"]["fields"]


def test_s2_identity_prefers_doi_and_encodes_it(capture, monkeypatch) -> None:
    monkeypatch.setattr(
        SemanticScholarBackend,
        "_parse_one",
        lambda self, p, rank=None: Paper(title="t", source="semantic_scholar"),
    )
    # Both identities present: DOI is the stronger one, its slash encoded.
    b = SemanticScholarBackend()
    q = SearchQuery.parse("", arxiv_id="2501.00010", doi="10.1038/nature12373")
    b.search(q, Settings())
    (call,) = capture
    assert call["url"] == f"{_S2_BASE}/paper/DOI:10.1038%2Fnature12373"


def test_s2_identity_parses_single_paper_payload() -> None:
    data = {
        "title": "Quantum error correction",
        "abstract": "abc",
        "year": 2019,
        "citationCount": 500,
        "externalIds": {"DOI": "10.2/qec", "ArXiv": "1907.11111"},
        "authors": [{"name": "John Preskill"}],
        "venue": "PRX Quantum",
        "url": "https://s2.org/p1",
    }
    b = SemanticScholarBackend()
    p = b._parse_one(data)
    assert p is not None
    assert p.title == "Quantum error correction"
    assert p.doi == "10.2/qec"
    assert p.arxiv_id == "1907.11111"
    assert p.raw_rank is None  # a /paper/{id} response has no list position


# --- engine: identity-only fans out to identity backends only --------------------


class RecordingFake(Backend):
    def __init__(self, name: str, supports_identity: bool):
        self.name = name
        self.supports_identity = supports_identity
        self.calls = 0

    requires_key = False
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> tuple[list[Paper], str | None]:
        self.calls += 1
        return [Paper(title="Surface code thresholds", source=self.name)], None


def test_run_multi_skips_non_identity_backends(no_http) -> None:
    plain = RecordingFake("plain", supports_identity=False)
    ident = RecordingFake("ident", supports_identity=True)
    outcome = run_multi(SearchQuery.parse("", arxiv_id="2501.00010"), [plain, ident], Settings())
    assert plain.calls == 0  # skipped without a call
    assert ident.calls == 1
    assert [p.title for p in outcome.results["ident"]] == ["Surface code thresholds"]
    assert outcome.results["plain"] == []  # selected, just unable to help
    assert outcome.errors == {}  # a skip is not an error


def test_run_multi_text_query_still_reaches_every_backend(no_http) -> None:
    plain = RecordingFake("plain", supports_identity=False)
    ident = RecordingFake("ident", supports_identity=True)
    run_multi(SearchQuery.parse("surface code"), [plain, ident], Settings())
    assert plain.calls == 1
    assert ident.calls == 1


def test_run_direct_identity_query_ranks_returned_hits(no_http) -> None:
    plain = RecordingFake("plain", supports_identity=False)
    ident = RecordingFake("ident", supports_identity=True)
    outcome = run_direct(SearchQuery.parse("", doi="10.1/x"), [plain, ident], Settings())
    assert outcome.per_backend_counts == {"plain": 0, "ident": 1}
    assert len(outcome.papers) == 1
    assert outcome.errors == {}


# --- app layer ------------------------------------------------------------------


class IdentityCaptureBackend(Backend):
    """Records the SearchQuery it received; supports identity lookups."""

    name = "idfake"
    requires_key = False
    cost_tier = COST_FAST
    supports_identity = True

    def __init__(self):
        self.seen: SearchQuery | None = None

    def search(self, query: SearchQuery, settings: Settings) -> tuple[list[Paper], str | None]:
        self.seen = query
        return [Paper(title="Surface code thresholds", source=self.name)], None


@pytest.fixture()
def idclient(monkeypatch) -> tuple[TestClient, IdentityCaptureBackend, RecordingFake]:
    ident = IdentityCaptureBackend()
    plain = RecordingFake("plain", supports_identity=False)
    monkeypatch.setattr(service_app, "select_backends", lambda names, s, **kw: [ident, plain])
    monkeypatch.setattr(service_app, "all_backends", lambda: [ident, plain])
    settings = Settings(service_token="secret", default_tools="idfake")
    return TestClient(create_app(settings)), ident, plain


_AUTH = {"Authorization": "Bearer secret"}


def test_app_empty_query_without_identity_is_400(idclient) -> None:
    client, _, _ = idclient
    for payload in ({}, {"query": ""}, {"query": "   "}):
        resp = client.post("/v1/search", json=payload, headers=_AUTH)
        assert resp.status_code == 400
        assert "detail" in resp.json()


def test_app_title_falls_back_to_query_text(idclient) -> None:
    client, ident, _ = idclient
    resp = client.post(
        "/v1/search", json={"query": "", "title": "surface code"}, headers=_AUTH
    )
    assert resp.status_code == 200
    # Title became the text; the plain (non-identity) backend ran too.
    assert ident.seen is not None and ident.seen.text == "surface code"
    assert resp.json()["hits"]


def test_app_identity_fields_reach_the_query(idclient) -> None:
    client, ident, plain = idclient
    resp = client.post(
        "/v1/search",
        json={"query": "", "arxiv_id": "2501.00010", "doi": "10.1/x"},
        headers=_AUTH,
    )
    assert resp.status_code == 200
    assert ident.seen is not None
    assert ident.seen.identity_only is True
    assert ident.seen.arxiv_id == "2501.00010"
    assert ident.seen.doi == "10.1/x"
    assert plain.calls == 0  # engine skipped it, no error surfaced
    assert resp.json()["errors"] == {}
    assert resp.json()["hits"][0]["source"] == "idfake"


def test_app_multi_mode_identity_query(idclient) -> None:
    client, ident, plain = idclient
    resp = client.post(
        "/v1/search",
        json={"query": "", "arxiv_id": "quant-ph/9508027", "mode": "multi"},
        headers=_AUTH,
    )
    assert resp.status_code == 200
    body = resp.json()
    # The skipped backend answers an empty list (it was selected, just
    # unable to help) — and no error is recorded for it.
    assert [h["title"] for h in body["results"]["idfake"]] == ["Surface code thresholds"]
    assert body["results"]["plain"] == []
    assert body["errors"] == {}
    assert plain.calls == 0
    assert ident.seen is not None and ident.seen.arxiv_id == "quant-ph/9508027"


def test_app_old_request_shape_still_works(idclient) -> None:
    """A pre-identity qatlasd request (query only) behaves exactly as before."""
    client, ident, plain = idclient
    resp = client.post("/v1/search", json={"query": "surface code"}, headers=_AUTH)
    assert resp.status_code == 200
    assert ident.seen is not None and ident.seen.arxiv_id is None
    assert plain.calls == 1
