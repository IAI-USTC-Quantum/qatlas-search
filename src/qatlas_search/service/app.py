"""FastAPI app: multi-source search + optional LLM conclusion, over HTTP.

Wire contract::

    POST /v1/search
      request:  {"query": str, "max_results": int = 10,
                 "sources": [str] | null, "agent": bool = false,
                 "ranking": "auto" | null}
      response: {"hits": [{title, authors, year, doi, arxiv_id, url,
                           venue, citations, source, score, score_detail}],
                 "conclusion": str | null,
                 "ranking": {"source": "llm"|"default",
                             "weights": {weight_lexical, weight_citation,
                                         weight_recency} | null},
                 "usage": {"llm_tokens": int},
                 "errors": {backend|intent|agent: msg}}

    GET /healthz -> {"status": "ok", "agent_configured": bool,
                     "backends": {name: ready bool}}

    GET /v1/admin/manifest -> config sections + current values (secrets masked)
    PUT /v1/admin/config   -> persist updates into the loaded YAML config

Auth: when ``settings.service_token`` is set, ``/v1/search`` and
``/v1/admin/*`` require a matching ``Authorization: Bearer <token>`` header
(the value matches qatlasd's ``search.remote.token`` — qatlasd terminates
user auth / metering and presents this shared token). ``/healthz`` stays
open for load-balancer probes.

The pipeline is deliberately thin: fan out to the selected available backends
(``engine.run_direct``), cap the merged hits at ``max_results``, and — only
when ``agent`` is true — ask ``agent.conclude`` for a one-paragraph conclusion.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from qatlas_search import __version__
from qatlas_search.agent import conclude
from qatlas_search.backends import all_backends, select_backends
from qatlas_search.config import Settings, get_settings
from qatlas_search.engine import run_direct
from qatlas_search.intent import extract_weights
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.service.admin import register_admin_routes

_MAX_RESULTS_CAP = 100


class SearchRequest(BaseModel):
    query: str
    max_results: int = 10
    sources: Optional[list[str]] = None
    agent: bool = False
    # "auto" = extract ranking weights (θ) from the query with one LLM call,
    # run concurrently with the backend fan-out; absent = code defaults.
    ranking: Optional[str] = None


def _hit_dict(p: Paper) -> dict:
    # Emit the score AS the sum of its (rounded) components so the wire
    # invariant sum(score_detail.values()) == score holds to the last
    # displayed digit (a consumer summing the raw floats sees <=1 ulp of
    # binary-rounding noise; rounding that sum to 4dp lands exactly on score).
    detail = {k: round(v, 4) for k, v in (p.score_detail or {}).items()}
    return {
        "title": p.title,
        "abstract": p.abstract,
        "authors": p.authors,
        "year": p.year,
        "doi": p.doi,
        "arxiv_id": p.arxiv_id,
        "url": p.url,
        "venue": p.venue,
        "citations": p.citations,
        "source": p.source,
        "score": round(sum(detail.values()), 4) if detail else round(p.score, 4),
        "score_detail": detail or None,
    }


def create_app(
    settings: Optional[Settings] = None,
    config_path: Optional[Path] = None,
) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="qatlas-search", version=__version__)

    def _check_token(authorization: Optional[str]) -> None:
        if settings.service_token and authorization != f"Bearer {settings.service_token}":
            raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    def _status() -> dict:
        return {
            "agent_configured": settings.agent_configured(),
            "backends": {b.name: b.available(settings) for b in all_backends()},
        }

    @app.post("/v1/search")
    def search(req: SearchRequest, authorization: Optional[str] = Header(default=None)):
        _check_token(authorization)
        if req.ranking not in (None, "auto"):
            raise HTTPException(status_code=400, detail="ranking must be 'auto'")
        max_results = min(max(req.max_results, 1), _MAX_RESULTS_CAP)
        names = req.sources if req.sources is not None else settings.default_tool_list()
        backends = select_backends(names, settings, only_available=True)

        weights_provider = None
        if req.ranking == "auto":
            # The provider runs inside run_direct's pool, concurrently with
            # the backend fan-out (engine.py), so it adds no serial latency.
            weights_provider = lambda: extract_weights(req.query, settings)  # noqa: E731

        query = SearchQuery.parse(req.query, max_results=settings.max_results_per_tool)
        outcome = run_direct(query, backends, settings, weights_provider)
        hits = outcome.papers[:max_results]

        if req.ranking == "auto" and outcome.weights is not None:
            ranking = {"source": "llm", "weights": outcome.weights.model_dump()}
        else:
            # Absent request, unconfigured/failing LLM — either way the
            # code-default weights scored the hits (reason, if any, is in
            # errors["intent"]).
            ranking = {"source": "default", "weights": None}

        errors = dict(outcome.errors)
        conclusion: Optional[str] = None
        llm_tokens = 0
        if req.agent:
            try:
                conclusion, llm_tokens = conclude(req.query, hits, settings)
                if conclusion is None and settings.agent_configured():
                    # Configured but failed: surface it instead of a silent null.
                    errors["agent"] = "agent conclusion unavailable"
            except Exception as exc:  # noqa: BLE001 - conclude() never raises; belt and suspenders
                errors["agent"] = f"{type(exc).__name__}: {exc}"

        return {
            "hits": [_hit_dict(p) for p in hits],
            "conclusion": conclusion,
            "ranking": ranking,
            "usage": {"llm_tokens": llm_tokens},
            "errors": errors,
        }

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", **_status()}

    register_admin_routes(
        app,
        settings=settings,
        check_token=_check_token,
        status=_status,
        config_path=config_path,
    )

    return app


# Module-level app for ``uvicorn qatlas_search.service.app:app``.
app = create_app()
