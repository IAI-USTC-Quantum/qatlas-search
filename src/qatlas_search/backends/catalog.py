"""QuantumAtlas catalog backend — papers already registered in qatlasd.

Calls ``GET {server_url}/api/papers`` on the configured qatlasd server — the
paginated papers-list endpoint (``internal/routes/papers_list.go`` in the main
repo). Query parameters are ``q`` (title substring filter) and ``per_page``
(capped at 100 server-side); the response is::

    {"items": [{"paper_id": "qa_...", "arxiv_id": ..., "doi": ...,
                "title": ..., "status": ..., "has_pdf": ..., "has_md": ...,
                "image_count": ..., "created_at": ..., "updated_at": ...}],
     "total": int, "page": int, "per_page": int}

The list payload carries no authors / year / abstract / citation count, so
those :class:`~qatlas_search.models.Paper` fields stay ``None`` rather than
being faked — the ranker reasons about absence correctly.

``server_url`` / ``token`` come straight from :class:`Settings` (the
``search:`` section of the YAML config); without both, ``available()`` is
False and the backend is never selected. Any failure (server unreachable,
non-2xx) degrades gracefully to zero results with ``last_error`` set — never
an exception.
"""

from __future__ import annotations

from qatlas_search.backends.base import COST_FAST, Backend, request_with_retry
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery


class CatalogBackend(Backend):
    name = "catalog"
    label = "Catalog (QuantumAtlas)"
    requires_key = False  # degrades gracefully; usefulness depends on config
    cost_tier = COST_FAST  # single HTTP call to qatlasd

    def available(self, settings: Settings) -> bool:
        return bool(settings.server_url and settings.token)

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        base = (settings.server_url or "").rstrip("/")
        token = settings.token
        if not (base and token):
            return []
        try:
            resp = request_with_retry(
                "GET",
                f"{base}/api/papers",
                settings=settings,
                params={"q": query.text, "per_page": query.max_results},
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"server: {type(exc).__name__}: {exc}"
            return []
        return self._parse(data, base)

    @staticmethod
    def _to_paper(item: dict, rank: int, base: str) -> Paper | None:
        title = item.get("title")
        if not title:
            return None
        arxiv_id = item.get("arxiv_id")
        return Paper(
            title=title,
            arxiv_id=arxiv_id,
            doi=item.get("doi"),
            url=f"{base}/abs/{arxiv_id}" if arxiv_id else None,
            source="catalog",
            raw_rank=rank,
        )

    def _parse(self, data: dict, base: str) -> list[Paper]:
        out: list[Paper] = []
        for rank, item in enumerate(data.get("items", []) or [], 1):
            paper = self._to_paper(item, rank, base)
            if paper:
                out.append(paper)
        return out
