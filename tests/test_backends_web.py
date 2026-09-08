"""Offline tests for the web-search backends (Wikipedia / SearXNG / Exa /
Serper / Brave / Kagi).

Same conventions as test_backends_new.py: ``_parse`` is pure (payload ->
list[Paper]) so canned fixtures suffice; request shapes are captured by
monkeypatching ``qatlas_search.backends.base.requests.request``. The fake
response needs ``status_code = 200`` as a plain attribute because
``request_with_retry`` reads it.
"""

from __future__ import annotations

import pytest

from qatlas_search.backends.brave import BraveBackend
from qatlas_search.backends.exa import ExaBackend
from qatlas_search.backends.kagi import KagiBackend
from qatlas_search.backends.searxng import SearxngBackend
from qatlas_search.backends.serper import SerperBackend
from qatlas_search.backends.wikipedia import WikipediaBackend
from qatlas_search.config import Settings
from qatlas_search.models import SearchQuery

class _Resp:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


def _capture_request(monkeypatch: pytest.MonkeyPatch, payload) -> dict:
    """Install a fake ``requests.request`` returning ``payload``; return
    a dict the fake fills with method/url/params/json/headers per call."""
    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["json"] = kwargs.get("json")
        captured["headers"] = kwargs.get("headers")
        return _Resp(payload)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    return captured


# --- Wikipedia -------------------------------------------------------------------

_WIKIPEDIA = {
    "query": {
        "search": [
            {
                "title": "Quantum computing",
                "pageid": 4921,
                "snippet": "A <b>quantum computer</b> exploits &amp; manipulates qubits.",
                "timestamp": "2024-05-01T12:00:00Z",
            }
        ]
    }
}


def test_wikipedia_parse() -> None:
    p = WikipediaBackend()._parse(_WIKIPEDIA)[0]
    assert p.title == "Quantum computing"
    assert p.abstract == "A quantum computer exploits & manipulates qubits."
    assert p.authors == []
    assert p.year == 2024
    assert p.url == "https://en.wikipedia.org/wiki/Quantum%20computing"
    assert p.source == "wikipedia"
    assert p.raw_rank == 1


def test_wikipedia_request_shape(monkeypatch) -> None:
    captured = _capture_request(monkeypatch, _WIKIPEDIA)
    papers, err = WikipediaBackend().search(
        SearchQuery.parse("quantum computing", max_results=3), Settings()
    )
    assert err is None
    assert papers and papers[0].source == "wikipedia"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://en.wikipedia.org/w/api.php"
    assert captured["params"] == {
        "action": "query",
        "list": "search",
        "srsearch": "quantum computing",
        "srlimit": 3,
        "format": "json",
    }


# --- SearXNG ---------------------------------------------------------------------


_SEARXNG = {
    "results": [
        {
            "url": "https://example.com/hybrid",
            "title": "Hybrid search",
            "content": "Dense and sparse retrieval combined.",
            "engine": "duckduckgo",
            "score": 1.25,
        },
        {
            "url": "https://example.com/dated",
            "title": "Dated hit",
            "content": "Carries a publish date.",
            "publishedDate": "2021-03-04T00:00:00",
            "score": 0.5,
        },
    ]
}


def test_searxng_parse() -> None:
    papers = SearxngBackend()._parse(_SEARXNG)
    assert papers[0].title == "Hybrid search"
    assert papers[0].abstract == "Dense and sparse retrieval combined."
    assert papers[0].year is None
    assert papers[0].raw_score == 1.25
    assert papers[1].year == 2021
    assert papers[0].source == "searxng"


def test_searxng_available_and_noop_without_url(monkeypatch) -> None:
    b = SearxngBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(searxng_url="http://sx")) is True

    def boom(method, url, **kwargs):
        raise AssertionError("must not be called")

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", boom)
    assert b.search(SearchQuery.parse("q"), Settings()) == ([], None)


def test_searxng_request_shape(monkeypatch) -> None:
    captured = _capture_request(monkeypatch, _SEARXNG)
    # Trailing slash on purpose: the backend must rstrip() the base URL.
    papers, err = SearxngBackend().search(
        SearchQuery.parse("hybrid"), Settings(searxng_url="http://sx/")
    )
    assert err is None
    assert papers and papers[0].source == "searxng"
    assert captured["method"] == "GET"
    assert captured["url"] == "http://sx/search"
    assert captured["params"] == {"q": "hybrid", "format": "json", "pageno": 1}


# --- Exa -------------------------------------------------------------------------


_EXA = {
    "results": [
        {
            "title": "Neural search explained",
            "url": "https://example.com/neural",
            "text": "Embedding-based retrieval overview.",
            "publishedDate": "2023-01-15",
            "author": "Grace Hopper",
            "score": 0.88,
        }
    ]
}


def test_exa_parse() -> None:
    p = ExaBackend()._parse(_EXA)[0]
    assert p.title == "Neural search explained"
    assert p.abstract == "Embedding-based retrieval overview."
    assert p.authors == ["Grace Hopper"]
    assert p.year == 2023
    assert p.raw_score == 0.88
    assert p.source == "exa"


def test_exa_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = ExaBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(exa_api_key="exa-key")) is True

    captured = _capture_request(monkeypatch, _EXA)
    papers, err = b.search(
        SearchQuery.parse("neural", max_results=4), Settings(exa_api_key="exa-key")
    )
    assert err is None
    assert papers and papers[0].source == "exa"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.exa.ai/search"
    assert captured["headers"]["x-api-key"] == "exa-key"
    assert captured["json"]["query"] == "neural"
    assert captured["json"]["numResults"] == 4
    assert captured["json"]["contents"] == {"text": {"maxCharacters": 1500}}


# --- Serper ----------------------------------------------------------------------


_SERPER = {
    "organic": [
        {
            "title": "Google hit",
            "link": "https://example.com/g",
            "snippet": "A SERP result.",
            "position": 3,
        },
        {
            "title": "No position",
            "link": "https://example.com/n",
            "snippet": "Falls back to the list index.",
        },
    ]
}


def test_serper_parse() -> None:
    papers = SerperBackend()._parse(_SERPER)
    assert papers[0].title == "Google hit"
    assert papers[0].url == "https://example.com/g"
    assert papers[0].abstract == "A SERP result."
    assert papers[0].raw_rank == 3  # position wins when present
    assert papers[1].raw_rank == 2  # else enumerate index + 1
    assert papers[0].raw_score is None
    assert papers[0].source == "serper"


def test_serper_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = SerperBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(serper_api_key="serper-key")) is True

    captured = _capture_request(monkeypatch, _SERPER)
    papers, err = b.search(
        SearchQuery.parse("serp", max_results=7), Settings(serper_api_key="serper-key")
    )
    assert err is None
    assert papers and papers[0].source == "serper"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://google.serper.dev/search"
    assert captured["headers"]["X-API-KEY"] == "serper-key"
    assert captured["json"] == {"q": "serp", "num": 7}


# --- Brave -----------------------------------------------------------------------


_BRAVE = {
    "web": {
        "results": [
            {
                "title": "Brave hit",
                "url": "https://example.com/brave",
                "description": "An independent web index.",
                "age": "2 days ago",
            }
        ]
    }
}


def test_brave_parse() -> None:
    p = BraveBackend()._parse(_BRAVE)[0]
    assert p.title == "Brave hit"
    assert p.abstract == "An independent web index."
    assert p.url == "https://example.com/brave"
    assert p.raw_rank == 1
    assert p.source == "brave"


def test_brave_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = BraveBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(brave_api_key="brave-key")) is True

    captured = _capture_request(monkeypatch, _BRAVE)
    papers, err = b.search(
        SearchQuery.parse("independent", max_results=5),
        Settings(brave_api_key="brave-key"),
    )
    assert err is None
    assert papers and papers[0].source == "brave"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.search.brave.com/res/v1/web/search"
    assert captured["headers"]["X-Subscription-Token"] == "brave-key"
    assert captured["headers"]["Accept"] == "application/json"
    assert captured["params"] == {"q": "independent", "count": 5}


# --- Kagi ------------------------------------------------------------------------


_KAGI = {
    "data": [
        {
            "t": 1,
            "rank": 1,
            "title": "Kagi hit",
            "url": "https://example.com/kagi",
            "snippet": "An ad-free result.",
            "tbr": 7,
        },
        {"node": "Node 1", "type": "meta", "message": "Search took 42 ms."},
        {
            "t": 0,
            "title": "Second hit",
            "url": "https://example.com/two",
            "snippet": "No tbr on this one.",
        },
    ]
}


def test_kagi_parse_skips_meta_entries() -> None:
    papers = KagiBackend()._parse(_KAGI)
    assert [p.title for p in papers] == ["Kagi hit", "Second hit"]
    assert papers[0].abstract == "An ad-free result."
    assert papers[0].raw_score == 7.0
    assert papers[1].raw_score is None
    assert papers[1].raw_rank == 3  # position in the raw data list, meta included
    assert papers[0].source == "kagi"


def test_kagi_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = KagiBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(kagi_api_key="kagi-key")) is True

    captured = _capture_request(monkeypatch, _KAGI)
    papers, err = b.search(SearchQuery.parse("ad-free"), Settings(kagi_api_key="kagi-key"))
    assert err is None
    assert papers and papers[0].source == "kagi"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://kagi.com/api/v1/search"
    assert captured["headers"]["Authorization"] == "Bot kagi-key"
    assert captured["params"] == {"q": "ad-free"}
