"""Ship executable example programs, not just illustrative documentation."""
from pathlib import Path

import pytest

from qatlas_search.cli import _read_scorer_program
from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scorers import rank_candidates


@pytest.mark.parametrize("filename, first_title", [
    ("recent.json", "surface code threshold recent"),
    ("classic.json", "surface code threshold classic"),
    ("annual-rate.json", "surface code threshold classic"),
])
def test_shipped_programs_are_valid_and_express_different_preferences(filename, first_title):
    path = Path(__file__).resolve().parent.parent / "docs" / "examples" / "scorers" / filename
    program = _read_scorer_program(str(path))
    candidates = [
        Paper(title="surface code threshold recent", citations=20, year=2025),
        Paper(title="surface code threshold classic", citations=3000, year=2016),
        Paper(title="surface code threshold middle", citations=200, year=2023),
    ]
    batch = rank_candidates(SearchQuery.parse("surface code threshold"), candidates, program,
                            as_of_year=2026, explain=True, explain_top=3)
    assert batch.papers[0].title == first_title
    assert len(batch.papers) == len(batch.explanations) == 3
    assert all(p.score_detail is None for p in batch.papers)
