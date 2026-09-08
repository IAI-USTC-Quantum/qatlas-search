"""Duplicate merging + the merge → score → sort ranking pipeline.

The complaint that motivated this package: vector similarity matches concepts
badly for literature lookup. This module collapses the multi-backend fan-out
into one record per paper (``merge``), applies the lexical-first composite
score — whose components and weights live in ``qatlas_search.scoring`` — and
returns the list sorted by that score. ``rank_custom`` shares the same merge
but selects only the caller's compiled program, never the default formula.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

from qatlas_search.models import Paper, SearchQuery, normalize_title
from qatlas_search.scoring import ScoringWeights, score_papers
from qatlas_search.scorers import CompiledScorer, ScoredBatch, rank_candidates


def _paper_keys(p: Paper) -> list[str]:
    """All identity keys a paper carries (it may have several).

    A paper can hold *both* a DOI and an arXiv id; returning both lets two
    records that each expose only one of them still merge (very common: an
    arXiv-only preprint hit vs. an OpenAlex hit carrying the journal DOI for the
    same work). Title is only a fallback when no strong id is present.
    """
    keys: list[str] = []
    if p.doi:
        keys.append("doi:" + p.doi.lower().strip())
    if p.arxiv_id:
        keys.append("arxiv:" + p.arxiv_id.lower().strip())
    if not keys:
        keys.append("title:" + normalize_title(p.title))
    return keys


def merge(papers: list[Paper]) -> list[Paper]:
    """Collapse duplicate papers found by multiple backends.

    Records are grouped by a union-find over *any* shared strong id (DOI or
    arXiv), with normalized title as a weak fallback key. So a DOI-only record
    and an arXiv-only record for the same paper still merge as long as some
    third record (or one of them) bridges the two ids. The merged record keeps
    the richest field from any source (present abstract, max citation count,
    lowest raw_rank) and records every contributing source.
    """
    n = len(papers)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    key_to_idx: dict[str, int] = {}
    for i, p in enumerate(papers):
        for k in _paper_keys(p):
            if k in key_to_idx:
                union(key_to_idx[k], i)
            else:
                key_to_idx[k] = i

    groups: dict[int, list[Paper]] = defaultdict(list)
    order: list[int] = []
    for i in range(n):
        r = find(i)
        if r not in groups:
            order.append(r)
        groups[r].append(papers[i])

    merged: list[Paper] = []
    for r in order:
        members = groups[r]
        best = members[0].model_copy(deep=True)
        sources: list[str] = []
        for m in members:
            for s in m.source.split(","):
                s = s.strip()
                if s and s not in sources:
                    sources.append(s)
            if not best.abstract and m.abstract:
                best.abstract = m.abstract
            if not best.doi and m.doi:
                best.doi = m.doi
            if not best.arxiv_id and m.arxiv_id:
                best.arxiv_id = m.arxiv_id
            if not best.url and m.url:
                best.url = m.url
            if not best.venue and m.venue:
                best.venue = m.venue
            if not best.year and m.year:
                best.year = m.year
            if m.citations is not None and (best.citations is None or m.citations > best.citations):
                best.citations = m.citations
            if m.raw_rank is not None and (best.raw_rank is None or m.raw_rank < best.raw_rank):
                best.raw_rank = m.raw_rank
            if len(m.authors) > len(best.authors):
                best.authors = m.authors
        best.source = ",".join(sources)
        merged.append(best)
    return merged


def rank(
    query: SearchQuery, papers: list[Paper], weights: Optional[ScoringWeights] = None
) -> list[Paper]:
    """Merge duplicates, apply the composite score, return sorted desc.

    Scoring itself (lexical/citation/recency components, the weights, and the
    cross-source agreement bonus) lives in ``qatlas_search.scoring``; this
    function just wires the merged set through it and sorts. ``weights``
    defaults to :class:`ScoringWeights` — scoring is configured only in code
    (``qatlas_search.scoring``), never via the YAML config or the admin API.
    """
    merged = merge(papers)
    score_papers(query, merged, weights or ScoringWeights())
    merged.sort(key=lambda p: p.score, reverse=True)
    return merged


def rank_custom(
    query: SearchQuery,
    papers: list[Paper],
    scorer: CompiledScorer,
    *,
    as_of_year: int,
    explain: bool = False,
    explain_top: int = 100,
) -> ScoredBatch:
    """Merge first, then run only the custom scorer, with no default top-k cut.

    The runtime enforces its candidate limit on the actual merged set: backend
    budgets are only upper bounds and cannot prove that deduplicated hits exceed
    the cap. It produces either a complete ranking or a structured ScorerError.
    """
    return rank_candidates(
        query, merge(papers), scorer, as_of_year=as_of_year,
        explain=explain, explain_top=explain_top,
    )
