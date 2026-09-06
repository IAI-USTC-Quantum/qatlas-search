"""Wikipedia backend — free, no key.

MediaWiki's search API returns page titles with HTML snippet excerpts; the
snippets are stripped to plain text for the abstract and the page timestamp
supplies a year. Good for background/definitions — never for citations.
"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import quote

from qatlas_search.backends.base import CATEGORY_WEB, COST_FAST, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
_TAG_RE = re.compile(r"<[^>]+>")


def _snippet_text(snippet: Any) -> str:
    if not isinstance(snippet, str):
        return ""
    return html.unescape(_TAG_RE.sub("", snippet))


def _year(timestamp: Any) -> int | None:
    head = timestamp[:4] if isinstance(timestamp, str) else ""
    return int(head) if head.isdigit() else None


class WikipediaBackend(Backend):
    name = "wikipedia"
    label = "Wikipedia"
    category = CATEGORY_WEB
    requires_key = False
    cost_tier = COST_FAST

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        try:
            resp = self._get(
                settings,
                _WIKIPEDIA_API,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query.text,
                    "srlimit": query.max_results,
                    "format": "json",
                },
            )
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        payload = data.get("query") or {}
        for i, r in enumerate(payload.get("search") or []):
            title = r.get("title")
            if not title:
                continue
            out.append(
                Paper(
                    title=title,
                    abstract=_snippet_text(r.get("snippet")) or None,
                    year=_year(r.get("timestamp")),
                    url=f"https://en.wikipedia.org/wiki/{quote(title, safe='')}",
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
