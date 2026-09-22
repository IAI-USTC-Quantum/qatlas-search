"""Round-2 retrieval: web hits → derived queries → paper backends.

The reinject stage of the fused pipeline (see ``engine.run_direct``):
web-engine hits never rank themselves — their only job is to *discover*
papers. This module consumes them and derives at most
``_MAX_DERIVED_QUERIES`` new queries through two channels, precision
first:

- **URL channel**: a hit whose url is an arXiv or DOI link resolves to a
  paper identifier (``arxiv:<id>`` / ``doi:<doi>``), which the matching
  backend fetches *exactly* (the Atom API's ``id_list`` / OpenAlex's
  single-work ``works/doi:<doi>`` endpoint) — full academic metadata, no
  relevance search, no false positives.
- **NL channel** (fallback for every other hit — news, blogs, wikis): the
  hit title becomes a quoted-phrase search, the same exact-match weapon
  the primary pipeline uses.

Round-2 targets are exactly the scholarly backends the caller selected in
round 1 — the allow-list is never silently exceeded. An id whose owning
backend was not selected is dropped in favour of the hit's title (the NL
channel may still find that paper through the selected engines).

Round 2 sends each backend its derived queries SEQUENTIALLY, with light
pacing between calls (arXiv etiquette), while different backends run in
parallel.
Discovered papers return as an ordinary ``list[Paper]`` and the caller
merges/scores them with the round-1 pool — always against the user's
ORIGINAL query, so a wayward injection simply scores low instead of
polluting the ranking (absolute-score property, scoring.py).

``reinject_counts`` from :func:`expand` is observational only; round-1
semantics elsewhere are untouched.
"""

from __future__ import annotations

import logging
import re
from functools import partial
from threading import Lock
from time import perf_counter
from typing import Mapping, Optional

from qatlas_search.backends.base import Backend
from qatlas_search.budget import Deadline, pause, run_calls
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery, normalize_doi

_LOG = logging.getLogger(__name__)

#: Kill-switch for the whole stage (repo convention: code constants, not
#: YAML). While True, a selection that MIXES web and scholarly engines
#: reinjects: web hits are consumed as material, and the derived queries
#: go to exactly the scholarly backends selected in round 1 — the caller's
#: allow-list is never exceeded. A web-only selection (or the flag off)
#: keeps the classic behaviour: web hits rank themselves.
REINJECT_ENABLED = True

#: Caps that bound round-2 cost: at most this many derived queries per
#: search, each fetching at most this many hits per backend.
_MAX_DERIVED_QUERIES = 3
_DERIVED_MAX_RESULTS = 5

# URL channel patterns. arXiv ids: modern 2301.03019[.vN] and legacy
# quant-ph/0606001 forms, from /abs/ or /pdf/ paths.
_ARXIV_URL_RE = re.compile(
    r"arxiv\.org/(?:abs|pdf)/"
    r"([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?|[A-Za-z\-\.]+/[0-9]{7})(?:\.pdf)?",
    re.IGNORECASE,
)
# Explicit DOI links (doi.org/...). Publisher pages whose path embeds the
# DOI (springer, incl. its content/pdf form) or a reconstructable prefix
# (nature) cover the rest.
_DOI_URL_RE = re.compile(r"doi\.org/(10\.\d{4,9}/[^\s?#'\"<>]+)", re.IGNORECASE)
_NATURE_URL_RE = re.compile(r"nature\.com/articles/([A-Za-z0-9\-\.]+)", re.IGNORECASE)
_SPRINGER_URL_RE = re.compile(
    r"springer\.[a-z\.]{2,7}/(?:article|content/pdf)/(10\.\d{4,9}/[^\s?#]+)",
    re.IGNORECASE,
)
# arXiv version suffix ("1910.00133v2" → "1910.00133"): id_list returns the
# latest version anyway, and a versionless key keeps abs/pdf/vN links to one
# paper from deriving two "different" queries.
_ARXIV_VERSION_RE = re.compile(r"v[0-9]+$", re.IGNORECASE)

#: Light pacing between a backend's sequential round-2 queries. arXiv asks
#: for ~3s between requests; we stay lighter because round-2 volume is ≤3
#: and round 1 already burst one call per backend.
_INTER_QUERY_PAUSE = 1.0


def _clean_doi(doi: str) -> str:
    """Normalize a scraped DOI: drop a ``.pdf`` tail and trailing sentence
    punctuation — both would 404 the ``works/doi:`` lookup."""
    if doi.lower().endswith(".pdf"):
        doi = doi[: -len(".pdf")]
    return doi.rstrip(".,);")


def _ids_from_url(url: Optional[str]) -> list[tuple[str, str]]:
    """Paper identifiers carried by a web hit's url, as ``(kind, value)``
    pairs (``("arxiv", "2301.03019")`` / ``("doi", "10.1038/...")``).
    Empty for everything else (NL channel feeds)."""
    if not url:
        return []
    out: list[tuple[str, str]] = []
    m = _ARXIV_URL_RE.search(url)
    if m:
        out.append(("arxiv", _ARXIV_VERSION_RE.sub("", m.group(1))))
    m = _DOI_URL_RE.search(url)
    if m:
        out.append(("doi", normalize_doi(_clean_doi(m.group(1)))))
    else:
        m = _NATURE_URL_RE.search(url)
        if m:
            suffix = m.group(1)
            if suffix.lower().endswith(".pdf"):
                suffix = suffix[: -len(".pdf")]
            out.append(("doi", normalize_doi(f"10.1038/{suffix.rstrip('.,);')}")))
        else:
            m = _SPRINGER_URL_RE.search(url)
            if m:
                out.append(("doi", normalize_doi(_clean_doi(m.group(1)))))
    return out


#: Which identity kinds each supports_identity backend can resolve (v0.4.0).
#: Keeps derived id queries from burning round-2 slots on selected targets
#: that would only skip them ("can't help" is not a failure, but it wastes
#: the query).
_IDENTITY_KINDS: dict[str, set[str]] = {
    "arxiv": {"arxiv", "semantic_scholar"},
    "doi": {"openalex", "semantic_scholar"},
}


def derive_queries(
    original: SearchQuery, web_hits: list[Paper], target_names: set[str]
) -> list[SearchQuery]:
    """W → derived round-2 queries for the given target backends.

    URL channel first (precise id fetches), then NL channel (hit titles as
    quoted phrases) in the sources' own order. An id whose owning backend
    is not among ``target_names`` is dropped BEFORE consuming a slot — the
    caller's allow-list is never silently exceeded (the hit's title may
    still find the same paper through the selected engines). Dedupes
    against the original query; caps at _MAX_DERIVED_QUERIES.
    """
    derived: list[SearchQuery] = []
    seen = {original.text.strip().lower()}
    hits = sorted(web_hits, key=lambda p: p.raw_rank if p.raw_rank else 10**9)

    consumed: set[int] = set()
    for idx, hit in enumerate(hits):
        ids = [
            (kind, value)
            for kind, value in _ids_from_url(hit.url)
            if _IDENTITY_KINDS[kind] & target_names
        ]
        if ids:
            # This hit points at a paper its targets can fetch exactly, so
            # its title must not also spend an NL slot re-finding it — even
            # when the id itself is a dup. When every id was filtered out
            # (no selected target resolves that kind) the hit is NOT
            # consumed: its title is now the only channel left to it.
            consumed.add(idx)
        for kind, value in ids:
            if len(derived) >= _MAX_DERIVED_QUERIES:
                return derived
            key = f"{kind}:{value}".lower()
            if key in seen:
                continue
            seen.add(key)
            kwargs = {"arxiv_id": value} if kind == "arxiv" else {"doi": value}
            derived.append(
                SearchQuery.parse("", max_results=_DERIVED_MAX_RESULTS, **kwargs)
            )

    for idx, hit in enumerate(hits):
        if len(derived) >= _MAX_DERIVED_QUERIES:
            break
        if idx in consumed:
            continue
        # A web title is the one field every engine guarantees; quoted, it
        # becomes an exact-phrase paper search. Quotes inside the title
        # would corrupt the phrase syntax, so blank them first.
        title = (hit.title or "").replace('"', " ").strip()
        if len(title) < 8:  # very short titles make noisy phrase queries
            continue
        text = f'"{title}"'
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        derived.append(SearchQuery.parse(text, max_results=_DERIVED_MAX_RESULTS))
    return derived


def _settings_for_key(
    b: Backend, settings: Settings, api_keys: Optional[Mapping[str, str]]
) -> Settings:
    """Mirror of ``engine._settings_for`` (kept local: engine imports this
    module, so importing back would cycle). A request-supplied key overrides
    the server-level value of exactly this backend's key field."""
    if not api_keys or not b.key_setting:
        return settings
    key = (api_keys.get(b.name) or "").strip()
    if not key:
        return settings
    return settings.model_copy(update={b.key_setting: key})


def expand(
    query: SearchQuery,
    web_hits: list[Paper],
    targets: list[Backend],
    settings: Settings,
    api_keys: Optional[Mapping[str, str]] = None,
    *,
    deadline: Optional[Deadline] = None,
) -> tuple[list[Paper], dict[str, int], Optional[str]]:
    """Run the whole reinject stage: derive → route → round-2 fan-out.

    ``targets`` are the scholarly backends the caller selected in round 1;
    round 2 never touches a backend beyond that allow-list. Returns
    ``(papers, reinject_counts, error)``. Never raises; a total failure
    returns ``([], {}, reason)`` so round-1 results still serve.
    """
    if not REINJECT_ENABLED or not web_hits or not targets:
        return [], {}, None
    derived = derive_queries(query, web_hits, {b.name for b in targets})
    if not derived:
        return [], {}, None

    # Route: identity queries go to the targets that resolve their kind
    # (derive already dropped ids no target can serve), text queries to all.
    plan: dict[str, list[SearchQuery]] = {b.name: [] for b in targets}
    for q in derived:
        kind = ("doi" if q.doi else "arxiv") if q.identity_only else None
        if kind is not None:
            for b in targets:
                if b.name in _IDENTITY_KINDS[kind]:
                    plan[b.name].append(q)
        else:
            for b in targets:
                plan[b.name].append(q)

    active = [b for b in targets if plan[b.name]]
    if not active:
        return [], {}, None

    stage_deadline = Deadline.after(settings.request_timeout, parent=deadline)
    started = perf_counter()
    # Publish each completed derived query separately, so a later slow query
    # cannot discard this backend's earlier hits. Only snapshots escape this
    # lock: late workers cannot mutate a response already being ranked/returned.
    guard = Lock()
    found_by_name: dict[str, list[Paper]] = {b.name: [] for b in active}
    errors_by_name: dict[str, list[str]] = {b.name: [] for b in active}

    def _run(b: Backend) -> None:
        s = _settings_for_key(b, settings, api_keys)
        for i, q in enumerate(plan[b.name]):
            stage_deadline.check()
            if i:
                pause(_INTER_QUERY_PAUSE)  # shared deadline includes pacing
            stage_deadline.check()
            try:
                result = b.search(q, s)  # sequential per backend
                if not (isinstance(result, tuple) and len(result) == 2):
                    raise ValueError(
                        f"contract violation: search() returned "
                        f"{type(result).__name__}, expected (papers, error)"
                    )
                papers, err = result
            except Exception as exc:  # noqa: BLE001 - contract-violation guard
                papers, err = [], f"{type(exc).__name__}: {exc}"
            with guard:
                stage_deadline.check()
                found_by_name[b.name].extend(papers)
                if err:
                    errors_by_name[b.name].append(f"{b.name}: {err}")

    _, unfinished = run_calls(
        {b.name: partial(_run, b) for b in active}, stage_deadline
    )
    papers: list[Paper] = []
    counts: dict[str, int] = {}
    failures: list[str] = []
    with guard:
        for b in active:
            found = found_by_name[b.name]
            papers.extend(found)
            counts[b.name] = len(found)
            failures.extend(errors_by_name[b.name])
            if b.name in unfinished:
                failures.append(f"{b.name}: {unfinished[b.name]}")
    _LOG.info("search_stage stage=reinject elapsed_ms=%.1f hits=%d failures=%d",
              (perf_counter() - started) * 1000, len(papers), len(failures))
    return papers, counts, "; ".join(failures) if failures else None
