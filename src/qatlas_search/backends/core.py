"""CORE backend — open-access corpus aggregator; API key required.

One GET against the v3 ``search/works`` endpoint returns OA records with
abstracts, DOIs and full-text download URLs. Author entries come back as
plain strings or ``{"name": ...}`` dicts depending on record age. The key
is free from core.ac.uk; per-request user keys land in ``core_api_key``
via the engine, ``search.core_api_key`` is the server-level fallback.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_CORE_SEARCH = "https://api.core.ac.uk/v3/search/works"


class CoreBackend(Backend):
    name = "core"
    label = "CORE"
    category = CATEGORY_ACADEMIC
    requires_key = True
    key_setting = "core_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _CORE_SEARCH,
                params={"q": query.text, "limit": query.max_results, "offset": 0},
                headers={"Authorization": f"Bearer {settings.core_api_key}"},
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, r in enumerate(data.get("results") or []):
            title = r.get("title")
            if not title:
                continue
            authors: list[str] = []
            for a in r.get("authors") or []:
                name = a.get("name") if isinstance(a, dict) else a
                if name:
                    authors.append(name)
            year = None
            try:
                year = int(r.get("yearPublished")) if r.get("yearPublished") else None
            except (TypeError, ValueError):
                year = None
            doi = r.get("doi")
            url = r.get("downloadUrl") or (f"https://doi.org/{doi}" if doi else None)
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=r.get("abstract") or None,
                    url=url,
                    doi=doi,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
