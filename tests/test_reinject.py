"""Round-2 reinject behaviour: the mixed-selection gate, allow-list respect,
query derivation/routing, and the (papers, error) consumers in engine.

All backends here are fakes — the reinject stage takes its round-2 targets
from the caller, so no registry or network is involved.
"""

from __future__ import annotations

from qatlas_search import engine, reinject
from qatlas_search.backends.base import CATEGORY_ACADEMIC, CATEGORY_WEB, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery


def _q(text: str = "surface code", n: int = 5) -> SearchQuery:
    return SearchQuery.parse(text, max_results=n)


def _desc(q: SearchQuery) -> str:
    """A stable one-line description of a (possibly identity-only) query."""
    if q.arxiv_id:
        return f"arxiv:{q.arxiv_id}"
    if q.doi:
        return f"doi:{q.doi}"
    return q.text


class FakeScholarly(Backend):
    """Records every received query; returns one paper per query."""

    category = CATEGORY_ACADEMIC

    def __init__(self, name: str):
        self.name = name
        self.queries: list[str] = []

    def search(self, query, settings):
        self.queries.append(_desc(query))
        return [Paper(title=f"found {_desc(query)}", source=self.name)], None


class FakeWeb(Backend):
    category = CATEGORY_WEB

    def __init__(self, hits):
        self.name = "fakeweb"
        self.hits = hits

    def search(self, query, settings):
        return list(self.hits), None


# --- engine: the mixed-selection gate --------------------------------------


def test_mixed_selection_drops_id_without_owner_and_uses_title() -> None:
    """arXiv link but no arXiv backend selected: the id query is dropped
    (allow-list respected) and the hit's title becomes an NL query instead."""
    sch = FakeScholarly("myscholar")
    web = FakeWeb(
        [Paper(title="Cool Physics Result", source="fakeweb", raw_rank=1,
               url="https://arxiv.org/abs/2301.03019")]
    )
    out = engine.run_direct(_q(), [sch, web], Settings())
    assert sch.queries == ["surface code", '"Cool Physics Result"']
    titles = [p.title for p in out.papers]
    assert "Cool Physics Result" not in titles  # web hit consumed, not ranked
    assert 'found "Cool Physics Result"' in titles  # P2 from the selection
    assert out.reinject_counts == {"myscholar": 1}
    assert out.per_backend_counts == {"myscholar": 1, "fakeweb": 1}  # round-1 only
    assert out.errors == {}


def test_mixed_selection_routes_id_to_selected_owner() -> None:
    """With arXiv selected, the arXiv link yields one exact id query to
    arXiv only (version stripped); the hit is consumed, so no title query."""
    arxiv = FakeScholarly("arxiv")
    other = FakeScholarly("other")
    web = FakeWeb(
        [Paper(title="Cool Physics Result", source="fakeweb", raw_rank=1,
               url="https://arxiv.org/abs/2301.03019v2")]
    )
    out = engine.run_direct(_q(), [arxiv, other, web], Settings())
    assert arxiv.queries == ["surface code", "arxiv:2301.03019"]
    assert other.queries == ["surface code"]  # round 1 only, never round 2
    assert out.reinject_counts == {"arxiv": 1}


def test_web_only_selection_ranks_web_hits() -> None:
    """A web-only selection never reinjects; its hits rank themselves
    (the classic pre-reinject behaviour)."""
    web = FakeWeb([Paper(title="Just a web page", source="fakeweb")])
    out = engine.run_direct(_q(), [web], Settings())
    assert [p.title for p in out.papers] == ["Just a web page"]
    assert out.reinject_counts == {}
    assert out.errors == {}


def test_disabled_flag_ranks_web_hits_again(monkeypatch) -> None:
    monkeypatch.setattr(engine, "REINJECT_ENABLED", False)
    sch = FakeScholarly("myscholar")
    web = FakeWeb([Paper(title="Just a web page", source="fakeweb")])
    out = engine.run_direct(_q(), [sch, web], Settings())
    assert sch.queries == ["surface code"]  # round 1 only — round 2 never ran
    assert any(p.title == "Just a web page" for p in out.papers)
    assert out.reinject_counts == {}


def test_reinject_failure_recorded_and_p1_serves() -> None:
    class FlakyScholarly(Backend):
        category = CATEGORY_ACADEMIC

        def __init__(self, name: str):
            self.name = name
            self.calls = 0

        def search(self, query, settings):
            self.calls += 1
            if self.calls == 1:  # round 1 succeeds
                return [Paper(title="P1 direct", source=self.name)], None
            return [], "HTTPError: 404 dead derived query"  # round 2 fails

    sch = FlakyScholarly("myscholar")
    web = FakeWeb(
        [Paper(title="Some Page Title", source="fakeweb", raw_rank=1, url=None)]
    )
    out = engine.run_direct(_q(), [sch, web], Settings())
    assert [p.title for p in out.papers] == ["P1 direct"]
    assert "reinject" in out.errors and "404" in out.errors["reinject"]


# --- reinject: routing and error aggregation -------------------------------


def test_doi_lookups_route_to_openalex_only() -> None:
    oa = FakeScholarly("openalex")
    ax = FakeScholarly("arxiv")
    papers, counts, err = reinject.expand(
        _q(),
        [Paper(title="Via doi link", source="t", raw_rank=1,
               url="https://doi.org/10.1038/s41586-019-1666-5")],
        [ax, oa],
        Settings(),
    )
    assert err is None
    assert oa.queries == ["doi:10.1038/s41586-019-1666-5"]
    assert ax.queries == []
    assert counts == {"openalex": 1}
    assert len(papers) == 1


def test_expand_aggregates_each_query_error() -> None:
    """A failure on one derived query is reported even when a later query
    on the same backend succeeds."""

    class FlakyOpenAlex(Backend):
        category = CATEGORY_ACADEMIC

        def __init__(self):
            self.name = "openalex"
            self.calls = 0

        def search(self, query, settings):
            self.calls += 1
            if self.calls == 1:
                return [], "HTTPError: 404 first miss"
            return [Paper(title="second try", source=self.name)], None

    web_hits = [
        Paper(title="First Paper Title", source="t", raw_rank=1, url=None),
        Paper(title="Second Paper Title", source="t", raw_rank=2, url=None),
    ]
    fo = FlakyOpenAlex()
    papers, counts, err = reinject.expand(_q(), web_hits, [fo], Settings())
    assert "404" in (err or "")
    assert [p.title for p in papers] == ["second try"]
    assert counts == {"openalex": 1}


def test_derive_filters_ids_by_owner_and_frees_slots() -> None:
    orig = _q("surface code threshold", 10)
    hits = [
        Paper(title="Paper one page", source="t", raw_rank=1,
              url="https://arxiv.org/abs/2301.03019"),
        Paper(title="Paper two page", source="t", raw_rank=2,
              url="https://doi.org/10.1038/s41586-019-1666-5"),
        Paper(title="Blog about physics", source="t", raw_rank=3, url=None),
    ]
    # No id-capable target selected: both ids are dropped without burning
    # slots and the titles take all three NL slots instead.
    qs = reinject.derive_queries(orig, hits, {"myscholar"})
    assert [_desc(q) for q in qs] == [
        '"Paper one page"', '"Paper two page"', '"Blog about physics"'
    ]
    assert not any(q.arxiv_id or q.doi for q in qs)  # identity dropped entirely
    # An id-capable target selected: the exact identity query wins and
    # consumes its hit (no title query for it).
    qs = reinject.derive_queries(orig, hits, {"arxiv"})
    assert _desc(qs[0]) == "arxiv:2301.03019"
    assert qs[0].identity_only
    assert '"Paper one page"' not in [_desc(q) for q in qs]


# --- engine: (papers, error) consumers under the tuple contract ------------


def test_run_multi_wires_backend_errors() -> None:
    class Boom(FakeScholarly):
        def search(self, query, settings):
            self.queries.append(query.text)
            return [], "ConnectionError: down"

    b = Boom("boomer")
    out = engine.run_multi(_q(), [b], Settings())
    assert out.results == {"boomer": []}
    assert out.errors == {"boomer": "ConnectionError: down"}


def test_contract_violation_raising_backend_isolated() -> None:
    class Raiser(Backend):
        name = "raiser"
        category = CATEGORY_ACADEMIC

        def search(self, query, settings):
            raise ValueError("kaboom")

    good = FakeScholarly("good")
    out = engine.run_direct(_q(), [Raiser(), good], Settings())
    assert "raiser" in out.errors and "kaboom" in out.errors["raiser"]
    assert out.per_backend_counts == {"raiser": 0, "good": 1}
    assert [p.title for p in out.papers] == ["found surface code"]


def test_contract_violation_bare_list_return_isolated() -> None:
    """A legacy bare-list return of length 2 must not unpack "successfully"
    into garbage — it fails loudly into errors instead."""

    class Legacy(Backend):
        name = "legacy"
        category = CATEGORY_ACADEMIC

        def search(self, query, settings):
            return [
                Paper(title="a", source="legacy"),
                Paper(title="b", source="legacy"),
            ]

    out = engine.run_direct(_q(), [Legacy()], Settings())
    assert "legacy" in out.errors and "contract violation" in out.errors["legacy"]
    assert out.papers == []
