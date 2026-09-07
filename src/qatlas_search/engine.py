"""Direct-mode engine: run selected backends concurrently, then rank.

Two result modes share the same fan-out:

- ``run_direct`` — the deterministic *fused* path (the default). Results
  are merged and scored by ``ranking.rank`` — lexical-first,
  citation-aware. When ``weights_provider`` is given (the
  ``ranking: "auto"`` intent path) it is submitted into the SAME pool
  before the backends, so the LLM intent call runs concurrently with
  the fan-out instead of adding serial latency; the extracted
  :class:`~qatlas_search.scoring.ScoringWeights` are handed to ``rank``
  and recorded on the outcome (``weights`` field), so the response can
  report which θ actually scored the hits.
- ``run_multi`` — the per-backend *raw* path. No merge, no scoring: each
  backend's hits come back in the source's own order under the backend's
  name, so the caller can render one result list per platform.

Backends run in a thread pool because each is a blocking ``requests``
call; a per-backend failure is isolated by the backend contract
(returns ``[]`` + sets ``last_error``), so a single 429 or timeout never
sinks the batch.

Per-request API keys (``api_keys``) override the server-level key of
exactly one backend: the engine hands every backend its own Settings copy
with that backend's ``key_setting`` field replaced, so user-supplied keys
never leak into sibling backends.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Mapping, Optional

from qatlas_search.backends.base import Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.ranking import rank
from qatlas_search.scoring import ScoringWeights

#: Produces ``(weights | None, reason | None)``; never raises (see intent.py).
WeightsProvider = Callable[[], tuple[Optional[ScoringWeights], Optional[str]]]


@dataclass
class SearchOutcome:
    papers: list[Paper]
    per_backend_counts: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    #: Weights that actually scored the papers (None = code defaults).
    weights: Optional[ScoringWeights] = None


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
) -> tuple[dict[str, list[Paper]], Optional[ScoringWeights], Optional[str]]:
    """Run the backends (plus the optional intent provider) concurrently.

    Returns (name -> hits, weights, intent_reason); every selected backend
    is present in the mapping (possibly empty) and backend failures are
    recorded into ``b.last_error`` for the caller to collect.

    An identity-only query (empty text + arXiv id / DOI) fans out to the
    backends that declare ``supports_identity`` only; the rest are skipped
    without a call — an empty search string would be a guaranteed per-backend
    400, which is "can't help" rather than "failed", so they stay [] with no
    ``last_error``.
    """
    run = backends
    if query.identity_only:
        run = [b for b in backends if b.supports_identity]
    found: dict[str, list[Paper]] = {b.name: [] for b in backends}
    weights: Optional[ScoringWeights] = None
    intent_reason: Optional[str] = None

    workers = len(run) + (1 if weights_provider else 0)
    if workers:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(b.search, query, _settings_for(b, settings, api_keys)): b
                for b in run
            }
            intent_future = pool.submit(weights_provider) if weights_provider else None
            for fut in as_completed(list(futures)):
                b = futures[fut]
                try:
                    found[b.name] = fut.result()
                except Exception as exc:  # noqa: BLE001 - belt and suspenders
                    found[b.name] = []
                    b.last_error = f"{type(exc).__name__}: {exc}"
            if intent_future is not None:
                try:
                    weights, intent_reason = intent_future.result()
                except Exception as exc:  # noqa: BLE001 - provider contract
                    weights, intent_reason = None, f"{type(exc).__name__}: {exc}"
    return found, weights, intent_reason


def _collect_errors(backends: list[Backend]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for b in backends:
        if b.last_error:
            errors[b.name] = b.last_error
    return errors


def run_direct(
    query: SearchQuery,
    backends: list[Backend],
    settings: Settings,
    api_keys: Optional[Mapping[str, str]] = None,
    weights_provider: Optional[WeightsProvider] = None,
) -> SearchOutcome:
    per_backend, weights, intent_reason = _fan_out(
        query, backends, settings, api_keys, weights_provider
    )
    raw: list[Paper] = []
    counts: dict[str, int] = {}
    for b in backends:
        found = per_backend.get(b.name, [])
        counts[b.name] = len(found)
        raw += found

    errors = _collect_errors(backends)
    if intent_reason:
        errors["intent"] = intent_reason
    ranked = rank(query, raw, weights)
    return SearchOutcome(
        papers=ranked, per_backend_counts=counts, errors=errors, weights=weights
    )


def run_multi(
    query: SearchQuery,
    backends: list[Backend],
    settings: Settings,
    api_keys: Optional[Mapping[str, str]] = None,
) -> MultiOutcome:
    per_backend, _, _ = _fan_out(query, backends, settings, api_keys, None)
    return MultiOutcome(results=per_backend, errors=_collect_errors(backends))
