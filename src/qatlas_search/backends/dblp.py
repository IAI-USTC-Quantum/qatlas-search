"""DBLP backend — free, no key.

Computer-science bibliography metadata (no abstracts, no citation counts).
``hits.hit`` is a list normally but collapses to a bare dict when there is
exactly one hit, and is absent entirely on zero results — all three shapes
normalized in ``_parse``.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_DBLP_SEARCH = "https://dblp.org/search/publ/api"


class DblpBackend(Backend):
    name = "dblp"
    label = "DBLP"
    category = CATEGORY_ACADEMIC
    requires_key = False
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        params = {"q": query.text, "format": "json", "h": query.max_results, "f": 0}
        try:
            resp = self._get(settings, _DBLP_SEARCH, params=params)
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        hits = ((data.get("result") or {}).get("hits") or {}).get("hit") or []
        if isinstance(hits, dict):
            hits = [hits]
        for i, hit in enumerate(hits):
            info = hit.get("info") or {}
            title = info.get("title")
            if not title:
                continue
            raw_authors = (info.get("authors") or {}).get("author") or []
            if isinstance(raw_authors, (str, dict)):
                raw_authors = [raw_authors]
            authors = []
            for a in raw_authors:
                name = a.get("text") if isinstance(a, dict) else a
                if isinstance(name, str) and name.strip():
                    authors.append(name.strip())
            venue = info.get("venue")
            if isinstance(venue, list):
                venue = venue[0] if venue else None
            ee = info.get("ee")
            if isinstance(ee, list):
                ee = ee[0] if ee else None
            year = None
            try:
                year = int(info.get("year")) if info.get("year") else None
            except (TypeError, ValueError):
                year = None
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=None,
                    venue=venue or None,
                    citations=None,
                    url=ee or info.get("url"),
                    doi=info.get("doi"),
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
