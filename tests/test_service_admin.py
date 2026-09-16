"""Offline tests for the /v1/admin/* endpoints (TestClient + tmp YAML config)."""

from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient

from qatlas_search import __version__, config as cfg
from qatlas_search.config import Settings
from qatlas_search.service import app as service_app
from qatlas_search.service.admin import _SECRET_MASK
from qatlas_search.service.app import create_app


class FakeBackend:
    """Only what the status payload needs; never touches the network."""

    name = "fake"

    def available(self, settings: Settings) -> bool:
        return True


@pytest.fixture()
def config_file(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text(
        "other:\n  keep: me\n"  # untouched top-level section
        "search:\n"
        "  service_token: secret\n"
        "  max_results_per_tool: 3\n"
        "  agent:\n"
        "    model: old-model\n",
        encoding="utf-8",
    )
    return f


@pytest.fixture()
def client(config_file, monkeypatch) -> TestClient:
    monkeypatch.setattr(service_app, "all_backends", lambda: [FakeBackend()])
    settings = Settings(
        service_token="secret",
        agent_api_key="sk-hidden",
        agent_model="old-model",
        max_results_per_tool=3,
    )
    return TestClient(create_app(settings, config_path=config_file))


_AUTH = {"Authorization": "Bearer secret"}


def _all_fields(manifest: dict) -> dict:
    return {f["key"]: f for s in manifest["sections"] for f in s["fields"]}


def test_manifest_requires_bearer_token(client) -> None:
    assert client.get("/v1/admin/manifest").status_code == 401
    assert (
        client.get("/v1/admin/manifest", headers={"Authorization": "Bearer wrong"})
        .status_code
        == 401
    )
    assert client.get("/v1/admin/manifest", headers=_AUTH).status_code == 200


def test_manifest_shape_status_and_secret_masking(client) -> None:
    body = client.get("/v1/admin/manifest", headers=_AUTH).json()
    assert body["title"] == "qatlas-search"
    assert body["version"] == __version__
    assert body["status"] == {"agent_configured": False, "backends": {"fake": True}}

    fields = _all_fields(body)
    # Every Settings field shows up exactly once, with the full field shape.
    # (Scoring weights are code-only: no weight_* fields, no ranking section.)
    assert set(fields) == set(Settings.model_fields)
    for f in fields.values():
        assert set(f) == {"key", "label", "type", "description", "value", "secret"}
        assert f["type"] in ("str", "int", "float", "bool")

    assert fields["service_token"] == {
        **fields["service_token"],
        "value": _SECRET_MASK,
        "secret": True,
    }
    assert fields["agent_api_key"]["value"] == _SECRET_MASK
    # Unset secret -> null, never a plaintext echo.
    assert fields["token"]["value"] is None
    assert fields["token"]["secret"] is True
    # Non-secret values come through as-is.
    assert fields["agent_model"]["value"] == "old-model"
    assert fields["agent_model"]["secret"] is False
    assert fields["max_results_per_tool"] == {
        **fields["max_results_per_tool"],
        "type": "int",
        "value": 3,
    }
    assert fields["openalex_email"]["value"] is None
    assert fields["openalex_email"]["secret"] is False
    assert fields["agent_enabled"]["type"] == "bool"


def test_put_requires_bearer_token(client) -> None:
    resp = client.put("/v1/admin/config", json={"updates": {"openalex_email": "a@b.c"}})
    assert resp.status_code == 401


def test_put_persists_into_search_section(client, config_file) -> None:
    resp = client.put(
        "/v1/admin/config",
        json={
            "updates": {
                "openalex_email": "you@example.com",
                "max_results_per_tool": 7,
                "agent_model": "new-model",
                "service_token": "new-secret",
            }
        },
        headers=_AUTH,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["restart_required"] is True
    assert set(body["applied"]) == {
        "openalex_email",
        "max_results_per_tool",
        "agent_model",
        "service_token",
    }

    raw = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert raw["other"] == {"keep": "me"}  # other sections preserved
    section = raw["search"]
    assert section["openalex_email"] == "you@example.com"
    assert section["max_results_per_tool"] == 7
    assert section["service_token"] == "new-secret"
    # agent_* fields go back into the nested agent: subsection.
    assert section["agent"] == {"model": "new-model"}
    assert "agent_model" not in section
    # ...and the file still loads into matching Settings.
    assert cfg.get_settings(paths=[config_file]).agent_model == "new-model"


def test_put_skips_masked_and_empty_secrets(client, config_file) -> None:
    before = config_file.read_text(encoding="utf-8")
    resp = client.put(
        "/v1/admin/config",
        json={"updates": {"service_token": _SECRET_MASK, "agent_api_key": None, "token": ""}},
        headers=_AUTH,
    )
    assert resp.status_code == 200
    assert resp.json() == {"applied": [], "restart_required": True}
    assert config_file.read_text(encoding="utf-8") == before


def test_put_unknown_key_is_400(client, config_file) -> None:
    before = config_file.read_text(encoding="utf-8")
    resp = client.put(
        "/v1/admin/config", json={"updates": {"nope": 1}}, headers=_AUTH
    )
    assert resp.status_code == 400
    assert config_file.read_text(encoding="utf-8") == before


def test_put_type_mismatch_is_400(client) -> None:
    for updates in (
        {"max_results_per_tool": "seven"},
        {"max_results_per_tool": True},  # bool is not an int here
        {"agent_enabled": "yes"},
        {"service_port": "eight"},
        {"openalex_email": 42},
        {"default_tools": None},  # required field cannot be cleared
    ):
        resp = client.put("/v1/admin/config", json={"updates": updates}, headers=_AUTH)
        assert resp.status_code == 400, updates


def test_put_null_clears_optional_field(client, config_file) -> None:
    client.put(
        "/v1/admin/config",
        json={"updates": {"openalex_email": "you@example.com"}},
        headers=_AUTH,
    )
    resp = client.put(
        "/v1/admin/config", json={"updates": {"openalex_email": None}}, headers=_AUTH
    )
    assert resp.status_code == 200
    raw = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert "openalex_email" not in raw["search"]


def test_put_without_config_file_is_500(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(service_app, "all_backends", lambda: [FakeBackend()])
    settings = Settings(service_token="secret")
    missing = tmp_path / "absent.yaml"
    client = TestClient(create_app(settings, config_path=missing))
    resp = client.put(
        "/v1/admin/config",
        json={"updates": {"openalex_email": "a@b.c"}},
        headers=_AUTH,
    )
    assert resp.status_code == 500
    assert "detail" in resp.json()


_SCORER_BOUNDS = [
    ("scorer_generation_max_concurrency", 1, 32),
    ("scorer_search_max_concurrency", 1, 64),
    ("scorer_generation_timeout", 1, 120),
    ("scorer_generation_max_tokens", 64, 4096),
    ("scorer_generation_total_tokens", 1024, 65536),
    ("scorer_generation_max_response_bytes", 1024, 262144),
]


def test_manifest_scoring_section_explains_shared_config_and_budgets(client) -> None:
    body = client.get("/v1/admin/manifest", headers=_AUTH).json()
    section = next(s for s in body["sections"] if s["key"] == "scoring")
    assert "independently of agent_enabled" in section["description"]
    for key in ("agent_base_url", "agent_api_key", "agent_model"):
        assert key in section["description"]
    fields = {f["key"]: f for f in section["fields"]}
    assert set(fields) == {"scorer_generation_enabled", *(key for key, _, _ in _SCORER_BOUNDS)}
    assert fields["scorer_generation_enabled"]["value"] is False
    assert fields["scorer_generation_enabled"]["type"] == "bool"
    assert fields["scorer_generation_timeout"]["type"] == "float"
    for key, lower, upper in _SCORER_BOUNDS:
        assert fields[key]["value"] == getattr(Settings(), key)
        assert str(lower) in fields[key]["description"]
        assert str(upper) in fields[key]["description"]
        assert fields[key]["secret"] is False
    assert "per completion" in fields["scorer_generation_max_tokens"]["description"]
    assert "input + output" in fields["scorer_generation_total_tokens"]["description"]


@pytest.mark.parametrize("key,lower,upper", _SCORER_BOUNDS)
def test_put_scorer_bounds_accepts_endpoints(client, config_file, key, lower, upper) -> None:
    for value in (lower, upper):
        resp = client.put(
            "/v1/admin/config", json={"updates": {key: value}}, headers=_AUTH
        )
        assert resp.status_code == 200
        section = yaml.safe_load(config_file.read_text(encoding="utf-8"))["search"]
        assert section[key] == value  # scorer settings stay flat
        assert getattr(cfg.get_settings(paths=[config_file]), key) == value


@pytest.mark.parametrize("key,lower,upper", _SCORER_BOUNDS)
def test_put_scorer_bounds_rejects_invalid_atomically(client, config_file, key, lower, upper) -> None:
    before = config_file.read_text(encoding="utf-8")
    for invalid in (lower - 1, upper + 1, True, None, "2"):
        resp = client.put(
            "/v1/admin/config",
            json={"updates": {"scorer_generation_enabled": True, key: invalid}},
            headers=_AUTH,
        )
        assert resp.status_code == 400
        assert key in resp.json()["detail"]
        assert config_file.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("key", [key for key, _, _ in _SCORER_BOUNDS] + ["request_timeout", "rag_timeout"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e400"])
def test_put_rejects_nonfinite_numbers(client, config_file, key, value) -> None:
    before = config_file.read_text(encoding="utf-8")
    # Raw JSON exercises values disallowed by httpx's JSON serializer, as
    # well as syntactically valid JSON whose numeric value overflows a float.
    resp = client.put(
        "/v1/admin/config",
        content='{"updates": {"' + key + '": ' + value + '}}',
        headers={**_AUTH, "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert config_file.read_text(encoding="utf-8") == before


def test_put_scorer_enable_does_not_enable_agent(client, config_file) -> None:
    resp = client.put(
        "/v1/admin/config",
        json={"updates": {
            "scorer_generation_enabled": True,
            "agent_base_url": "https://llm.example.test/v1",
            "agent_api_key": "test-key",
        }},
        headers=_AUTH,
    )
    assert resp.status_code == 200
    settings = cfg.get_settings(paths=[config_file])
    assert settings.scorer_generation_available() is True
    assert settings.agent_enabled is False
    assert settings.agent_configured() is False


@pytest.mark.parametrize("value", ["true", 1, None])
def test_put_scorer_enable_requires_bool(client, config_file, value) -> None:
    before = config_file.read_text(encoding="utf-8")
    resp = client.put(
        "/v1/admin/config",
        json={"updates": {"scorer_generation_enabled": value}},
        headers=_AUTH,
    )
    assert resp.status_code == 400
    assert config_file.read_text(encoding="utf-8") == before
