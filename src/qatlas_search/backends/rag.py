"""qatlas-rag backend — semantic retrieval over the local paper corpus.

Calls ``POST {rag_url}/v1/retrieve`` on the independently deployed qatlas-rag
service (GPU, bge-m3 hybrid retrieval). The interface protocol is::

    POST {url}/v1/retrieve      Authorization: Bearer {token}
      request:  {"query": str, "max_results": int}
      response: {"hits": [{title, authors[], year?, doi?, arxiv_id?, url?,
                           venue?, citations?, source, score}],
                 "errors": {backend: msg}}

    GET {url}/healthz -> 200 (readiness probe on the qatlas-rag side)

The hit shape matches what the other backends emit, so hits map straight onto
:class:`~qatlas_search.models.Paper` (``source`` is forced to ``"rag"`` and
the service's own relevance ``score`` becomes ``raw_score``).

``rag_url`` / ``rag_token`` / ``rag_timeout`` come from :class:`Settings` (the
``rag:`` section of the YAML config); unless ``rag_enabled`` is set *and* both
URL and token are configured, ``available()`` is False and the backend is
never selected. Any failure (unreachable, timeout, non-2xx) degrades
gracefully to zero results with ``last_error`` set — never an exception.
"""

from __future__ import annotations

from qatlas_search.backends.base import COST_MEDIUM, Backend, request_with_retry
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery


class RagBackend(Backend):
    name = "rag"
    label = "RAG (qatlas-rag)"
    requires_key = False  # degrades gracefully; usefulness depends on config
    cost_tier = COST_MEDIUM  # GPU-side hybrid retrieval round-trip

    def available(self, settings: Settings) -> bool:
        return bool(settings.rag_enabled and settings.rag_url and settings.rag_token)

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        base = (settings.rag_url or "").rstrip("/")
        token = settings.rag_token
        if not (settings.rag_enabled and base and token):
            return []
        try:
            resp = request_with_retry(
                "POST",
                f"{base}/v1/retrieve",
                settings=settings,
                timeout=settings.rag_timeout or settings.request_timeout,
                json={"query": query.text, "max_results": query.max_results},
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"server: {type(exc).__name__}: {exc}"
            return []
        return self._parse(data)

    @staticmethod
    def _to_paper(item: dict, rank: int) -> Paper | None:
        title = item.get("title")
        if not title:
            return None
        return Paper(
            title=title,
            authors=item.get("authors") or [],
            year=item.get("year"),
            doi=item.get("doi"),
            arxiv_id=item.get("arxiv_id"),
            url=item.get("url"),
            venue=item.get("venue"),
            citations=item.get("citations"),
            source="rag",
            raw_rank=rank,
            raw_score=item.get("score"),
        )

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        for rank, item in enumerate(data.get("hits", []) or [], 1):
            paper = self._to_paper(item, rank)
            if paper:
                out.append(paper)
        return out
