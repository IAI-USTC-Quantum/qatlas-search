"""Serper.dev backend — Google SERP via API key.

One POST to google.serper.dev returns the organic results list (title, link,
snippet, position). No scores or citations — a plain web fallback when the
scholarly sources come up empty. The key is normally supplied per user via
qatlasd (``api_keys.serper``); ``search.serper_api_key`` in the YAML is the
server-level fallback.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_WEB, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_SERPER_SEARCH = "https://google.serper.dev/search"


class SerperBackend(Backend):
    name = "serper"
    label = "Google (Serper)"
    category = CATEGORY_WEB
    requires_key = True
    key_setting = "serper_api_key"
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._post(
                settings,
                _SERPER_SEARCH,
                json={"q": query.text, "num": query.max_results},
                headers={"X-API-KEY": settings.serper_api_key},
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, r in enumerate(data.get("organic") or []):
            title = r.get("title")
            if not title:
                continue
            out.append(
                Paper(
                    title=title,
                    abstract=r.get("snippet") or None,
                    url=r.get("link") or None,
                    source=self.name,
                    raw_rank=r.get("position") or i + 1,
                )
            )
        return out
