"""NASA ADS backend — astronomy/physics literature; API token required.

One GET against the classic ``/v1/search/query`` returns Solr docs keyed
by bibcode. Author lists can run to hundreds of names (capped here),
``doi`` wobbles between str and list, dates arrive as "2020-01-00" style
strings, and ``identifier`` mixes ``arXiv:`` ids with arXiv bibcodes. The
token (free from ui.adsabs.harvard.edu) rides a Bearer header.
"""

from __future__ import annotations

import re

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_ADS_SEARCH = "https://api.adsabs.harvard.edu/v1/search/query"
_ADS_FL = "bibcode,title,author,abstract,pub,date,citation_count,doi,identifier"
_ARXIV_PREFIX = re.compile(r"^arxiv:", re.IGNORECASE)
#: ADS docs can carry hundreds of co-authors; keep the head for display.
_MAX_AUTHORS = 15


class AdsBackend(Backend):
    name = "ads"
    label = "NASA ADS"
    category = CATEGORY_ACADEMIC
    requires_key = True
    key_setting = "ads_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _ADS_SEARCH,
                params={
                    "q": query.text,
                    "rows": query.max_results,
                    "start": 0,
                    "fl": _ADS_FL,
                },
                headers={"Authorization": f"Bearer {settings.ads_api_key}"},
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        docs = (data.get("response") or {}).get("docs") or []
        for i, r in enumerate(docs):
            title = r.get("title")
            if not title:
                continue
            authors = [
                a for a in (r.get("author") or []) if isinstance(a, str)
            ][:_MAX_AUTHORS]
            doi = r.get("doi")
            if isinstance(doi, list):
                doi = doi[0] if doi else None
            arxiv_id = None
            for ident in r.get("identifier") or []:
                if isinstance(ident, str) and "arxiv" in ident.lower():
                    arxiv_id = _ARXIV_PREFIX.sub("", ident)
                    break
            year = None
            if r.get("date"):
                try:
                    year = int(str(r["date"])[:4])
                except ValueError:
                    year = None
            url = (
                f"https://ui.adsabs.harvard.edu/abs/{r['bibcode']}"
                if r.get("bibcode")
                else None
            )
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=r.get("abstract") or None,
                    venue=r.get("pub") or None,
                    citations=r.get("citation_count"),
                    url=url,
                    doi=doi,
                    arxiv_id=arxiv_id,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
