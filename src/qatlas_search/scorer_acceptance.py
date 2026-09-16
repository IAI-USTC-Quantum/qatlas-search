"""Offline-first finite-sample regression; not a universal semantic proof.

Run ``python -m qatlas_search.scorer_acceptance`` without configuration/network.
``--live`` explicitly opts into the configured generator's existing deadline,
response/token budgets and at most two completions. No retrieval is performed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence

from qatlas_search import __version__
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorers import CompiledScorer, ScorerError, compile_scorer, rank_candidates
from qatlas_search.scorers.schema import FEATURE_VERSION

QUERY = "quantum error correction"
REQUIREMENTS = "只要2020年之后，最终分数直接使用系统已有的 lexical 特征，按分数降序排序，不加入引用数或其他加分项。"
EXPECTED_PROGRAM = {
    "language": "qatlas-expr-v1",
    "filter": "coalesce(year, 0) > 2020",
    "score": "lexical",
}
AS_OF_YEAR = 2030
SCOPE = "Finite synthetic samples only; not a universal semantic proof."


class AcceptanceError(Exception):
    """Fixed, non-sensitive diagnostic, never model prose or expressions."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def synthetic_papers() -> list[Paper]:
    """Fresh, uniquely identified fixtures, including independent perturbations.

    Each title/abstract pair occurs with citations 0 and 99999 (also missing),
    years 2021 and 2024, and one/multiple sources. Thus those changes must leave
    scores unchanged, rather than merely preserving order on lexical=1 hits.
    """
    papers = []
    for title, abstract in (
        ("Botanical field observations", None),
        ("Quantum devices", None),
        ("Quantum error correction", None),
        ("Laboratory observations", "quantum error correction"),
    ):
        for year in (None, 2019, 2020, 2021, 2022, 2024, 2030):
            for citations in (0, 99999, None):
                for source in ("synthetic", "synthetic,independent"):
                    papers.append(Paper(
                        title=title, abstract=abstract, year=year,
                        citations=citations, source=source,
                        doi=f"10.0000/scorer-acceptance-{len(papers):03d}",
                    ))
    return papers


def _signature(papers: list[Paper]) -> list[tuple[str, str, float]]:
    return [(paper.identity_key(), paper.title, paper.score) for paper in papers]


def validate_generated_program(program: dict | CompiledScorer) -> dict:
    """Pure compiler/runtime comparison against the fixed expected program.

    Every fixture is checked individually, including rejected fixtures; then
    the full ranked lists are compared (no top-k truncation or normalization).
    Exact scores, identity, title and stable descending order must all match.
    Equivalent programs can pass these samples; this is not a general proof.
    Raises ScorerError for invalid programs, AcceptanceError for mismatches.
    """
    compiled = program if isinstance(program, CompiledScorer) else compile_scorer(program)
    expected = compile_scorer(EXPECTED_PROGRAM)
    fixtures = synthetic_papers()
    query = SearchQuery.parse(QUERY, max_results=len(fixtures))

    def ranked(items: list[Paper], scorer: CompiledScorer) -> list[Paper]:
        return rank_candidates(query, items, scorer, as_of_year=AS_OF_YEAR).papers

    # Singleton comparison ensures every exclusion/retention/score is checked,
    # independently of whether the fixture would appear near the top of a list.
    for paper in fixtures:
        if _signature(ranked([paper], compiled)) != _signature(ranked([paper], expected)):
            raise AcceptanceError("semantic_mismatch")
    expected_ranked = ranked(fixtures, expected)
    if _signature(ranked(fixtures, compiled)) != _signature(expected_ranked):
        raise AcceptanceError("ranking_mismatch")
    return {
        "fixtures_checked": len(fixtures),
        "retained": len(expected_ranked),
        "excluded": len(fixtures) - len(expected_ranked),
        "verification_scope": SCOPE,
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse normally echoes unknown input, which could contain a secret.
        raise AcceptanceError("invalid_arguments")


def _live_program(report: dict) -> dict:
    # Intentionally lazy: the default path neither loads config nor imports the
    # model transport. Usage is owned here, so failures retain known tokens.
    from qatlas_search.config import get_settings
    from qatlas_search.scorer_generation import GenerationError, GenerationRequest, Usage, generate_scorer

    usage = Usage()
    try:
        settings = get_settings()
        if not settings.scorer_generation_available():
            raise AcceptanceError("generation_unavailable")
        report["generation_attempted"] = True
        result = asyncio.run(generate_scorer(
            GenerationRequest(query=QUERY, requirements=REQUIREMENTS), settings, usage,
        ))
        # Do not echo summary, warnings, raw response or an exception message.
        return result["scorer"]
    except GenerationError as exc:
        raise AcceptanceError(exc.detail["code"]) from None
    finally:
        report["usage"] = {"llm_tokens": usage.llm_tokens}


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(
        prog="python -m qatlas_search.scorer_acceptance", allow_abbrev=False,
        description="Offline-first scorer regression. " + SCOPE,
    )
    parser.add_argument(
        "--live", action="store_true",
        help="opt into real configured model calls (at most two completions; existing budgets apply)",
    )
    report = {
        "mode": "offline", "model_called": False, "passed": False,
        "version": __version__, "feature_version": FEATURE_VERSION,
        "usage": {"llm_tokens": 0}, "verification_scope": SCOPE,
    }
    try:
        args = parser.parse_args(argv)
        if args.live:
            report["mode"] = "live"
            # Generator entry does not prove an HTTP call happened (its budget
            # can reject before transport). Do not misreport model_called=true.
            del report["model_called"]
            report["generation_attempted"] = False
            program = _live_program(report)
        else:
            program = EXPECTED_PROGRAM
        compiled = compile_scorer(program)
        report.update(validate_generated_program(compiled))
        report.update(passed=True, code="ok", scorer=compiled.program.model_dump())
    except AcceptanceError as exc:
        report["code"] = exc.code
    except ScorerError as exc:
        report["code"] = exc.detail["code"]
    except TimeoutError:
        report["code"] = "generation_timeout"
    except Exception:
        # Config/transport/library errors must never expose private exception
        # text, URLs, headers, keys, response bodies or tracebacks.
        report["code"] = "acceptance_error"
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
