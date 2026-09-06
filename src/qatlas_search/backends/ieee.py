"""IEEE Xplore backend — metadata API, key required.

One GET against the Xplore ``/api/v1/search/articles`` endpoint; the key
rides as an ``apikey`` query param. Zero-hit responses omit ``articles``
entirely (``{"total_records": 0}``), so the parse treats it as optional.
Author entries are ``{"name": ...}`` dicts, occasionally plain strings.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_IEEE_SEARCH = "https://ieeexploreapi.ieee.org/api/v1/search/articles"


class IeeeBackend(Backend):
    name = "ieee"
    label = "IEEE Xplore"
    category = CATEGORY_ACADEMIC
    requires_key = True
    key_setting = "ieee_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _IEEE_SEARCH,
                params={
                    "querytext": query.text,
                    "max_records": query.max_results,
                    "apikey": settings.ieee_api_key,
                    "format": "json",
                },
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, r in enumerate(data.get("articles") or []):
            title = r.get("title")
            if not title:
                continue
            authors = []
            for a in r.get("authors") or []:
                name = a.get("name") if isinstance(a, dict) else a
                if name:
                    authors.append(name)
            year = None
            try:
                year = (
                    int(r.get("publication_year"))
                    if r.get("publication_year")
                    else None
                )
            except (TypeError, ValueError):
                year = None
            article_number = r.get("article_number")
            url = r.get("html_url") or (
                f"https://ieeexplore.ieee.org/document/{article_number}"
                if article_number
                else None
            )
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=r.get("abstract") or None,
                    venue=r.get("publication_title") or None,
                    url=url,
                    doi=r.get("doi"),
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
