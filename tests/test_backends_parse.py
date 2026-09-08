"""Offline parser tests for each backend, plus opt-in live `network` tests.

The ``_parse`` methods are pure (payload -> list[Paper]) so we test them with
canned fixtures and no network. The live calls at the bottom are marked
``network`` and excluded by default (`-m "not network"`).
"""

from __future__ import annotations

import pytest

from qatlas_search.backends.arxiv import ArxivBackend
from qatlas_search.backends.catalog import CatalogBackend
from qatlas_search.backends.crossref import CrossrefBackend
from qatlas_search.backends.openalex import OpenAlexBackend, _reconstruct_abstract
from qatlas_search.backends.semantic_scholar import SemanticScholarBackend
from qatlas_search.config import Settings
from qatlas_search.models import SearchQuery

_ARXIV_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2501.00010v2</id>
    <published>2025-01-03T00:00:00Z</published>
    <title>Surface code threshold improvements</title>
    <summary>We study the surface code.</summary>
    <author><name>Ada Lovelace</name></author>
    <author><name>Alan Turing</name></author>
  </entry>
</feed>"""


def test_arxiv_parse() -> None:
    papers = ArxivBackend()._parse(_ARXIV_XML)
    assert len(papers) == 1
    p = papers[0]
    assert p.title == "Surface code threshold improvements"
    assert p.arxiv_id == "2501.00010"
    assert p.year == 2025
    assert p.citations is None
    assert p.authors == ["Ada Lovelace", "Alan Turing"]
    assert p.source == "arxiv"


def test_arxiv_build_query_uses_quoted_phrases() -> None:
    q = SearchQuery.parse('"magic state" distillation')
    built = ArxivBackend()._build_query(q)
    assert 'all:"magic state"' in built
    assert "all:distillation" in built


def test_arxiv_search_url_encodes_unsafe_terms() -> None:
    """A token with URL-significant chars must be percent-encoded so it cannot
    terminate the search_query value early; the all:/+AND+ structure stays.
    """
    b = ArxivBackend()
    url = b._search_url(SearchQuery.parse("spin & charge"))
    assert "&" not in url.split("search_query=", 1)[1]  # no raw & in the query value
    assert "%26" in url  # the literal ampersand survived as an encoded term
    # field prefixes and the AND operator are preserved
    assert "all:" in url
    assert "+AND+" in url

    phrase_url = b._search_url(SearchQuery.parse('"magic state" distillation'))
    assert "%22" in phrase_url  # quotes encoded
    assert "+AND+" in phrase_url


def test_openalex_reconstruct_abstract() -> None:
    inverted = {"Surface": [0], "code": [1], "works": [2]}
    assert _reconstruct_abstract(inverted) == "Surface code works"
    assert _reconstruct_abstract(None) is None


def test_openalex_parse() -> None:
    data = {
        "results": [
            {
                "display_name": "A cited paper",
                "publication_year": 2020,
                "cited_by_count": 123,
                "doi": "https://doi.org/10.1/xyz",
                "relevance_score": 9.5,
                "abstract_inverted_index": {"Hello": [0], "world": [1]},
                "authorships": [{"author": {"display_name": "Grace Hopper"}}],
                "primary_location": {"source": {"display_name": "Nature"}},
                "locations": [
                    {
                        "source": {"display_name": "arXiv"},
                        "landing_page_url": "https://arxiv.org/abs/2001.00001",
                    }
                ],
                "id": "https://openalex.org/W1",
            }
        ]
    }
    p = OpenAlexBackend()._parse(data)[0]
    assert p.citations == 123
    assert p.doi == "10.1/xyz"
    assert p.arxiv_id == "2001.00001"
    assert p.abstract == "Hello world"
    assert p.venue == "Nature"
    assert p.authors == ["Grace Hopper"]


def test_semantic_scholar_parse() -> None:
    data = {
        "data": [
            {
                "title": "Quantum error correction",
                "abstract": "abc",
                "year": 2019,
                "citationCount": 500,
                "externalIds": {"DOI": "10.2/qec", "ArXiv": "1907.11111"},
                "authors": [{"name": "John Preskill"}],
                "venue": "PRX Quantum",
                "url": "https://s2.org/p1",
            }
        ]
    }
    p = SemanticScholarBackend()._parse(data)[0]
    assert p.citations == 500
    assert p.doi == "10.2/qec"
    assert p.arxiv_id == "1907.11111"
    assert p.venue == "PRX Quantum"


def test_crossref_parse_strips_abstract_tags() -> None:
    data = {
        "message": {
            "items": [
                {
                    "title": ["Cross disc paper"],
                    "issued": {"date-parts": [[2018, 5]]},
                    "is-referenced-by-count": 7,
                    "DOI": "10.3/cd",
                    "abstract": "<jats:p>Body text</jats:p>",
                    "author": [{"given": "Lise", "family": "Meitner"}],
                    "container-title": ["Physica"],
                    "URL": "https://doi.org/10.3/cd",
                }
            ]
        }
    }
    p = CrossrefBackend()._parse(data)[0]
    assert p.citations == 7
    assert p.abstract == "Body text"
    assert p.authors == ["Lise Meitner"]
    assert p.venue == "Physica"


def test_catalog_parses_papers_list_response() -> None:
    """qatlasd GET /api/papers payload (papers_list.go) -> catalog Papers."""
    data = {
        "items": [
            {
                "paper_id": "qa_01JABC",
                "arxiv_id": "2501.00010",
                "doi": "10.1/ab",
                "title": "Surface Codes",
                "status": "ready",
                "has_pdf": True,
                "has_md": True,
                "image_count": 3,
                "created_at": "2025-01-03T00:00:00Z",
                "updated_at": "2025-01-04T00:00:00Z",
            },
            {
                "paper_id": "qa_01JDEF",
                "arxiv_id": None,
                "doi": None,
                "title": "Lattice Surgery",
                "status": "pending",
                "has_pdf": False,
                "has_md": False,
                "image_count": 0,
                "created_at": "2025-02-01T00:00:00Z",
                "updated_at": "2025-02-01T00:00:00Z",
            },
        ],
        "total": 2,
        "page": 1,
        "per_page": 20,
    }
    papers = CatalogBackend()._parse(data, "http://server")
    assert len(papers) == 2
    p = papers[0]
    assert p.source == "catalog"
    assert p.title == "Surface Codes"
    assert p.arxiv_id == "2501.00010"
    assert p.doi == "10.1/ab"
    assert p.url == "http://server/abs/2501.00010"
    # The list payload carries no authors/year/abstract — left unset, not faked.
    assert p.authors == []
    assert p.year is None
    # No arXiv id -> no URL.
    assert papers[1].url is None


def test_catalog_unavailable_without_credentials() -> None:
    b = CatalogBackend()
    assert b.available(Settings(server_url=None, token=None)) is False
    assert b.available(Settings(server_url="http://x", token=None)) is False
    assert b.available(Settings(server_url="http://x", token="t")) is True


def test_catalog_search_calls_papers_list_endpoint(monkeypatch) -> None:
    """The request hits {server}/api/papers with q/per_page + bearer token."""
    from qatlas_search.backends import base

    captured: dict = {}

    class _Resp:
        # status_code is required: request_with_retry inspects it on every
        # non-final attempt even when the response is otherwise a stub.
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"items": [], "total": 0, "page": 1, "per_page": 5}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["headers"] = kwargs.get("headers")
        return _Resp()

    monkeypatch.setattr(base.requests, "request", fake_request)
    s = Settings(server_url="http://server/", token="tok")
    papers, err = CatalogBackend().search(SearchQuery.parse("surface code", max_results=5), s)
    assert err is None
    assert papers == []
    assert captured["method"] == "GET"
    assert captured["url"] == "http://server/api/papers"
    assert captured["params"] == {"q": "surface code", "per_page": 5}
    assert captured["headers"]["Authorization"] == "Bearer tok"


def test_catalog_search_failure_returns_error(monkeypatch) -> None:
    from qatlas_search.backends import base

    def boom(method, url, **kwargs):
        raise ConnectionError("down")

    monkeypatch.setattr(base.requests, "request", boom)
    b = CatalogBackend()
    s = Settings(server_url="http://server", token="tok", request_timeout=0.01)
    papers, err = b.search(SearchQuery.parse("x"), s)
    assert papers == []
    assert err and "down" in err


# --- opt-in live calls (excluded by default) -------------------------------
@pytest.mark.network
def test_arxiv_live() -> None:
    papers, err = ArxivBackend().search(SearchQuery.parse("surface code", max_results=3), Settings())
    assert err is None
    assert papers and papers[0].title


@pytest.mark.network
def test_openalex_live() -> None:
    papers, err = OpenAlexBackend().search(
        SearchQuery.parse("quantum error correction", max_results=3), Settings()
    )
    assert err is None
    assert papers and any(p.citations is not None for p in papers)
