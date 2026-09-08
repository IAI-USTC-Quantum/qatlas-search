"""Pure limited-plan interpreter, stable ranking and bounded single-run traces."""
from __future__ import annotations

import heapq
import json
import math
from dataclasses import dataclass
from types import MappingProxyType

from qatlas_search.models import Paper, SearchQuery

from .compiler import CompiledScorer, Plan
from .features import FeatureValues, finite_number
from .schema import MAX_CANDIDATES, MAX_EXPLANATION_BYTES, ScorerError


def _clamp(x: float, lo: float, hi: float) -> float:
    if lo > hi:
        raise ValueError("Invalid clamp bounds")
    return min(max(x, lo), hi)


# These are explicit registrations, never getattr(math, user_input).
_FUNCTIONS = MappingProxyType({
    "min": min, "max": max, "abs": abs, "clamp": _clamp,
    "log1p": math.log1p, "sqrt": math.sqrt, "exp": math.exp,
})


@dataclass(frozen=True, slots=True)
class ScoredBatch:
    papers: list[Paper]
    explanations: list[dict] | None


def _json_size(value: object) -> int:
    # Default JSON spacing is conservative relative to compact API encoding.
    return len(json.dumps(value, allow_nan=False).encode("utf-8"))


class _Trace:
    __slots__ = ("steps", "features", "truncated", "_remaining", "_limit")

    def __init__(self, limit: int):
        self.steps: list[dict] = []
        self.features: dict[str, float | None] = {}
        self.truncated = False
        self._limit = limit
        # Reserve fixed structure and at most six short feature/value pairs.
        self._remaining = max(0, limit - 512)

    def record(self, node: Plan, field: str, value: object, extra: dict) -> None:
        if node.op == "feature":
            self.features[node.value] = value
        event = {"field": field, "op": node.op, "position": node.position, "value": value, **extra}
        if node.op == "feature":
            event["feature"] = node.value
        size = _json_size(event) + 2
        if size <= self._remaining:
            self.steps.append(event)
            self._remaining -= size
        else:
            self.truncated = True

    def finish(self, index: int, score: float) -> dict:
        result = {"candidate_index": index, "features": self.features, "filter": True,
                  "score": score, "steps": self.steps, "truncated": self.truncated}
        while _json_size(result) > self._limit and self.steps:
            self.steps.pop()
            result["truncated"] = True
        if _json_size(result) > self._limit:
            return {"truncated": True}
        return result


def _execute(node: Plan, features: FeatureValues, field: str, index: int, trace: _Trace | None):
    """The only evaluator: each visited node executes once, and only once."""
    def child(n: int):
        return _execute(node.args[n], features, field, index, trace)

    extra = {}
    try:
        op = node.op
        if op == "literal":
            value = node.value
        elif op == "feature":
            value = features.get(node.value)
        elif op == "where":
            condition = child(0)
            value = child(1 if condition else 2)
            extra["branch"] = "then" if condition else "else"
        elif op == "coalesce":
            value = child(0)
            extra["used_fallback"] = value is None
            if value is None:
                value = child(1)
        elif op == "is_missing":
            value = child(0) is None
        elif op in ("and", "or"):
            visited = 0
            for arg in node.args:
                value = _execute(arg, features, field, index, trace)
                visited += 1
                if (op == "and" and not value) or (op == "or" and value):
                    break
            extra = {"evaluated_operands": visited, "skipped_operands": len(node.args) - visited}
        elif op == "positive":
            value = +child(0)
        elif op == "negative":
            value = -child(0)
        elif op == "not":
            value = not child(0)
        elif op in _FUNCTIONS:
            value = _FUNCTIONS[op](*(child(n) for n in range(len(node.args))))
        else:
            a, b = child(0), child(1)
            if op == "+":
                value = a + b
            elif op == "-":
                value = a - b
            elif op == "*":
                value = a * b
            elif op == "/":
                value = a / b
            elif op == "<":
                value = a < b
            elif op == "<=":
                value = a <= b
            elif op == ">":
                value = a > b
            elif op == ">=":
                value = a >= b
            elif op == "==":
                value = a == b
            elif op == "!=":
                value = a != b
            else:
                raise ValueError("Invalid plan operation")
        if node.kind == "number" or (node.kind == "number?" and value is not None):
            value = finite_number(value)
        elif node.kind == "boolean" and type(value) is not bool:
            raise ValueError("Invalid boolean result")
    except ScorerError:
        raise
    except ZeroDivisionError:
        raise ScorerError("division_by_zero", "Division by zero in executed expression.", field=field,
                          position=node.position, candidate_index=index) from None
    except (ValueError, OverflowError, TypeError):
        raise ScorerError("numeric_error", "Executed expression has an invalid numeric value, domain or non-finite result.",
                          field=field, position=node.position, candidate_index=index) from None
    if trace is not None:
        trace.record(node, field, value, extra)
    return value


def rank_candidates(
    query: SearchQuery, papers: list[Paper], program: CompiledScorer, *,
    as_of_year: int, explain: bool = False, explain_top: int = 100,
) -> ScoredBatch:
    """Rank all already-merged candidates; never mutate inputs, even on failure.

    Runtime has no constant folding: empty candidates do not execute even 1/0.
    Every candidate's temporary trace has a per-hit slice of the output budget;
    only a bounded heap of the best explain_top traces survives that candidate.
    """
    if len(papers) > MAX_CANDIDATES:
        raise ScorerError("candidate_limit", "Scorer candidate limit exceeded.", field="candidates",
                          limit=MAX_CANDIDATES, actual=len(papers))
    if type(as_of_year) is not int or as_of_year <= 0:
        raise ScorerError("context", "Reference year must be a positive integer.", field="as_of_year")
    if type(explain) is not bool:
        raise ScorerError("context", "Explain must be a boolean.", field="explain")
    if type(explain_top) is not int or explain_top < 0:
        raise ScorerError("context", "Explanation count must be a nonnegative integer.", field="explain_top")
    top = min(explain_top, len(papers), MAX_CANDIDATES) if explain else 0
    # Account for brackets and default JSON comma-space separators as well.
    per_hit_budget = (MAX_EXPLANATION_BYTES - 2 - 2 * max(top - 1, 0)) // top if top else 0
    best_traces: list[tuple[float, int, dict]] = []
    scored: list[tuple[int, Paper]] = []
    for index, paper in enumerate(papers):
        features = FeatureValues(query, paper, as_of_year)
        trace = _Trace(per_hit_budget) if top else None
        if not _execute(program.filter_plan, features, "filter", index, trace):
            continue
        score = _execute(program.score_plan, features, "score", index, trace)
        copied = paper.model_copy(update={"score": score, "score_detail": None})
        scored.append((index, copied))
        if trace is not None:
            entry = (score, -index, trace.finish(index, score))
            if len(best_traces) < top:
                heapq.heappush(best_traces, entry)
            elif entry[:2] > best_traces[0][:2]:
                heapq.heapreplace(best_traces, entry)
    scored.sort(key=lambda pair: pair[1].score, reverse=True)
    if not explain:
        explanations = None
    else:
        retained = {-negative_index: data for _, negative_index, data in best_traces}
        explanations = [retained[index] for index, _ in scored[:top]]
    return ScoredBatch([paper for _, paper in scored], explanations)
