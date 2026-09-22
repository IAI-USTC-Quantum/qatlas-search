"""Optional LLM ranking-intent extraction: query → ScoringWeights (θ).

The mild half of the "ranking as functional" idea (the archived radical
version lives in qatlas-search分析/排序泛函提案（未来升级方向）.md): the
platform still owns the scoring *function* and its signal vocabulary —
``qatlas_search.scoring`` remains the single source of ``paper.score`` —
while the LLM only chooses parameter values (θ) for one request, inside a
hard-clamped cage. There is no programmable surface here.

Talks to the same OpenAI-compatible endpoint as the conclusion agent
(``agent_*`` settings, plain ``requests``). **Never raises** and never
blocks the search: any failure (unconfigured, network, malformed payload)
returns ``(None, reason)`` so scoring falls back to the code-default
weights and the caller can record ``errors["intent"]``.
"""

from __future__ import annotations

import json
from typing import Optional

import requests

from qatlas_search.budget import network_timeout
from qatlas_search.config import Settings
from qatlas_search.scoring import ScoringWeights

# The cage: θ may only move each weight inside these bounds, and lexical
# keeps a floor so a bad extraction cannot turn the lexical-first search
# into a pure citation/recency sort.
_W_MIN = 0.0
_W_MAX = 2.0
_LEXICAL_FLOOR = 0.3
_DEFAULTS = ScoringWeights()

_SYSTEM_PROMPT = (
    "You tune an academic-paper ranking function for ONE query. It scores "
    "each paper as: weight_lexical * term/phrase match + weight_citation * "
    "log-citations + weight_recency * newness (plus a small fixed "
    "cross-source bonus you cannot tune). Defaults: lexical=1.0, "
    "citation=0.6, recency=0.2. Adjust ONLY when the query expresses a "
    "clear preference — e.g. 'latest advances/最新进展' → recency up, "
    "citation down; 'seminal/奠基性' → citation up, recency down; "
    "'survey/综述' → citation up. Output STRICT JSON with exactly the keys "
    '{"weight_lexical": <float>, "weight_citation": <float>, '
    '"weight_recency": <float>} and nothing else. When in doubt, return '
    "the defaults."
)


def _clamp(value: object, default: float) -> float:
    """Coerce to a bounded float; any problem falls back to the default."""
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):  # NaN / inf guards
        return default
    return min(max(v, _W_MIN), _W_MAX)


def _weights_from_payload(data: object) -> ScoringWeights:
    """Validate + clamp an LLM payload into ScoringWeights.

    Unknown keys are ignored; missing keys keep the code defaults.
    """
    raw = data if isinstance(data, dict) else {}
    return ScoringWeights(
        weight_lexical=max(
            _clamp(raw.get("weight_lexical", _DEFAULTS.weight_lexical), _DEFAULTS.weight_lexical),
            _LEXICAL_FLOOR,
        ),
        weight_citation=_clamp(
            raw.get("weight_citation", _DEFAULTS.weight_citation), _DEFAULTS.weight_citation
        ),
        weight_recency=_clamp(
            raw.get("weight_recency", _DEFAULTS.weight_recency), _DEFAULTS.weight_recency
        ),
    )


def extract_weights(
    query: str, settings: Settings
) -> tuple[Optional[ScoringWeights], Optional[str]]:
    """Return ``(weights, None)`` on success or ``(None, reason)`` on failure.

    Never raises and never performs a request unless the LLM endpoint is
    fully configured (``settings.agent_configured()``).
    """
    if not settings.agent_configured():
        return None, "llm endpoint not configured"
    try:
        resp = requests.post(
            f"{settings.agent_base_url.rstrip('/')}/chat/completions",  # type: ignore[union-attr]
            headers={"Authorization": f"Bearer {settings.agent_api_key}"},
            json={
                "model": settings.agent_model,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": query},
                ],
                # Reuse the conclusion agent's budget: reasoning-style models
                # spend tokens on hidden reasoning before the JSON, so a tiny
                # cap yields an empty content payload.
                "max_tokens": settings.agent_max_tokens,
                "temperature": 0,
            },
            timeout=network_timeout(settings.request_timeout),
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        content = (choices[0].get("message") or {}).get("content") if choices else None
        if not content or not content.strip():
            return None, "empty llm response"
        # Tolerate markdown fences / stray text around the JSON object.
        text = content.strip()
        if "{" in text and "}" in text:
            text = text[text.index("{") : text.rindex("}") + 1]
        return _weights_from_payload(json.loads(text)), None
    except Exception as exc:  # noqa: BLE001 - intent extraction is best-effort
        return None, f"{type(exc).__name__}: {exc}"
