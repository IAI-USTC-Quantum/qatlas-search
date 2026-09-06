"""Offline tests for config loading (standalone YAML, no qatlas package)."""

from __future__ import annotations

from qatlas_search import config as cfg
from qatlas_search.config import Settings, get_settings


def test_missing_files_yield_defaults(tmp_path) -> None:
    s = get_settings(paths=[tmp_path / "absent.yaml", tmp_path / "also-absent.yaml"])
    assert s.max_results_per_tool == 10
    assert s.semantic_scholar_api_key is None
    assert s.agent_enabled is False
    assert s.service_port == 8600


def test_reads_search_section(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text(
        "server_url: https://example.test\n"  # top-level, outside search: ignored
        "search:\n"
        "  openalex_email: you@example.com\n"
        "  max_results_per_tool: 3\n"
        "  default_tools: arxiv,openalex\n"
        "  weight_citation: 0.9\n"
        "  service_token: shared-secret\n",
        encoding="utf-8",
    )
    s = get_settings(paths=[f])
    assert s.openalex_email == "you@example.com"
    assert s.max_results_per_tool == 3
    assert s.default_tool_list() == ["arxiv", "openalex"]
    assert s.service_token == "shared-secret"
    assert s.server_url is None  # top-level key is NOT picked up
    # Scoring weights are code-only (qatlas_search.scoring): the YAML
    # weight_citation key above is ignored like any unknown key.
    assert not hasattr(s, "weights")


def test_nested_agent_section_is_flattened(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text(
        "search:\n"
        "  agent:\n"
        "    enabled: true\n"
        "    base_url: https://llm.example.com/v1\n"
        "    api_key: sk-test\n"
        "    model: test-model\n"
        "    max_tokens: 256\n",
        encoding="utf-8",
    )
    s = get_settings(paths=[f])
    assert s.agent_enabled is True
    assert s.agent_base_url == "https://llm.example.com/v1"
    assert s.agent_api_key == "sk-test"
    assert s.agent_model == "test-model"
    assert s.agent_max_tokens == 256
    assert s.agent_configured() is True


def test_flat_agent_fields_also_accepted(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text(
        "search:\n"
        "  agent_enabled: true\n"
        "  agent_base_url: https://llm.example.com/v1\n"
        "  agent_api_key: sk-test\n"
        "  agent_model: test-model\n",
        encoding="utf-8",
    )
    s = get_settings(paths=[f])
    assert s.agent_configured() is True
    assert s.agent_max_tokens == 1024  # default


def test_nested_rag_section_is_flattened(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text(
        "search:\n"
        "  rag:\n"
        "    enabled: true\n"
        "    url: http://qatlas-rag:8700\n"
        "    token: rag-secret\n"
        "    timeout: 30.0\n",
        encoding="utf-8",
    )
    s = get_settings(paths=[f])
    assert s.rag_enabled is True
    assert s.rag_url == "http://qatlas-rag:8700"
    assert s.rag_token == "rag-secret"
    assert s.rag_timeout == 30.0


def test_rag_defaults_to_disabled(tmp_path) -> None:
    s = get_settings(paths=[tmp_path / "absent.yaml"])
    assert s.rag_enabled is False
    assert s.rag_url is None
    assert s.rag_token is None
    assert s.rag_timeout is None


def test_rag_updates_write_back_into_nested_section(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("search:\n  service_port: 8600\n", encoding="utf-8")
    applied = cfg.write_config_updates(
        {"rag_enabled": True, "rag_url": "http://rag:8700", "rag_token": "t"}, f
    )
    assert applied == ["rag_enabled", "rag_url", "rag_token"]
    import yaml

    section = yaml.safe_load(f.read_text(encoding="utf-8"))["search"]
    assert section["rag"] == {"enabled": True, "url": "http://rag:8700", "token": "t"}
    assert "rag_enabled" not in section  # no stale flat key
    # ...and the file still loads into matching Settings.
    s = get_settings(paths=[f])
    assert s.rag_enabled is True and s.rag_url == "http://rag:8700"


def test_weight_keys_are_ignored_entirely(tmp_path) -> None:
    # Scoring weights live in code (qatlas_search.scoring); weight_* keys in
    # the YAML — flat, nested, or as a blob, valid or invalid — are unknown
    # keys: ignored without degrading anything else to defaults.
    f = tmp_path / "config.yaml"
    f.write_text(
        "search:\n"
        "  service_token: keepme\n"
        "  weight_lexical: 9.9\n"
        "  weight_citation: heavy\n"
        "  weights:\n"
        "    weight_lexical: 2.0\n",
        encoding="utf-8",
    )
    s = get_settings(paths=[f])
    assert s.service_token == "keepme"
    assert not hasattr(s, "weights")

    g = tmp_path / "config2.yaml"
    g.write_text("search:\n  service_port: 9000\n  weights: 5\n", encoding="utf-8")
    assert get_settings(paths=[g]).service_port == 9000  # scalar blob ignored too


def test_first_existing_path_wins(tmp_path) -> None:
    first = tmp_path / "a.yaml"
    second = tmp_path / "b.yaml"
    first.write_text("search:\n  max_results_per_tool: 3\n", encoding="utf-8")
    second.write_text("search:\n  max_results_per_tool: 9\n", encoding="utf-8")
    assert get_settings(paths=[first, second]).max_results_per_tool == 3
    assert get_settings(paths=[tmp_path / "absent.yaml", second]).max_results_per_tool == 9


def test_broken_yaml_yields_defaults(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("search: [this is: not, valid: yaml\n", encoding="utf-8")
    s = get_settings(paths=[f])
    assert s == Settings()


def test_empty_strings_are_unset(tmp_path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("search:\n  openalex_email: ''\n  service_token: ''\n", encoding="utf-8")
    s = get_settings(paths=[f])
    assert s.openalex_email is None
    assert s.service_token is None
