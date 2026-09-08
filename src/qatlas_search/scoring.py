"""Default/auto composite scoring and shared lexical primitives.

The default formula, its weights (:class:`ScoringWeights`) and components live
here. ``ranking.rank`` uses this implementation; ``ranking.rank_custom`` instead
uses a caller-supplied program from ``qatlas_search.scorers``. A request selects
exactly one strategy after merge. Backends and response serializers do not
compute the final ranking.

    score = (w_lex * lexical(query, title+abstract)
          + w_cite * citation(log-saturated citation rate per year)
          + w_rec * recency(exponential decay, 5-year half-life)
          + agreement)   (small log bonus when N>1 backends find the paper)
          / D            (calibration divisor → emitted score in ~[0, 1])

Every component is ABSOLUTE — a function of the query and the paper alone
(plus the wall-clock year, injectable via ``now`` for deterministic tests).
For fixed query, weights, merged paper record and year, the same paper scores
identically regardless of other returned papers; changing those inputs can
change its score.
(Earlier versions min-max normalized citations/recency *within the result
set*, which made each score relative to whatever the search returned.)

The weights are defined here as :class:`ScoringWeights` — and here only:
scoring is configured **in code**, deliberately NOT exposed through the
service YAML config or the ``/v1/admin/*`` manifest, so the score a paper
gets is fully determined by this file (plus the query and the paper record).
Defaults weight exact term/phrase overlap above citations above recency
(the academic prior: vector similarity matches concepts badly for literature
lookup, so scoring is deliberately *lexical-first*).

Lexical term weights come from a fixed reference-corpus frequency table
(``_TERM_DF``): with the empty default every token weighs the same, which is
bit-identical to uniform weighting, and a token missing from a populated
table is never boosted (miss → maximally common). The table is a pure
upgrade — populate it from a real corpus snapshot when available.

Citation uses the annual rate (total citations / age in years, age floored
at 1) rather than the raw total, so papers of different vintages compete on
equal footing; log1p saturation bounds the heavy tail. Unreported citations
(``None``, e.g. arXiv) or an unknown year score a neutral 0.5 — absence of
a signal is never punished as a low one (same stance for recency's unknown
year). The agreement term is the only component that reflects the search
execution itself (how many backends corroborated the paper); it is kept
because cross-source corroboration is a relevance signal about *this* paper,
independent of the other papers in the result set.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field

from qatlas_search.models import Paper, SearchQuery, _WORD_RE


class ScoringWeights(BaseModel):
    """Composite-score weights — the academic prior: lexical first, citations
    next, recency last. Code-level configuration only: callers may pass an
    instance to score_papers()/rank(); there is no YAML/admin surface.

    Weights are constrained non-negative so the calibration denominator
    (see ``_calibration_denominator``) is strictly positive for ANY instance
    a caller constructs — a hand-built all-cancelling weight set cannot
    zero it out."""

    weight_lexical: float = Field(default=1.0, ge=0.0)
    weight_citation: float = Field(default=0.6, ge=0.0)
    weight_recency: float = Field(default=0.2, ge=0.0)


# Cross-source agreement bonus for a paper found by every registered backend.
_AGREEMENT_MAX = 0.15 * math.log1p(5)  #5待改为22，会随backend增多而增大，怕越界，目前先不改


def _calibration_denominator(weights: ScoringWeights) -> float:
    """The maximum attainable composite for a single-phrase query.

    Dividing the composite (and every score_detail line) by this puts the
    emitted score in ~[0, 1] so it is comparable with qatlasd's locally
    bounded providers, without changing the within-result ordering (a
    positive constant is order-preserving). Queries quoting 2+ phrases can
    still exceed 1.0 slightly — capping the per-phrase boost is a separate,
    not-yet-approved change.
    """
    return (
        weights.weight_lexical * 1.5  # token-hit base ≤ 1.0 + one phrase boost 0.5
        + weights.weight_citation
        + weights.weight_recency
        + _AGREEMENT_MAX
    )


# --- reference-corpus term-frequency table (empty = uniform weights) ------
# term -> number of reference-corpus documents containing it. Deliberately a
# code constant (like the weights): the empty table is bit-identical to
# uniform term weighting, a miss is never boosted, and populating it from a
# real corpus snapshot is a pure, incremental upgrade.
_TERM_DF: dict[str, int] = {}
_CORPUS_N: int = 0  # reference-corpus size


def _idf(token: str) -> float:
    """BM25-style idf against the fixed reference corpus.

    A token missing from the table counts as maximally common (df = N), so
    unknown tokens are never boosted — a half-empty table cannot mistake a
    common word for a rare one. With an empty table every idf is exactly
    1.0, i.e. uniform weighting.
    """
    df = _TERM_DF.get(token, _CORPUS_N)
    return math.log((_CORPUS_N + 1) / (df + 1)) + 1.0


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _lexical_parts(
    query: SearchQuery, paper: Paper, idf: Optional[dict[str, float]] = None
) -> tuple[float, float]:
    """``(base, phrase_boost)`` — the two halves of :func:`lexical_score`.

    Split out so the score breakdown can attribute them separately.
    ``base`` is the idf-weighted query-token hit rate (title hit full
    weight, abstract-only half); with an empty frequency table the weights
    are uniform and this equals the plain hit rate. ``phrase_boost`` is the
    verbatim required-phrase bonus.
    """
    q_tokens = query.tokens()
    if not q_tokens:
        return 0.0, 0.0
    if idf is None:
        idf = {t: _idf(t) for t in set(q_tokens)}

    title = paper.title.lower()
    abstract = (paper.abstract or "").lower()
    title_tokens = set(_tokens(title))
    abstract_tokens = set(_tokens(abstract))

    hit_weight = 0.0
    total_weight = 0.0
    for tok in q_tokens:
        w = idf.get(tok, 1.0)
        total_weight += w
        if tok in title_tokens:
            hit_weight += w  # title match: full weight
        elif tok in abstract_tokens:
            hit_weight += w * 0.5  # abstract-only match: half weight
    base = hit_weight / total_weight

    # Verbatim phrase boosts (the reason quoted queries exist).
    phrase_boost = 0.0
    for phrase in query.required_phrases:
        p = phrase.lower().strip()
        if not p:
            continue
        if p in title:
            phrase_boost += 0.5
        elif p in abstract:
            phrase_boost += 0.25

    return base, phrase_boost


def lexical_score(query: SearchQuery, paper: Paper) -> float:
    """Idf-weighted fraction of query tokens present, with exact-title and
    phrase boosts.

    Returns a value in [0, ~1.5]. Title hits count double (a term in the title
    is a far stronger relevance signal than one buried in the abstract), and
    each verbatim required-phrase match adds a flat boost. Depends only on
    (query, paper) — never on the rest of the result set.
    """
    base, phrase_boost = _lexical_parts(query, paper)
    return base + phrase_boost


# Citation-rate saturation: citations-per-year that maps to a full 1.0
# component (log1p knee). A code constant, like the weights. 300 rather than
# 100: top papers in this field routinely exceed 100 cites/year, and a lower
# knee saturated the component for the whole first page of results.
_CITATION_RATE_FULL = 300.0

# Recency half-life in years: a paper loses half its recency credit every
# this many years. A code constant, like the weights.
_RECENCY_HALF_LIFE = 5.0


def _citation_score(p: Paper, now: int) -> float:
    """Absolute citation signal: log-saturated annual citation rate.

    ``rate = citations / max(now - year, 1)`` — dividing by age puts papers
    of different vintages on equal footing (a 2-year-old paper with 50
    citations outrates a 20-year-old one with 500); ``log1p`` saturation
    then bounds the heavy tail into [0, 1] with the knee at
    ``_CITATION_RATE_FULL`` cites/year. Unreported citations (``None`` — or
    negative, which some sources emit as an unknown-sentinel and which would
    otherwise poison log1p and sink the whole search) or an unknown year
    return the neutral 0.5 — missing evidence is not a low
    score. Independent of whatever else the search returned.
    """
    if p.citations is None or p.citations < 0 or not p.year:
        return 0.5
    rate = p.citations / max(now - p.year, 1)
    return min(math.log1p(rate) / math.log1p(_CITATION_RATE_FULL), 1.0)


def _recency_score(p: Paper, now: int) -> float:
    """Absolute recency: exponential decay with a 5-year half-life.

    This year's paper scores 1.0, a 5-year-old one 0.5, a 10-year-old 0.25.
    An unknown year returns the neutral 0.5 (a missing date is not evidence
    of being old — catalog hits, which never carry a year, are no longer
    systematically punished). Independent of the result set.
    """
    if not p.year:
        return 0.5
    age = max(now - p.year, 0)
    return 0.5 ** (age / _RECENCY_HALF_LIFE)


def _current_year() -> int:
    return date.today().year


def score_papers(
    query: SearchQuery,
    papers: list[Paper],
    weights: ScoringWeights,
    *,
    now: Optional[int] = None,
) -> None:
    """Fill ``paper.score`` and ``paper.score_detail`` on every paper, in place.

    ``score_detail`` is the explainability bill for ``score``: the five
    weighted contributions (lexical, phrase, citation, recency, agreement),
    each already divided by the calibration denominator so both the score
    and its bill live in ~[0, 1] (see ``_calibration_denominator``). The
    composite is computed AS the sum of the bill's lines, so the two can
    never disagree. Every component is absolute (query × paper × calendar
    year), so the same paper scores identically regardless of which other
    papers the search returned. ``now`` (the year) is injectable so tests
    can pin it; production callers omit it and get the system clock.

    Called by ``ranking.rank`` on the merged result set; the caller sorts.
    """
    if now is None:
        now = _current_year()
    token_idf = {t: _idf(t) for t in set(query.tokens())}
    denom = _calibration_denominator(weights)
    for p in papers:
        base, phrase = _lexical_parts(query, p, token_idf)
        n_sources = len([s for s in p.source.split(",") if s.strip()])
        agreement = math.log1p(max(n_sources - 1, 0)) * 0.15
        detail = {
            "lexical": weights.weight_lexical * base / denom,
            "phrase": weights.weight_lexical * phrase / denom,
            "citation": weights.weight_citation * _citation_score(p, now) / denom,
            "recency": weights.weight_recency * _recency_score(p, now) / denom,
            "agreement": agreement / denom,
        }
        p.score = sum(detail.values())
        p.score_detail = detail
