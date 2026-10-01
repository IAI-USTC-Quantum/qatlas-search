"""``qatlas-search`` — multi-source academic paper search CLI.

Two modes:

* **server mode (default)**: POST to qatlasd's ``/api/search/agentic``.
  qatlasd terminates user auth, meters usage and anchors identities, then fans
  out to a qatlas-search service instance. Server URL + bearer token resolve
  in order: ``--server``/``--token`` flags → the plugin ``CliContext`` (when
  mounted as the ``qatlas search`` command) → the qatlas client auth (lazy
  import; the ``qatlas`` package is optional and its absence is fine) → the
  top-level ``server_url``/``token`` of ``~/.config/qatlas/config.yaml``.
* **``--direct``**: query the backends from this process
  (``engine.run_direct``) — bring-your-own keys, bypasses qatlasd entirely:
  no metering, no identity anchoring.

Subcommands (all server mode, via qatlasd):

* ``survey GOAL [--author …] [--year-from …] …`` — rule-based survey search
  (``POST /api/search/survey``), post-filter bounded coverage;
* ``multi QUERY [--sources a,b]`` — per-backend raw hit lists without
  cross-source fusion (``POST /api/search/multi``).

Examples::

    qatlas-search "surface code threshold"
    qatlas-search "VQE ansatz" --no-agent --max-results 5
    qatlas-search --direct '"quantum supremacy" sampling' --tools arxiv,openalex --json
    qatlas-search --list-tools
    qatlas search survey "topological qubits" --author "Felix von Oppenheim" --min-citations 50
    qatlas search multi "quantum error correction" --sources arxiv,openalex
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
        "abstract": p.abstract,
        "raw_rank": p.raw_rank,
        "raw_score": p.raw_score,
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
    paper_ids: list[str | None] | None = None,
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
        if paper_ids is not None and i <= len(paper_ids) and paper_ids[i - 1]:
            print(f"    qatlas_id={paper_ids[i - 1]}")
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


def _resolve_server(
    args: argparse.Namespace, ctx: Optional[object] = None
) -> tuple[Optional[str], Optional[str]]:
    """(base_url, token): CLI flags → plugin CliContext → qatlas client auth → client config.yaml."""
    base = args.server
    token = args.token
    if not (base and token) and ctx is not None:
        base = base or (getattr(ctx, "server_base_url", "") or None)
        token = token or (getattr(ctx, "token", "") or None)
    if not (base and token):
        # Lazy: the qatlas client package is optional; any failure here just
        # falls through to the next resolution step.
        try:
            from qatlas.client.plugins.registry import build_cli_context

            resolved = build_cli_context()
            base = base or (resolved.server_base_url or None)
            token = token or (resolved.token or None)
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


def _server_post(base: str, token: Optional[str], path: str, payload: dict, timeout: float = _SERVER_TIMEOUT):
    """POST to qatlasd, preferring the qatlas client's shared plugin layer.

    When the ``qatlas`` client package is installed (the normal case — this
    CLI mounts as its plugin), requests go through
    ``qatlas.client.pluginsupport.server_request`` and inherit its auth /
    version-negotiation headers and TLS handling for free. Search calls are
    queries, so version negotiation treats them as reads: a (major, minor)
    mismatch warns once instead of hard-failing. Without the qatlas package
    (standalone ``qatlas-search`` usage) the plain requests call is kept.
    """
    try:
        from qatlas.client.plugins.base import CliContext
        from qatlas.client.pluginsupport import server_request

        request_ctx = CliContext(
            server_base_url=base, token=token or "", request_timeout=timeout
        )
        return server_request(request_ctx, "POST", path, json=payload, write=False)
    except ImportError:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return requests.post(
            f"{base.rstrip('/')}/{path.lstrip('/')}",
            json=payload,
            headers=headers,
            timeout=timeout,
        )


def _run_server(args: argparse.Namespace, ctx: Optional[object] = None) -> int:
    base, token = _resolve_server(args, ctx)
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
        resp = _server_post(base, token, "/api/search/agentic", payload)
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

    errors = data.get("errors") or {}
    if errors:
        failed = ", ".join(sorted(errors))
        print(f"# warning: search errors: {failed}", file=sys.stderr)
        if args.verbose:
            for name, err in errors.items():
                print(f"#   {name} ERROR: {err}", file=sys.stderr)
    # Preserve usable partial results; an errored empty search is not evidence
    # that no paper matches. Unanchored candidates are usable results too.
    exit_code = int(bool(errors) and not (data.get("results") or data.get("candidates")))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return exit_code

    conclusion = data.get("conclusion")
    if conclusion:
        print(conclusion)
        print()

    # Anchored results: each entry is {paper_id, hit, created}; the hit
    # carries the normalized paper fields, paper_id links the registry.
    papers: list[Paper] = []
    paper_ids: list[str | None] = []
    for r in data.get("results") or []:
        hit = dict(r.get("hit") or {})
        hit.setdefault("url", None)
        p = Paper(**{k: v for k, v in hit.items() if k in Paper.model_fields})
        if r.get("paper_id"):
            p.url = p.url or f"{base.rstrip('/')}/zh/papers/{r['paper_id']}"
        papers.append(p)
        paper_ids.append(r.get("paper_id"))
    _print_human(papers, args.top, paper_ids=paper_ids)

    usage = data.get("usage") or {}
    if usage:
        print(
            f"# usage today: {usage.get('today', '?')}/{usage.get('limit', '?')}"
            f"  llm_tokens={usage.get('llm_tokens', 0)}",
            file=sys.stderr,
        )

    return exit_code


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
            "errors": outcome.errors,
            "per_backend_counts": outcome.per_backend_counts,
            "reinject_counts": outcome.reinject_counts,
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
    return int(bool(outcome.errors) and not outcome.papers)


# ---------------------------------------------------------------------------
# `qatlas search survey` — rule-based survey search via qatlasd
# ---------------------------------------------------------------------------


_DOCS_URL = "https://qatlas.hfnl.app.chenzhaoyun.com/doc/guide/cli.html"


def build_survey_parser(prog: str = "qatlas search survey") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Rule-based survey search via qatlasd (/api/search/survey). Rules "
            "filter retrieved metadata — coverage is post-filter bounded, NOT "
            "exhaustive over all literature."
        ),
        epilog=(
            "examples:\n"
            '  qatlas search survey "topological qubits" \\\n'
            '      --author "Felix von Oppenheim" --year-from 2020 --min-citations 50\n'
            '  qatlas search survey "surface codes" --query "surface code threshold" \\\n'
            "      --query mbqec --sort citations --json\n"
            "\n"
            "notes:\n"
            "  - identity hits are anchored in the paper registry;\n"
            "  - --agent (default on) lets the server plan queries with an LLM\n"
            "    and consumes the per-user agentic daily quota;\n"
            "  - requires a qatlasd PAT with papers:read (qatlas auth login).\n"
            "\n"
            f"documentation: {_DOCS_URL}"
        ),
    )
    p.add_argument("goal", help="survey goal (what the survey should cover)")
    p.add_argument(
        "--query",
        dest="queries",
        action="append",
        metavar="Q",
        help="explicit retrieval query (repeatable, max 6; default derives "
        "from the goal and author rules)",
    )
    p.add_argument("--author", dest="authors", action="append", help="author filter (repeatable)")
    p.add_argument("--venue", dest="venues", action="append", help="venue filter (repeatable)")
    p.add_argument("--year-from", type=int, default=None, help="publication year lower bound (1600-2100)")
    p.add_argument("--year-to", type=int, default=None, help="publication year upper bound (1600-2100)")
    p.add_argument("--min-citations", type=int, default=None, help="minimum citation count")
    p.add_argument(
        "--sort",
        choices=("relevance", "newest", "citations"),
        default=None,
        help="hit ordering over the bounded retrieved set (default: relevance)",
    )
    p.add_argument(
        "--sources",
        help="comma-separated backend allow-list (default: semantic_scholar,arxiv,openalex)",
    )
    p.add_argument("--max-results", type=int, default=25, help="max hits (1-100; default 25)")
    p.add_argument(
        "--agent",
        dest="agentic",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="let the server plan queries with an LLM — consumes agentic daily "
        "quota (default: on)",
    )
    p.add_argument("--top", type=int, default=15, help="hits to show (default 15)")
    p.add_argument("--json", action="store_true", help="emit the raw server response as JSON")
    p.add_argument("-v", "--verbose", action="store_true", help="show per-query run details")
    p.add_argument("--server", help="qatlasd base URL")
    p.add_argument("--token", help="qatlasd bearer token")
    return p


def _survey_payload(args: argparse.Namespace) -> dict:
    payload: dict = {
        "goal": args.goal,
        "sources": (
            [s.strip() for s in args.sources.split(",") if s.strip()]
            if args.sources
            else ["semantic_scholar", "arxiv", "openalex"]
        ),
        "max_results": args.max_results,
        "agentic": args.agentic,
    }
    if args.queries:
        payload["queries"] = args.queries
    rules: dict = {}
    if args.authors:
        rules["authors"] = args.authors
    if args.venues:
        rules["venues"] = args.venues
    if args.year_from is not None:
        rules["year_from"] = args.year_from
    if args.year_to is not None:
        rules["year_to"] = args.year_to
    if args.min_citations is not None:
        rules["min_citations"] = args.min_citations
    if args.sort:
        rules["sort"] = args.sort
    if rules:
        payload["rules"] = rules
    return payload


def _run_survey_command(argv: list[str], ctx: Optional[object] = None) -> int:
    prog = "qatlas search survey" if ctx is not None else "qatlas-search survey"
    args = build_survey_parser(prog).parse_args(argv)
    if not args.goal.strip():
        print("error: survey goal must not be blank", file=sys.stderr)
        return 2
    if args.queries and len(args.queries) > 6:
        print(f"error: at most 6 --query values allowed (got {len(args.queries)})", file=sys.stderr)
        return 2
    base, token = _resolve_server(args, ctx)
    if not (base and token):
        print(
            "error: no qatlasd server/token could be resolved. Run "
            "`qatlas auth login` first, or pass --server/--token.",
            file=sys.stderr,
        )
        return 2

    try:
        resp = _server_post(base, token, "/api/search/survey", _survey_payload(args))
        if resp.status_code == 429:
            data = resp.json()
            usage = data.get("usage") or data.get("metering") or {}
            print(
                f"error: {data.get('detail', 'daily limit reached')} "
                f"(today {usage.get('today', '?')}/{usage.get('limit', '?')})",
                file=sys.stderr,
            )
            return 1
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        print(f"error: survey search failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    coverage = data.get("coverage") or {}
    print(
        f"# coverage: filter_mode={coverage.get('filter_mode', '?')} "
        f"exhaustive={coverage.get('exhaustive', '?')} "
        f"queries={coverage.get('query_count', '?')} (rules filter retrieved "
        "metadata; not an exhaustive survey)",
        file=sys.stderr,
    )
    plan = data.get("plan") or {}
    if args.verbose:
        for q in plan.get("queries") or []:
            print(f"# query: {q}", file=sys.stderr)
        for w in plan.get("warnings") or []:
            print(f"# plan warning: {w}", file=sys.stderr)

    hits = data.get("hits") or []
    papers = [
        Paper(**{k: v for k, v in dict(h).items() if k in Paper.model_fields})
        for h in hits
    ]
    _print_human(papers, args.top)

    metering = data.get("metering") or {}
    if metering:
        print(
            f"# usage today: {metering.get('today', '?')}/{metering.get('limit', '?')}"
            f"  llm_tokens={(data.get('usage') or {}).get('llm_tokens', 0)}",
            file=sys.stderr,
        )
    errors = data.get("errors") or {}
    if errors:
        print(f"# warning: partial failure: {', '.join(sorted(errors))}", file=sys.stderr)
        if args.verbose:
            for name, err in errors.items():
                print(f"#   {name} ERROR: {err}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# `qatlas search multi` — per-backend raw search via qatlasd
# ---------------------------------------------------------------------------


def build_multi_parser(prog: str = "qatlas search multi") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Per-backend raw search via qatlasd (/api/search/multi): every "
            "selected backend returns its own hit list in the platform's own "
            "ordering — no cross-source fusion or scoring. Personal backend "
            "keys configured on the server are injected automatically."
        ),
        epilog=(
            "examples:\n"
            '  qatlas search multi "quantum error correction" --sources arxiv,openalex\n'
            '  qatlas search multi "fault tolerance" --sources semantic_scholar,wikipedia --json\n'
            "\n"
            "notes:\n"
            "  - available backends: qatlas search --list-tools (server mode\n"
            "    shows live availability + your configured keys);\n"
            "  - key-requiring backends (CORE, NASA ADS, IEEE, Scopus, ...) use\n"
            "    the personal keys saved in your qatlasd dashboard;\n"
            "  - requires a qatlasd PAT with papers:read (qatlas auth login).\n"
            "\n"
            f"documentation: {_DOCS_URL}"
        ),
    )
    p.add_argument("query", help='search query (use "quotes" for exact phrases)')
    p.add_argument(
        "--sources",
        help="comma-separated backend allow-list (e.g. arxiv,openalex,wikipedia); "
        "default is the server-side selection",
    )
    p.add_argument("--max-results", type=int, default=10, help="max hits per backend (default 10)")
    p.add_argument("--top", type=int, default=10, help="hits to show per backend (default 10)")
    p.add_argument("--json", action="store_true", help="emit the raw server response as JSON")
    p.add_argument("-v", "--verbose", action="store_true", help="show per-backend hit counts")
    p.add_argument("--server", help="qatlasd base URL")
    p.add_argument("--token", help="qatlasd bearer token")
    return p


def _run_multi_command(argv: list[str], ctx: Optional[object] = None) -> int:
    prog = "qatlas search multi" if ctx is not None else "qatlas-search multi"
    args = build_multi_parser(prog).parse_args(argv)
    base, token = _resolve_server(args, ctx)
    if not (base and token):
        print(
            "error: no qatlasd server/token could be resolved. Run "
            "`qatlas auth login` first, or pass --server/--token.",
            file=sys.stderr,
        )
        return 2

    payload: dict = {"text": args.query, "max_results": args.max_results}
    if args.sources:
        payload["sources"] = [s.strip() for s in args.sources.split(",") if s.strip()]

    try:
        resp = _server_post(base, token, "/api/search/multi", payload)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        print(f"error: multi search failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    results = data.get("results") or {}
    for backend in sorted(results):
        hits = results[backend] or []
        print(f"== {backend} ({len(hits)} hits)")
        for i, h in enumerate(hits[: args.top], 1):
            ident = h.get("doi") or h.get("arxiv_id") or ""
            cites = "?" if h.get("citations") is None else str(h.get("citations"))
            year = h.get("year") or "----"
            print(f"{i:>3}. [{year}] {h.get('title') or '(no title)'}")
            line = f"      citations={cites}"
            if ident:
                line += f"  {ident}"
            if h.get("paper_id"):
                line += f"  paper_id={h['paper_id']}"
            print(line)
        print()

    errors = data.get("errors") or {}
    if errors:
        print(f"# warning: backend failures: {', '.join(sorted(errors))}", file=sys.stderr)
        if args.verbose:
            for name, err in errors.items():
                print(f"#   {name} ERROR: {err}", file=sys.stderr)
    if args.verbose:
        for backend, hits in sorted(results.items()):
            print(f"#   {backend}: {len(hits or [])} hits", file=sys.stderr)
    return 0


def build_parser(prog: str = "qatlas-search") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Multi-source academic paper search for QuantumAtlas: one query is "
            "fanned out to arXiv / OpenAlex / Semantic Scholar / Crossref / "
            "PubMed / Europe PMC / DBLP / DOAJ / OpenAIRE / the qatlasd catalog "
            "(plus optional web and key-requiring backends), then fused into a "
            "single ranked list."
        ),
        epilog=(
            "modes (this parser covers the first two; the rest are subcommands):\n"
            "  qatlas search QUERY            agentic search via qatlasd (default):\n"
            "                                 fused hits + optional LLM conclusion,\n"
            "                                 metered against the per-user daily quota\n"
            "  qatlas search QUERY --direct   run the fan-out locally with your own\n"
            "                                 backend keys (no server, no metering)\n"
            "  qatlas search survey GOAL      rule-based survey search (author /\n"
            "                                 venue / year / citation filters)\n"
            "  qatlas search multi QUERY      per-backend raw results in each\n"
            "                                 platform's own ordering (no fusion)\n"
            "\n"
            "examples:\n"
            '  qatlas search "surface code threshold"\n'
            '  qatlas search "quantum error correction" --json --top 20\n'
            '  qatlas search "graph neural networks" --direct --tools arxiv,openalex,crossref\n'
            "  qatlas search --list-tools          # backend catalog (server mode: live)\n"
            "\n"
            "authentication (server mode):\n"
            "  server URL + PAT come from the qatlas client (qatlas auth login);\n"
            "  --server / --token override per call. papers:read scope required.\n"
            "\n"
            f"documentation: {_DOCS_URL}"
        ),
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


def main(argv: list[str] | None = None, ctx: Optional[object] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Subcommands (mounted under `qatlas search ...` when installed as the
    # qatlas CLI plugin). The bare `qatlas search "query"` form stays the
    # default agentic path for backward compatibility.
    prog = "qatlas search" if ctx is not None else "qatlas-search"
    if argv and argv[0] == "survey":
        return _run_survey_command(argv[1:], ctx)
    if argv and argv[0] == "multi":
        return _run_multi_command(argv[1:], ctx)

    as_of_year = date.today().year
    args = build_parser(prog).parse_args(argv)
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
        return _run_server(args, ctx)
    except (ScorerError, _CLIError) as exc:
        print(json.dumps({"detail": exc.detail}, ensure_ascii=False), file=sys.stderr)
        return 2 if isinstance(exc, _CLIError) else 1


if __name__ == "__main__":
    raise SystemExit(main())
