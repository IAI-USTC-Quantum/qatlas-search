"""Tavily backend — web search for LLM/RAG workflows; API key required.

One POST returns title + url + a content excerpt per hit plus the
engine's own relevance score. Free tier: 1,000 credits/month, no card.
The key is normally supplied per user via qatlasd (``api_keys.tavily``);
``search.tavily_api_key`` in the YAML is the server-level fallback.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_WEB, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_TAVILY_SEARCH = "https://api.tavily.com/search"


class TavilyBackend(Backend):
    name = "tavily"
    label = "Tavily"
    category = CATEGORY_WEB
    requires_key = True
    key_setting = "tavily_api_key"
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._post(
                settings,
                _TAVILY_SEARCH,
                json={
                    "query": query.text,
                    "search_depth": "basic",
                    "max_results": query.max_results,
                },
                headers={"Authorization": f"Bearer {settings.tavily_api_key}"},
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
            out.append(
                Paper(
                    title=title,
                    abstract=r.get("content") or None,
                    url=r.get("url") or None,
                    source=self.name,
                    raw_rank=i + 1,
                    raw_score=r.get("score"),
                )
            )
        return out
