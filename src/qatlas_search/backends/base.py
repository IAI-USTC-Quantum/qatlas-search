"""Backend abstraction: each academic source is one search *tool*.

A backend is a small object with metadata (name, whether it needs a key, a
coarse cost/latency tier) plus a single ``search(query, settings) ->
(papers, error)`` method. Backends MUST be resilient: any network/parse
failure returns ``([], reason)`` rather than raising, so one source
429-ing never sinks the whole multi-tool search. The error rides the
return value — never instance state — so attribution stays correct even
when concurrent requests share the registry's backend singletons: every
caller owns its own result. This is what lets the CLI run them
concurrently and report partial results.
"""

from __future__ import annotations

import time
import hashlib
import threading
from urllib.parse import urlsplit
from abc import ABC, abstractmethod

import requests

from qatlas_search.budget import BudgetExpired, network_timeout, pause
from qatlas_search.config import Settings
from qatlas_search.models import Paper, SearchQuery

# Coarse buckets the CLI uses to honor a time/cost budget.
COST_FAST = "fast"  # single cheap HTTP call, no key
COST_MEDIUM = "medium"  # heavier API or reconstruction work
COST_SLOW = "slow"  # multiple round-trips / local scan

# Result categories surfaced by /v1/backends so the SPA can group the
# backend picker (scholarly sources vs plain web engines).
CATEGORY_ACADEMIC = "academic"
CATEGORY_WEB = "web"

# Transient-failure retry policy shared by every backend's HTTP call.
_RETRY_STATUS = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3
_BACKOFF_BASE = 0.5  # seconds; exponential: 0.5, 1.0, ...
_RETRY_AFTER_CAP = 8  # honor 429 Retry-After but never block the batch this long


class RequestSlots:
    """Per-key, process-wide minimum start interval across requests and retries.

    Run one search process per S2 key, or share an external limiter across replicas.
    """
    def __init__(self, clock=time.monotonic, sleep=None):
        self.clock, self.sleep = clock, sleep or pause
        self.guard = threading.Lock()
        self.slots = {}

    def wait(self, key, timeout=None):
        identity = hashlib.sha256(key.encode()).hexdigest()
        with self.guard:
            lock, last = self.slots.setdefault(identity, (threading.Lock(), [None]))
        acquired = lock.acquire() if timeout is None else lock.acquire(timeout=network_timeout(timeout))
        if not acquired:
            raise BudgetExpired("rate-limit queue exceeded search time budget")
        try:
            now = self.clock()
            if last[0] is not None:
                self.sleep(max(0, last[0] + 1.0 - now))
            last[0] = self.clock()
        finally:
            lock.release()


_S2_SLOTS = RequestSlots()


def request_with_retry(method: str, url: str, *, settings: Settings, **kwargs) -> requests.Response:
    """HTTP request with bounded retry/backoff on *transient* failures.

    Retries on connection errors, timeouts, and 429/5xx responses up to
    ``_MAX_ATTEMPTS`` (exponential backoff, honoring a numeric ``Retry-After``
    on 429, capped so a single slow source can't stall the whole search). The
    last error / ``HTTPError`` is raised when attempts are exhausted, so a
    backend's existing ``try/except`` still returns it as the error half of
    its result tuple — i.e. retries make the path more robust without
    changing the failure contract.
    """
    timeout = kwargs.pop("timeout", settings.request_timeout)
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        last = attempt == _MAX_ATTEMPTS
        if urlsplit(url).hostname == 'api.semanticscholar.org':
            _S2_SLOTS.wait((kwargs.get('headers') or {}).get('x-api-key', 'anonymous'), timeout=timeout)
        try:
            # Retries share the worker's deadline; they do not each receive a
            # fresh 20-second allowance. Includes multi-step backend calls.
            resp = requests.request(method, url, timeout=network_timeout(timeout), **kwargs)
        except (requests.Timeout, requests.ConnectionError):
            if last:
                raise
            pause(_BACKOFF_BASE * 2 ** (attempt - 1))
            continue
        if not last and resp.status_code in _RETRY_STATUS:
            delay = _BACKOFF_BASE * 2 ** (attempt - 1)
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(int(retry_after), _RETRY_AFTER_CAP)
            if callable(close := getattr(resp, "close", None)):
                close()
            pause(delay)
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("request_with_retry: unreachable")  # pragma: no cover


def _user_agent(settings: Settings) -> str:
    """Polite-pool User-Agent. OpenAlex/Crossref reward a contact mailto."""
    email = settings.openalex_email or settings.crossref_email
    base = "qatlas-search/0.1"
    return f"{base} (mailto:{email})" if email else base


class Backend(ABC):
    name: str = ""
    #: Display label for UIs (brand name, deliberately not translated).
    label: str = ""
    #: CATEGORY_ACADEMIC or CATEGORY_WEB — drives picker grouping.
    category: str = CATEGORY_ACADEMIC
    requires_key: bool = False
    #: Settings field holding this backend's API key. A per-request key
    #: (``api_keys[name]`` on /v1/search) is injected by copying Settings
    #: with exactly this field overridden (see engine._settings_for), so a
    #: user-supplied key beats the server-level fallback. None = no key slot.
    key_setting: str | None = None
    cost_tier: str = COST_FAST
    #: Whether search() can resolve a paper by identity (DOI / arXiv id)
    #: when the query has no text. Identity-only queries never reach the
    #: others: the engine skips them without a call (an empty search string
    #: is a per-backend 400 — "can't help", not "failed"), so a backend
    #: with this bit set should itself return [] silently when the query's
    #: identity is of a kind it cannot use (e.g. arXiv with a DOI-only
    #: query).
    supports_identity: bool = False

    def available(self, settings: Settings) -> bool:
        """True when this backend can run with the current config."""
        if not self.requires_key:
            return True
        return bool(self.key_setting and getattr(settings, self.key_setting, None))

    @abstractmethod
    def search(
        self, query: SearchQuery, settings: Settings
    ) -> tuple[list[Paper], str | None]: ...

    # -- shared HTTP helpers -------------------------------------------------
    def _get(self, settings: Settings, url: str, **kwargs) -> requests.Response:
        headers = kwargs.pop("headers", {})
        headers.setdefault("User-Agent", _user_agent(settings))
        return request_with_retry("GET", url, settings=settings, headers=headers, **kwargs)

    def _post(self, settings: Settings, url: str, **kwargs) -> requests.Response:
        headers = kwargs.pop("headers", {})
        headers.setdefault("User-Agent", _user_agent(settings))
        return request_with_retry("POST", url, settings=settings, headers=headers, **kwargs)
