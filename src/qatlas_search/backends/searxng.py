"""SearXNG backend — self-hosted metasearch, no key.

One GET fans out to the instance's configured engines and merges the hits
(``score`` is SearXNG's fused ranking). The instance must enable JSON output
(``search.formats`` in its settings.yml). Config-gated on ``searxng_url``
instead of a key: without it the backend is unavailable and search() no-ops.
"""

from __future__ import annotations

from typing import Any

from qatlas_search.backends.base import CATEGORY_WEB, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery


def _year(value: Any) -> int | None:
    head = value[:4] if isinstance(value, str) else ""
    return int(head) if head.isdigit() else None


class SearxngBackend(Backend):
    name = "searxng"
    label = "SearXNG"
    category = CATEGORY_WEB
    requires_key = False  # gated on searxng_url instead
    cost_tier = COST_FAST

    def available(self, settings: Settings) -> bool:
        return bool(settings.searxng_url)

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        base = (settings.searxng_url or "").rstrip("/")
        if not base:
            return []
        try:
            resp = self._get(
                settings,
                f"{base}/search",
                params={"q": query.text, "format": "json", "pageno": 1},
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
                    year=_year(r.get("publishedDate")),
                    url=r.get("url") or None,
                    source=self.name,
                    raw_rank=i + 1,
                    raw_score=r.get("score"),
                )
            )
        return out
