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
from datetime import date
from pathlib import Path
from typing import Optional

import requests

from qatlas_search import __version__
from qatlas_search.backends import all_backends, select_backends
from qatlas_search.config import Settings, get_settings
from qatlas_search.engine import run_direct
from qatlas_search.intent import extract_weights
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorers import ScorerError, capabilities, compile_scorer
from qatlas_search.scorers.schema import MAX_PROGRAM_BYTES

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


def _paper_dict(p: Paper, *, custom: bool = False, explanation: dict | None = None) -> dict:
    # Keep the legacy rounded component bill, but never apply it to a custom
    # score: custom values can be negative and carry more than four decimals.
    detail = {} if custom else {k: round(v, 4) for k, v in (p.score_detail or {}).items()}
    result = {
        "title": p.title,
        "authors": p.authors,
        "year": p.year,
        "citations": p.citations,
        "doi": p.doi,
        "arxiv_id": p.arxiv_id,
        "url": p.url,
        "venue": p.venue,
        "source": p.source,
        "score": p.score if custom else (round(sum(detail.values()), 4) if detail else round(p.score, 4)),
        "score_detail": detail or None,
    }
    if custom and explanation is not None:
        result["score_explanation"] = explanation
    return result


def _print_human(
    papers: list[Paper], top: int, *, custom: bool = False,
    explanations: list[dict] | None = None,
) -> None:
    if not papers:
        print("No results.", file=sys.stderr)
        return
    for i, p in enumerate(papers[:top], 1):
        cites = "?" if p.citations is None else str(p.citations)
        year = p.year or "----"
        ident = p.doi or p.arxiv_id or ""
        print(f"{i:>2}. [{year}] {p.title}")
        score = str(p.score) if custom else f"{p.score:.3f}"
        print(
            f"    score={score}  citations={cites}  sources={p.source}"
            + (f"  {ident}" if ident else "")
        )
        if p.url:
            print(f"    {p.url}")
        if custom and explanations is not None and i <= len(explanations):
            print("    " + json.dumps({"score_explanation": explanations[i - 1]}, ensure_ascii=False))


class _CLIError(Exception):
    """Safe local validation detail, without OS paths or raw input echoes."""

    def __init__(self, code: str, message: str, field: str):
        self.detail = {"code": code, "message": message, "field": field}
        super().__init__(message)


def _validate_scorer_args(args: argparse.Namespace) -> None:
    custom = args.ranking == "scorer"
    has_file = args.scorer_file is not None
    if not args.direct and (custom or has_file or args.explain):
        raise _CLIError(
            "scorer_server_unsupported",
            "Scorer parameters and --explain are not supported in server mode; use --direct.",
            "ranking",
        )
    if custom and not has_file:
        raise _CLIError("scorer_required", "--ranking scorer requires --scorer-file.", "scorer_file")
    if has_file and not custom:
        raise _CLIError("scorer_mode_mismatch", "--scorer-file requires --ranking scorer.", "ranking")
    if custom:
        if args.top <= 0:
            raise _CLIError("invalid_top", "--top must be greater than zero in scorer mode.", "top")
        if args.max_results is not None and args.max_results <= 0:
            raise _CLIError(
                "invalid_max_results", "--max-results must be greater than zero in scorer mode.", "max_results"
            )


def _read_scorer_program(path: str):
    # Bound the binary read before decoding or parsing. stat() alone would be
    # racy and would not protect against special files or a growing file.
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_PROGRAM_BYTES + 1)
    except (OSError, ValueError):
        raise _CLIError("scorer_file_error", "Cannot read scorer file.", "scorer_file") from None
    if len(raw) > MAX_PROGRAM_BYTES:
        raise _CLIError(
            "scorer_too_large", f"Scorer file exceeds the {MAX_PROGRAM_BYTES}-byte limit.", "scorer_file"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _CLIError("scorer_encoding_error", "Scorer file must be UTF-8.", "scorer_file") from None
    try:
        program = json.loads(text)
    except (ValueError, RecursionError):
        raise _CLIError("scorer_json_error", "Scorer file must contain valid JSON.", "scorer_file") from None
    return compile_scorer(program)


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
    # Static errors must fail before availability checks, key injection or any
    # search/intent call. Compile once and share that plan with the engine.
    scorer = _read_scorer_program(args.scorer_file) if args.ranking == "scorer" else None
    if args.max_results is not None:
        settings.max_results_per_tool = args.max_results
    if scorer is not None and settings.max_results_per_tool <= 0:
        raise _CLIError(
            "invalid_max_results", "Configured max results must be greater than zero in scorer mode.", "max_results"
        )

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

    scorer_options = (
        {"scorer": scorer, "explain": args.explain, "explain_top": max(args.top, 0),
         "as_of_year": args.as_of_year}
        if scorer is not None else {}
    )
    outcome = run_direct(
        query,
        backends,
        settings,
        weights_provider=(lambda: extract_weights(args.query, settings)) if args.ranking == "auto" else None,
        **scorer_options,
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

    explanations = outcome.score_explanations if scorer is not None and args.explain else None
    if args.json:
        payload: dict = {
            "query": query.text,
            "results": [
                _paper_dict(
                    p, custom=scorer is not None,
                    explanation=explanations[i] if explanations is not None and i < len(explanations) else None,
                )
                for i, p in enumerate(outcome.papers[: args.top])
            ],
        }
        if scorer is not None:
            payload["ranking"] = outcome.scorer_ranking
        elif args.ranking == "auto":
            payload["ranking"] = {
                "source": "llm" if outcome.weights is not None else "default",
                "weights": outcome.weights.model_dump() if outcome.weights else None,
            }
        # Do not inflate bounded custom traces with pretty-print indentation.
        # Legacy default/auto JSON remains pretty-printed for compatibility.
        print(json.dumps(payload, ensure_ascii=False, indent=None if scorer is not None else 2))
    else:
        _print_human(outcome.papers, args.top, custom=scorer is not None, explanations=explanations)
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
        choices=("auto", "scorer"),
        default=None,
        help="Direct mode: auto extracts weights with one configured LLM call; "
        "scorer executes the program supplied by --scorer-file.",
    )
    p.add_argument("--scorer-file", metavar="PATH", help="UTF-8 JSON scoring program (direct scorer mode; max 4 KiB)")
    p.add_argument("--explain", action="store_true", help="Include custom score execution trees (direct mode)")
    p.add_argument(
        "--list-scoring-capabilities", action="store_true",
        help="Print local scoring capabilities as JSON; no query or configuration required",
    )
    p.add_argument("--max-results", type=int, default=None, help="Max hits to return")
    p.add_argument("--top", type=int, default=15, help="How many ranked results to show")
    p.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    p.add_argument("-v", "--verbose", action="store_true", help="Show per-backend counts/errors")
    return p


def main(argv: list[str] | None = None) -> int:
    as_of_year = date.today().year
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    args.as_of_year = as_of_year
    if args.list_scoring_capabilities:
        print(json.dumps(capabilities(), ensure_ascii=False, indent=2))
        return 0

    try:
        # Server scorer options fail before config loading or auth resolution,
        # including --explain without an explicit --ranking scorer.
        _validate_scorer_args(args)
        settings = get_settings()
        if args.list_tools:
            return _list_tools(settings)

        if not args.query:
            print("error: a query is required (or use --list-tools or --list-scoring-capabilities)", file=sys.stderr)
            return 2

        if args.direct:
            return _run_direct(args, settings)
        return _run_server(args)
    except (ScorerError, _CLIError) as exc:
        print(json.dumps({"detail": exc.detail}, ensure_ascii=False), file=sys.stderr)
        return 2 if isinstance(exc, _CLIError) else 1


if __name__ == "__main__":
    raise SystemExit(main())
