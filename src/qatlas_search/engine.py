"""Direct-mode engine: run selected backends concurrently, then rank.

This is the deterministic path (the default). Backends run in a thread
pool because each is a blocking ``requests`` call; a per-backend failure is
isolated by the backend contract (returns ``[]`` + sets ``last_error``), so a
single 429 or timeout never sinks the batch. Results are merged and scored by
``ranking.rank`` — lexical-first, citation-aware.

When ``weights_provider`` is given (the ``ranking: "auto"`` intent path), it
is submitted into the SAME pool before the backends, so the LLM intent call
runs concurrently with the fan-out instead of adding serial latency; the
extracted :class:`~qatlas_search.scoring.ScoringWeights` are handed to
``rank`` and recorded on the outcome (``weights`` field), so the response can
report which θ actually scored the hits.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Optional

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


def run_direct(
    query: SearchQuery,
    backends: list[Backend],
    settings: Settings,
    weights_provider: Optional[WeightsProvider] = None,
) -> SearchOutcome:
    raw: list[Paper] = []
    counts: dict[str, int] = {}
    errors: dict[str, str] = {}
    weights: Optional[ScoringWeights] = None

    workers = len(backends) + (1 if weights_provider else 0)
    if workers:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(b.search, query, settings): b for b in backends}
            intent_future = pool.submit(weights_provider) if weights_provider else None
            for fut in as_completed(list(futures)):
                b = futures[fut]
                try:
                    found = fut.result()
                except Exception as exc:  # noqa: BLE001 - belt and suspenders
                    found = []
                    errors[b.name] = f"{type(exc).__name__}: {exc}"
                counts[b.name] = len(found)
                if b.last_error:
                    errors[b.name] = b.last_error
                raw += found
            if intent_future is not None:
                try:
                    weights, reason = intent_future.result()
                except Exception as exc:  # noqa: BLE001 - provider contract
                    weights, reason = None, f"{type(exc).__name__}: {exc}"
                if reason:
                    errors["intent"] = reason

    ranked = rank(query, raw, weights)
    return SearchOutcome(
        papers=ranked, per_backend_counts=counts, errors=errors, weights=weights
    )
