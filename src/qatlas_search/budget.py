"""Shared wall-clock budgets and bounded workers for blocking search calls.

A deadline limits how long the caller waits; it cannot kill synchronous I/O
already running in ``requests``. Such work retains its executor slot until it
really finishes. The process-wide executor therefore bounds residual work,
including across requests, rather than creating a new pool on every request.
Threads are started lazily, and retry sleeps/timeouts cooperate with the active
worker deadline. A requests timeout is not itself a hard total I/O deadline.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import ContextVar
from dataclasses import dataclass
from threading import BoundedSemaphore
import time
from typing import Any, TypeVar


class BudgetExpired(TimeoutError):
    """The shared search deadline has expired."""


class WorkerCapacityError(RuntimeError):
    """All bounded worker slots are occupied; no task was queued."""


@dataclass(frozen=True)
class Deadline:
    expires_at: float

    @classmethod
    def after(cls, seconds: float, parent: Deadline | None = None) -> Deadline:
        expires_at = time.monotonic() + seconds
        if parent is not None:
            expires_at = min(expires_at, parent.expires_at)
        return cls(expires_at)

    def remaining(self) -> float:
        return max(0.0, self.expires_at - time.monotonic())

    def check(self) -> None:
        if self.remaining() <= 0:
            raise BudgetExpired("search time budget exceeded")


_ACTIVE_DEADLINE: ContextVar[Deadline | None] = ContextVar(
    "search_deadline", default=None
)
_TIMEOUT_ERROR = "TimeoutError: search time budget exceeded"
_T = TypeVar("_T")


def network_timeout(seconds: float) -> float:
    """Clamp a network operation's timeout to this worker's remaining budget."""
    deadline = _ACTIVE_DEADLINE.get()
    if deadline is None:
        return seconds
    remaining = deadline.remaining()
    if remaining <= 0:
        deadline.check()
    return min(seconds, remaining)


def pause(seconds: float) -> None:
    """Sleep cooperatively with a worker deadline, or normally outside workers."""
    deadline = _ACTIVE_DEADLINE.get()
    if deadline is None:
        time.sleep(seconds)
        return
    deadline.check()
    time.sleep(min(seconds, deadline.remaining()))
    deadline.check()


class BoundedExecutor:
    """A fixed pool with a nonblocking cap on running plus queued tasks.

    Slots belong to futures, not HTTP requests: a caller timing out does not
    release a running task's slot. Cancellation releases a slot only when the
    future actually becomes done (a running future cannot be cancelled).
    """

    def __init__(self, max_workers: int = 32) -> None:
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="search-budget"
        )
        self._slots = BoundedSemaphore(max_workers)

    def submit(self, call: Callable[[], _T], deadline: Deadline) -> Future[_T]:
        deadline.check()
        if not self._slots.acquire(blocking=False):
            raise WorkerCapacityError("search worker capacity exhausted")

        def invoke() -> _T:
            token = _ACTIVE_DEADLINE.set(deadline)
            try:
                deadline.check()
                result = call()
                # A completed future may be observed after the wait deadline;
                # never turn an explicitly late result into a successful one.
                deadline.check()
                return result
            finally:
                _ACTIVE_DEADLINE.reset(token)

        try:
            future = self._pool.submit(invoke)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return future

    def shutdown(self, wait: bool = True) -> None:
        """Clean up the pool; not part of the per-request timeout path."""
        self._pool.shutdown(wait=wait)


_EXECUTOR = BoundedExecutor(32)


def _error_text(exc: Exception) -> str:
    if isinstance(exc, BudgetExpired):
        return _TIMEOUT_ERROR
    return f"{type(exc).__name__}: {exc}"


def run_calls(
    calls: dict[str, Callable[[], Any]], deadline: Deadline
) -> tuple[dict[str, Any], dict[str, str]]:
    """Run independent calls under one deadline, retaining partial results.

    Capacity failures and timeouts are returned per call, never raised to the
    caller. Pending work is cancelled where possible; running I/O is left in
    its bounded slot, without waiting for it or shutting down the shared pool.
    """
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    futures: dict[Future[Any], str] = {}
    for name, call in calls.items():
        try:
            futures[_EXECUTOR.submit(call, deadline)] = name
        except Exception as exc:
            errors[name] = _error_text(exc)

    if futures:
        done, pending = wait(futures, timeout=deadline.remaining())
        for future in done:
            name = futures[future]
            try:
                results[name] = future.result()
            except Exception as exc:
                errors[name] = _error_text(exc)
        for future in pending:
            future.cancel()
            errors[futures[future]] = _TIMEOUT_ERROR
    return results, errors
