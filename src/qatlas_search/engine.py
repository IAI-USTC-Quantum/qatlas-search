"""Direct-mode engine: run selected backends concurrently, then rank.

Two result modes share the same fan-out:

- ``run_direct`` — the deterministic *fused* path (the default). Results
  are merged and scored by ``ranking.rank`` — lexical-first,
  citation-aware. When the selection MIXES web and scholarly engines and
  ``reinject.REINJECT_ENABLED`` is on, web hits feed the round-2 reinject
  stage (reinject.py): derived queries go to exactly round 1's scholarly
  backends, and the papers they discover join the round-1 pool before
  merge/score — always scored against the user's original query. Any other
  selection (web-only, scholarly-only) or the flag off keeps the classic
  behaviour: web hits rank themselves. When ``weights_provider`` is given (the
  ``ranking: "auto"`` intent path) it is submitted into the SAME pool
  alongside the backends, so the LLM intent call runs concurrently with
  the fan-out instead of adding serial latency; the extracted
  :class:`~qatlas_search.scoring.ScoringWeights` are handed to ``rank``
  and recorded on the outcome (``weights`` field), so the response can
  report which θ actually scored the hits. A compiled ``scorer`` instead
  selects ``ranking.rank_custom`` on the full merged pool, without an intent
  call or default-score pass; program failures propagate explicitly.
- ``run_multi`` — the per-backend *raw* path. No merge, no scoring: each
  backend's hits come back in the source's own order under the backend's
  name, so the caller can render one result list per platform.

Backends run in a thread pool because each is a blocking ``requests``
call; a per-backend failure is isolated by the backend contract
(returns ``([], reason)`` — the error rides the return value, never
instance state, so attribution stays correct under concurrent requests),
and a single 429 or timeout never sinks the batch.

Per-request API keys (``api_keys``) override the server-level key of
exactly one backend: the engine hands every backend its own Settings copy
with that backend's ``key_setting`` field replaced, so user-supplied keys
never leak into sibling backends.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from dataclasses import dataclass, field
from datetime import date
import logging
from time import perf_counter
from typing import Mapping, Optional

from qatlas_search.backends.base import CATEGORY_WEB, Backend
from qatlas_search.budget import Deadline, run_calls
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.ranking import rank, rank_custom
from qatlas_search.scorers import CompiledScorer, ranking_metadata
from qatlas_search.reinject import REINJECT_ENABLED, expand as _expand
from qatlas_search.scoring import ScoringWeights

_LOG = logging.getLogger(__name__)

#: Produces ``(weights | None, reason | None)``; never raises (see intent.py).
WeightsProvider = Callable[[], tuple[Optional[ScoringWeights], Optional[str]]]


@dataclass
class SearchOutcome:
    papers: list[Paper]
    per_backend_counts: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    #: Weights that actually scored the papers (None = code defaults).
    weights: Optional[ScoringWeights] = None
    #: Observational only: per-backend hit counts from the round-2 reinject
    #: stage. Never consulted by merge/rank; ``per_backend_counts`` above
    #: keeps its round-1-only meaning.
    reinject_counts: dict[str, int] = field(default_factory=dict)
    #: Present only for a caller-supplied compiled scoring program.
    scorer_ranking: Optional[dict] = None
    #: Corresponds to the first explain_top ranked papers, never raw backend hits.
    score_explanations: Optional[list[dict]] = None


@dataclass
class MultiOutcome:
    """Per-backend raw results (multi mode): no merge, no ranking."""

    results: dict[str, list[Paper]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def _settings_for(
    b: Backend, settings: Settings, api_keys: Optional[Mapping[str, str]]
) -> Settings:
    """Settings view for one backend call: a request-supplied key overrides
    the server-level value of exactly this backend's key field."""
    if not api_keys or not b.key_setting:
        return settings
    key = (api_keys.get(b.name) or "").strip()
    if not key:
        return settings
    return settings.model_copy(update={b.key_setting: key})


def _fan_out(
    query: SearchQuery,
    backends: list[Backend],
    settings: Settings,
    api_keys: Optional[Mapping[str, str]],
    weights_provider: Optional[WeightsProvider],
    deadline: Deadline,
) -> tuple[
    dict[str, list[Paper]], dict[str, str], Optional[ScoringWeights], Optional[str]
]:
    """Run the backends (plus the optional intent provider) concurrently.

    Returns (name -> hits, name -> error, weights, intent_reason); every
    selected backend is present in the mapping (possibly empty). A backend's
    failure arrives as its error string in the same return value as its
    papers, so attribution is correct by construction even when concurrent
    requests share the registry's backend singletons.

    An identity-only query (empty text + arXiv id / DOI) fans out to the
    backends that declare ``supports_identity`` only; the rest are skipped
    without a call — an empty search string would be a guaranteed per-backend
    400, which is "can't help" rather than "failed", so they stay [] with no
    error recorded.
    """
    run = backends
    if query.identity_only:
        run = [b for b in backends if b.supports_identity]
    found: dict[str, list[Paper]] = {b.name: [] for b in backends}
    errors: dict[str, str] = {}
    weights: Optional[ScoringWeights] = None
    intent_reason: Optional[str] = None

    calls = {
        b.name: partial(b.search, query, _settings_for(b, settings, api_keys))
        for b in run
    }
    # Backend registry names cannot contain this internal task name.
    intent_task = "__intent__"
    if weights_provider:
        calls[intent_task] = weights_provider
    started = perf_counter()
    completed, failures = run_calls(
        calls, Deadline.after(settings.request_timeout, parent=deadline)
    )
    intent_reason = failures.pop(intent_task, None)
    errors.update(failures)
    for name, result in completed.items():
        try:
            if not (isinstance(result, tuple) and len(result) == 2):
                raise ValueError(
                    "contract violation: search() returned "
                    f"{type(result).__name__}, expected (papers, error)"
                )
            if name == intent_task:
                weights, intent_reason = result
            else:
                papers, err = result
                found[name] = papers
                if err:
                    errors[name] = err
        except Exception as exc:  # noqa: BLE001 - contract-violation guard
            reason = f"{type(exc).__name__}: {exc}"
            if name == intent_task:
                intent_reason = reason
            else:
                errors[name] = reason
    _LOG.info("search_stage stage=fanout elapsed_ms=%.1f failed_tasks=%d",
              (perf_counter() - started) * 1000, len(errors) + bool(intent_reason))
    return found, errors, weights, intent_reason


def run_direct(
    query: SearchQuery,
    backends: list[Backend],
    settings: Settings,
    api_keys: Optional[Mapping[str, str]] = None,
    weights_provider: Optional[WeightsProvider] = None,
    *,
    scorer: Optional[CompiledScorer] = None,
    explain: bool = False,
    explain_top: int = 100,
    as_of_year: Optional[int] = None,
    deadline: Optional[Deadline] = None,
) -> SearchOutcome:
    deadline = deadline or Deadline.after(settings.search_timeout)
    # Freeze custom-scoring context before any network calls, not after fan-out.
    if scorer is not None and weights_provider is not None:
        raise ValueError("scorer and weights_provider are mutually exclusive")
    if scorer is not None and as_of_year is None:
        as_of_year = date.today().year
    retrieval_started = perf_counter() if scorer is not None else 0.0
    per_backend, errors, weights, intent_reason = _fan_out(
        query, backends, settings, api_keys, weights_provider, deadline
    )
    raw: list[Paper] = []
    counts: dict[str, int] = {}
    web_hits: list[Paper] = []
    academic: list[Backend] = []
    for b in backends:
        found = per_backend.get(b.name, [])
        counts[b.name] = len(found)
        if b.category == CATEGORY_WEB:
            web_hits += found
        else:
            academic.append(b)
            raw += found

    reinject_counts: dict[str, int] = {}
    if REINJECT_ENABLED and web_hits and academic:
        # Mixed selection: web hits become round-2 material and the derived
        # queries go to exactly round 1's scholarly backends. Any other
        # selection (web-only, scholarly-only) or the flag off keeps the
        # classic behaviour — web hits simply join the fused ranking.
        discovered, reinject_counts, reinject_err = _expand(
            query, web_hits, academic, settings, api_keys, deadline=deadline
        )
        raw += discovered
        if reinject_err:
            errors["reinject"] = reinject_err
    else:
        raw += web_hits

    if intent_reason:
        errors["intent"] = intent_reason
    scorer_ranking = None
    explanations = None
    if scorer is None:
        ranked = rank(query, raw, weights)
    else:
        # Select exactly one scorer on the entire merged pool; explicit program
        # failures propagate to the API/CLI, never fall back or become source errors.
        _LOG.info("scorer_retrieval", extra={
            "elapsed_ms": round((perf_counter() - retrieval_started) * 1000, 3),
            "raw_candidates": len(raw),
        })
        scoring_started = perf_counter()
        scoring_result = "scoring_failed"
        ranked_candidates = 0
        try:
            batch = rank_custom(
                query, raw, scorer, as_of_year=as_of_year,
                explain=explain, explain_top=explain_top,
            )
            ranked_candidates = len(batch.papers)
            scoring_result = "ok"
        finally:
            _LOG.info("scorer_merge_score", extra={
                "elapsed_ms": round((perf_counter() - scoring_started) * 1000, 3),
                "raw_candidates": len(raw), "ranked_candidates": ranked_candidates,
                "result_code": scoring_result,
            })
        ranked = batch.papers
        explanations = batch.explanations
        scorer_ranking = ranking_metadata(scorer, as_of_year)
    return SearchOutcome(
        papers=ranked,
        per_backend_counts=counts,
        errors=errors,
        weights=weights,
        reinject_counts=reinject_counts,
        scorer_ranking=scorer_ranking,
        score_explanations=explanations,
    )


def run_multi(
    query: SearchQuery,
    backends: list[Backend],
    settings: Settings,
    api_keys: Optional[Mapping[str, str]] = None,
    *,
    deadline: Optional[Deadline] = None,
) -> MultiOutcome:
    deadline = deadline or Deadline.after(settings.search_timeout)
    per_backend, errors, _, _ = _fan_out(query, backends, settings, api_keys, None, deadline)
    return MultiOutcome(results=per_backend, errors=errors)
