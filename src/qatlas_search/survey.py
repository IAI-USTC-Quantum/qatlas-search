"""Bounded, replayable query planning and rule-based academic search."""

from __future__ import annotations

import json
import unicodedata
from typing import Literal
from pydantic import BaseModel, Field, model_validator
from pydantic_core import PydanticCustomError
import requests
from .backends import select_backends
from .engine import run_multi
from .intent import _weights_from_payload
from .models import SearchQuery
from .ranking import rank


class Rules(BaseModel):
    authors: list[str] = Field(default_factory=list, max_length=20)
    venues: list[str] = Field(default_factory=list, max_length=20)
    year_from: int | None = Field(default=None, ge=1600, le=2100)
    year_to: int | None = Field(default=None, ge=1600, le=2100)
    min_citations: int | None = Field(default=None, ge=0)
    sort: Literal["relevance", "newest", "citations"] = "relevance"

    @model_validator(mode="after")
    def years(self):
        if self.year_from and self.year_to and self.year_from > self.year_to:
            raise ValueError("invalid year interval")
        return self

    def matches(self, paper):
        def norm(s):
            return "".join(
                c for c in unicodedata.normalize("NFKD", s.casefold()) if c.isalnum()
            )
        if self.authors and not (
            {norm(a) for a in self.authors} & {norm(a) for a in paper.authors}
        ):
            return False
        if self.venues and norm(paper.venue or "") not in {
            norm(v) for v in self.venues
        }:
            return False
        if self.year_from and (paper.year is None or paper.year < self.year_from):
            return False
        if self.year_to and (paper.year is None or paper.year > self.year_to):
            return False
        if self.min_citations is not None and (
            paper.citations is None or paper.citations < self.min_citations
        ):
            return False
        return True


class SurveyRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=4000)
    queries: list[str] = Field(default_factory=list, max_length=6)
    rules: Rules = Field(default_factory=Rules)
    sources: list[str] = Field(
        default_factory=lambda: ["semantic_scholar", "arxiv", "openalex"], max_length=32
    )
    max_results: int = Field(default=25, ge=1, le=100)
    agentic: bool = False
    api_keys: dict[str, str] = Field(default_factory=dict, exclude=True, repr=False)

    @model_validator(mode="before")
    @classmethod
    def reject_unsupported_scoring(cls, data):
        # Even null/false is an explicit use of an unsupported search option.
        # Do not silently turn a caller's scorer into the default survey ranker.
        if isinstance(data, dict):
            for field in ("ranking", "scorer", "explain"):
                if field in data:
                    raise PydanticCustomError(
                        "unsupported_survey_parameter",
                        "survey-search does not support {field}; use /v1/search",
                        {"field": field},
                    )
        return data

    @model_validator(mode="after")
    def keywords(self):
        if not self.goal.strip():
            raise ValueError("goal must not be blank")
        if any(not q.strip() or len(q) > 500 for q in self.queries):
            raise ValueError("queries must be nonempty and at most 500 characters")
        return self


def make_plan(req, settings):
    plan = {
        "queries": req.queries
        or list(
            dict.fromkeys(
                [req.goal[:500]]
                + [f"{author} {req.goal[:400]}" for author in req.rules.authors]
            )
        )[:6],
        "rules": req.rules.model_dump(),
        "planner": "explicit" if req.queries else "literal",
        "weights": None,
        "warnings": [],
        "llm_tokens": 0,
    }
    if not req.agentic:
        return plan
    if not settings.agent_configured():
        plan["warnings"].append("LLM unavailable; literal queries retained")
        return plan
    try:
        response = requests.post(
            settings.agent_base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + settings.agent_api_key},
            timeout=settings.request_timeout,
            json={
                "model": settings.agent_model,
                "temperature": 0,
                "max_tokens": settings.agent_max_tokens,
                "messages": [
                    {
                        "role": "system",
                        "content": 'Plan academic retrieval, not an answer. Return JSON {"queries":[up to 5 short search queries],"weights":{"weight_lexical":1,"weight_citation":0.6,"weight_recency":0.2}}. Expand useful synonyms. Never invent papers. User rules remain hard constraints; you cannot change them.',
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"goal": req.goal, "rules": req.rules.model_dump()}
                        ),
                    },
                ],
            },
        )
        response.raise_for_status()
        plan["llm_tokens"] = max(
            0, int(response.json().get("usage", {}).get("total_tokens", 0))
        )
        content = response.json()["choices"][0]["message"]["content"]
        payload = json.loads(content[content.index("{") : content.rindex("}") + 1])
        queries = payload.get("queries")
        if not isinstance(queries, list) or not all(
            isinstance(q, str) and 0 < len(q.strip()) <= 500 for q in queries
        ):
            raise ValueError("invalid query plan")
        plan["queries"] = list(dict.fromkeys(plan["queries"] + queries))[:6]
        plan["weights"] = _weights_from_payload(payload.get("weights")).model_dump()
        plan["planner"] = "llm"
    except Exception as exc:
        plan["warnings"].append("Planner failed: " + type(exc).__name__)
    return plan


def survey_search(req, settings):
    plan = make_plan(req, settings)
    raw = []
    runs = []
    errors = {}
    for text in plan["queries"]:
        backends = select_backends(
            req.sources, settings, only_available=True, api_keys=req.api_keys
        )
        selected = {b.name for b in backends}
        for name in req.sources:
            if name not in selected:
                errors[name] = "backend unavailable"
        query = SearchQuery.parse(
            text, max_results=min(100, settings.max_results_per_tool)
        )
        result = run_multi(query, backends, settings, req.api_keys)
        hits = [p for group in result.results.values() for p in group]
        accepted = [p for p in hits if req.rules.matches(p)]
        raw.extend(accepted)
        runs.append(
            {
                "query": text,
                "retrieved": len(hits),
                "accepted": len(accepted),
                "errors": result.errors,
            }
        )
        errors.update(result.errors)
    weights = _weights_from_payload(plan["weights"]) if plan["weights"] else None
    hits = rank(SearchQuery.parse(req.goal, max_results=req.max_results), raw, weights)
    if req.rules.sort == "newest":
        hits.sort(key=lambda p: (p.year is None, -(p.year or 0), -p.score))
    if req.rules.sort == "citations":
        hits.sort(key=lambda p: (p.citations is None, -(p.citations or 0), -p.score))
    return {
        "plan": plan,
        "usage": {"llm_tokens": plan.pop("llm_tokens", 0)},
        "hits": [p.model_dump() for p in hits[: req.max_results]],
        "queries": runs,
        "errors": errors,
        "coverage": {
            "filter_mode": "post_filter_bounded",
            "exhaustive": False,
            "query_count": len(runs),
            "note": "Rules filter fetched metadata. Missing fields do not satisfy rules; ranking is over this bounded retrieved set, not all literature.",
        },
    }
