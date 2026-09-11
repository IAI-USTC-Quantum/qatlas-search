"""Offline tests for the server-mode subcommands: survey / multi / v2 ctx."""

from __future__ import annotations

import argparse
import json
import sys
import types
from unittest.mock import Mock

import pytest
import requests

from qatlas_search import cli


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)


def _resp(json_body, status=200):
    resp = Mock()
    resp.status_code = status
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=json_body)
    return resp


class _FakeCtx:
    def __init__(self, base="http://ctx.test", token="ctx-token"):
        self.server_base_url = base
        self.token = token


# ---------------------------------------------------------------------------
# _resolve_server: flags → ctx → fallbacks
# ---------------------------------------------------------------------------


def _server_args(**overrides) -> argparse.Namespace:
    defaults = {"server": None, "token": None}
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_resolve_server_prefers_flags_over_ctx():
    base, token = cli._resolve_server(
        _server_args(server="http://flag.test", token="flag-token"), _FakeCtx()
    )
    assert (base, token) == ("http://flag.test", "flag-token")


def test_resolve_server_falls_back_to_ctx():
    base, token = cli._resolve_server(_server_args(), _FakeCtx())
    assert (base, token) == ("http://ctx.test", "ctx-token")


def test_resolve_server_fills_gap_from_ctx():
    base, token = cli._resolve_server(_server_args(server="http://flag.test"), _FakeCtx())
    assert (base, token) == ("http://flag.test", "ctx-token")


# ---------------------------------------------------------------------------
# _server_post: pluginsupport when the qatlas client is importable
# ---------------------------------------------------------------------------


def _fake_qatlas_modules(monkeypatch, captured):
    base_pkg = types.ModuleType("qatlas")
    client_pkg = types.ModuleType("qatlas.client")
    plugins_pkg = types.ModuleType("qatlas.client.plugins")

    base_mod = types.ModuleType("qatlas.client.plugins.base")

    class CliContext:
        def __init__(self, server_base_url="", token="", request_timeout=120.0,
                     insecure=False, client_version=""):
            self.server_base_url = server_base_url
            self.token = token

    base_mod.CliContext = CliContext

    support_mod = types.ModuleType("qatlas.client.pluginsupport")

    def server_request(ctx, method, path, *, json=None, write=None, params=None):
        captured.update(
            method=method, path=path, json=json, write=write,
            base=ctx.server_base_url, token=ctx.token,
        )
        return _resp({"ok": True})

    support_mod.server_request = server_request

    for name, mod in [
        ("qatlas", base_pkg),
        ("qatlas.client", client_pkg),
        ("qatlas.client.plugins", plugins_pkg),
        ("qatlas.client.plugins.base", base_mod),
        ("qatlas.client.pluginsupport", support_mod),
    ]:
        monkeypatch.setitem(sys.modules, name, mod)


def test_server_post_uses_pluginsupport_when_importable(monkeypatch):
    captured: dict = {}
    _fake_qatlas_modules(monkeypatch, captured)
    resp = cli._server_post("http://s.test", "tok", "/api/search/multi", {"text": "q"})
    assert resp.json() == {"ok": True}
    assert captured["path"] == "/api/search/multi"
    assert captured["base"] == "http://s.test"
    assert captured["token"] == "tok"
    # Search calls are queries: negotiation treats them as reads.
    assert captured["write"] is False


def test_server_post_falls_back_to_plain_requests(monkeypatch):
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, json=json, headers=headers, timeout=timeout)
        return _resp({"ok": True})

    # No fake qatlas modules registered → ImportError → plain requests path.
    monkeypatch.setattr(cli.requests, "post", fake_post)
    resp = cli._server_post("http://s.test/", "tok", "/api/search/agentic", {"text": "q"})
    assert resp.json() == {"ok": True}
    assert captured["url"] == "http://s.test/api/search/agentic"
    assert captured["headers"] == {"Authorization": "Bearer tok"}


# ---------------------------------------------------------------------------
# survey payload + command
# ---------------------------------------------------------------------------


def _survey_args(*argv):
    return cli.build_survey_parser().parse_args(argv)


def test_survey_payload_defaults():
    payload = cli._survey_payload(_survey_args("topological qubits"))
    assert payload == {
        "goal": "topological qubits",
        "sources": ["semantic_scholar", "arxiv", "openalex"],
        "max_results": 25,
        "agentic": True,
    }


def test_survey_payload_rules_and_queries():
    payload = cli._survey_payload(
        _survey_args(
            "goal text",
            "--query", "q1", "--query", "q2",
            "--author", "A. Author",
            "--venue", "Nature",
            "--year-from", "2020",
            "--min-citations", "50",
            "--sort", "newest",
            "--sources", "arxiv, openalex",
            "--max-results", "10",
            "--no-agent",
        )
    )
    assert payload["queries"] == ["q1", "q2"]
    assert payload["rules"] == {
        "authors": ["A. Author"],
        "venues": ["Nature"],
        "year_from": 2020,
        "min_citations": 50,
        "sort": "newest",
    }
    assert payload["sources"] == ["arxiv", "openalex"]
    assert payload["max_results"] == 10
    assert payload["agentic"] is False


def test_survey_command_human_output(monkeypatch, capsys):
    body = {
        "coverage": {
            "filter_mode": "post_filter_bounded",
            "exhaustive": False,
            "query_count": 2,
        },
        "plan": {"queries": ["q1", "q2"], "warnings": ["LLM unavailable"]},
        "hits": [
            {
                "title": "Majorana paper", "authors": ["F. von Oppenheim"],
                "year": 2025, "citations": 80, "doi": "10.1/x",
                "arxiv_id": None, "url": "https://doi.org/10.1/x",
                "venue": "Nature", "source": "openalex", "paper_id": "qa_1",
            }
        ],
        "queries": [],
        "errors": {"semantic_scholar": "missing API key"},
        "usage": {"llm_tokens": 12},
        "metering": {"today": 3, "limit": 10000},
    }
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", lambda *a, **kw: _resp(body))
    assert cli.main(["survey", "topological qubits"], ctx=_FakeCtx()) == 0
    captured = capsys.readouterr()
    assert "post_filter_bounded" in captured.err
    assert "exhaustive=False" in captured.err
    assert "Majorana paper" in captured.out
    assert "usage today: 3/10000" in captured.err
    assert "partial failure: semantic_scholar" in captured.err


def test_survey_command_verbose_lists_plan_queries(monkeypatch, capsys):
    body = {
        "coverage": {"filter_mode": "post_filter_bounded", "exhaustive": False, "query_count": 1},
        "plan": {"queries": ["planned q"], "warnings": []},
        "hits": [],
        "queries": [],
        "errors": {},
        "usage": {"llm_tokens": 0},
    }
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", lambda *a, **kw: _resp(body))
    assert cli.main(["survey", "goal", "-v"], ctx=_FakeCtx()) == 0
    err = capsys.readouterr().err
    assert "planned q" in err


def test_survey_command_json(monkeypatch, capsys):
    body = {"coverage": {}, "plan": {}, "hits": [], "queries": [], "errors": {}, "usage": {}}
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", lambda *a, **kw: _resp(body))
    assert cli.main(["survey", "goal", "--json"], ctx=_FakeCtx()) == 0
    assert json.loads(capsys.readouterr().out) == body


def test_survey_rejects_more_than_six_queries(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(
        cli, "_server_post", lambda *a, **kw: pytest.fail("should not reach the server")
    )
    argv = ["survey", "goal"] + [q for q in ("--query", "q1", "--query", "q2", "--query", "q3",
                                            "--query", "q4", "--query", "q5", "--query", "q6",
                                            "--query", "q7")]
    assert cli.main(argv) == 2
    assert "at most 6" in capsys.readouterr().err


def test_survey_429_reports_usage(monkeypatch, capsys):
    resp = Mock(status_code=429)
    resp.json = Mock(return_value={"detail": "daily agentic search limit reached",
                                   "metering": {"today": 10000, "limit": 10000}})
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", lambda *a, **kw: resp)
    assert cli.main(["survey", "goal"], ctx=_FakeCtx()) == 1
    assert "10000/10000" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# multi command
# ---------------------------------------------------------------------------


def test_multi_command_human_output(monkeypatch, capsys):
    body = {
        "results": {
            "arxiv": [
                {"title": "Arxiv Paper", "year": 2024, "citations": 10, "doi": None,
                 "arxiv_id": "2401.1", "paper_id": "qa_a"}
            ],
            "openalex": [],
        },
        "errors": {"wikipedia": "backend failed"},
        "remote": True,
    }
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", lambda *a, **kw: _resp(body))
    assert cli.main(["multi", "quantum error correction"], ctx=_FakeCtx()) == 0
    captured = capsys.readouterr()
    assert "== arxiv (1 hits)" in captured.out
    assert "Arxiv Paper" in captured.out
    assert "paper_id=qa_a" in captured.out
    assert "backend failures: wikipedia" in captured.err


def test_multi_command_sends_sources(monkeypatch):
    captured: dict = {}

    def fake_post(base, token, path, payload):
        captured.update(path=path, payload=payload)
        return _resp({"results": {}, "errors": {}, "remote": True})

    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", fake_post)
    assert cli.main(["multi", "text", "--sources", "arxiv, openalex", "--max-results", "5"]) == 0
    assert captured["path"] == "/api/search/multi"
    assert captured["payload"] == {
        "text": "text", "max_results": 5, "sources": ["arxiv", "openalex"],
    }


def test_multi_command_json(monkeypatch, capsys):
    body = {"results": {"a": []}, "errors": {}, "remote": True}
    monkeypatch.setattr(cli, "_resolve_server", lambda args, ctx=None: ("http://s", "t"))
    monkeypatch.setattr(cli, "_server_post", lambda *a, **kw: _resp(body))
    assert cli.main(["multi", "text", "--json"], ctx=_FakeCtx()) == 0
    assert json.loads(capsys.readouterr().out) == body


# ---------------------------------------------------------------------------
# dispatch integration
# ---------------------------------------------------------------------------


def test_main_passes_ctx_to_legacy_server_path(monkeypatch):
    seen = {}

    def fake_run_server(args, ctx=None):
        seen["ctx"] = ctx
        return 0

    monkeypatch.setattr(cli, "_run_server", fake_run_server)
    assert cli.main(["some query"], ctx=_FakeCtx()) == 0
    assert isinstance(seen["ctx"], _FakeCtx)


def test_main_help_still_reaches_legacy_parser(capsys):
    # argparse's --help prints and raises SystemExit(0) — standard behaviour.
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--help"])
    assert exc_info.value.code == 0
    assert "Multi-source academic paper search" in capsys.readouterr().out
