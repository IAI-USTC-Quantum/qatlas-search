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

which is flattened onto the same ``agent_*`` fields at load time.

No env vars, no ``.env``. Tests construct ``Settings(...)`` directly or pass an
explicit path list to :func:`get_settings`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel


class Settings(BaseModel):
    # --- third-party API keys (all optional; arXiv/OpenAlex/Crossref need none) ---
    semantic_scholar_api_key: Optional[str] = None

    # Contact emails opt into the OpenAlex / Crossref "polite pool" (faster,
    # more reliable). Strongly recommended but not required.
    openalex_email: Optional[str] = None
    crossref_email: Optional[str] = None

    # --- catalog backend: qatlasd base URL + bearer token ---
    server_url: Optional[str] = None
    token: Optional[str] = None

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

    # --- tool selection / budget ---
    # Comma-separated default allow-list. Crossref is off by default (noisier,
    # broad cross-discipline) but available via sources/--tools.
    default_tools: str = "arxiv,openalex,semantic_scholar,catalog"
    max_results_per_tool: int = 10
    request_timeout: float = 20.0

    # --- ranking weights (the academic prior: lexical first, citations next) ---
    weight_lexical: float = 1.0
    weight_citation: float = 0.6
    weight_recency: float = 0.2

    def default_tool_list(self) -> list[str]:
        return [t.strip() for t in self.default_tools.split(",") if t.strip()]

    def agent_configured(self) -> bool:
        """True when the agent is enabled AND fully configured (endpoint+key+model)."""
        return bool(
            self.agent_enabled
            and self.agent_base_url
            and self.agent_api_key
            and self.agent_model
        )


_FIELDS = set(Settings.model_fields)

# Nested ``agent:`` section keys -> flat Settings field names.
_AGENT_NESTED = {
    "enabled": "agent_enabled",
    "base_url": "agent_base_url",
    "api_key": "agent_api_key",
    "model": "agent_model",
    "max_tokens": "agent_max_tokens",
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
        if key == "agent" and isinstance(value, dict):
            # Flatten the nested agent section onto the agent_* fields.
            for sub_key, sub_value in value.items():
                field = _AGENT_NESTED.get(sub_key)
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
                return Settings(**_read_search_section(path))
        except Exception:
            # A broken config file degrades to defaults, not a crash loop.
            return Settings()
    return Settings()
