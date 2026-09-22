"""FastAPI app: multi-source search + optional LLM conclusion, over HTTP.

Wire contract::

    POST /v1/search
      request:  {"query": str, "max_results": int = 10,
                 "sources": [str] | null, "agent": bool = false,
                 "ranking": "auto" | "scorer" | null,
                 "scorer": {"language", "filter"?, "score"} | null,
                 "explain": bool = false,
                 "mode": "fused" | "multi" = "fused",
                 "api_keys": {backend: key} | null,
                 "arxiv_id": str | null, "doi": str | null,
                 "title": str | null}
      response (mode=fused):
                 {"hits": [{title, abstract, authors, year, doi, arxiv_id,
                            url, venue, citations, source, score,
                            score_detail, raw_rank, raw_score}],
                  "conclusion": str | null,
                  "ranking": {"source": "llm"|"default",
                              "weights": {weight_lexical, weight_citation,
                                          weight_recency} | null},
                  "usage": {"llm_tokens": int},
                  "errors": {backend|intent|agent: msg}}
      response (mode=multi):
                 {"results": {backend: [hit, ...]},   # per-backend raw
                              # lists in the source's own order, NO
                              # cross-backend merge or ranking
                  "conclusion": null,
                  "usage": {"llm_tokens": 0},
                  "errors": {backend: msg}}

    GET /v1/backends -> {"backends": [{name, label, category,
                                       requires_key, user_key, available}]}

    GET /v1/scoring/capabilities -> versioned scorer grammar/features/limits
                                  plus generation_available
    POST /v1/scoring/generate -> bounded natural-language DSL compilation only

    Custom ranking: ranking.source="scorer" includes the effective program,
    hash, feature_version, as_of_year, score_scale="custom" and weights=null.
    Its hit score is finite and unrounded (not bounded to 0..1), score_detail
    is null, and explain=true adds bounded score_explanation traces.
    Explicit invalid programs fail with 413/422 and never silently fall back.

    GET /healthz -> {"status": "ok", "agent_configured": bool,
                     "backends": {name: ready bool}}

    GET /v1/admin/manifest -> config sections + current values (secrets masked)
    PUT /v1/admin/config   -> persist updates into the loaded YAML config

Auth: when ``settings.service_token`` is set, ``/v1/search``,
``/v1/backends``, ``/v1/scoring/capabilities`` and ``/v1/admin/*`` require a matching
``Authorization: Bearer <token>`` header (the value matches qatlasd's
``search.remote.token`` — qatlasd terminates user auth / metering and
presents this shared token). ``/healthz`` stays open for load-balancer
probes.

``api_keys`` carries per-user third-party keys that qatlasd decrypts and
injects on behalf of the signed-in browser user; they override the
server-level fallback for exactly the named backend. The service trusts
its caller (network-internal, shared token) and never persists them.

``arxiv_id`` / ``doi`` / ``title`` (all optional) let qatlasd forward a
search entry that carries a paper identity instead of text: an empty
``query`` with an identity runs an identity-aware lookup (arXiv ``id_list``,
OpenAlex ``filter=doi:``, Semantic Scholar ``paper/{arXiv|DOI:...}``; the
remaining backends are skipped without a call), an empty ``query`` with
only a ``title`` searches on the title — mirroring qatlasd's own
text-then-title query construction — and a request with none of the four
is rejected with 400. Older qatlasd builds send none of these fields and
get the exact previous behavior; newer ones may send them to an older
qatlas-search, which ignores unknown fields.

The pipeline is deliberately thin: fan out to the selected available
backends (``engine.run_direct`` / ``engine.run_multi``), cap the merged
hits at ``max_results`` (fused) or per-backend ``max_results`` (multi),
and — only when ``agent`` is true — ask ``agent.conclude`` for a
one-paragraph conclusion (fused mode only; multi mode has no merged top
set to conclude over).
"""

from __future__ import annotations

from datetime import date
from functools import partial
import logging
from pathlib import Path
from time import perf_counter
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from qatlas_search.survey import SurveyRequest, survey_search
from qatlas_search import __version__
from qatlas_search.agent import conclude
from qatlas_search.backends import all_backends, backend_meta, select_backends
from qatlas_search.budget import Deadline, run_calls
from qatlas_search.config import Settings, get_settings
from qatlas_search.engine import run_direct, run_multi
from qatlas_search.intent import extract_weights
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorer_generation import GenerationError, GenerationRequest, Usage, generate_scorer
from qatlas_search.service.admission import AdmissionMiddleware
from qatlas_search.service.admin import register_admin_routes
from qatlas_search.service.body_limit import SearchBodyLimitMiddleware
from qatlas_search.service.survey_validation import survey_validation_response
from qatlas_search.scorers import ScorerError, capabilities, compile_scorer

_LOG = logging.getLogger(__name__)
_MAX_RESULTS_CAP = 100
_MAX_API_KEYS = 32
_MAX_KEY_LEN = 512


class SearchRequest(BaseModel):
    # Default "" rather than required: a request with no query at all hits
    # the empty-search guard below (a clean 400) instead of a 422.
    query: str = ""
    max_results: int = 10
    sources: Optional[list[str]] = None
    agent: bool = False
    # "auto" = extract ranking weights (θ) from the query with one LLM call,
    # run concurrently with the backend fan-out; absent = code defaults.
    # (fused mode only — multi never ranks.)
    ranking: Optional[str] = None
    # Validate this object with the shared compiler after mode/auth checks, so
    # API and CLI report the same bounded errors without echoing raw inputs.
    scorer: Any = Field(default=None, description="qatlas-expr-v1 program; requires ranking=scorer")
    explain: Any = Field(default=False, description="Boolean; include scorer execution explanations")
    # "fused" (default): merge + rank across backends, one hit list.
    # "multi": one raw hit list per backend, in the source's own order.
    mode: str = "fused"
    # Per-user third-party keys injected by qatlasd (backend name -> key).
    api_keys: Optional[dict[str, str]] = None
    # Paper identity forwarded by qatlasd when a search entry has an id but
    # no text: an empty query + identity = identity-aware lookup; title is
    # the text fallback when query is empty (same text-then-title order
    # qatlasd itself uses).
    arxiv_id: Optional[str] = None
    doi: Optional[str] = None
    title: Optional[str] = None


def _sanitize_keys(raw: Optional[dict[str, str]]) -> dict[str, str]:
    """Trim, drop empties, bound the payload; at most _MAX_API_KEYS keys."""
    if not raw:
        return {}
    out: dict[str, str] = {}
    for name, key in list(raw.items())[:_MAX_API_KEYS]:
        key = (key or "").strip()
        if key:
            out[name] = key[:_MAX_KEY_LEN]
    return out


def _hit_dict(p: Paper, *, custom: bool = False, explanation: Optional[dict] = None) -> dict:
    # Emit the score AS the sum of its (rounded) components so the wire
    # invariant sum(score_detail.values()) == score holds to the last
    # displayed digit (a consumer summing the raw floats sees <=1 ulp of
    # binary-rounding noise; rounding that sum to 4dp lands exactly on score).
    detail = {k: round(v, 4) for k, v in (p.score_detail or {}).items()}
    hit = {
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
        "raw_rank": p.raw_rank,
        "raw_score": p.raw_score,
    }
    if custom:
        hit["score"] = p.score
        hit["score_detail"] = None
        if explanation is not None:
            hit["score_explanation"] = explanation
    return hit


def create_app(
    settings: Optional[Settings] = None,
    config_path: Optional[Path] = None,
) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="qatlas-search", version=__version__)
    app.add_middleware(SearchBodyLimitMiddleware, service_token=settings.service_token)
    # Starlette's last-added middleware runs first: admit before buffering,
    # parsing, or dispatching any work to the shared sync threadpool.
    app.add_middleware(
        AdmissionMiddleware, generation_limit=settings.scorer_generation_max_concurrency,
        search_limit=settings.scorer_search_max_concurrency, service_token=settings.service_token,
    )

    @app.exception_handler(ScorerError)
    async def scorer_error_handler(request, exc: ScorerError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request, exc: RequestValidationError):
        # Use the matched route, not a raw path comparison, so mounted/root_path
        # deployments get the same redaction as direct requests.
        if getattr(request.scope.get("route"), "path", None) == "/v1/scoring/generate":
            # Never serialize Pydantic's input/context (may contain private text).
            error = exc.errors()[0] if exc.errors() else {}
            loc = error.get("loc", ())
            field = loc[1] if len(loc) > 1 and loc[1] in ("query", "requirements") else "body"
            return JSONResponse(status_code=422, content={
                "detail": {"code": "invalid_request", "message": "Expected only nonempty query and requirements strings, each at most 4000 characters.", "field": field},
                "usage": {"llm_tokens": 0},
            })
        if getattr(request.scope.get("route"), "path", None) == "/v1/survey-search":
            return survey_validation_response(exc)
        return await request_validation_exception_handler(request, exc)

    def _check_token(authorization: Optional[str]) -> None:
        if settings.service_token and authorization != f"Bearer {settings.service_token}":
            raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    def _status() -> dict:
        return {
            "agent_configured": settings.agent_configured(),
            "backends": {b.name: b.available(settings) for b in all_backends()},
        }

    @app.post("/v1/survey-search")
    def survey(req: SurveyRequest, authorization: Optional[str] = Header(default=None)):
        _check_token(authorization)
        req.api_keys = _sanitize_keys(req.api_keys)
        return survey_search(req, settings)

    @app.post("/v1/search")
    def search(req: SearchRequest, authorization: Optional[str] = Header(default=None)):
        _check_token(authorization)
        search_started = perf_counter()
        deadline = Deadline.after(settings.search_timeout)
        as_of_year = date.today().year
        if type(req.explain) is not bool:
            raise ScorerError("type", "explain must be a boolean", field="explain")
        if req.ranking not in (None, "auto", "scorer"):
            raise HTTPException(status_code=400, detail="ranking must be 'auto' or 'scorer'")
        if req.mode not in ("fused", "multi"):
            raise HTTPException(status_code=400, detail="mode must be 'fused' or 'multi'")
        if req.ranking == "scorer":
            if req.scorer is None:
                raise HTTPException(status_code=400, detail="ranking=scorer requires a scorer program")
            if req.mode == "multi":
                raise HTTPException(status_code=400, detail="ranking=scorer requires mode=fused")
        elif req.scorer is not None:
            raise HTTPException(status_code=400, detail="scorer requires ranking=scorer")
        # Parse/type-check before selecting or invoking any backend/LLM.
        scorer = None
        if req.ranking == "scorer":
            compile_started = perf_counter()
            compile_result = "compile_failed"
            try:
                scorer = compile_scorer(req.scorer)
                compile_result = "ok"
            finally:
                _LOG.info("scorer_compile", extra={
                    "elapsed_ms": round((perf_counter() - compile_started) * 1000, 3),
                    "result_code": compile_result,
                })
        arxiv_id = (req.arxiv_id or "").strip() or None
        doi = (req.doi or "").strip() or None
        title = (req.title or "").strip()
        text = req.query.strip()
        if not text and not arxiv_id and not doi:
            if title:
                # qatlasd fills its query from the entry title when the text
                # is empty; honor the same fallback when the field arrives.
                text = title
            else:
                raise HTTPException(
                    status_code=400,
                    detail="empty search request: provide query, title, arxiv_id or doi",
                )
        api_keys = _sanitize_keys(req.api_keys)
        max_results = min(max(req.max_results, 1), _MAX_RESULTS_CAP)
        names = req.sources if req.sources is not None else settings.default_tool_list()
        backends = select_backends(names, settings, only_available=True, api_keys=api_keys)

        # A requested-but-dropped backend is surfaced in errors (missing key
        # or server credentials) instead of vanishing silently.
        errors: dict[str, str] = {}
        selected = {b.name for b in backends}
        for name in names:
            if name not in selected and name not in errors:
                errors[name] = "backend unavailable (missing API key or server credentials)"

        per_backend_budget = (
            min(max_results, settings.max_results_per_tool)
            if req.mode == "multi"
            else settings.max_results_per_tool
        )
        query = SearchQuery.parse(
            text, max_results=per_backend_budget, arxiv_id=arxiv_id, doi=doi
        )

        if req.mode == "multi":
            outcome = run_multi(query, backends, settings, api_keys, deadline=deadline)
            errors.update(outcome.errors)
            _LOG.info("search_completed mode=multi elapsed_ms=%.1f failed_stages=%d",
                      (perf_counter() - search_started) * 1000, len(errors))
            return {
                "results": {
                    name: [_hit_dict(p) for p in papers]
                    for name, papers in outcome.results.items()
                },
                "conclusion": None,
                "usage": {"llm_tokens": 0},
                "errors": errors,
            }

        weights_provider = None
        if req.ranking == "auto":
            # The provider runs inside run_direct's pool, concurrently with
            # the backend fan-out (engine.py), so it adds no serial latency.
            weights_provider = lambda: extract_weights(query.text, settings)  # noqa: E731

        if scorer is None:
            outcome = run_direct(query, backends, settings, api_keys, weights_provider,
                                 deadline=deadline)
        else:
            outcome = run_direct(
                query, backends, settings, api_keys,
                scorer=scorer, explain=req.explain, explain_top=max_results,
                as_of_year=as_of_year, deadline=deadline,
            )
        hits = outcome.papers[:max_results]
        if scorer is not None:
            _LOG.info("scorer_search_returned", extra={"returned_candidates": len(hits)})

        if scorer is not None:
            ranking = outcome.scorer_ranking
        elif req.ranking == "auto" and outcome.weights is not None:
            ranking = {"source": "llm", "weights": outcome.weights.model_dump()}
        else:
            # Absent request, unconfigured/failing LLM — either way the
            # code-default weights scored the hits (reason, if any, is in
            # errors["intent"]).
            ranking = {"source": "default", "weights": None}

        errors.update(outcome.errors)
        conclusion: Optional[str] = None
        llm_tokens = 0
        if req.agent and settings.agent_configured():
            started = perf_counter()
            completed, failures = run_calls(
                {"agent": partial(conclude, query.text, hits, settings)},
                Deadline.after(settings.request_timeout, parent=deadline),
            )
            errors.update(failures)
            if "agent" in completed:
                try:
                    conclusion, llm_tokens = completed["agent"]
                    if conclusion is None and settings.agent_configured():
                        errors["agent"] = "agent conclusion unavailable"
                except Exception as exc:  # noqa: BLE001 - provider contract guard
                    errors["agent"] = f"{type(exc).__name__}: {exc}"
            _LOG.info("search_stage stage=agent elapsed_ms=%.1f failed=%s",
                      (perf_counter() - started) * 1000, "agent" in errors)

        _LOG.info("search_completed mode=fused elapsed_ms=%.1f hits=%d failed_stages=%d",
                  (perf_counter() - search_started) * 1000, len(hits), len(errors))
        explanations = outcome.score_explanations or []
        return {
            "hits": [
                _hit_dict(
                    p, custom=scorer is not None,
                    explanation=explanations[i] if i < len(explanations) else None,
                )
                for i, p in enumerate(hits)
            ],
            "conclusion": conclusion,
            "ranking": ranking,
            "usage": {"llm_tokens": llm_tokens},
            "errors": errors,
        }

    @app.get("/v1/backends")
    def list_backends(authorization: Optional[str] = Header(default=None)):
        """Backend catalog for qatlasd's /api/search/backends merge: identity,
        key semantics and server-level availability. Availability here does
        NOT include per-request keys — the caller combines it with those."""
        _check_token(authorization)
        return {"backends": [backend_meta(b, settings) for b in all_backends()]}

    @app.get("/v1/scoring/capabilities")
    def scoring_capabilities(authorization: Optional[str] = Header(default=None)):
        """Versioned, key-free programming reference for callers and agents."""
        _check_token(authorization)
        return {**capabilities(), "generation_available": settings.scorer_generation_available()}

    @app.post("/v1/scoring/generate")
    async def scoring_generate(req: GenerationRequest, authorization: Optional[str] = Header(default=None)):
        # Middleware authenticates before parsing; retain defense in depth.
        if settings.service_token and authorization != f"Bearer {settings.service_token}":
            return JSONResponse(status_code=401, content={
                "detail": {"code": "unauthorized", "message": "invalid or missing bearer token"},
                "usage": {"llm_tokens": 0},
            })
        usage = Usage()
        generation_started = perf_counter()
        result_code = "cancelled"
        try:
            result = await generate_scorer(req, settings, usage)
            result_code = "ok"
            return result
        except GenerationError as exc:
            result_code = exc.detail["code"]
            return JSONResponse(status_code=exc.status_code,
                                content={"detail": exc.detail, "usage": {"llm_tokens": usage.llm_tokens}})
        except Exception:  # Do not leak upstream errors, credentials or prompts.
            result_code = "generation_failed"
            return JSONResponse(status_code=502, content={
                "detail": {"code": "generation_failed", "message": "Scorer generation failed."},
                "usage": {"llm_tokens": usage.llm_tokens},
            })
        finally:
            # Fixed low-cardinality event/code and numeric fields only. Never
            # log query, requirements, expressions, model configuration or errors.
            _LOG.info("scorer_generation", extra={
                "elapsed_ms": round((perf_counter() - generation_started) * 1000, 3),
                "llm_tokens": usage.llm_tokens, "result_code": result_code,
            })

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
