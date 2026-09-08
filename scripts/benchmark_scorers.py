"""Repeatable offline scorer benchmark, not an HTTP/upstream or quality test.

Run from the checkout: .venv/bin/python scripts/benchmark_scorers.py --repeats 5
Times exclude fixture construction and (for rank) compilation. Tracemalloc
measures Python allocations during a separate execution, not total process RSS.
"""
from __future__ import annotations

import argparse
import json
import platform
import statistics
import time
import tracemalloc

from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorers import compile_scorer, rank_candidates

PROGRAM = {
    "language": "qatlas-expr-v1",
    "filter": "lexical >= 0.5",
    "score": "where(coalesce(age_years, 100) <= 2, lexical + phrase, lexical * log1p(coalesce(citations, 0)))",
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error("repeats must be between 1 and 100")
    compile_ms = []
    for _ in range(args.repeats):
        start = time.perf_counter()
        compiled = compile_scorer(PROGRAM)
        compile_ms.append((time.perf_counter() - start) * 1000)
    query = SearchQuery.parse('"surface code" threshold')
    measurements = []
    for n in (100, 1000):
        papers = [Paper(
            title=f"surface code threshold {i}", abstract="surface code threshold",
            year=2000 + i % 27, citations=i, source="arxiv,openalex",
        ) for i in range(n)]
        for explain in (False, True):
            durations = []
            for _ in range(args.repeats):
                start = time.perf_counter()
                batch = rank_candidates(query, papers, compiled, as_of_year=2026,
                                        explain=explain, explain_top=100)
                durations.append((time.perf_counter() - start) * 1000)
            tracemalloc.start()
            rank_candidates(query, papers, compiled, as_of_year=2026,
                            explain=explain, explain_top=100)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            measurements.append({
                "candidates": n, "explain": explain,
                "rank_ms_median": round(statistics.median(durations), 3),
                "rank_ms_min": round(min(durations), 3),
                "rank_ms_max": round(max(durations), 3),
                "python_peak_kib": round(peak / 1024, 2),
                "explanation_json_bytes": len(json.dumps(batch.explanations).encode()) if explain else 0,
            })
    print(json.dumps({
        "python": platform.python_version(), "platform": platform.platform(),
        "repeats": args.repeats, "as_of_year": 2026, "explain_top": 100,
        "compile_ms_median": round(statistics.median(compile_ms), 3),
        "measurements": measurements,
        "note": "Local measurements, not latency guarantees; no network, no LLM, already-merged fixture candidates.",
    }, indent=2))


if __name__ == "__main__":
    main()
