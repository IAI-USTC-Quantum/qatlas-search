"""Optional LLM conclusion over a search result set.

The service pipeline is deliberately simple: multi-source fan-out, then —
when the caller asks for it — a single LLM call that writes a short academic
conclusion over the top hits. This module is that one call.

It talks to any OpenAI-compatible ``/chat/completions`` endpoint with plain
``requests`` (no openai/anthropic SDK dependency — the package stays thin),
and it **never raises**: any failure (disabled, unconfigured, network error,
malformed payload) returns ``(None, 0)`` so the caller can record
``errors["agent"]`` and still serve the hit list.
"""

from __future__ import annotations

from typing import Optional

import requests

from qatlas_search.budget import network_timeout
from qatlas_search.config import Settings
from qatlas_search.models import Paper

# How many ranked hits the model sees, and how much of each abstract.
_TOP_HITS = 10
_ABSTRACT_CHARS = 500

_SYSTEM_PROMPT = (
    "You are an academic literature-search assistant. Given a query and a "
    "ranked list of papers, write one concise conclusion paragraph: point out "
    "which works are most relevant to the query and why. Write in the same "
    "language as the query. Do not invent papers that are not in the list."
)


def _format_hits(papers: list[Paper]) -> str:
    lines: list[str] = []
    for i, p in enumerate(papers[:_TOP_HITS], 1):
        year = p.year or "----"
        cites = "?" if p.citations is None else str(p.citations)
        lines.append(f"{i}. [{year}] {p.title} (citations: {cites}, source: {p.source})")
        if p.abstract:
            abstract = " ".join(p.abstract.split())
            if len(abstract) > _ABSTRACT_CHARS:
                abstract = abstract[:_ABSTRACT_CHARS] + "..."
            lines.append(f"   Abstract: {abstract}")
    return "\n".join(lines)


def conclude(
    query: str, papers: list[Paper], settings: Settings
) -> tuple[Optional[str], int]:
    """Return ``(conclusion, total_tokens)``; ``(None, 0)`` when not produced.

    Never raises and never performs a request unless the agent is enabled AND
    fully configured (``settings.agent_configured()``).
    """
    if not settings.agent_configured():
        return None, 0
    try:
        resp = requests.post(
            f"{settings.agent_base_url.rstrip('/')}/chat/completions",  # type: ignore[union-attr]
            headers={"Authorization": f"Bearer {settings.agent_api_key}"},
            json={
                "model": settings.agent_model,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": f"Query: {query}\n\nTop hits:\n{_format_hits(papers)}",
                    },
                ],
                "max_tokens": settings.agent_max_tokens,
            },
            timeout=network_timeout(settings.request_timeout),
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        content = (choices[0].get("message") or {}).get("content") if choices else None
        tokens = (data.get("usage") or {}).get("total_tokens") or 0
        return content, int(tokens)
    except Exception:  # noqa: BLE001 - the conclusion is best-effort by design
        return None, 0
