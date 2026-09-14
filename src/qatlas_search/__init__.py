"""qatlas-search: multi-source academic search microservice for QuantumAtlas.

Why this exists
---------------
The Qdrant/bge-m3 RAG path (``qatlas_rag``) ranks by vector similarity. For
*academic* lookup that is the wrong prior: a researcher wants **exact
term/phrase matches** and **citation count**, not fuzzy semantic neighbours.
This package retrieves by **strict lexical matching** (title / abstract /
metadata exact terms) plus citation weighting, with no GPU and no vector store.

As a *microservice*, the pipeline is deliberately simple: multi-source fan-out
across the backends, then (optionally) one LLM call that writes a short
conclusion over the top hits. Without ``agent`` the response is just the ranked
hit list. User-facing traffic arrives via qatlasd (which owns auth, metering
and identity anchoring); this service only sees network-internal requests.

Layout
------
- ``qatlas_search.models``    — unified ``Paper`` result + ``SearchQuery``.
- ``qatlas_search.backends``  — one search backend per source (arXiv, OpenAlex,
  Semantic Scholar, Crossref, and the qatlasd paper catalog).
- ``qatlas_search.ranking``   — merge duplicate hits across backends, then rank.
- ``qatlas_search.scoring``   — the default/auto composite score + its weights.
- ``qatlas_search.scorers``   — caller-supplied, restricted scoring programs;
  ranking selects exactly one scoring strategy after merging.
- ``qatlas_search.engine``    — run the selected backends concurrently + rank.
- ``qatlas_search.agent``     — optional LLM conclusion over the top hits.
- ``qatlas_search.service``   — the FastAPI app (``/v1/search``, ``/healthz``).
- ``qatlas_search.cli``       — ``qatlas-search`` entry point (server mode by
  default, ``--direct`` for local in-process searches).

Config (see ``config.py``): a standalone YAML ``search:`` section, read from
``~/.qatlas/config.yaml`` or the container mount point
``/etc/qatlas-search/config.yaml``. No dependency on the ``qatlas`` package.
"""

from __future__ import annotations

from importlib.metadata import version

from qatlas_search.models import Paper, SearchQuery

__version__ = version("qatlas-search")

__all__ = ["__version__", "Paper", "SearchQuery"]
