"""Kagi backend — paid web search, API token required.

One GET with a ``Bot`` bearer token. The ``data`` list is heterogeneous:
result entries carry title / url / snippet plus ``tbr`` (Kagi's
time-to-be-read quality signal, minutes) and sometimes ``rank``; other
entries (node summaries, meta stats) have no title+url pair and are skipped.
The key is normally supplied per user via qatlasd (``api_keys.kagi``);
``search.kagi_api_key`` in the YAML is the server-level fallback.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_WEB, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_KAGI_SEARCH = "https://kagi.com/api/v1/search"


class KagiBackend(Backend):
    name = "kagi"
    label = "Kagi"
    category = CATEGORY_WEB
    requires_key = True
    key_setting = "kagi_api_key"
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _KAGI_SEARCH,
                params={"q": query.text},
                headers={"Authorization": f"Bot {settings.kagi_api_key}"},
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for i, r in enumerate(data.get("data") or []):
            title = r.get("title")
            url = r.get("url")
            if not (title and url):
                continue
            tbr = r.get("tbr")
            out.append(
                Paper(
                    title=title,
                    abstract=r.get("snippet") or None,
                    url=url,
                    source=self.name,
                    raw_rank=i + 1,
                    raw_score=float(tbr) if isinstance(tbr, (int, float)) else None,
                )
            )
        return out
