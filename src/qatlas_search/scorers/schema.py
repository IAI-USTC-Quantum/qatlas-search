"""Versioned public scorer format, safe errors and machine-readable reference."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

LANGUAGE = "qatlas-expr-v1"
FEATURE_VERSION = "v1"
MAX_PROGRAM_BYTES = 4096
MAX_CANDIDATES = 1000
MAX_EXPLANATION_BYTES = 65536
MAX_REQUEST_BYTES = 65536
MAX_JSON_DEPTH = 64
MAX_AST_NODES = 256
MAX_AST_DEPTH = 32
MAX_PARSE_NESTING = 32


class ScorerError(ValueError):
    """Expected, public-safe failure; never includes expressions or input objects."""

    def __init__(
        self, code: str, message: str, *, status_code: int = 422,
        field: str = "scorer", position: dict | None = None,
        candidate_index: int | None = None, **context: int,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = {"code": code, "message": message, "field": field}
        if position is not None:
            self.detail["position"] = position
        if candidate_index is not None:
            self.detail["candidate_index"] = candidate_index
        self.detail.update(context)


class ScorerProgram(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    language: Literal["qatlas-expr-v1"]
    filter: str = "true"
    score: str


def capabilities() -> dict:
    """Return fresh JSON-safe data; callers cannot mutate compiler registries."""
    return {
        "language": LANGUAGE,
        "languages": [LANGUAGE],
        "feature_version": FEATURE_VERSION,
        "schema": ScorerProgram.model_json_schema(),
        "features": {
            "lexical": {"type": "number", "unit": "ratio", "range": [0, 1], "missing": "never", "definition": "Existing unweighted lexical base: title full, abstract half; existing token/IDF semantics."},
            "phrase": {"type": "number", "unit": "bonus", "range": {"min": 0}, "missing": "never", "definition": "Existing required-phrase bonus: title 0.5, abstract 0.25 per phrase; can exceed 1."},
            "citations": {"type": "number|null", "unit": "citations", "missing": "Unknown or negative sentinel becomes null; known zero remains zero."},
            "year": {"type": "number|null", "unit": "calendar_year", "missing": "Missing or nonpositive year becomes null."},
            "age_years": {"type": "number|null", "unit": "years", "missing": "Null when year is null.", "definition": "max(as_of_year - year, 0)"},
            "source_count": {"type": "number", "unit": "sources", "missing": "never", "definition": "Count distinct, stripped, nonempty comma-separated sources after merge."},
        },
        "operators": {
            "precedence_high_to_low": [["parentheses", "function calls"], ["unary +", "unary -"], ["*", "/"], ["+", "-"], ["<", "<=", ">", ">=", "==", "!="], ["not"], ["and"], ["or"]],
            "arithmetic": "Finite non-null numbers only; binary arithmetic is left-associative; division by zero fails.",
            "comparison": "Ordering requires non-null numbers; == and != require same non-null type. No chained comparisons.",
            "boolean": "Strict boolean operands/results; and/or short-circuit left to right. No boolean-to-number conversion.",
        },
        "functions": {
            "min": {"signature": "min(number, number) -> number", "domain": "finite numbers"},
            "max": {"signature": "max(number, number) -> number", "domain": "finite numbers"},
            "abs": {"signature": "abs(number) -> number", "domain": "finite numbers"},
            "clamp": {"signature": "clamp(x: number, lo: number, hi: number) -> number", "domain": "lo <= hi"},
            "log1p": {"signature": "log1p(x: number) -> number", "domain": "x > -1"},
            "sqrt": {"signature": "sqrt(x: number) -> number", "domain": "x >= 0"},
            "exp": {"signature": "exp(x: number) -> number", "domain": "finite result; overflow fails"},
            "coalesce": {"signature": "coalesce(x: T|null, fallback: T) -> T", "domain": "Same base type; fallback must be non-null.", "short_circuit": "fallback evaluated only when x is null; non-null x is also accepted"},
            "is_missing": {"signature": "is_missing(x: T|null) -> boolean", "domain": "Any supported type, including non-null types"},
            "where": {"signature": "where(condition: boolean, a: T, b: T) -> T", "domain": "Same branch base type; nullable if either branch nullable.", "short_circuit": "Only selected branch is evaluated"},
        },
        "semantics": {
            "literals": "Finite decimal floating-point/integer syntax with optional exponent; lowercase true/false only. No strings, null literal, numeric underscores or base prefixes.",
            "nullable": "Use coalesce before arithmetic/comparison or a numeric score; no branch/filter non-null inference.",
            "evaluation": "filter defaults to true; false skips score. No candidates means no runtime evaluation. Only executed numeric features/intermediates are validated.",
            "identity_queries": "Without query text lexical and phrase are both zero.",
            "ranking": "Merged full candidates; finite custom scores descending, ties stable; not normalized or rounded.",
            "position": "One-based line/column in outer-whitespace-trimmed effective expression; end position is exclusive.",
            "hash": "SHA256 of canonical typed plan with language and feature version; whitespace/parentheses and numeric spelling do not matter; years/data excluded.",
            "explanations": "Single execution trace, only used features and executed nodes; bounded top-hit retention and total JSON list budget, including truncated placeholders.",
        },
        "limits": {
            "max_program_bytes": MAX_PROGRAM_BYTES, "max_request_bytes": MAX_REQUEST_BYTES,
            "max_json_depth": MAX_JSON_DEPTH,
            "max_ast_nodes": MAX_AST_NODES, "max_ast_depth": MAX_AST_DEPTH,
            "max_parse_nesting": MAX_PARSE_NESTING, "max_candidates": MAX_CANDIDATES,
            "max_explanation_bytes": MAX_EXPLANATION_BYTES,
            "program_size_encoding": "UTF-8 compact JSON with ensure_ascii=false, including supplied fields before whitespace normalization",
            "ast_counting": "filter and score combined, including expression roots, operators and name contexts; depth root is 1",
        },
        "examples": [
            {"language": LANGUAGE, "score": "lexical * exp(-coalesce(age_years, 10) / 2)"},
            {"language": LANGUAGE, "filter": "lexical >= 0.6 and not is_missing(citations)", "score": "log1p(coalesce(citations, 0))"},
            {"language": LANGUAGE, "score": "where(coalesce(age_years, 100) <= 2, lexical + phrase, lexical * log1p(coalesce(citations, 0)))"},
        ],
        "supported_modes": ["HTTP search", "CLI direct", "identity search", "agent summary after scoring"],
        "unsupported": ["multi", "CLI server until qatlasd forwarding", "rank endpoint", "candidate export", "automatic scorer generation", "assignment", "loops", "recursion", "imports", "attributes", "subscripts", "containers", "comprehensions", "strings", "chained comparisons", "power", "arbitrary code/host functions", "network/files", "randomness", "cross-candidate statistics", "branch null inference"],
    }
