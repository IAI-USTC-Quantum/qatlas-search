"""Europe PMC backend — free, no key.

One JSON call covering PubMed/MEDLINE, PMC full text and life-science
preprints, with abstracts (``resultType=core``), citation counts and
DOIs. Cursor pagination exists (``cursorMark``/``nextCursorMark``) but a
single first page is all the search surface needs.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_EUROPEPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


class EuropePmcBackend(Backend):
    name = "europepmc"
    label = "Europe PMC"
    category = CATEGORY_ACADEMIC
    requires_key = False
    cost_tier = COST_MEDIUM  # core records carry full abstracts

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        params = {
            "query": query.text,
            "format": "json",
            "resultType": "core",
            "pageSize": query.max_results,
            "cursorMark": "*",
        }
        try:
            resp = self._get(settings, _EUROPEPMC_SEARCH, params=params)
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        results = (data.get("resultList") or {}).get("result") or []
        for i, r in enumerate(results):
            title = r.get("title")
            if not title:
                continue
            year = None
            try:
                year = int(r.get("pubYear")) if r.get("pubYear") else None
            except (TypeError, ValueError):
                year = None
            authors = [
                a.strip()
                for a in (r.get("authorString") or "").split(",")
                if a.strip()
            ]
            url = None
            src = r.get("source")
            rid = r.get("id")
            if src and rid:
                url = f"https://europepmc.org/article/{src}/{rid}"
            elif r.get("doi"):
                url = "https://doi.org/" + str(r["doi"])
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=r.get("abstractText") or None,
                    venue=r.get("journalTitle") or None,
                    citations=r.get("citedByCount"),
                    url=url,
                    doi=r.get("doi"),
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
