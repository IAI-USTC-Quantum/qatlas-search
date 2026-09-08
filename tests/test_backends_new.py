"""Offline tests for the new backends (Europe PMC / PubMed / Tavily) plus
the per-request api_keys selection semantics.

Same conventions as test_backends_parse.py: ``_parse`` is pure (payload ->
list[Paper]) so canned fixtures suffice; request shapes are captured by
monkeypatching ``qatlas_search.backends.base.requests.request``.
"""

from __future__ import annotations

from qatlas_search.backends import select_backends
from qatlas_search.backends.base import Backend
from qatlas_search.backends.europepmc import EuropePmcBackend
from qatlas_search.backends.pubmed import PubmedBackend
from qatlas_search.backends.tavily import TavilyBackend
from qatlas_search.config import Settings
from qatlas_search.engine import run_multi
from qatlas_search.models import SearchQuery

# --- Europe PMC ---------------------------------------------------------------

_EUROPEPMC = {
    "resultList": {
        "result": [
            {
                "id": "12345678",
                "source": "MED",
                "title": "A biomedical study",
                "authorString": "Grace Hopper, Alan Turing",
                "journalTitle": "Nature Medicine",
                "pubYear": "2021",
                "doi": "10.1/eupmc",
                "citedByCount": 33,
                "abstractText": "We study cells.",
            }
        ]
    }
}


def test_europepmc_parse() -> None:
    p = EuropePmcBackend()._parse(_EUROPEPMC)[0]
    assert p.title == "A biomedical study"
    assert p.authors == ["Grace Hopper", "Alan Turing"]
    assert p.venue == "Nature Medicine"
    assert p.year == 2021
    assert p.citations == 33
    assert p.doi == "10.1/eupmc"
    assert p.url == "https://europepmc.org/article/MED/12345678"
    assert p.source == "europepmc"
    assert p.raw_rank == 1


# --- PubMed (esearch -> efetch) ------------------------------------------------

_ESEARCH = {"esearchresult": {"idlist": ["2", "1"]}}

_EFETCH = """<?xml version="1.0"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation PMID="1">
      <Article>
        <Journal><Title>Cell</Title><PubDate><Year>2019</Year></PubDate></Journal>
        <ArticleTitle>First paper</ArticleTitle>
        <Abstract>
          <AbstractText Label="BACKGROUND">Background text.</AbstractText>
          <AbstractText>Plain text.</AbstractText>
        </Abstract>
        <AuthorList>
          <Author><LastName>Lovelace</LastName><ForeName>Ada</ForeName></Author>
        </AuthorList>
      </Article>
      <ArticleIdList><ArticleId IdType="pubmed">1</ArticleId><ArticleId IdType="doi">10.1/one</ArticleId></ArticleIdList>
    </MedlineCitation>
  </PubmedArticle>
  <PubmedArticle>
    <MedlineCitation PMID="2">
      <Article>
        <Journal><Title>Neuron</Title><PubDate><Year>2022</Year></PubDate></Journal>
        <ArticleTitle>Second paper</ArticleTitle>
        <AuthorList/>
      </Article>
      <ArticleIdList><ArticleId IdType="pubmed">2</ArticleId></ArticleIdList>
    </MedlineCitation>
  </PubmedArticle>
</PubmedArticleSet>"""


def test_pubmed_parse_and_relevance_order(monkeypatch) -> None:
    calls: list[tuple[str, str, dict]] = []

    class _Resp:
        status_code = 200

        def __init__(self, payload, text=None):
            self._payload, self._text = payload, text

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return self._payload

        @property
        def text(self):
            return self._text

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("params") or {}))
        if "esearch" in url:
            return _Resp(_ESEARCH)
        return _Resp(None, text=_EFETCH)

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = PubmedBackend().search(SearchQuery.parse("neurons", max_results=2), Settings())
    assert err is None
    # efetch answers in id order (1, 2); esearch's relevance order is 2, 1.
    assert [p.title for p in papers] == ["Second paper", "First paper"]
    first, second = papers[1], papers[0]
    assert first.title == "First paper"
    assert first.authors == ["Ada Lovelace"]
    assert first.venue == "Cell"
    assert first.year == 2019
    assert first.doi == "10.1/one"
    assert first.url == "https://pubmed.ncbi.nlm.nih.gov/1/"
    assert first.abstract == "BACKGROUND: Background text. Plain text."
    assert second.year == 2022 and second.doi is None
    # esearch carried the budget + sort; efetch carried the joined id list.
    assert calls[0][2]["retmax"] == 2
    assert calls[0][2]["sort"] == "relevance"
    assert calls[1][2]["id"] == "2,1"


def test_pubmed_key_raises_request_shape(monkeypatch) -> None:
    captured: dict = {}

    class _Resp:
        # status_code is required: request_with_retry inspects it on every
        # non-final attempt even when the response is otherwise a stub.
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"esearchresult": {"idlist": []}}

    def fake_request(method, url, **kwargs):
        captured.update(kwargs.get("params") or {})
        return _Resp()

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = PubmedBackend().search(
        SearchQuery.parse("q"),
        Settings(pubmed_api_key="ncbi-key", crossref_email="a@b.c"),
    )
    assert err is None
    assert papers == []
    assert captured["api_key"] == "ncbi-key"
    assert captured["tool"] == "qatlas-search"
    assert captured["email"] == "a@b.c"


# --- Tavily ---------------------------------------------------------------------

_TAVILY = {
    "results": [
        {
            "title": "Quantum computing explained",
            "url": "https://example.com/qc",
            "content": "An intro to quantum computing.",
            "score": 0.97,
        }
    ]
}


def test_tavily_parse() -> None:
    p = TavilyBackend()._parse(_TAVILY)[0]
    assert p.title == "Quantum computing explained"
    assert p.url == "https://example.com/qc"
    assert p.abstract == "An intro to quantum computing."
    assert p.raw_score == 0.97
    assert p.source == "tavily"


def test_tavily_unavailable_without_key_and_request_shape(monkeypatch) -> None:
    b = TavilyBackend()
    assert b.available(Settings()) is False
    assert b.available(Settings(tavily_api_key="tvly-x")) is True

    captured: dict = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return _TAVILY

    def fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = kwargs.get("headers")
        captured["json"] = kwargs.get("json")
        return _Resp()

    from qatlas_search.backends import base

    monkeypatch.setattr(base.requests, "request", fake_request)
    papers, err = b.search(SearchQuery.parse("quantum"), Settings(tavily_api_key="tvly-x"))
    assert err is None
    assert papers and papers[0].source == "tavily"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["headers"]["Authorization"] == "Bearer tvly-x"
    assert captured["json"]["query"] == "quantum"


# --- per-request api_keys --------------------------------------------------------


def test_select_backends_with_request_keys() -> None:
    s = Settings()
    # Key-requiring backend: dropped without a key, selectable with one.
    assert select_backends(["tavily", "arxiv"], s) == [select_backends(["arxiv"], s)[0]]
    picked = select_backends(["tavily", "arxiv"], s, api_keys={"tavily": "k"})
    assert [b.name for b in picked] == ["tavily", "arxiv"]
    # Empty/whitespace keys don't unlock anything.
    assert select_backends(["tavily"], s, api_keys={"tavily": "  "}) == []


def test_run_multi_applies_request_keys(monkeypatch) -> None:
    """A keyed backend unlocked by api_keys sees the key via its Settings
    copy; the server-level Settings object stays untouched."""
    from qatlas_search.backends import base

    seen: dict = {}

    class KeyedFake(Backend):
        name = "keyfake"
        requires_key = True
        key_setting = "tavily_api_key"

        def search(self, query, settings):
            seen["key"] = settings.tavily_api_key
            return [], None

    def boom(method, url, **kwargs):
        raise AssertionError("must not be called")

    monkeypatch.setattr(base.requests, "request", boom)
    s = Settings()
    run_multi(SearchQuery.parse("q"), [KeyedFake()], s, {"keyfake": "req-key"})
    assert seen["key"] == "req-key"
    assert s.tavily_api_key is None  # server settings not mutated
