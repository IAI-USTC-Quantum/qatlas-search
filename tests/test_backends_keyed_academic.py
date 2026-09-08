"""Offline tests for the keyed academic backends (CORE / NASA ADS / Springer
Nature / IEEE Xplore / Scopus).

Same conventions as test_backends_new.py: ``_parse`` is pure (payload ->
list[Paper]) so canned fixtures suffice — including each API's awkward shapes
(string-or-dict authors, list-valued DOI, bare-dict single hits); request
shapes are captured by monkeypatching ``qatlas_search.backends.base.requests.request``.
"""

from __future__ import annotations

from qatlas_search.backends.ads import AdsBackend
from qatlas_search.backends.core import CoreBackend
from qatlas_search.backends.ieee import IeeeBackend
from qatlas_search.backends.scopus import ScopusBackend
from qatlas_search.backends.springer import SpringerBackend
from qatlas_search.config import Settings
from qatlas_search.models import SearchQuery


class _Resp:
    # request_with_retry reads status_code as a plain attribute.
    status_code = 200
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


# --- CORE ------------------------------------------------------------------------

_CORE = {
    "results": [
        {
            "title": "An open-access paper",
            "abstract": "Open science.",
            "authors": ["Grace Hopper", "Alan Turing"],
            "yearPublished": 2021,
            "doi": "10.1/core",
            "downloadUrl": "https://core.ac.uk/downloads/1.pdf",
        },
        {
            # newer records ship authors as dicts; year may be a string.
            "title": "Authors as dicts",
            "authors": [{"name": "Ada Lovelace"}],
            "yearPublished": "2019",
            "doi": "10.2/core",
        },
        {"authors": []},  # no title -> skipped
    ]
}


def test_core_parse() -> None:
    papers = CoreBackend()._parse(_CORE)
    assert len(papers) == 2
    first, second = papers
    assert first.title == "An open-access paper"
    assert first.authors == ["Grace Hopper", "Alan Turing"]
    assert first.year == 2021
    assert first.abstract == "Open science."
    assert first.doi == "10.1/core"
    assert first.url == "https://core.ac.uk/downloads/1.pdf"
    assert first.source == "core"
    assert first.raw_rank == 1
    assert first.citations is None
    assert second.authors == ["Ada Lovelace"]
    assert second.year == 2019
    assert second.url == "https://doi.org/10.2/core"  # no downloadUrl -> DOI fallback
    assert second.raw_rank == 2


def test_core_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = CoreBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(core_api_key="core-key")) is True

    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["headers"] = kwargs.get("headers")
        return _Resp(_CORE)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = b.search(
        SearchQuery.parse("quantum", max_results=5), Settings(core_api_key="core-key")
    )
    assert err is None
    assert papers and papers[0].source == "core"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.core.ac.uk/v3/search/works"
    assert captured["params"] == {"q": "quantum", "limit": 5, "offset": 0}
    assert captured["headers"]["Authorization"] == "Bearer core-key"


# --- NASA ADS ----------------------------------------------------------------------

_ADS = {
    "response": {
        "docs": [
            {
                "bibcode": "2020ApJ...902...12A",
                "title": "A space paper",
                "author": [f"Author {n}" for n in range(16)],
                "abstract": "About space.",
                "pub": "The Astrophysical Journal",
                "date": "2020-01-00",
                "citation_count": 42,
                "doi": ["10.1/ads", "10.1/ads-alt"],
                "identifier": ["arXiv:2010.12345", "2020ApJ...902...12A"],
            },
            {
                "bibcode": "2021arXiv2105.43210B",
                "title": "Bibcode-identified preprint",
                "author": ["Kip Thorne"],
                "pub": "arXiv.org",
                "date": "2021-05-00",
                "identifier": ["2021arXiv2105.43210B"],
            },
            {"author": ["Nobody"]},  # no title -> skipped
        ]
    }
}


def test_ads_parse() -> None:
    papers = AdsBackend()._parse(_ADS)
    assert len(papers) == 2
    first, second = papers
    assert first.title == "A space paper"
    # 16 supplied authors are capped at the first 15.
    assert first.authors == [f"Author {n}" for n in range(15)]
    assert first.venue == "The Astrophysical Journal"
    assert first.year == 2020  # "2020-01-00" -> first 4 chars
    assert first.abstract == "About space."
    assert first.citations == 42
    assert first.doi == "10.1/ads"  # list-valued doi -> first entry
    assert first.arxiv_id == "2010.12345"  # "arxiv:" prefix stripped
    assert first.url == "https://ui.adsabs.harvard.edu/abs/2020ApJ...902...12A"
    assert first.source == "ads"
    assert first.raw_rank == 1
    # an arXiv bibcode matches the "contains arxiv" rule but has no prefix.
    assert second.arxiv_id == "2021arXiv2105.43210B"
    assert second.doi is None
    assert second.citations is None
    assert second.year == 2021


def test_ads_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = AdsBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(ads_api_key="ads-key")) is True

    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["headers"] = kwargs.get("headers")
        return _Resp(_ADS)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = b.search(
        SearchQuery.parse("quantum", max_results=5), Settings(ads_api_key="ads-key")
    )
    assert err is None
    assert papers and papers[0].source == "ads"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.adsabs.harvard.edu/v1/search/query"
    assert captured["params"] == {
        "q": "quantum",
        "rows": 5,
        "start": 0,
        "fl": "bibcode,title,author,abstract,pub,date,citation_count,doi,identifier",
    }
    assert captured["headers"]["Authorization"] == "Bearer ads-key"


# --- Springer Nature ---------------------------------------------------------------

_SPRINGER = {
    "result": [
        {
            "total": "2",
            "records": [
                {
                    "title": "A springer paper",
                    "creators": [{"creator": {"name": "Grace Hopper"}}],
                    "publicationName": "Nature Physics",
                    "publicationDate": "2020-05-01",
                    "doi": "10.1/springer",
                    "url": [{"value": "https://link.springer.com/article/10.1"}],
                    "abstract": "Springer abstract.",
                }
            ],
        },
        {
            "records": [
                {
                    # flat creator dicts, journal.name venue, pubDate fallback.
                    "title": "Legacy record shape",
                    "creators": [{"name": "Ada Lovelace"}],
                    "journal": {"name": "Scientific Reports"},
                    "pubDate": "2019-03-02",
                    "doi": "10.2/springer",
                }
            ]
        },
    ]
}


def test_springer_parse() -> None:
    papers = SpringerBackend()._parse(_SPRINGER)
    assert len(papers) == 2
    first, second = papers
    assert first.title == "A springer paper"
    assert first.authors == ["Grace Hopper"]
    assert first.venue == "Nature Physics"
    assert first.year == 2020
    assert first.abstract == "Springer abstract."
    assert first.doi == "10.1/springer"
    assert first.url == "https://link.springer.com/article/10.1"
    assert first.source == "springer"
    assert first.raw_rank == 1
    assert second.authors == ["Ada Lovelace"]  # creators[].name fallback
    assert second.venue == "Scientific Reports"  # journal.name fallback
    assert second.year == 2019  # pubDate fallback
    assert second.abstract is None
    assert second.url == "https://doi.org/10.2/springer"  # no url list
    assert second.raw_rank == 2  # ranks count across result entries


def test_springer_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = SpringerBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(springer_api_key="springer-key")) is True

    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["headers"] = kwargs.get("headers")
        return _Resp(_SPRINGER)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = b.search(
        SearchQuery.parse("quantum", max_results=5),
        Settings(springer_api_key="springer-key"),
    )
    assert err is None
    assert papers and papers[0].source == "springer"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.springernature.com/metadata/json"
    assert captured["params"] == {
        "q": "quantum",
        "api_key": "springer-key",
        "p": 5,
        "s": 1,
    }
    assert "Authorization" not in captured["headers"]


# --- IEEE Xplore -------------------------------------------------------------------

_IEEE = {
    "articles": [
        {
            "title": "An IEEE paper",
            "authors": [{"name": "Grace Hopper"}, {"name": "Alan Turing"}],
            "publication_title": "IEEE Transactions on Information Theory",
            "publication_year": 2021,
            "doi": "10.1/ieee",
            "abstract": "Information theory.",
            "article_number": "1234567",
            "html_url": "https://ieeexplore.ieee.org/document/1234567/",
        },
        {
            # string author entries, string year, url from article_number.
            "title": "Legacy shape",
            "authors": ["Ada Lovelace"],
            "publication_title": "IEEE Access",
            "publication_year": "2020",
            "article_number": "7654321",
        },
    ]
}


def test_ieee_parse() -> None:
    papers = IeeeBackend()._parse(_IEEE)
    assert len(papers) == 2
    first, second = papers
    assert first.title == "An IEEE paper"
    assert first.authors == ["Grace Hopper", "Alan Turing"]
    assert first.venue == "IEEE Transactions on Information Theory"
    assert first.year == 2021
    assert first.abstract == "Information theory."
    assert first.doi == "10.1/ieee"
    assert first.url == "https://ieeexplore.ieee.org/document/1234567/"
    assert first.source == "ieee"
    assert first.raw_rank == 1
    assert first.citations is None
    assert second.authors == ["Ada Lovelace"]
    assert second.year == 2020
    assert second.doi is None
    assert second.url == "https://ieeexplore.ieee.org/document/7654321"
    assert second.raw_rank == 2


def test_ieee_parse_zero_hits_omits_articles() -> None:
    assert IeeeBackend()._parse({"total_records": 0}) == []


def test_ieee_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = IeeeBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(ieee_api_key="ieee-key")) is True

    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["headers"] = kwargs.get("headers")
        return _Resp(_IEEE)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = b.search(
        SearchQuery.parse("quantum", max_results=5), Settings(ieee_api_key="ieee-key")
    )
    assert err is None
    assert papers and papers[0].source == "ieee"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://ieeexploreapi.ieee.org/api/v1/search/articles"
    assert captured["params"] == {
        "querytext": "quantum",
        "max_records": 5,
        "apikey": "ieee-key",
        "format": "json",
    }
    assert "Authorization" not in captured["headers"]


# --- Scopus ------------------------------------------------------------------------

_SCOPUS = {
    "search-results": {
        "entry": [
            {
                "dc:title": "A scopus-indexed paper",
                "dc:creator": "Hopper, G.",
                "prism:publicationName": "Physics Letters B",
                "prism:coverDate": "2020-01-01",
                "citedby-count": "42",
                "prism:doi": "10.1/scopus",
                "prism:url": "https://api.elsevier.com/content/abstract/scopus-id/1",
            },
            # entries without dc:title (error payloads) are skipped.
            {"prism:url": "https://api.elsevier.com/content/abstract/scopus-id/2"},
        ]
    }
}

_SCOPUS_SINGLE = {
    "search-results": {
        "entry": {  # a single hit arrives as a bare dict
            "dc:title": "Single hit",
            "dc:creator": "Turing, A.",
            "prism:coverDate": "2021-06-30",
            "citedby-count": "7",
            "prism:doi": "10.2/scopus",
        }
    }
}

_SCOPUS_ERROR = {
    "search-results": {"entry": {"service-error": {"status": "AUTHENTICATION_ERROR"}}}
}


def test_scopus_parse_list_and_title_guard() -> None:
    papers = ScopusBackend()._parse(_SCOPUS)
    assert len(papers) == 1
    p = papers[0]
    assert p.title == "A scopus-indexed paper"
    assert p.authors == ["Hopper, G."]
    assert p.venue == "Physics Letters B"
    assert p.year == 2020
    assert p.citations == 42  # "42" string -> int
    assert p.doi == "10.1/scopus"
    assert p.url == "https://doi.org/10.1/scopus"  # DOI link beats prism:url
    assert p.abstract is None  # dc:description needs entitlement
    assert p.source == "scopus"
    assert p.raw_rank == 1


def test_scopus_parse_single_hit_and_error_payload() -> None:
    papers = ScopusBackend()._parse(_SCOPUS_SINGLE)
    assert len(papers) == 1
    assert papers[0].title == "Single hit"
    assert papers[0].authors == ["Turing, A."]
    assert papers[0].year == 2021
    assert papers[0].citations == 7
    assert papers[0].venue is None
    assert papers[0].url == "https://doi.org/10.2/scopus"  # no prism:url either
    assert papers[0].raw_rank == 1
    assert ScopusBackend()._parse(_SCOPUS_ERROR) == []


def test_scopus_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = ScopusBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(scopus_api_key="scopus-key")) is True

    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        captured["headers"] = kwargs.get("headers")
        return _Resp(_SCOPUS)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = b.search(
        SearchQuery.parse("quantum", max_results=5),
        Settings(scopus_api_key="scopus-key"),
    )
    assert err is None
    assert papers and papers[0].source == "scopus"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.elsevier.com/content/search/scopus"
    assert captured["params"] == {"query": "quantum", "count": 5, "start": 0}
    assert captured["headers"]["X-ELS-APIKey"] == "scopus-key"
    assert captured["headers"]["Accept"] == "application/json"
