"""Exa backend — neural (embedding-based) web search; API key required.

One POST returns title + url + a text excerpt (via ``contents.text``) plus
the engine's similarity score; ``publishedDate`` / ``author`` are best-effort
per hit. The key is normally supplied per user via qatlasd (``api_keys.exa``);
``search.exa_api_key`` in the YAML is the server-level fallback.
"""

from __future__ import annotations

from typing import Any

from qatlas_search.backends.base import CATEGORY_WEB, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_EXA_SEARCH = "https://api.exa.ai/search"
_EXA_MAX_CHARS = 1500


def _year(value: Any) -> int | None:
    head = value[:4] if isinstance(value, str) else ""
    return int(head) if head.isdigit() else None


class ExaBackend(Backend):
    name = "exa"
    label = "Exa"
    category = CATEGORY_WEB
    requires_key = True
    key_setting = "exa_api_key"
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._post(
                settings,
                _EXA_SEARCH,
                json={
                    "query": query.text,
                    "numResults": query.max_results,
                    "contents": {"text": {"maxCharacters": _EXA_MAX_CHARS}},
                },
                headers={"x-api-key": settings.exa_api_key},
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
            author = r.get("author")
            out.append(
                Paper(
                    title=title,
                    authors=[author] if isinstance(author, str) and author else [],
                    year=_year(r.get("publishedDate")),
                    abstract=r.get("text") or None,
                    url=r.get("url") or None,
                    source=self.name,
                    raw_rank=i + 1,
                    raw_score=r.get("score"),
                )
            )
        return out
