"""Offline budget tests: real bounded workers plus deterministic local clocks."""

from concurrent.futures import Future
from dataclasses import FrozenInstanceError
from threading import Event
import time

import pytest

from qatlas_search import budget
from qatlas_search.budget import (
    BoundedExecutor,
    BudgetExpired,
    Deadline,
    WorkerCapacityError,
    network_timeout,
    pause,
    run_calls,
)


TIMEOUT = "TimeoutError: search time budget exceeded"


@pytest.fixture
def workers(monkeypatch):
    pools = []
    releases = []

    def create(size=2):
        pool = BoundedExecutor(size)
        pools.append(pool)
        monkeypatch.setattr(budget, "_EXECUTOR", pool)
        release = Event()
        releases.append(release)
        return pool, release

    yield create
    # Always release blockers before joining, including on assertion failures.
    for release in releases:
        release.set()
    for pool in pools:
        pool.shutdown()


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 100.0

        def __init__(self):
            self.sleeps = []

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            if seconds < 0:
                raise ValueError("sleep length must be non-negative")
            self.sleeps.append(seconds)
            self.now += seconds

    clock = Clock()
    # Replace only budget's module reference, never process-wide time methods:
    # concurrent.futures/Event/pytest must keep their own real clocks.
    monkeypatch.setattr(budget, "time", clock)
    return clock


def test_deadline_is_frozen_monotonic_and_parent_bounded(clock):
    parent = Deadline.after(5)
    assert parent.expires_at == 105
    assert Deadline.after(20, parent).expires_at == 105
    assert Deadline.after(2, parent).expires_at == 102
    with pytest.raises(FrozenInstanceError):
        parent.expires_at = 999
    clock.now = 104
    assert parent.remaining() == 1
    parent.check()
    clock.now = 105
    assert parent.remaining() == 0
    with pytest.raises(BudgetExpired, match="search time budget exceeded"):
        parent.check()
    clock.now = 110
    assert parent.remaining() == 0
    assert Deadline.after(5, parent).expires_at == 105
    assert isinstance(BudgetExpired(), TimeoutError)


def test_helpers_without_deadline_preserve_original_behavior(clock):
    assert network_timeout(20) == 20
    pause(3)
    assert clock.sleeps == [3]
    with pytest.raises(ValueError):
        pause(-1)
    assert budget._ACTIVE_DEADLINE.get() is None


def test_network_timeout_clamps_and_rejects_expired_worker(workers, clock):
    pool, _ = workers(1)
    deadline = Deadline.after(5)

    def call():
        assert network_timeout(20) == 5
        assert network_timeout(2) == 2
        clock.now += 5
        with pytest.raises(BudgetExpired):
            network_timeout(20)
        return "checked"

    with pytest.raises(BudgetExpired):
        pool.submit(call, deadline).result(timeout=2)
    assert network_timeout(20) == 20


def test_pause_sleeps_at_most_budget_and_checks_afterward(workers, clock):
    pool, _ = workers(1)

    def call():
        pause(2)
        assert clock.sleeps == [2]
        with pytest.raises(BudgetExpired):
            pause(20)
        assert clock.sleeps == [2, 3]
        with pytest.raises(BudgetExpired):
            pause(1)
        assert clock.sleeps == [2, 3]  # no sleep after expiration

    with pytest.raises(BudgetExpired):
        pool.submit(call, Deadline.after(5)).result(timeout=2)


def test_run_calls_preserves_partial_results_without_waiting_for_io(workers):
    _, release = workers(2)
    started = Event()

    def slow():
        started.set()
        assert release.wait(5)
        return "late"

    def fast():
        assert started.wait(2)
        return ["available"]

    before = time.monotonic()
    results, errors = run_calls(
        {"slow": slow, "fast": fast}, Deadline.after(0.2)
    )
    elapsed = time.monotonic() - before
    assert started.is_set()
    assert not release.is_set()
    assert elapsed < 1.5  # intentionally generous, but well below blocked I/O
    assert results == {"fast": ["available"]}
    assert errors == {"slow": TIMEOUT}


def test_timeout_keeps_slot_saturation_fails_fast_then_recovers(workers, monkeypatch):
    pool, release = workers(1)
    started = Event()
    freed = Event()
    submitted = []
    submit = pool.submit

    def record(call, deadline):
        future = submit(call, deadline)
        submitted.append(future)
        # Registered after the executor's slot-release callback.
        future.add_done_callback(lambda _: freed.set())
        return future

    monkeypatch.setattr(pool, "submit", record)

    def blocked():
        started.set()
        assert release.wait(5)
        return "late"

    assert run_calls({"blocked": blocked}, Deadline.after(0.1)) == (
        {}, {"blocked": TIMEOUT}
    )
    assert started.is_set()
    assert not submitted[0].done()
    assert not submitted[0].cancel()
    before = time.monotonic()
    for _ in range(10):
        results, errors = run_calls({"extra": lambda: "bad"}, Deadline.after(2))
        assert results == {}
        assert errors["extra"].startswith("WorkerCapacityError:")
    assert time.monotonic() - before < 1
    assert len(submitted) == 1
    release.set()
    assert freed.wait(2)
    with pytest.raises(BudgetExpired):
        submitted[0].result(timeout=2)
    assert run_calls({"next": lambda: "ok"}, Deadline.after(2)) == (
        {"next": "ok"}, {}
    )


def test_late_result_is_rejected_even_in_completed_snapshot(workers, monkeypatch, clock):
    pool, _ = workers(1)
    submit = pool.submit
    completed = Event()
    executed = Event()

    def wait_for_completion(call, deadline):
        future = submit(call, deadline)
        future.add_done_callback(lambda _: completed.set())
        assert completed.wait(2)
        assert future.done()
        return future

    # Force run_calls' wait() to see an already-done future after expiration,
    # instead of merely exercising its pending-future timeout branch.
    monkeypatch.setattr(pool, "submit", wait_for_completion)

    def late():
        executed.set()
        clock.now += 2
        return "must not be accepted"

    assert run_calls({"late": late}, Deadline.after(1)) == (
        {}, {"late": TIMEOUT}
    )
    assert executed.is_set()
    assert pool._pool.submit(budget._ACTIVE_DEADLINE.get).result(timeout=2) is None
    assert budget._ACTIVE_DEADLINE.get() is None


def test_simultaneous_workers_have_independent_contexts(workers):
    pool, release = workers(2)
    started_a, started_b = Event(), Event()
    deadline_a = Deadline.after(10)
    deadline_b = Deadline.after(20)

    def call(expected, started, sibling):
        started.set()
        assert sibling.wait(2)
        assert release.wait(5)
        assert budget._ACTIVE_DEADLINE.get() is expected
        return network_timeout(100)

    first = pool.submit(lambda: call(deadline_a, started_a, started_b), deadline_a)
    second = pool.submit(lambda: call(deadline_b, started_b, started_a), deadline_b)
    assert started_a.wait(2) and started_b.wait(2)
    assert budget._ACTIVE_DEADLINE.get() is None
    assert network_timeout(100) == 100
    release.set()
    assert 0 < first.result(timeout=2) <= 10
    assert 10 < second.result(timeout=2) <= 20


@pytest.mark.parametrize("raises", [False, True])
def test_context_resets_on_reused_thread_even_after_exception(workers, raises):
    pool, _ = workers(1)
    deadline = Deadline.after(5)
    finished = Event()

    def call():
        assert budget._ACTIVE_DEADLINE.get() is deadline
        if raises:
            raise ValueError("worker error")
        return "ok"

    future = pool.submit(call, deadline)
    future.add_done_callback(lambda _: finished.set())
    assert finished.wait(2)
    if raises:
        with pytest.raises(ValueError, match="worker error"):
            future.result()
    else:
        assert future.result() == "ok"
    # Raw submission probes the reused worker *outside* the context wrapper.
    assert pool._pool.submit(budget._ACTIVE_DEADLINE.get).result(timeout=2) is None
    later = Deadline.after(5)
    assert pool.submit(budget._ACTIVE_DEADLINE.get, later).result(timeout=2) is later
    assert budget._ACTIVE_DEADLINE.get() is None


def test_expired_submission_never_executes_and_does_not_take_slot(workers):
    pool, _ = workers(1)
    executed = Event()
    with pytest.raises(BudgetExpired):
        pool.submit(executed.set, Deadline.after(-1))
    assert run_calls({"expired": executed.set}, Deadline.after(-1)) == (
        {}, {"expired": TIMEOUT}
    )
    assert not executed.is_set()
    assert run_calls({"fresh": lambda: 42}, Deadline.after(2)) == ({"fresh": 42}, {})


def test_worker_checks_deadline_again_before_execution(workers, monkeypatch, clock):
    pool, _ = workers(1)
    runners = []
    future = Future()

    def deferred_submit(runner):
        runners.append(runner)
        return future

    monkeypatch.setattr(pool._pool, "submit", deferred_submit)
    executed = Event()
    pool.submit(executed.set, Deadline.after(1))
    clock.now += 2
    with pytest.raises(BudgetExpired) as caught:
        runners[0]()
    future.set_exception(caught.value)
    assert not executed.is_set()
    assert budget._ACTIVE_DEADLINE.get() is None


def test_cancellation_releases_slot_for_not_yet_started_future(workers, monkeypatch):
    pool, _ = workers(1)
    futures = []

    def deferred_submit(runner):
        future = Future()
        futures.append(future)
        return future

    monkeypatch.setattr(pool._pool, "submit", deferred_submit)
    first = pool.submit(lambda: None, Deadline.after(2))
    with pytest.raises(WorkerCapacityError):
        pool.submit(lambda: None, Deadline.after(2))
    assert first.cancel()
    second = pool.submit(lambda: None, Deadline.after(2))
    assert second is futures[1]
    assert second.cancel()


def test_submission_exception_releases_slot(workers, monkeypatch):
    pool, _ = workers(1)
    submit = pool._pool.submit

    def broken_submit(*args, **kwargs):
        raise RuntimeError("submission failed")

    monkeypatch.setattr(pool._pool, "submit", broken_submit)
    assert run_calls({"bad": lambda: None}, Deadline.after(2)) == (
        {}, {"bad": "RuntimeError: submission failed"}
    )
    monkeypatch.setattr(pool._pool, "submit", submit)
    assert run_calls({"good": lambda: 1}, Deadline.after(2)) == ({"good": 1}, {})


def test_run_calls_reports_worker_errors_and_budget_errors(workers):
    workers(2)

    def fail():
        raise ValueError("bad source")

    def expire():
        raise BudgetExpired("search time budget exceeded")

    results, errors = run_calls({"bad": fail, "expired": expire}, Deadline.after(2))
    assert results == {}
    assert errors == {"bad": "ValueError: bad source", "expired": TIMEOUT}


def test_run_calls_cancels_pending_futures_on_timeout(workers, monkeypatch):
    pool, _ = workers(1)
    future = Future()
    monkeypatch.setattr(pool._pool, "submit", lambda runner: future)
    assert run_calls({"queued": lambda: None}, Deadline.after(0.01)) == (
        {}, {"queued": TIMEOUT}
    )
    assert future.cancelled()


def test_empty_calls_are_valid_even_with_expired_deadline(workers):
    workers(1)
    assert run_calls({}, Deadline.after(-1)) == ({}, {})
