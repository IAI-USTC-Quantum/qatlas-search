"""Offline deadline regressions across retrieval, reinjection, HTTP and service.

Real workers use Events, not slow network calls. A private executor is drained
only after every blocker is released, even when an assertion fails. Virtual
wall time is local to budget.py; pytest/Event/HTTP-client clocks stay real.
"""

from __future__ import annotations

from hashlib import sha256
from threading import Event, Lock
from types import SimpleNamespace
import time

import pytest
from fastapi.testclient import TestClient

from qatlas_search import budget, engine, reinject
from qatlas_search.backends import base
from qatlas_search.backends.base import Backend, CATEGORY_WEB
from qatlas_search.budget import BoundedExecutor, BudgetExpired, Deadline
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.service import app as service_app


TIMEOUT = "TimeoutError: search time budget exceeded"
WAIT_BUDGET = 0.3


@pytest.fixture(autouse=True)
def workers(monkeypatch):
    pool = BoundedExecutor(max_workers=8)
    events = []
    futures = []
    submit = pool.submit

    def event():
        value = Event()
        events.append(value)
        return value

    def record(call, deadline):
        future = submit(call, deadline)
        futures.append(future)
        return future

    def drain():
        for value in events:
            value.set()
        pool.shutdown(wait=True)

    monkeypatch.setattr(pool, "submit", record)
    monkeypatch.setattr(budget, "_EXECUTOR", pool)
    try:
        yield SimpleNamespace(pool=pool, event=event, futures=futures, drain=drain)
    finally:
        drain()


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 100.0

        def __init__(self):
            self.sleeps = []

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            assert seconds >= 0
            self.sleeps.append(seconds)
            self.now += seconds

    value = Clock()
    monkeypatch.setattr(budget, "time", value)
    return value


class FakeBackend(Backend):
    def __init__(self, name, search, *, category="academic"):
        self.name = name
        self.category = category
        self._search = search

    def search(self, query, settings):
        return self._search(query, settings)


def paper(title="Surface code thresholds", source="fast"):
    return Paper(title=title, source=source)


def query():
    return SearchQuery.parse("surface code")


def client_for(monkeypatch, backends, settings):
    monkeypatch.setattr(service_app, "select_backends", lambda *a, **kw: backends)
    return TestClient(service_app.create_app(settings))


def test_timeout_defaults():
    settings = Settings()
    assert settings.search_timeout == 50
    assert settings.request_timeout == 20


@pytest.mark.parametrize("mode", ["direct", "multi"])
def test_hung_source_keeps_fast_hits_and_reports_timeout(mode, workers):
    started, release = workers.event(), workers.event()

    def slow(q, settings):
        started.set()
        assert release.wait(5), "test blocker was not released"
        return [paper("Late source result", "slow")], None

    def fast(q, settings):
        assert started.wait(2)
        return [paper()], None

    backends = [FakeBackend("slow", slow), FakeBackend("fast", fast)]
    settings = Settings(request_timeout=WAIT_BUDGET, search_timeout=5)
    before = time.monotonic()
    out = getattr(engine, f"run_{mode}")(query(), backends, settings)
    assert time.monotonic() - before < 2
    assert started.is_set() and not release.is_set()
    assert out.errors == {"slow": TIMEOUT}
    if mode == "multi":
        assert out.results["slow"] == []
        hits = out.results["fast"]
    else:
        assert out.per_backend_counts == {"slow": 0, "fast": 1}
        hits = out.papers
    assert [p.title for p in hits] == ["Surface code thresholds"]
    snapshot = [p.model_dump() for p in hits]
    workers.drain()
    assert [p.model_dump() for p in hits] == snapshot
    assert out.errors == {"slow": TIMEOUT}


@pytest.mark.parametrize("mode", ["direct", "multi"])
@pytest.mark.parametrize("overall", [7, 50])
def test_fanout_stage_is_minimum_of_request_and_overall_budget(
    mode, overall, workers, monkeypatch, clock
):
    captured = []
    real_run = budget.run_calls

    def capture(calls, deadline):
        captured.append(deadline.expires_at)
        return real_run(calls, deadline)

    monkeypatch.setattr(engine, "run_calls", capture)
    out = getattr(engine, f"run_{mode}")(
        query(), [FakeBackend("fast", lambda q, s: ([paper()], None))],
        Settings(request_timeout=20, search_timeout=100),
        deadline=Deadline.after(overall),
    )
    assert captured == [100 + min(20, overall)]
    assert out.errors == {}


@pytest.mark.parametrize("through_engine", [False, True])
def test_reinject_publishes_each_query_and_freezes_partial_snapshot(
    through_engine, workers, monkeypatch
):
    monkeypatch.setattr(reinject, "_INTER_QUERY_PAUSE", 0)
    started, release = workers.event(), workers.event()
    calls = []
    titles = ["Surface code discovery one", "Surface code discovery two",
              "Surface code discovery three"]
    web_hits = [paper(title, "web") for title in titles]

    def scholarly(q, settings):
        if q.text == query().text:
            return [paper("Surface code original", "scholar")], None
        calls.append(q.text)
        if len(calls) == 2:
            started.set()
            assert release.wait(5), "test blocker was not released"
        return [paper(f"Surface code derived {len(calls)}", "scholar")], None

    scholar = FakeBackend("scholar", scholarly)
    settings = Settings(request_timeout=WAIT_BUDGET, search_timeout=5)
    before = time.monotonic()
    if through_engine:
        out = engine.run_direct(
            query(), [scholar, FakeBackend("web", lambda q, s: (web_hits, None),
                                         category=CATEGORY_WEB)], settings,
        )
        hits, counts, error = out.papers, out.reinject_counts, out.errors["reinject"]
        assert out.per_backend_counts == {"scholar": 1, "web": 3}
        assert {p.title for p in hits} == {
            "Surface code original", "Surface code derived 1"
        }
    else:
        hits, counts, error = reinject.expand(query(), web_hits, [scholar], settings)
        assert [p.title for p in hits] == ["Surface code derived 1"]
    assert time.monotonic() - before < 2
    assert started.is_set() and not release.is_set()
    assert counts == {"scholar": 1}
    assert error == f"scholar: {TIMEOUT}"
    assert calls == [f'"{title}"' for title in titles[:2]]
    snapshot = [p.model_dump() for p in hits]
    workers.drain()  # Join the late worker before checking for late mutation/calls.
    assert calls == [f'"{title}"' for title in titles[:2]]
    assert [p.model_dump() for p in hits] == snapshot
    assert counts == {"scholar": 1}
    assert all(f.done() for f in workers.futures)


def test_hung_conclusion_preserves_service_hits(workers, monkeypatch):
    started, release = workers.event(), workers.event()

    def conclude(*args):
        started.set()
        assert release.wait(5), "test blocker was not released"
        return "too late", 999

    monkeypatch.setattr(service_app, "conclude", conclude)
    settings = Settings(
        request_timeout=5, search_timeout=WAIT_BUDGET,
        agent_enabled=True, agent_base_url="https://llm.invalid/v1",
        agent_api_key="fixture", agent_model="fixture",
    )
    backend = FakeBackend("fast", lambda q, s: ([paper()], None))
    with client_for(monkeypatch, [backend], settings) as client:
        before = time.monotonic()
        response = client.post("/v1/search", json={
            "query": "surface code", "sources": ["fast"], "agent": True,
        })
        assert time.monotonic() - before < 2
    assert response.status_code == 200
    body = response.json()
    assert started.is_set() and not release.is_set()
    assert [p["title"] for p in body["hits"]] == ["Surface code thresholds"]
    assert body["errors"] == {"agent": TIMEOUT}
    assert body["conclusion"] is None
    assert body["usage"] == {"llm_tokens": 0}
    workers.drain()
    assert response.json() == body


def test_unconfigured_agent_skips_worker_submission_and_conclusion(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unconfigured agent must not submit work or call conclude")

    # Patch only the service's agent runner: real engine fan-out remains active.
    monkeypatch.setattr(service_app, "run_calls", forbidden)
    monkeypatch.setattr(service_app, "conclude", forbidden)
    backend = FakeBackend("fast", lambda q, s: ([paper()], None))
    settings = Settings()
    assert not settings.agent_configured()
    with client_for(monkeypatch, [backend], settings) as client:
        response = client.post("/v1/search", json={
            "query": "surface code", "sources": ["fast"], "agent": True,
        })
    assert response.status_code == 200
    body = response.json()
    assert [p["title"] for p in body["hits"]] == ["Surface code thresholds"]
    assert body["errors"] == {}
    assert body["conclusion"] is None
    assert body["usage"] == {"llm_tokens": 0}


def test_hung_auto_intent_falls_back_to_identical_default_ranking(workers, monkeypatch):
    started, release = workers.event(), workers.event()

    def intent(*args):
        started.set()
        assert release.wait(5), "test blocker was not released"
        return None, "late intent"

    monkeypatch.setattr(service_app, "extract_weights", intent)
    backend = FakeBackend("fast", lambda q, s: ([paper()], None))
    settings = Settings(request_timeout=WAIT_BUDGET, search_timeout=5)
    with client_for(monkeypatch, [backend], settings) as client:
        payload = {"query": "surface code", "sources": ["fast"]}
        default = client.post("/v1/search", json=payload)
        before = time.monotonic()
        response = client.post("/v1/search", json={**payload, "ranking": "auto"})
        assert time.monotonic() - before < 2
    assert default.status_code == response.status_code == 200
    body = response.json()
    assert started.is_set() and not release.is_set()
    assert body["hits"] == default.json()["hits"]
    assert body["ranking"] == {"source": "default", "weights": None}
    assert body["errors"] == {"intent": TIMEOUT}
    workers.drain()
    assert response.json() == body


@pytest.mark.parametrize(
    "total,reinject_cost,expected_stages,expected_network",
    [
        (45, 18, [120, 138, 145], [20, 20, 9]),
        (30, 8, [120, 130, 130], [20, 12, 4]),
    ],
)
def test_service_shares_original_deadline_across_both_rounds_and_agent(
    workers, monkeypatch, clock, total, reinject_cost, expected_stages, expected_network
):
    # Fan-out uses 18 virtual seconds without sleeping. Both reinjection and
    # the final LLM must clamp to the ORIGINAL total, not reset its allowance.
    stages, overall_deadlines, network_budgets = [], [], []
    real_run = budget.run_calls
    real_direct, real_expand = engine.run_direct, engine._expand

    def record_stage(label, cost):
        def run(calls, deadline):
            stages.append((label, deadline.expires_at))
            result = real_run(calls, deadline)
            clock.now += cost
            return result
        return run

    def direct(*args, **kwargs):
        overall_deadlines.append(kwargs["deadline"])
        return real_direct(*args, **kwargs)

    def expand(*args, **kwargs):
        overall_deadlines.append(kwargs["deadline"])
        return real_expand(*args, **kwargs)

    def scholarly(q, settings):
        network_budgets.append(budget.network_timeout(20))
        return [paper(q.text, "scholar")], None

    def conclude(*args):
        network_budgets.append(budget.network_timeout(20))
        return "within remaining budget", 7

    monkeypatch.setattr(service_app, "run_direct", direct)
    monkeypatch.setattr(engine, "_expand", expand)
    monkeypatch.setattr(engine, "run_calls", record_stage("fanout", 18))
    monkeypatch.setattr(reinject, "run_calls", record_stage("reinject", reinject_cost))
    monkeypatch.setattr(service_app, "run_calls", record_stage("agent", 0))
    monkeypatch.setattr(service_app, "conclude", conclude)
    backends = [FakeBackend("scholar", scholarly), FakeBackend(
        "web", lambda q, s: ([paper("Surface code discovery", "web")], None),
        category=CATEGORY_WEB,
    )]
    with client_for(monkeypatch, backends, Settings(
        request_timeout=20, search_timeout=total,
        agent_enabled=True, agent_base_url="https://llm.invalid/v1",
        agent_api_key="fixture", agent_model="fixture",
    )) as client:
        response = client.post("/v1/search", json={
            "query": "surface code", "sources": ["scholar", "web"], "agent": True,
        })
    assert response.status_code == 200
    assert [label for label, _ in stages] == ["fanout", "reinject", "agent"]
    assert [expires for _, expires in stages] == expected_stages
    assert overall_deadlines[0] is overall_deadlines[1]
    assert overall_deadlines[0].expires_at == 100 + total
    assert network_budgets == expected_network
    assert response.json()["errors"] == {}
    assert len(response.json()["hits"]) == 2
    assert response.json()["conclusion"] == "within remaining budget"


def test_retry_after_cannot_start_another_request_after_deadline(
    workers, monkeypatch, clock
):
    attempts, closed = [], []
    response = SimpleNamespace(status_code=429, headers={"Retry-After": "120"},
                               close=lambda: closed.append(True))

    def request(method, url, **kwargs):
        attempts.append(kwargs["timeout"])
        return response

    monkeypatch.setattr(base.requests, "request", request)
    future = workers.pool.submit(
        lambda: base.request_with_retry(
            "GET", "https://offline.invalid/search", settings=Settings(),
        ), Deadline.after(3),
    )
    with pytest.raises(BudgetExpired):
        future.result(timeout=2)
    assert attempts == [3]  # Network timeout is remaining budget, not default 20.
    assert closed == [True]
    assert clock.sleeps == [3]  # Retry-After 120 (even capped at 8) is still too long.
    assert clock.now == 103


def test_s2_lock_wait_expires_without_network_or_waiting_for_lock_release(
    workers, monkeypatch
):
    key = "offline-test-key"
    slots = base.RequestSlots()
    lock = Lock()
    lock.acquire()
    slots.slots[sha256(key.encode()).hexdigest()] = (lock, [None])
    monkeypatch.setattr(base, "_S2_SLOTS", slots)
    requests = []

    def request(*args, **kwargs):
        requests.append((args, kwargs))
        raise AssertionError("S2 must not reach HTTP while its key lock is held")

    monkeypatch.setattr(base.requests, "request", request)
    try:
        before = time.monotonic()
        future = workers.pool.submit(
            lambda: base.request_with_retry(
                "GET", "https://api.semanticscholar.org/graph/v1/paper/search",
                settings=Settings(request_timeout=20), headers={"x-api-key": key},
            ), Deadline.after(WAIT_BUDGET),
        )
        with pytest.raises(BudgetExpired, match="rate-limit queue"):
            future.result(timeout=2)
        assert time.monotonic() - before < 2
        assert lock.locked()
        assert requests == []
    finally:
        lock.release()
