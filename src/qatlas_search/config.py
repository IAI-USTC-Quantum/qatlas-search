"""Configuration for the qatlas-search service.

Standalone: unlike the old in-tree module, this package does **not** depend on
the ``qatlas`` client package. Settings come from a YAML file — the first path
that exists wins:

1. ``~/.qatlas/config.yaml``           (single-node / local dev)
2. ``/etc/qatlas-search/config.yaml``  (container mount point)

Only the top-level ``search:`` section of that file is read. A missing file,
a missing section, or an unreadable file all yield built-in defaults — config
loading never raises.

The LLM conclusion can be configured either flat (``agent_enabled``,
``agent_base_url``, ...) or as a nested ``agent:`` section::

    search:
      agent:
        enabled: true
        base_url: https://api.example.com/v1
        api_key: sk-...
        model: my-model

which is flattened onto the same ``agent_*`` fields at load time. The
``rag:`` backend section (``rag: {enabled, url, token, timeout}``) works the
same way, flattening onto ``rag_*`` fields.

No env vars, no ``.env``. Tests construct ``Settings(...)`` directly or pass an
explicit path list to :func:`get_settings`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field, ValidationError


class Settings(BaseModel):
    # --- third-party API keys (all optional; arXiv/Crossref need none) ---
    semantic_scholar_api_key: Optional[str] = None

    # Optional accelerators — these do NOT gate availability: OpenAlex now
    # meters anonymous use to a tiny daily budget (a free account key raises
    # it to $1/day) and a PubMed key raises NCBI's per-IP rate limit. Both
    # are prime candidates for per-user keys injected by qatlasd.
    openalex_api_key: Optional[str] = None
    pubmed_api_key: Optional[str] = None

    # --- key-requiring backends ---
    # Server-level fallback keys. qatlasd normally injects per-user keys at
    # request time (``api_keys`` on /v1/search); these YAML values serve
    # CLI --direct runs and as the server-wide fallback.
    core_api_key: Optional[str] = None
    ads_api_key: Optional[str] = None
    springer_api_key: Optional[str] = None
    ieee_api_key: Optional[str] = None
    scopus_api_key: Optional[str] = None
    tavily_api_key: Optional[str] = None
    exa_api_key: Optional[str] = None
    serper_api_key: Optional[str] = None
    brave_api_key: Optional[str] = None
    kagi_api_key: Optional[str] = None

    # --- self-hosted SearXNG metasearch (optional web backend) ---
    # Instance base URL; JSON output must be enabled on the instance
    # (``search.formats`` in its settings.yml).
    searxng_url: Optional[str] = None

    # Contact emails opt into the OpenAlex / Crossref "polite pool" (faster,
    # more reliable). Strongly recommended but not required.
    openalex_email: Optional[str] = None
    crossref_email: Optional[str] = None

    # --- catalog backend: qatlasd base URL + bearer token ---
    server_url: Optional[str] = None
    token: Optional[str] = None

    # --- rag backend: qatlas-rag semantic retrieval service ---
    # Off by default; needs the service URL and bearer token to be selectable.
    rag_enabled: bool = False
    rag_url: Optional[str] = None
    rag_token: Optional[str] = None
    # Per-request timeout for qatlas-rag; None falls back to request_timeout.
    rag_timeout: Optional[float] = None

    # --- service layer ---
    # Shared bearer token for /v1/search. Must match qatlasd's
    # ``search.remote.token``; empty means the endpoint is unauthenticated
    # (acceptable only on a trusted private network).
    service_token: Optional[str] = None
    service_port: int = 8600

    # --- optional LLM conclusion (OpenAI-compatible /chat/completions) ---
    agent_enabled: bool = False
    agent_base_url: Optional[str] = None
    agent_api_key: Optional[str] = None
    agent_model: Optional[str] = None
    agent_max_tokens: int = 1024

    # --- optional scoring generation (shares agent endpoint/key/model) ---
    # Independent of agent_enabled; disabled unless explicitly opted in.
    scorer_generation_enabled: bool = False
    scorer_generation_max_concurrency: int = Field(default=2, ge=1, le=32)
    scorer_search_max_concurrency: int = Field(default=4, ge=1, le=64)
    scorer_generation_timeout: float = Field(
        default=30.0, ge=1, le=120, allow_inf_nan=False
    )
    # Output limit per completion, separate from the total input+output budget.
    scorer_generation_max_tokens: int = Field(default=1024, ge=64, le=4096)
    scorer_generation_total_tokens: int = Field(default=16384, ge=1024, le=65536)
    scorer_generation_max_response_bytes: int = Field(
        default=65536, ge=1024, le=262144
    )

    # --- tool selection / budget ---
    # Comma-separated default allow-list. Crossref is off by default (noisier,
    # broad cross-discipline) but available via sources/--tools.
    default_tools: str = "arxiv,openalex,semantic_scholar,catalog"
    max_results_per_tool: int = 10
    request_timeout: float = 20.0
    # End-to-end waiting budget for /v1/search (fan-out, reinject, conclusion).
    # Leave headroom below qatlasd's default 60s for ranking, minting and delivery.
    search_timeout: float = Field(default=50.0, gt=0, le=300, allow_inf_nan=False)

    def default_tool_list(self) -> list[str]:
        return [t.strip() for t in self.default_tools.split(",") if t.strip()]

    def scorer_generation_available(self) -> bool:
        """Scoring opt-in plus nonblank shared LLM config, not agent_enabled."""
        return self.scorer_generation_enabled and all(
            value is not None and bool(value.strip())
            for value in (self.agent_base_url, self.agent_api_key, self.agent_model)
        )

    def agent_configured(self) -> bool:
        """True when the agent is enabled AND fully configured (endpoint+key+model)."""
        return bool(
            self.agent_enabled
            and self.agent_base_url
            and self.agent_api_key
            and self.agent_model
        )


_FIELDS = set(Settings.model_fields)

# Nested section keys -> flat Settings field names (``agent:`` and ``rag:``
# subsections of ``search:`` are flattened onto the ``agent_*`` / ``rag_*``
# fields at load time).
_NESTED_SECTIONS = {
    "agent": {
        "enabled": "agent_enabled",
        "base_url": "agent_base_url",
        "api_key": "agent_api_key",
        "model": "agent_model",
        "max_tokens": "agent_max_tokens",
    },
    "rag": {
        "enabled": "rag_enabled",
        "url": "rag_url",
        "token": "rag_token",
        "timeout": "rag_timeout",
    },
}


def _config_paths() -> list[Path]:
    """Candidate YAML paths, in resolution order (first existing wins)."""
    return [
        Path.home() / ".qatlas" / "config.yaml",
        Path("/etc/qatlas-search/config.yaml"),
    ]


def _coerce(value: Any) -> Any:
    """Treat an empty YAML string as unset (uniform None)."""
    return None if value == "" else value


def _read_search_section(path: Path) -> dict[str, Any]:
    """Extract the flattened ``search:`` section; {} on any problem."""
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        return {}
    section = raw.get("search") or {}
    if not isinstance(section, dict):
        return {}
    data: dict[str, Any] = {}
    for key, value in section.items():
        nested = _NESTED_SECTIONS.get(key)
        if nested is not None and isinstance(value, dict):
            # Flatten the nested section onto the corresponding flat fields.
            for sub_key, sub_value in value.items():
                field = nested.get(sub_key)
                if field is None:
                    continue
                coerced = _coerce(sub_value)
                if coerced is not None:
                    data[field] = coerced
            continue
        if key in _FIELDS:
            coerced = _coerce(value)
            if coerced is not None:
                data[key] = coerced
    return data


def get_settings(paths: Optional[list[Path]] = None) -> Settings:
    """Build :class:`Settings` from the first existing YAML config.

    ``paths`` overrides the default resolution order (tests). A missing file
    or section just yields built-in defaults — never raises.
    """
    for path in paths if paths is not None else _config_paths():
        try:
            if path.is_file():
                data = _read_search_section(path)
                if "search_timeout" in data:
                    try:
                        Settings(search_timeout=data["search_timeout"])
                    except ValidationError:
                        # A malformed new budget must not trigger the legacy
                        # whole-config fallback and discard service_token/keys.
                        # Admin/direct Settings validation remains strict.
                        data.pop("search_timeout")
                return Settings(**data)
        except Exception:
            # A broken config file degrades to defaults, not a crash loop.
            return Settings()
    return Settings()


def get_config_path(paths: Optional[list[Path]] = None) -> Optional[Path]:
    """The YAML file :func:`get_settings` would load (first existing), or None.

    Same resolution order as loading, so admin writes land in the file the
    running process actually read.
    """
    for path in paths if paths is not None else _config_paths():
        if path.is_file():
            return path
    return None


# Flat field name -> (nested section, sub key); the inverse of the load-time
# flattening, used to write updates back into the nested subsections.
_NESTED_INV = {
    field: (section, sub)
    for section, mapping in _NESTED_SECTIONS.items()
    for sub, field in mapping.items()
}


def write_config_updates(updates: dict[str, Any], path: Path) -> list[str]:
    """Persist ``updates`` into the ``search:`` section of ``path``.

    The whole file is rewritten with PyYAML, so comments and formatting are
    lost; every section other than ``search:`` is preserved verbatim.
    ``agent_*`` / ``rag_*`` fields are written back into the nested
    ``agent:`` / ``rag:`` subsections — the inverse of the load-time
    flattening — and any stale flat ``agent_*`` / ``rag_*`` keys under
    ``search:`` are removed. A value of ``None`` removes the key. Returns
    the applied keys in request order.

    Raises ``FileNotFoundError``/``OSError`` when the file is missing or not
    writable.
    """
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raw = {}
    section = raw.get("search")
    if not isinstance(section, dict):
        section = {}
        raw["search"] = section

    applied: list[str] = []
    for key, value in updates.items():
        nested = _NESTED_INV.get(key)
        if nested is not None:
            section_name, sub_key = nested
            section.pop(key, None)  # drop any stale flat key
            subsection = section.get(section_name)
            if not isinstance(subsection, dict):
                subsection = {}
                section[section_name] = subsection
            if value is None:
                subsection.pop(sub_key, None)
            else:
                subsection[sub_key] = value
        elif value is None:
            section.pop(key, None)
        else:
            section[key] = value
        applied.append(key)

    for section_name in _NESTED_SECTIONS:
        subsection = section.get(section_name)
        if isinstance(subsection, dict) and not subsection:
            del section[section_name]

    path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return applied
