"""Smoke tests that need no optional deps and no network."""

from __future__ import annotations

import importlib
from pathlib import Path


def test_version_exposed() -> None:
    import qatlas_search

    # Compare against the VERSION file instead of a hardcoded literal so a
    # bump that misses one of the two spots fails loudly (v0.4.0 missed
    # __init__ and this test masked it by still passing).
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    assert qatlas_search.__version__ == version_file.read_text().strip()


def test_cli_module_imports() -> None:
    mod = importlib.import_module("qatlas_search.cli")
    assert callable(mod.main)


def test_config_imports_with_defaults() -> None:
    from qatlas_search import config

    s = config.Settings()
    assert s.max_results_per_tool == 10
    assert "arxiv" in s.default_tool_list()
    assert s.semantic_scholar_api_key is None
    assert s.service_port == 8600
    assert s.agent_configured() is False


def test_registry_lists_all_backends() -> None:
    from qatlas_search.backends import all_backends, get_backend

    names = {b.name for b in all_backends()}
    assert {"arxiv", "openalex", "semantic_scholar", "crossref", "catalog"} <= names
    assert get_backend("arxiv") is not None
    assert get_backend("nope") is None


def test_free_backends_available_keyless() -> None:
    from qatlas_search.backends import get_backend
    from qatlas_search.config import Settings

    s = Settings()
    # arXiv/OpenAlex/Crossref/Semantic Scholar do not hard-require a key.
    for name in ("arxiv", "openalex", "crossref", "semantic_scholar"):
        assert get_backend(name).available(s) is True
    # The catalog backend needs qatlasd credentials.
    assert get_backend("catalog").available(s) is False


def test_service_module_imports_and_builds_app() -> None:
    from fastapi import FastAPI

    from qatlas_search.config import Settings
    from qatlas_search.service.app import create_app

    assert isinstance(create_app(Settings()), FastAPI)


def test_package_has_no_ai_sdk_dependency() -> None:
    """The LLM conclusion is a plain requests call — no agent SDK imports."""
    import sys

    importlib.import_module("qatlas_search")
    importlib.import_module("qatlas_search.engine")
    importlib.import_module("qatlas_search.cli")
    importlib.import_module("qatlas_search.agent")
    assert "pydantic_ai" not in sys.modules
    assert "claude_agent_sdk" not in sys.modules
    assert "openai" not in sys.modules
    assert "anthropic" not in sys.modules


def test_plugin_factory_shape_without_qatlas_installed() -> None:
    """The entry-point factory only imports qatlas lazily; the module itself
    must import cleanly without the qatlas client package."""
    import qatlas_search.qatlas_plugin as qp

    assert callable(qp.plugin)


def test_request_with_retry_retries_on_429_then_succeeds(monkeypatch) -> None:
    from qatlas_search.backends import base
    from qatlas_search.config import Settings

    class _Resp:
        def __init__(self, status):
            self.status_code = status
            self.headers = {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise AssertionError("should not raise on 200")

    calls = {"n": 0}

    def fake_request(method, url, **kwargs):
        calls["n"] += 1
        return _Resp(429 if calls["n"] == 1 else 200)

    monkeypatch.setattr(base.requests, "request", fake_request)
    monkeypatch.setattr(base.time, "sleep", lambda *_: None)

    resp = base.request_with_retry("GET", "http://x", settings=Settings())
    assert resp.status_code == 200
    assert calls["n"] == 2  # retried once after the 429
