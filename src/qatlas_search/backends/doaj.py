"""DOAJ backend — free, no key.

Directory of Open Access Journals article metadata, with full abstracts.
The v2 API takes the query term percent-encoded in the URL path (there is
no query-parameter form), pagination via ``page``/``pageSize``.
"""

from __future__ import annotations

from urllib.parse import quote

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_DOAJ_SEARCH = "https://doaj.org/api/v2/search/articles/"


class DoajBackend(Backend):
    name = "doaj"
    label = "DOAJ"
    category = CATEGORY_ACADEMIC
    requires_key = False
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        url = _DOAJ_SEARCH + quote(query.text, safe="")
        params = {"pageSize": query.max_results, "page": 1}
        try:
            resp = self._get(settings, url, params=params)
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, r in enumerate(data.get("results") or []):
            bib = r.get("bibjson") or {}
            title = bib.get("title")
            if not title:
                continue
            authors = []
            for a in bib.get("author") or []:
                name = a.get("name") if isinstance(a, dict) else None
                if isinstance(name, str) and name.strip():
                    authors.append(name.strip())
            year = None
            try:
                year = int(bib.get("year")) if bib.get("year") else None
            except (TypeError, ValueError):
                year = None
            journal = bib.get("journal")
            venue = journal.get("title") if isinstance(journal, dict) else None
            doi = None
            for ident in bib.get("identifier") or []:
                if isinstance(ident, dict) and ident.get("type") == "doi":
                    doi = ident.get("id")
                    break
            url = None
            links = bib.get("link") or []
            for link in links:
                if isinstance(link, dict) and link.get("type") == "fulltext":
                    url = link.get("url")
                    break
            if not url and links and isinstance(links[0], dict):
                url = links[0].get("url")
            if not url and doi:
                url = "https://doi.org/" + str(doi)
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=bib.get("abstract") or None,
                    venue=venue or None,
                    citations=None,
                    url=url,
                    doi=doi,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
