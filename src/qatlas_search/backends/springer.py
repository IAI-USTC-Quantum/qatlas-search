"""Springer Nature backend — metadata API, free key required.

One GET against ``api.springernature.com/metadata/json`` covers Springer
and Nature journals/books; the key rides as an ``api_key`` query param.
Records nest authors under ``creators[].creator.name`` (some payloads
flatten to ``creators[].name``), links under ``url[].value``, and the
response wraps records in a ``result[]`` list that usually has one entry.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_SPRINGER_SEARCH = "https://api.springernature.com/metadata/json"


class SpringerBackend(Backend):
    name = "springer"
    label = "Springer Nature"
    category = CATEGORY_ACADEMIC
    requires_key = True
    key_setting = "springer_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _SPRINGER_SEARCH,
                params={
                    "q": query.text,
                    "api_key": settings.springer_api_key,
                    "p": query.max_results,
                    "s": 1,
                },
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        records = [
            r
            for result in data.get("result") or []
            for r in (result.get("records") or [])
        ]
        out: list[Paper] = []
        for i, r in enumerate(records):
            title = r.get("title")
            if not title:
                continue
            authors: list[str] = []
            for c in r.get("creators") or []:
                if isinstance(c, str):
                    name = c
                elif isinstance(c, dict):
                    creator = c.get("creator")
                    name = (
                        creator.get("name")
                        if isinstance(creator, dict)
                        else c.get("name")
                    )
                else:
                    name = None
                if name:
                    authors.append(name)
            venue = r.get("publicationName")
            if not venue and isinstance(r.get("journal"), dict):
                venue = r["journal"].get("name")
            year = None
            date = r.get("publicationDate") or r.get("pubDate")
            if date:
                try:
                    year = int(str(date)[:4])
                except ValueError:
                    year = None
            doi = r.get("doi")
            url = None
            urls = r.get("url")
            if isinstance(urls, list) and urls:
                first = urls[0]
                if isinstance(first, dict):
                    url = first.get("value")
                elif isinstance(first, str):
                    url = first
            url = url or (f"https://doi.org/{doi}" if doi else None)
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=r.get("abstract") or None,
                    venue=venue,
                    url=url,
                    doi=doi,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
