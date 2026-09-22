"""Admin endpoints proxied by qatlasd's management UI.

Wire contract::

    GET /v1/admin/manifest
      response: {"title", "version",
                 "status": {"agent_configured": bool, "backends": {name: bool}},
                 "sections": [{"key", "title", "description",
                               "fields": [{"key", "label", "type", "description",
                                           "value", "secret"}]}]}

    PUT /v1/admin/config
      request:  {"updates": {field: value}}
      response: {"applied": [field], "restart_required": true}

Both endpoints share the bearer-token guard of ``/v1/search``. Secret fields
(``token``, ``service_token``, ``rag_token``, ``*_api_key``) are masked in the
manifest and a masked/null/empty value in an update means "leave unchanged".
Updates are persisted into the YAML file the running process loaded (nested
``agent.*`` / ``rag.*`` fields go back into their subsections); a restart is
required for changes to take effect.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable, Optional, get_args

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, TypeAdapter, ValidationError

from qatlas_search import __version__
from qatlas_search.config import (
    Settings,
    get_config_path,
    write_config_updates,
)

_SECRET_MASK = "••••••••"


def _is_secret(key: str) -> bool:
    return key in ("token", "service_token", "rag_token") or key.endswith("_api_key")


def _base_type(annotation: Any) -> Any:
    args = [a for a in get_args(annotation) if a is not type(None)]
    return args[0] if args else annotation


def _allows_none(annotation: Any) -> bool:
    return type(None) in get_args(annotation)


def _field_kind(annotation: Any) -> str:
    base = _base_type(annotation)
    if base is bool:
        return "bool"
    if base is int:
        return "int"
    if base is float:
        return "float"
    return "str"


# Curated grouping/ordering; fields not listed here fall back to "general".
_SECTIONS = [
    ("general", "General", "Service behaviour and request budget.", [
        "service_port", "default_tools", "max_results_per_tool", "request_timeout", "search_timeout",
    ]),
    ("backends", "Backends", "Third-party data sources, the qatlasd catalog, and qatlas-rag.", [
        "semantic_scholar_api_key", "openalex_api_key", "openalex_email",
        "crossref_email", "pubmed_api_key", "core_api_key", "ads_api_key",
        "springer_api_key", "ieee_api_key", "scopus_api_key", "searxng_url",
        "server_url", "token", "rag_enabled", "rag_url", "rag_token",
        "rag_timeout",
    ]),
    ("web", "Web engines", "General-purpose web search backends (per-user keys are the norm).", [
        "tavily_api_key", "exa_api_key", "serper_api_key", "brave_api_key",
        "kagi_api_key",
    ]),
    ("agent", "Agent", "Optional LLM conclusion over the top hits (OpenAI-compatible).", [
        "agent_enabled", "agent_base_url", "agent_api_key", "agent_model",
        "agent_max_tokens",
    ]),
    ("scoring", "Scoring", "Optional scorer generation; reuses agent_base_url, agent_api_key and agent_model independently of agent_enabled. Disabled by default; bounded resource budgets.", [
        "scorer_generation_enabled", "scorer_generation_max_concurrency",
        "scorer_search_max_concurrency", "scorer_generation_timeout",
        "scorer_generation_max_tokens", "scorer_generation_total_tokens",
        "scorer_generation_max_response_bytes",
    ]),
]

_FIELD_SECTION = {f: s for s, _, _, fields in _SECTIONS for f in fields}

# key -> (label, description); unlisted fields get a humanized key and "".
_FIELD_META = {
    "semantic_scholar_api_key": ("Semantic Scholar API key", "Raises the Semantic Scholar rate limit; qatlasd injects per-user keys at request time."),
    "openalex_api_key": ("OpenAlex API key", "Free account key; raises OpenAlex's anonymous daily budget. Per-user keys take precedence."),
    "openalex_email": ("OpenAlex email", "Contact email for the OpenAlex polite pool."),
    "crossref_email": ("Crossref email", "Contact email for the Crossref polite pool."),
    "pubmed_api_key": ("PubMed API key", "Optional; raises NCBI's per-IP rate limit from 3 to 10 req/s."),
    "core_api_key": ("CORE API key", "CORE v3 key. Server fallback; per-user keys are injected by qatlasd."),
    "ads_api_key": ("NASA ADS token", "Free ADS account token. Server fallback; per-user keys are injected by qatlasd."),
    "springer_api_key": ("Springer Nature API key", "Free key from dev.springernature.com. Server fallback for per-user keys."),
    "ieee_api_key": ("IEEE Xplore API key", "Free IEEE developer key. Server fallback for per-user keys."),
    "scopus_api_key": ("Scopus (Elsevier) API key", "Elsevier developer key; entitlement depends on subscription. Server fallback for per-user keys."),
    "searxng_url": ("SearXNG URL", "Self-hosted SearXNG instance base URL (JSON output must be enabled on it)."),
    "server_url": ("qatlasd URL", "Base URL of the qatlasd paper catalog backend."),
    "token": ("qatlasd token", "Bearer token for the qatlasd paper catalog backend."),
    "rag_enabled": ("RAG enabled", "Enable the qatlas-rag semantic retrieval backend."),
    "rag_url": ("qatlas-rag URL", "Base URL of the qatlas-rag retrieval service."),
    "rag_token": ("qatlas-rag token", "Bearer token for the qatlas-rag retrieval service."),
    "rag_timeout": ("qatlas-rag timeout", "Per-request timeout for qatlas-rag in seconds (falls back to request_timeout)."),
    "tavily_api_key": ("Tavily API key", "Web search; free 1,000 credits/month. Server fallback for per-user keys."),
    "exa_api_key": ("Exa API key", "Neural web search; $10 free credits/month. Server fallback for per-user keys."),
    "serper_api_key": ("Serper API key", "Google SERP results. Server fallback for per-user keys."),
    "brave_api_key": ("Brave Search API token", "Web SERP; $5 free credits/month. Server fallback for per-user keys."),
    "kagi_api_key": ("Kagi API token", "Paid Kagi API credit. Server fallback for per-user keys."),
    "service_token": ("Service token", "Shared bearer token for /v1/search and /v1/admin/*; must match qatlasd's search.remote.token."),
    "service_port": ("Service port", "Port the service listens on."),
    "agent_enabled": ("Agent enabled", "Enable the optional LLM conclusion over the top hits."),
    "agent_base_url": ("Agent base URL", "OpenAI-compatible endpoint base (…/v1)."),
    "agent_api_key": ("Agent API key", "API key for the LLM endpoint."),
    "agent_model": ("Agent model", "Model name for the LLM conclusion."),
    "agent_max_tokens": ("Agent max tokens", "Completion token budget for the LLM conclusion."),
    "scorer_generation_enabled": ("Scorer generation enabled", "Opt in to scorer generation using agent_base_url, agent_api_key and agent_model; does not require agent_enabled."),
    "scorer_generation_max_concurrency": ("Scorer generation concurrency", "Maximum concurrent generation calls (1–32; default 2)."),
    "scorer_search_max_concurrency": ("Scorer search concurrency", "Maximum concurrent scorer searches (1–64; default 4)."),
    "scorer_generation_timeout": ("Scorer generation timeout", "Generation timeout in seconds (1–120; default 30)."),
    "scorer_generation_max_tokens": ("Scorer completion tokens", "Maximum output tokens per completion (64–4096; default 1024)."),
    "scorer_generation_total_tokens": ("Scorer total tokens", "Total input + output token budget for scorer generation (1024–65536; default 16384)."),
    "scorer_generation_max_response_bytes": ("Scorer response bytes", "Maximum bytes per generation response (1024–262144; default 65536)."),
    "default_tools": ("Default tools", "Comma-separated default backend allow-list."),
    "max_results_per_tool": ("Max results per tool", "Per-backend result budget."),
    "request_timeout": ("Request timeout", "Network and per-stage wait limit in seconds; retries share the stage budget (default 20)."),
    "search_timeout": ("Search time budget", "Total network waiting budget for fan-out, reinjection and conclusion (default 50s). Keep below qatlasd's remote timeout with headroom for ranking and minting."),
}


def _field_manifest(key: str, settings: Settings) -> dict:
    field = Settings.model_fields[key]
    label, description = _FIELD_META.get(
        key, (key.replace("_", " ").capitalize(), "")
    )
    secret = _is_secret(key)
    value = getattr(settings, key)
    if secret:
        value = _SECRET_MASK if value else None
    return {
        "key": key,
        "label": label,
        "type": _field_kind(field.annotation),
        "description": description,
        "value": value,
        "secret": secret,
    }


def build_manifest(settings: Settings, status: dict) -> dict:
    """Config schema + current (masked) values, grouped into sections."""
    grouped: dict[str, list[dict]] = {key: [] for key, _, _, _ in _SECTIONS}
    for key in Settings.model_fields:
        grouped.setdefault(_FIELD_SECTION.get(key, "general"), []).append(
            _field_manifest(key, settings)
        )
    return {
        "title": "qatlas-search",
        "version": __version__,
        "status": status,
        "sections": [
            {"key": key, "title": title, "description": description,
             "fields": grouped.get(key, [])}
            for key, title, description, _ in _SECTIONS
        ],
    }


class ConfigUpdate(BaseModel):
    updates: dict[str, Any]


def _validate_value(key: str, value: Any) -> Any:
    """Type-check against the Settings field; returns the value to persist.

    ``None``/``""`` on an optional string field clears it (removed from YAML);
    on a required field it is rejected.
    """
    annotation = Settings.model_fields[key].annotation
    kind = _field_kind(annotation)
    if kind == "bool":
        if isinstance(value, bool):
            return value
        raise HTTPException(400, detail=f"{key} expects a bool")
    if kind == "int":
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise HTTPException(400, detail=f"{key} expects an int")
    if kind == "float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                number = float(value)
            except OverflowError as exc:
                raise HTTPException(400, detail=f"{key} expects a finite float") from exc
            if not math.isfinite(number):
                raise HTTPException(400, detail=f"{key} expects a finite float")
            return number
        raise HTTPException(400, detail=f"{key} expects a float")
    if value is None or value == "":
        if _allows_none(annotation):
            return None
        raise HTTPException(400, detail=f"{key} is required")
    if isinstance(value, str):
        return value
    raise HTTPException(400, detail=f"{key} expects a string")


def _normalize_updates(updates: dict[str, Any]) -> dict[str, Any]:
    """Filter no-op secrets and type-check the rest; 400 on any violation."""
    normalized: dict[str, Any] = {}
    for key, value in updates.items():
        if key not in Settings.model_fields:
            raise HTTPException(400, detail=f"unknown config key: {key}")
        if _is_secret(key) and (value is None or value == "" or value == _SECRET_MASK):
            continue  # masked / empty secret means "leave unchanged"
        value = _validate_value(key, value)
        # Keep the strict admin type contract above, then apply the Settings
        # field's Pydantic bounds rather than maintaining duplicate limits.
        field = Settings.model_fields[key]
        try:
            normalized[key] = TypeAdapter(field.rebuild_annotation()).validate_python(value)
        except ValidationError as exc:
            # Do not echo submitted values, which may include credentials.
            raise HTTPException(400, detail=f"{key} violates its configured bounds") from exc
    return normalized


def register_admin_routes(
    app: FastAPI,
    *,
    settings: Settings,
    check_token: Callable[[Optional[str]], None],
    status: Callable[[], dict],
    config_path: Optional[Path] = None,
) -> None:
    """Mount ``/v1/admin/manifest`` and ``/v1/admin/config`` on ``app``.

    ``check_token``/``status`` are the same callables ``/v1/search`` and
    ``/healthz`` use. ``config_path`` pins the YAML file to write to (tests);
    the default resolves the file the process actually loaded.
    """

    @app.get("/v1/admin/manifest")
    def admin_manifest(authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return build_manifest(settings, status())

    @app.put("/v1/admin/config")
    def admin_config(
        req: ConfigUpdate, authorization: Optional[str] = Header(default=None)
    ):
        check_token(authorization)
        updates = _normalize_updates(req.updates)
        if not updates:
            return {"applied": [], "restart_required": True}
        path = config_path if config_path is not None else get_config_path()
        if path is None or not path.is_file():
            raise HTTPException(
                500, detail="no config file found to persist updates into"
            )
        try:
            applied = write_config_updates(updates, path)
        except OSError as exc:
            raise HTTPException(
                500, detail=f"cannot write config file {path}: {exc}"
            ) from exc
        return {"applied": applied, "restart_required": True}
