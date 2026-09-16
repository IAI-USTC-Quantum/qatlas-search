"""Offline TCP fixture for QuantumAtlas's opt-in Go scoring contract test.

Run from this repository with `.venv/bin/python tests/scoring_contract_server.py`.
It prints QATLAS_SCORING_CONTRACT_URL, binds loopback on an ephemeral port and
uses synthetic papers/model output only. Never deploy this fixture as a service.
"""
from __future__ import annotations

import json
import socket

import uvicorn

from qatlas_search import scorer_generation
from qatlas_search.backends import _REGISTRY
from qatlas_search.backends.base import Backend
from qatlas_search.config import Settings
from qatlas_search.models import Paper
from qatlas_search.service.app import create_app


class FixtureBackend(Backend):
    name = "contract_fixture"

    def search(self, query, settings):
        return [
            Paper(title="Old excluded", year=2000, citations=999, source=self.name),
            Paper(title="Recent leader", year=2024, citations=20, source=self.name),
            Paper(title="Recent zero citations", year=2021, citations=0, source=self.name),
            Paper(title="Unknown year excluded", citations=100, source=self.name),
        ], None


async def fixture_completion(client, messages, settings, usage):
    usage.llm_tokens += 41
    return json.dumps({
        "scorer": {
            "language": "qatlas-expr-v1",
            "filter": "coalesce(year, 0) >= 2020",
            "score": "coalesce(citations, 0) - 2",
        },
        "summary": "Keep reported years since 2020; score citations minus two.",
        "warnings": ["Synthetic offline fixture, not a real model response."],
    })


def main():
    _REGISTRY[FixtureBackend.name] = FixtureBackend()
    scorer_generation._completion = fixture_completion
    settings = Settings(
        service_token="contract-test-token",
        scorer_generation_enabled=True,
        agent_base_url="https://never-called.invalid/v1",
        agent_api_key="synthetic-test-key",
        agent_model="synthetic-test-model",
        default_tools=FixtureBackend.name,
    )
    app = create_app(settings)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    print(f"QATLAS_SCORING_CONTRACT_URL=http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])


if __name__ == "__main__":
    main()
