"""``qatlas-search`` — multi-source academic paper search CLI.

Two modes:

* **server mode (default)**: POST to qatlasd's ``/api/search/agentic``.
  qatlasd terminates user auth, meters usage and anchors identities, then fans
  out to a qatlas-search service instance. Server URL + bearer token resolve
  in order: ``--server``/``--token`` flags → the qatlas client auth (lazy
  import; the ``qatlas`` package is optional and its absence is fine) → the
  top-level ``server_url``/``token`` of ``~/.config/qatlas/config.yaml``.
* **``--direct``**: query the backends from this process
  (``engine.run_direct``) — bring-your-own keys, bypasses qatlasd entirely:
  no metering, no identity anchoring.

Examples::

    qatlas-search "surface code threshold"
    qatlas-search "VQE ansatz" --no-agent --max-results 5
    qatlas-search --direct '"quantum supremacy" sampling' --tools arxiv,openalex --json
    qatlas-search --list-tools
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

import requests

from qatlas_search import __version__
from qatlas_search.backends import all_backends, select_backends
from qatlas_search.config import Settings, get_settings
from qatlas_search.engine import run_direct
from qatlas_search.intent import extract_weights
from qatlas_search.models import Paper, SearchQuery

# Generous: server mode may include an LLM conclusion round-trip.
_SERVER_TIMEOUT = 120.0


def _list_tools(settings: Settings) -> int:
    print("Available search tools (✓ = ready with current config):\n")
    for b in all_backends():
        ok = "✓" if b.available(settings) else "✗"
        key = " (needs API key)" if b.requires_key else ""
        print(f"  {ok} {b.name:<18} cost={b.cost_tier:<6}{key}")
    print(
        "\nDefault selection: "
        + ", ".join(settings.default_tool_list())
        + "\nLocal (direct-mode) readiness is configured under the 'search:' "
        "section of\n~/.qatlas/config.yaml (see README)."
    )
    return 0


def _paper_dict(p: Paper) -> dict:
    # Emit the score AS the sum of its (rounded) components so the JSON
    # invariant sum(score_detail.values()) == score holds to the last
    # displayed digit (raw-float sums may differ by <=1 ulp of noise).
    detail = {k: round(v, 4) for k, v in (p.score_detail or {}).items()}
    return {
        "title": p.title,
        "authors": p.authors,
        "year": p.year,
        "citations": p.citations,
        "doi": p.doi,
        "arxiv_id": p.arxiv_id,
        "url": p.url,
        "venue": p.venue,
        "source": p.source,
        "score": round(sum(detail.values()), 4) if detail else round(p.score, 4),
        "score_detail": detail or None,
    }


def _print_human(papers: list[Paper], top: int) -> None:
    if not papers:
        print("No results.", file=sys.stderr)
        return
    for i, p in enumerate(papers[:top], 1):
        cites = "?" if p.citations is None else str(p.citations)
        year = p.year or "----"
        ident = p.doi or p.arxiv_id or ""
        print(f"{i:>2}. [{year}] {p.title}")
        print(
            f"    score={p.score:.3f}  citations={cites}  sources={p.source}"
            + (f"  {ident}" if ident else "")
        )
        if p.url:
            print(f"    {p.url}")


def _resolve_server(args: argparse.Namespace) -> tuple[Optional[str], Optional[str]]:
    """(base_url, token): CLI flags → qatlas client auth → client config.yaml."""
    base = args.server
    token = args.token
    if not (base and token):
        # Lazy: the qatlas client package is optional; any failure here just
        # falls through to the next resolution step.
        try:
            from qatlas.client._common import default_base_url
            from qatlas.client.auth import get_stored_token

            if not base:
                base = default_base_url() or None
            if base and not token:
                token = get_stored_token(base) or None
        except Exception:
            pass
    if not (base and token):
        try:
            import yaml

            path = Path.home() / ".config" / "qatlas" / "config.yaml"
            if path.is_file():
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if isinstance(raw, dict):
                    base = base or raw.get("server_url") or None
                    token = token or raw.get("token") or None
        except Exception:
            pass
    return base, token


def _run_server(args: argparse.Namespace) -> int:
    base, token = _resolve_server(args)
    if not (base and token):
        print(
            "error: no qatlasd server/token could be resolved. Run "
            "`qatlas auth login` first, or pass --server/--token, or use "
            "--direct for local bring-your-own-key search.",
            file=sys.stderr,
        )
        return 2

    payload: dict = {
        # qatlasd's /api/search/agentic takes a standard SearchEntry
        # ({text, max_results, ...}) plus the "agent" extension field.
        "text": args.query,
        "max_results": args.max_results if args.max_results is not None else 10,
        "agent": args.agent,
    }
    if args.tools:
        # Backend selection lives on the microservice (its own config);
        # SearchEntry has no sources field, so --tools is direct-mode only.
        print(
            "# note: --tools is ignored in server mode (backend selection is "
            "the microservice's config); use --direct to pick backends",
            file=sys.stderr,
        )
    if args.ranking:
        # The qatlasd /api/search/agentic protocol has no ranking field yet.
        print(
            "# note: --ranking is ignored in server mode (the server protocol "
            "does not forward it); use --direct to extract ranking intent locally",
            file=sys.stderr,
        )

    try:
        resp = requests.post(
            f"{base.rstrip('/')}/api/search/agentic",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_SERVER_TIMEOUT,
        )
        if resp.status_code == 429:
            data = resp.json()
            usage = data.get("usage") or {}
            print(
                f"error: {data.get('detail', 'daily limit reached')} "
                f"(today {usage.get('today', '?')}/{usage.get('limit', '?')})",
                file=sys.stderr,
            )
            return 1
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        print(f"error: server search failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    conclusion = data.get("conclusion")
    if conclusion:
        print(conclusion)
        print()

    # Anchored results: each entry is {paper_id, hit, created}; the hit
    # carries the normalized paper fields, paper_id links the registry.
    papers: list[Paper] = []
    for r in data.get("results") or []:
        hit = dict(r.get("hit") or {})
        hit.setdefault("url", None)
        p = Paper(**{k: v for k, v in hit.items() if k in Paper.model_fields})
        if r.get("paper_id"):
            p.url = p.url or f"{base.rstrip('/')}/zh/papers/{r['paper_id']}"
        papers.append(p)
    _print_human(papers, args.top)

    usage = data.get("usage") or {}
    if usage:
        print(
            f"# usage today: {usage.get('today', '?')}/{usage.get('limit', '?')}"
            f"  llm_tokens={usage.get('llm_tokens', 0)}",
            file=sys.stderr,
        )

    errors = data.get("errors") or {}
    if errors:
        failed = ", ".join(sorted(errors))
        print(f"# warning: partial failure: {failed}", file=sys.stderr)
        if args.verbose:
            for name, err in errors.items():
                print(f"#   {name} ERROR: {err}", file=sys.stderr)
    return 0


def _run_direct(args: argparse.Namespace, settings: Settings) -> int:
    if args.max_results is not None:
        settings.max_results_per_tool = args.max_results

    requested = (
        [t.strip() for t in args.tools.split(",") if t.strip()]
        if args.tools
        else settings.default_tool_list()
    )
    backends = select_backends(requested, settings, only_available=True)
    if not backends:
        print(
            "error: none of the requested tools are available with the current "
            "config. Run `qatlas-search --list-tools` to see what's ready.",
            file=sys.stderr,
        )
        return 1

    query = SearchQuery.parse(args.query, max_results=settings.max_results_per_tool)

    if args.verbose:
        print(f"# tools: {', '.join(b.name for b in backends)}", file=sys.stderr)

    outcome = run_direct(
        query,
        backends,
        settings,
        (lambda: extract_weights(args.query, settings)) if args.ranking == "auto" else None,
    )
    if args.ranking == "auto":
        src = "llm" if outcome.weights is not None else "default"
        print(
            f"# ranking: {src} "
            + (
                " ".join(f"{k}={v}" for k, v in outcome.weights.model_dump().items())
                if outcome.weights
                else "(see intent error above)"
            ),
            file=sys.stderr,
        )
    if args.verbose:
        for name, count in outcome.per_backend_counts.items():
            print(f"#   {name}: {count} hits", file=sys.stderr)
        for name, err in outcome.errors.items():
            print(f"#   {name} ERROR: {err}", file=sys.stderr)
    elif outcome.errors:
        # Surface partial failure even without -v, so an empty/short result set
        # is never silently caused by a backend that errored out.
        failed = ", ".join(sorted(outcome.errors))
        print(
            f"# warning: {len(outcome.errors)} backend(s) failed: {failed} "
            "(use -v for detail)",
            file=sys.stderr,
        )

    if args.json:
        payload: dict = {
            "query": query.text,
            "results": [_paper_dict(p) for p in outcome.papers[: args.top]],
        }
        if args.ranking == "auto":
            payload["ranking"] = {
                "source": "llm" if outcome.weights is not None else "default",
                "weights": outcome.weights.model_dump() if outcome.weights else None,
            }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_human(outcome.papers, args.top)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="qatlas-search",
        description="Multi-source academic paper search for QuantumAtlas.",
    )
    p.add_argument("query", nargs="?", help='Search query (use "quotes" for exact phrases)')
    p.add_argument("--version", action="version", version=f"qatlas-search {__version__}")
    p.add_argument("--list-tools", action="store_true", help="List backends and exit")
    p.add_argument(
        "--direct",
        action="store_true",
        help="Query backends locally (bring-your-own keys; bypasses qatlasd, "
        "no metering / identity anchoring). Default: go through qatlasd.",
    )
    p.add_argument("--server", help="qatlasd base URL (server mode)")
    p.add_argument("--token", help="qatlasd bearer token (server mode)")
    p.add_argument(
        "--agent",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Ask the server for an LLM conclusion over the hits "
        "(server mode only; default: on)",
    )
    p.add_argument(
        "--tools",
        help="Comma-separated backend allow-list (default: from config). "
        "e.g. arxiv,openalex,semantic_scholar,crossref,catalog",
    )
    p.add_argument(
        "--ranking",
        choices=("auto",),
        default=None,
        help="Extract ranking weights from the query with one LLM call "
        "(direct mode; needs the agent LLM configured)",
    )
    p.add_argument("--max-results", type=int, default=None, help="Max hits to return")
    p.add_argument("--top", type=int, default=15, help="How many ranked results to show")
    p.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    p.add_argument("-v", "--verbose", action="store_true", help="Show per-backend counts/errors")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    settings = get_settings()

    if args.list_tools:
        return _list_tools(settings)

    if not args.query:
        print("error: a query is required (or use --list-tools)", file=sys.stderr)
        return 2

    if args.direct:
        return _run_direct(args, settings)
    return _run_server(args)


if __name__ == "__main__":
    raise SystemExit(main())
