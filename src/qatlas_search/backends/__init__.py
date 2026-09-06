"""Backend registry + selection helpers.

The registry maps a stable tool name to a singleton ``Backend``. Selection is a
two-stage filter the CLI, the service and the agent all reuse:

    requested (request sources / --tools / config default)
        ∩ registered
        ∩ available(settings, api_keys)   # server key/config OR request key

so a caller can never accidentally invoke a backend that has no credentials,
and is only ever handed tools that were allowed *and* can actually run. A
per-request key (``api_keys[name]``) makes a key-requiring backend available
even when the server has no fallback key configured.
"""

from __future__ import annotations

from typing import Mapping, Optional

from qatlas_search.backends.ads import AdsBackend
from qatlas_search.backends.arxiv import ArxivBackend
from qatlas_search.backends.base import Backend
from qatlas_search.backends.brave import BraveBackend
from qatlas_search.backends.catalog import CatalogBackend
from qatlas_search.backends.core import CoreBackend
from qatlas_search.backends.crossref import CrossrefBackend
from qatlas_search.backends.dblp import DblpBackend
from qatlas_search.backends.doaj import DoajBackend
from qatlas_search.backends.europepmc import EuropePmcBackend
from qatlas_search.backends.exa import ExaBackend
from qatlas_search.backends.ieee import IeeeBackend
from qatlas_search.backends.kagi import KagiBackend
from qatlas_search.backends.openalex import OpenAlexBackend
from qatlas_search.backends.openaire import OpenAireBackend
from qatlas_search.backends.pubmed import PubmedBackend
from qatlas_search.backends.rag import RagBackend
from qatlas_search.backends.scopus import ScopusBackend
from qatlas_search.backends.searxng import SearxngBackend
from qatlas_search.backends.semantic_scholar import SemanticScholarBackend
from qatlas_search.backends.serper import SerperBackend
from qatlas_search.backends.springer import SpringerBackend
from qatlas_search.backends.tavily import TavilyBackend
from qatlas_search.backends.wikipedia import WikipediaBackend
from qatlas_search.config import Settings

# Insertion order is the canonical display order.
_REGISTRY: dict[str, Backend] = {
    b.name: b
    for b in (
        # academic — keyless / optional key
        ArxivBackend(),
        OpenAlexBackend(),
        SemanticScholarBackend(),
        CrossrefBackend(),
        PubmedBackend(),
        EuropePmcBackend(),
        DblpBackend(),
        DoajBackend(),
        OpenAireBackend(),
        # academic — user/server key required
        CoreBackend(),
        AdsBackend(),
        SpringerBackend(),
        IeeeBackend(),
        ScopusBackend(),
        # internal (config-gated)
        CatalogBackend(),
        RagBackend(),
        # web engines
        WikipediaBackend(),
        SearxngBackend(),
        TavilyBackend(),
        ExaBackend(),
        SerperBackend(),
        BraveBackend(),
        KagiBackend(),
    )
}


def all_backends() -> list[Backend]:
    return list(_REGISTRY.values())


def get_backend(name: str) -> Backend | None:
    return _REGISTRY.get(name)


def backend_meta(b: Backend, settings: Settings) -> dict:
    """Backend descriptor for /v1/backends: identity + key semantics +
    server-level availability (qatlasd merges this with per-user keys)."""
    return {
        "name": b.name,
        "label": b.label or b.name,
        "category": b.category,
        "requires_key": b.requires_key,
        "user_key": bool(b.key_setting),
        "available": b.available(settings),
    }


def _backend_available(
    b: Backend, settings: Settings, api_keys: Optional[Mapping[str, str]]
) -> bool:
    if b.available(settings):
        return True
    if b.key_setting and api_keys:
        return bool((api_keys.get(b.name) or "").strip())
    return False


def select_backends(
    names: list[str],
    settings: Settings,
    *,
    only_available: bool = True,
    api_keys: Optional[Mapping[str, str]] = None,
) -> list[Backend]:
    """Resolve a list of names to backends, preserving the requested order.

    Unknown names are skipped. When ``only_available`` (the default), backends
    that are neither server-available (``available(settings)``) nor unlocked
    by a per-request key (``api_keys[name]``) are dropped.
    """
    out: list[Backend] = []
    for name in names:
        b = _REGISTRY.get(name)
        if b is None:
            continue
        if only_available and not _backend_available(b, settings, api_keys):
            continue
        if b not in out:
            out.append(b)
    return out
