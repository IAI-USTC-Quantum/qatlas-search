"""Lazy v1 features over already-merged papers; no metadata is exposed to DSL."""
from __future__ import annotations

import math

from qatlas_search.models import Paper, SearchQuery
from qatlas_search.scoring import _lexical_parts


def finite_number(value: object) -> float:
    """No bool coercion, arbitrary numeric protocols or non-finite floats."""
    if type(value) not in (int, float):
        raise ValueError("Expected a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Expected a finite number")
    return number


class FeatureValues:
    """Load only executed feature references, caching at most six values."""

    __slots__ = ("_query", "_paper", "_year", "_cache", "_lexical_pair")

    def __init__(self, query: SearchQuery, paper: Paper, as_of_year: int):
        self._query = query
        self._paper = paper
        self._year = as_of_year
        self._cache: dict[str, float | None] = {}
        self._lexical_pair: tuple[float, float] | None = None

    def get(self, name: str) -> float | None:
        if name in self._cache:
            return self._cache[name]
        if name in ("lexical", "phrase"):
            # Reuse the existing lexical definition, including IDF and phrases.
            if self._lexical_pair is None:
                self._lexical_pair = _lexical_parts(self._query, self._paper)
            value = finite_number(self._lexical_pair[0 if name == "lexical" else 1])
        elif name in ("citations", "year"):
            raw = getattr(self._paper, name)
            value = None if raw is None else finite_number(raw)
            if value is not None and (value < 0 if name == "citations" else value <= 0):
                value = None
        elif name == "age_years":
            year = self.get("year")
            value = None if year is None else finite_number(max(finite_number(self._year) - year, 0.0))
        elif name == "source_count":
            value = float(len({s.strip() for s in self._paper.source.split(",") if s.strip()}))
        else:  # Compiler is the only caller and owns the fixed name whitelist.
            raise ValueError("Unknown feature")
        self._cache[name] = value
        return value
