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
    assert fields["weight_lexical"]["type"] == "float"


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
                "weight_citation": 0.9,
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
        "weight_citation",
        "service_token",
    }

    raw = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert raw["other"] == {"keep": "me"}  # other sections preserved
    section = raw["search"]
    assert section["openalex_email"] == "you@example.com"
    assert section["max_results_per_tool"] == 7
    assert section["weight_citation"] == 0.9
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
        {"weight_lexical": "heavy"},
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
