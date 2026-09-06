"""OpenAIRE backend — free, no key.

EU open-science aggregator publications endpoint. The JSON is a mechanical
JSON-ification of an XML schema, so element text sits under a ``"$"`` key and
repeated elements collapse to a bare dict when there is exactly one — the
module-level ``_text`` helper and the list normalizations absorb both.
"""

from __future__ import annotations

from qatlas_search.backends.base import CATEGORY_ACADEMIC, COST_MEDIUM, Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

_OPENAIRE_SEARCH = "https://api.openaire.eu/search/publications"


def _text(value: object) -> str | None:
    """Text of an OpenAIRE element: a bare str, or a dict whose payload sits
    under ``$``/``content`` (JSON-ified XML text node). Anything else -> None."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        for key in ("$", "content"):
            text = value.get(key)
            if isinstance(text, str) and text:
                return text
    return None


def _as_list(value: object) -> list:
    if isinstance(value, dict):
        return [value]
    return value if isinstance(value, list) else []


class OpenAireBackend(Backend):
    name = "openaire"
    label = "OpenAIRE"
    category = CATEGORY_ACADEMIC
    requires_key = False
    cost_tier = COST_MEDIUM

    def search(self, query: SearchQuery, settings: Settings) -> list[Paper]:
        self.last_error = None
        params = {"keywords": query.text, "size": query.max_results, "page": 1, "format": "json"}
        try:
            resp = self._get(settings, _OPENAIRE_SEARCH, params=params)
            return self._parse(resp.json())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

    def _parse(self, data: dict) -> list[Paper]:
        out: list[Paper] = []
        results = (data.get("response") or {}).get("results") or {}
        for i, r in enumerate(_as_list(results.get("result"))):
            entity = ((r.get("metadata") or {}).get("oaf:entity") or {}).get("oaf:result") or {}
            title = None
            for t in _as_list(entity.get("title")):
                title = _text(t)
                if title:
                    break
            if not title:
                continue
            authors = [a for a in (_text(c) for c in _as_list(entity.get("creator"))) if a]
            year = None
            accepted = _text(entity.get("dateofacceptance"))
            if accepted:
                try:
                    year = int(accepted[:4])
                except ValueError:
                    year = None
            doi = None
            for p in _as_list(entity.get("pid")):
                if isinstance(p, dict) and p.get("@classid") == "doi":
                    doi = _text(p)
                    break
            abstract = None
            for d in _as_list(entity.get("description")):
                abstract = _text(d)
                if abstract:
                    break
            out.append(
                Paper(
                    title=title,
                    authors=authors,
                    year=year,
                    abstract=abstract,
                    venue=None,
                    citations=None,
                    url=("https://doi.org/" + doi) if doi else None,
                    doi=doi,
                    source=self.name,
                    raw_rank=i + 1,
                )
            )
        return out
