"""OpenAlex backend — free, no key (contact email opts into the polite pool).

OpenAlex is the citation-aware workhorse: every work carries ``cited_by_count``,
and results can be sorted by it. Abstracts arrive as an *inverted index*
(token -> positions) which we reconstruct into plain text so the lexical ranker
can score against it.
"""

from __future__ import annotations

import re

from qatlas_search.backends.base import COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_OPENALEX_WORKS = "https://api.openalex.org/works"
# Round-2 reinject id fetch: "doi:<doi>" — exact retrieval via the
# single-work works/doi:<doi> endpoint instead of a relevance search.
# The tail excludes URL-reserved chars (#? would truncate the request
# path) ; trailing sentence punctuation is stripped in search().
_DOI_LOOKUP_RE = re.compile(r"^doi:(10\.\d{4,9}/[^\s?#]+)$", re.IGNORECASE)


def _reconstruct_abstract(inverted: dict | None) -> str | None:
    """Rebuild plain text from OpenAlex's abstract_inverted_index."""
    if not inverted:
        return None
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted.items():
        for i in idxs:
            positions.append((i, word))
    if not positions:
        return None
    positions.sort()
    return " ".join(w for _, w in positions)


class OpenAlexBackend(Backend):
    name = "openalex"
    label = "OpenAlex"
    # Keyless use is metered to a tiny daily budget since 2025; a free
    # account key (per-user via qatlasd, or openalex_api_key here) raises
    # it, but the backend stays selectable without one.
    requires_key = False
    key_setting = "openalex_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> tuple[list[Paper], str | None]:
        # Polite-pool / account-key extras ride on both request shapes.
        optional: dict = {}
        if settings.openalex_email:
            optional["mailto"] = settings.openalex_email
        if settings.openalex_api_key:
            optional["api_key"] = settings.openalex_api_key
        try:
            m = _DOI_LOOKUP_RE.match(query.text.strip())
            if m:
                # Exact work fetch (reinject round 2): the single-work
                # response is one entry of the search "results" shape, so
                # the existing parser handles it via a one-element wrap.
                # Typed trailing punctuation ("doi:10.x/yyy.") would 404.
                doi = m.group(1).rstrip(".,);")
                resp = self._get(
                    settings,
                    f"{_OPENALEX_WORKS}/doi:{doi}",
                    params=optional,
                )
                return self._parse({"results": [resp.json()]}), None
            resp = self._get(
                settings,
                _OPENALEX_WORKS,
                params={
                    "search": query.text,
                    "per_page": query.max_results,
                    # Relevance first; citations enter via the ranker so the
                    # lexical signal isn't drowned out by a single mega-cited
                    # survey.
                    "sort": "relevance_score:desc",
                    **optional,
                },
            )
            return self._parse(resp.json()), None
        except Exception as exc:  # noqa: BLE001
            return [], f"{type(exc).__name__}: {exc}"

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, w in enumerate(data.get("results", [])):
            title = w.get("display_name") or w.get("title")
            if not title:
                continue
            doi = w.get("doi")
            if doi and doi.startswith("https://doi.org/"):
                doi = doi[len("https://doi.org/") :]
            arxiv_id = None
            for loc in w.get("locations") or []:
                src = loc.get("source") or {}
                if "arxiv" in (src.get("display_name") or "").lower():
                    landing = loc.get("landing_page_url") or ""
                    if "/abs/" in landing:
                        arxiv_id = landing.rsplit("/abs/", 1)[-1].split("v")[0]
            authors = [
                (a.get("author") or {}).get("display_name", "")
                for a in (w.get("authorships") or [])
            ]
            venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name")
            out.append(
                Paper(
                    title=title,
                    authors=[a for a in authors if a],
                    year=w.get("publication_year"),
                    abstract=_reconstruct_abstract(w.get("abstract_inverted_index")),
                    venue=venue,
                    citations=w.get("cited_by_count"),
                    url=w.get("id"),
                    doi=doi,
                    arxiv_id=arxiv_id,
                    source=self.name,
                    raw_rank=i + 1,
                    raw_score=w.get("relevance_score"),
                )
            )
        return out
