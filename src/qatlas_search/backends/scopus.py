"""Scopus backend — Elsevier API key required.

One GET against ``api.elsevier.com/content/search/scopus`` with the key in
an ``X-ELS-APIKey`` header (plus ``Accept: application/json`` — the default
is XML). Abstracts need full-text entitlement and are absent otherwise.
``entry`` is a list normally, a bare dict for a single hit, and a
``{"service-error": ...}`` dict on some zero-hit/error responses.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_SCOPUS_SEARCH = "https://api.elsevier.com/content/search/scopus"


class ScopusBackend(Backend):
    name = "scopus"
    label = "Scopus"
    category = CATEGORY_ACADEMIC
    requires_key = True
    key_setting = "scopus_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _SCOPUS_SEARCH,
                params={"query": query.text, "count": query.max_results, "start": 0},
                headers={
                    "X-ELS-APIKey": settings.scopus_api_key,
                    "Accept": "application/json",
                },
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        results = data.get("search-results") or {}
        entries = results.get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        out: list[Paper] = []
        for i, r in enumerate(entries):
            title = r.get("dc:title")
            if not title:
                # zero-hit / error payloads carry e.g. {"service-error": ...}
                continue
            creator = r.get("dc:creator")
            year = None
            if r.get("prism:coverDate"):
                try:
                    year = int(str(r["prism:coverDate"])[:4])
                except ValueError:
                    year = None
            citations = None
            try:
                citations = (
                    int(r.get("citedby-count")) if r.get("citedby-count") else None
                )
            except (TypeError, ValueError):
                citations = None
            doi = r.get("prism:doi")
            url = f"https://doi.org/{doi}" if doi else r.get("prism:url")
            out.append(
                Paper(
                    title=title,
                    authors=[creator] if creator else [],
                    year=year,
                    abstract=r.get("dc:description") or None,
                    venue=r.get("prism:publicationName") or None,
                    citations=citations,
                    url=url,
                    doi=doi,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
