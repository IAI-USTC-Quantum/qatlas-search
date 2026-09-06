"""Brave Search backend — web SERP, API key required.

One GET against Brave's independent index; ``web.results`` carries title /
url / description per hit. The key is normally supplied per user via qatlasd
(``api_keys.brave``); ``search.brave_api_key`` in the YAML is the
server-level fallback.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_WEB, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_BRAVE_SEARCH = "https://api.search.brave.com/res/v1/web/search"


class BraveBackend(Backend):
    name = "brave"
    label = "Brave Search"
    category = CATEGORY_WEB
    requires_key = True
    key_setting = "brave_api_key"
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _BRAVE_SEARCH,
                params={"q": query.text, "count": query.max_results},
                headers={
                    "X-Subscription-Token": settings.brave_api_key,
                    "Accept": "application/json",
                },
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        web = data.get("web") or {}
        for i, r in enumerate(web.get("results") or []):
            title = r.get("title")
            if not title:
                continue
            out.append(
                Paper(
                    title=title,
                    abstract=r.get("description") or None,
                    url=r.get("url") or None,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
