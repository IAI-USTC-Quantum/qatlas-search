"""Semantic Scholar backend — free; optional API key raises the rate limit.

S2's relevance search is strong for term matching and reports ``citationCount``
plus cross-source ids (DOI, arXiv). Without a key the public endpoint is heavily
rate-limited (frequent HTTP 429); we surface that as ``last_error`` and return
``[]`` rather than blocking the other backends. Set
``search.semantic_scholar_api_key`` in the qatlas config for reliable use.
"""

from __future__ import annotations

from urllib.parse import quote

from qatlas_search.backends.base import COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery, normalize_doi

_S2_BASE = "https://api.semanticscholar.org/graph/v1"
_S2_SEARCH = f"{_S2_BASE}/paper/search"
_S2_PAPER = f"{_S2_BASE}/paper"
_FIELDS = "title,abstract,year,citationCount,externalIds,authors,venue,url"


class SemanticScholarBackend(Backend):
    name = "semantic_scholar"
    label = "Semantic Scholar"
    # Usable without a key, but the unauthenticated pool is shared globally
    # and de facto always saturated (429); not a hard requirement.
    requires_key = False
    key_setting = "semantic_scholar_api_key"
    cost_tier = COST_MEDIUM
    supports_identity = True

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        headers = {}
        if settings.semantic_scholar_api_key:
            headers["x-api-key"] = settings.semantic_scholar_api_key
        try:
            if query.identity_only:
                # Identifier lookup: DOI is the stronger identity when the
                # query carries both (same priority as Paper.identity_key).
                if query.doi:
                    ident = "DOI:" + normalize_doi(query.doi)
                else:
                    ident = "arXiv:" + (query.arxiv_id or "")
                resp = self._get(
                    settings,
                    f"{_S2_PAPER}/{quote(ident, safe=':')}",
                    params={"fields": _FIELDS},
                    headers=headers,
                )
                paper = self._parse_one(resp.json())
                return [paper] if paper else []
            resp = self._get(
                settings,
                _S2_SEARCH,
                params={
                    "query": query.text,
                    "limit": query.max_results,
                    "fields": _FIELDS,
                },
                headers=headers,
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, p in enumerate(data.get("data", []) or []):
            hit = self._parse_one(p, rank=i + 1)
            if hit:
                out.append(hit)
        return out

    def _parse_one(self, p: dict, rank: int | None = None) -> Paper | None:
        """One S2 paper record (a /search item or a /paper/{id} response)."""
        title = p.get("title")
        if not title:
            return None
        ext = p.get("externalIds") or {}
        doi = ext.get("DOI")
        arxiv_id = ext.get("ArXiv")
        authors = [a.get("name", "") for a in (p.get("authors") or [])]
        return Paper(
            title=title,
            authors=[a for a in authors if a],
            year=p.get("year"),
            abstract=p.get("abstract"),
            venue=p.get("venue") or None,
            citations=p.get("citationCount"),
            url=p.get("url"),
            doi=doi,
            arxiv_id=arxiv_id,
            source=self.name,
            raw_rank=rank,
        )
