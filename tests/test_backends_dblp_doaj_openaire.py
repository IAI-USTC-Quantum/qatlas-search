"""Offline tests for the DBLP / DOAJ / OpenAIRE backends.

Same conventions as test_backends_new.py: ``_parse`` is pure (payload ->
list[Paper]) so canned fixtures cover the list / bare-dict / missing shapes
each API uses for 0/1/many hits; request shapes are captured by
monkeypatching ``qatlas_search.backends.base.requests.request``.
"""

from __future__ import annotations

from qatlas_search.backends.dblp import DblpBackend
from qatlas_search.backends.doaj import DoajBackend
from qatlas_search.backends.openaire import OpenAireBackend, _text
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


# --- DBLP ------------------------------------------------------------------------


_DBLP_MULTI = {
    "result": {
        "hits": {
            "@total": "2",
            "hit": [
                {
                    "@id": "h1",
                    "@score": "1.5",
                    "info": {
                        "title": "Quantum error correction",
                        "authors": {"author": ["Ada Lovelace", {"text": "Grace Hopper"}]},
                        "venue": ["QIP", "LNCS"],
                        "year": "2019",
                        "doi": "10.1/dblp-one",
                        "ee": ["https://doi.org/10.1/dblp-one", "https://alt.example"],
                        "url": "https://dblp.org/rec/conf/qip/one",
                    },
                },
                {
                    "@id": "h2",
                    "info": {
                        "title": "Single-author note",
                        "authors": {"author": "Alan Turing"},
                        "venue": "CoRR",
                        "year": "not-a-year",
                        "url": "https://dblp.org/rec/journals/corr/two",
                    },
                },
            ],
        }
    }
}


def test_dblp_parse() -> None:
    papers = DblpBackend()._parse(_DBLP_MULTI)
    assert len(papers) == 2
    first, second = papers
    assert first.title == "Quantum error correction"
    assert first.authors == ["Ada Lovelace", "Grace Hopper"]
    assert first.venue == "QIP"
    assert first.year == 2019
    assert first.doi == "10.1/dblp-one"
    assert first.url == "https://doi.org/10.1/dblp-one"  # first "ee" beats the record page
    assert first.abstract is None
    assert first.citations is None
    assert first.source == "dblp"
    assert first.raw_rank == 1
    assert second.authors == ["Alan Turing"]
    assert second.venue == "CoRR"
    assert second.year is None  # unparseable year -> not reported
    assert second.url == "https://dblp.org/rec/journals/corr/two"  # no "ee" -> record page
    assert second.doi is None
    assert second.raw_rank == 2


def test_dblp_single_hit_dict_and_empty() -> None:
    single = {
        "result": {
            "hits": {
                "@total": "1",
                "hit": {
                    "@id": "h1",
                    "info": {
                        "title": "Only hit",
                        "authors": {"author": "Only Author"},
                        "year": "2020",
                    },
                },
            }
        }
    }
    papers = DblpBackend()._parse(single)
    assert len(papers) == 1
    assert papers[0].title == "Only hit"
    assert papers[0].authors == ["Only Author"]
    # zero hits: "hits" carries only "@total" and no "hit" key at all
    assert DblpBackend()._parse({"result": {"hits": {"@total": "0"}}}) == []
    assert DblpBackend()._parse({}) == []


def test_dblp_request_shape(monkeypatch) -> None:
    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        return _Resp(_DBLP_MULTI)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = DblpBackend().search(SearchQuery.parse("quantum", max_results=7), Settings())
    assert err is None
    assert papers and papers[0].source == "dblp"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://dblp.org/search/publ/api"
    assert captured["params"] == {"q": "quantum", "format": "json", "h": 7, "f": 0}


# --- DOAJ ------------------------------------------------------------------------


_DOAJ = {
    "total": 3,
    "results": [
        {
            "id": "one",
            "bibjson": {
                "title": "An open access article",
                "author": [{"name": "Marie Curie"}, {"name": "Niels Bohr"}],
                "year": "2021",
                "journal": {"title": "Open Physics"},
                "identifier": [
                    {"type": "pissn", "id": "1234-5678"},
                    {"type": "doi", "id": "10.2/doaj-one"},
                ],
                "link": [
                    {"type": "homepage", "url": "https://journal.example/"},
                    {"type": "fulltext", "url": "https://journal.example/pdf/one"},
                ],
                "abstract": "A very long abstract kept as-is.",
            },
        },
        {
            "id": "two",
            "bibjson": {
                "title": "No links article",
                "year": None,
                "journal": {},
                "identifier": [{"type": "doi", "id": "10.2/doaj-two"}],
            },
        },
        {
            "id": "three",
            "bibjson": {
                "title": "Publisher page only",
                "year": "2022",
                "journal": {"title": "Mathematics"},
                "identifier": [{"type": "eissn", "id": "1111-2222"}],
                "link": [{"type": "homepage", "url": "https://math.example/article/3"}],
            },
        },
    ],
}


def test_doaj_parse() -> None:
    papers = DoajBackend()._parse(_DOAJ)
    assert len(papers) == 3
    first, second, third = papers
    assert first.title == "An open access article"
    assert first.authors == ["Marie Curie", "Niels Bohr"]
    assert first.year == 2021
    assert first.venue == "Open Physics"
    assert first.doi == "10.2/doaj-one"  # first identifier with type == "doi"
    assert first.url == "https://journal.example/pdf/one"  # first fulltext link
    assert first.abstract == "A very long abstract kept as-is."
    assert first.citations is None
    assert first.source == "doaj"
    assert first.raw_rank == 1
    assert second.authors == []
    assert second.year is None
    assert second.venue is None
    assert second.abstract is None
    assert second.url == "https://doi.org/10.2/doaj-two"  # no links -> DOI fallback
    assert third.url == "https://math.example/article/3"  # no fulltext -> first any link
    assert third.doi is None
    assert third.raw_rank == 3


def test_doaj_empty_payload() -> None:
    b = DoajBackend()
    assert b._parse({"results": [], "total": 0}) == []
    assert b._parse({}) == []


def test_doaj_request_shape_percent_encodes_path(monkeypatch) -> None:
    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        return _Resp(_DOAJ)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = DoajBackend().search(
        SearchQuery.parse("quantum & error correction", max_results=5), Settings()
    )
    assert err is None
    assert papers and papers[0].source == "doaj"
    assert captured["method"] == "GET"
    # the whole query term rides in the path, percent-encoded with nothing safe
    assert (
        captured["url"] == "https://doaj.org/api/v2/search/articles/"
        "quantum%20%26%20error%20correction"
    )
    assert captured["params"] == {"pageSize": 5, "page": 1}


# --- OpenAIRE ---------------------------------------------------------------------


_OPENAIRE_RESULT = {
    "header": {"dri:objIdentifier": "oai:dnet:pubs::01"},
    "metadata": {
        "oaf:entity": {
            "oaf:result": {
                "title": [
                    {"$": "", "@classname": "main title"},  # empty main title must be skipped
                    {"$": "Main title", "@classname": "main title"},
                    {"$": "Alternative title", "@classname": "alternative title"},
                ],
                "creator": [
                    {"@order": "2", "$": "David Hilbert"},
                    {"@order": "1", "$": "Emmy Noether"},
                ],
                "dateofacceptance": {"$": "2020-05-12"},
                "publisher": {"$": "Springer"},
                "pid": [
                    {"@classid": "pmid", "$": "12345678"},
                    {"@classid": "doi", "$": "10.3/openaire-one"},
                ],
                "description": [{"$": "First description."}, {"$": "Second description."}],
                "bestaccessright": {"@classname": "OPEN"},
            }
        }
    },
}

_OPENAIRE_BARE = {
    "metadata": {
        "oaf:entity": {
            "oaf:result": {
                "title": {"$": "Bare dict fields", "@classname": "main title"},
                "creator": {"@order": "1", "$": "Solo Author"},
                "pid": {"@classid": "doi", "$": "10.3/openaire-two"},
            }
        }
    }
}


def test_openaire_text_helper() -> None:
    assert _text("plain") == "plain"
    assert _text({"$": "dollar"}) == "dollar"
    assert _text({"content": "content"}) == "content"
    assert _text({"$": "", "content": "fallback"}) == "fallback"
    assert _text({"@classid": "doi"}) is None
    assert _text([{"$": "list"}]) is None
    assert _text(None) is None
    assert _text("") is None


def test_openaire_parse() -> None:
    papers = OpenAireBackend()._parse(
        {"response": {"results": {"result": [_OPENAIRE_RESULT, _OPENAIRE_BARE]}}}
    )
    assert len(papers) == 2
    first, second = papers
    assert first.title == "Main title"
    assert first.authors == ["David Hilbert", "Emmy Noether"]
    assert first.year == 2020
    assert first.doi == "10.3/openaire-one"  # first pid with @classid == "doi"
    assert first.url == "https://doi.org/10.3/openaire-one"
    assert first.abstract == "First description."
    assert first.venue is None  # publisher deliberately not mapped
    assert first.citations is None
    assert first.source == "openaire"
    assert first.raw_rank == 1
    # repeated elements collapsed to bare dicts still parse
    assert second.title == "Bare dict fields"
    assert second.authors == ["Solo Author"]
    assert second.doi == "10.3/openaire-two"
    assert second.year is None
    assert second.abstract is None
    assert second.raw_rank == 2


def test_openaire_single_hit_dict_and_zero_hits() -> None:
    single = {"response": {"results": {"result": _OPENAIRE_BARE}}}
    papers = OpenAireBackend()._parse(single)
    assert len(papers) == 1
    assert papers[0].title == "Bare dict fields"
    # zero hits: "results" is missing entirely
    assert OpenAireBackend()._parse({"response": {}}) == []
    assert OpenAireBackend()._parse({}) == []


def test_openaire_request_shape(monkeypatch) -> None:
    captured: dict = {}

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        return _Resp({"response": {"results": {"result": [_OPENAIRE_RESULT]}}})

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = OpenAireBackend().search(SearchQuery.parse("qubits", max_results=4), Settings())
    assert err is None
    assert papers and papers[0].source == "openaire"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.openaire.eu/search/publications"
    assert captured["params"] == {"keywords": "qubits", "size": 4, "page": 1, "format": "json"}
