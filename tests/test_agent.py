"""Offline tests for the optional LLM conclusion (requests fully mocked)."""

from __future__ import annotations

import pytest

from qatlas_search import agent
from qatlas_search.config import Settings
from qatlas_search.models import Paper

_AGENT_SETTINGS = Settings(
    agent_enabled=True,
    agent_base_url="https://llm.example.com/v1",
    agent_api_key="sk-test",
    agent_model="test-model",
    agent_max_tokens=256,
)


class _Resp:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


def test_unconfigured_returns_none_without_any_request(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_post(*a, **kw):
        calls["n"] += 1
        raise AssertionError("must not perform a request when unconfigured")

    monkeypatch.setattr(agent.requests, "post", fake_post)
    # disabled entirely
    assert agent.conclude("q", [Paper(title="t")], Settings()) == (None, 0)
    # enabled but missing endpoint/key/model
    partial = Settings(agent_enabled=True, agent_base_url="https://x")
    assert agent.conclude("q", [Paper(title="t")], partial) == (None, 0)
    assert calls["n"] == 0


def test_conclude_success_returns_content_and_tokens(monkeypatch) -> None:
    captured: dict = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs["json"]
        captured["headers"] = kwargs["headers"]
        return _Resp(
            {
                "choices": [{"message": {"content": "最相关的是表面码阈值方面的工作。"}}],
                "usage": {"total_tokens": 123},
            }
        )

    monkeypatch.setattr(agent.requests, "post", fake_post)
    papers = [
        Paper(title="Surface code thresholds", year=2024, citations=42, abstract="We study..."),
        Paper(title="Unrelated"),
    ]
    conclusion, tokens = agent.conclude("surface code threshold", papers, _AGENT_SETTINGS)
    assert conclusion == "最相关的是表面码阈值方面的工作。"
    assert tokens == 123
    assert captured["url"] == "https://llm.example.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"]["model"] == "test-model"
    assert captured["json"]["max_tokens"] == 256
    # The user message embeds the query and the hit list.
    user_msg = captured["json"]["messages"][1]["content"]
    assert "surface code threshold" in user_msg
    assert "Surface code thresholds" in user_msg


@pytest.mark.parametrize("base_url", [
    "https://api.deepseek.com",
    "https://API.DEEPSEEK.COM./v1/",
    "https://gateway.invalid/v1",
])
def test_conclude_payload_keeps_provider_defaults(monkeypatch, base_url) -> None:
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs)
        captured["url"] = url
        return _Resp({"choices": [{"message": {"content": "done"}}]})

    monkeypatch.setattr(agent.requests, "post", fake_post)
    config = _AGENT_SETTINGS.model_copy(update={
        "agent_base_url": base_url, "agent_model": "deepseek-v4-pro",
        "scorer_generation_enabled": True,
    })
    assert agent.conclude("q", [Paper(title="t")], config) == ("done", 0)
    assert captured["url"] == base_url.rstrip("/") + "/chat/completions"
    assert set(captured["json"]) == {"model", "messages", "max_tokens"}
    assert captured["json"]["model"] == "deepseek-v4-pro"
    assert captured["json"]["max_tokens"] == 256
    assert captured["timeout"] == config.request_timeout
    assert captured["headers"] == {"Authorization": "Bearer sk-test"}


def test_conclude_missing_usage_yields_zero_tokens(monkeypatch) -> None:
    monkeypatch.setattr(
        agent.requests,
        "post",
        lambda *a, **kw: _Resp({"choices": [{"message": {"content": "done"}}]}),
    )
    assert agent.conclude("q", [Paper(title="t")], _AGENT_SETTINGS) == ("done", 0)


def test_conclude_never_raises(monkeypatch) -> None:
    def boom(*a, **kw):
        raise ConnectionError("endpoint down")

    monkeypatch.setattr(agent.requests, "post", boom)
    assert agent.conclude("q", [Paper(title="t")], _AGENT_SETTINGS) == (None, 0)

    # Malformed payloads also degrade to (None, 0) — KeyError would be raised
    # only on a bug, so the broad guard must catch odd-but-parseable shapes too.
    monkeypatch.setattr(agent.requests, "post", lambda *a, **kw: _Resp({"choices": []}))
    assert agent.conclude("q", [Paper(title="t")], _AGENT_SETTINGS) == (None, 0)
