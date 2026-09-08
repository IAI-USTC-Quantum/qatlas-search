"""Parse and type-check untrusted expressions into immutable, restricted plans.

Python's AST is only a syntax parser. No bytecode is generated or executed.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import math
import re
import tokenize
from dataclasses import dataclass
from types import MappingProxyType

from pydantic import ValidationError

from .schema import (
    FEATURE_VERSION, MAX_AST_DEPTH, MAX_AST_NODES, MAX_PARSE_NESTING,
    MAX_PROGRAM_BYTES, ScorerError, ScorerProgram,
)

FEATURE_TYPES = MappingProxyType({
    "lexical": "number", "phrase": "number", "citations": "number?",
    "year": "number?", "age_years": "number?", "source_count": "number",
})
FUNCTION_ARITY = MappingProxyType({
    "min": 2, "max": 2, "abs": 1, "clamp": 3, "log1p": 1,
    "sqrt": 1, "exp": 1, "coalesce": 2, "is_missing": 1, "where": 3,
})
_BINARY = MappingProxyType({ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"})
_COMPARE = MappingProxyType({ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="})
_DECIMAL = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


@dataclass(frozen=True, slots=True)
class Plan:
    op: str
    kind: str
    args: tuple[Plan, ...] = ()
    value: float | bool | str | None = None
    line: int = 1
    column: int = 1
    end_line: int = 1
    end_column: int = 1

    @property
    def position(self) -> dict:
        return {"line": self.line, "column": self.column,
                "end_line": self.end_line, "end_column": self.end_column}

    def canonical(self) -> list:
        return [self.op, self.kind, self.value, [arg.canonical() for arg in self.args]]


@dataclass(frozen=True, slots=True)
class CompiledScorer:
    program: ScorerProgram
    filter_plan: Plan
    score_plan: Plan
    scorer_hash: str

    @property
    def language(self) -> str:
        return self.program.language

    @property
    def filter(self) -> str:
        return self.program.filter

    @property
    def score(self) -> str:
        return self.program.score


def _position(node: ast.AST) -> dict:
    return {"line": getattr(node, "lineno", 1),
            "column": getattr(node, "col_offset", 0) + 1,
            "end_line": getattr(node, "end_lineno", 1),
            "end_column": getattr(node, "end_col_offset", 0) + 1}


def _error(code: str, message: str, field: str, node: ast.AST) -> ScorerError:
    return ScorerError(code, message, field=field, position=_position(node))


def _preflight(source: str, field: str) -> None:
    """Bound parser nesting and reject big integers *before* AST construction."""
    # CPython's tokenizer can raise SystemError (not just SyntaxError) for
    # embedded NUL combined with malformed multiline tokens. Reject it first.
    if "\x00" in source:
        prefix = source[:source.index("\x00")]
        raise ScorerError("syntax", "Invalid expression syntax.", field=field,
                          position={"line": prefix.count("\n") + 1,
                                    "column": len(prefix.rsplit("\n", 1)[-1]) + 1})
    nesting = 0
    previous = None
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for token in tokens:
            position = {"line": token.start[0], "column": token.start[1] + 1,
                        "end_line": token.end[0], "end_column": token.end[1] + 1}
            # Reject ambiguous tokens such as 1and before CPython emits a
            # SyntaxWarning (or a future parser version changes their meaning).
            if (previous is not None and previous.type == tokenize.NUMBER
                    and token.type == tokenize.NAME and previous.end == token.start):
                raise ScorerError("syntax", "Numeric literals need a token boundary.",
                                  field=field, position=position)
            previous = token
            if token.type == tokenize.NUMBER:
                if not _DECIMAL.fullmatch(token.string):
                    raise ScorerError("literal", "Only finite decimal numeric literals are supported.", field=field, position=position)
                if not math.isfinite(float(token.string)):
                    raise ScorerError("non_finite", "Numeric literal must be finite.", field=field, position=position)
            elif token.type in (tokenize.STRING, tokenize.COMMENT):
                raise ScorerError("syntax", "Strings and comments are not supported.", field=field, position=position)
            elif token.type == tokenize.NAME and not token.string.isascii():
                raise ScorerError("syntax", "Only ASCII feature and function names are supported.", field=field, position=position)
            elif token.type == tokenize.OP:
                if token.string in ("(", "[", "{"):
                    nesting += 1
                    if nesting > MAX_PARSE_NESTING:
                        raise ScorerError("depth_limit", "Expression nesting limit exceeded.", field=field, position=position, limit=MAX_PARSE_NESTING)
                elif token.string in (")", "]", "}"):
                    nesting -= 1
    except (tokenize.TokenError, IndentationError, SyntaxError, ValueError, OverflowError, SystemError) as exc:
        if isinstance(exc, ScorerError):
            raise
        raise ScorerError("syntax", "Invalid expression syntax.", field=field,
                          position={"line": 1, "column": 1}) from None


def _parse(source: str, field: str) -> ast.Expression:
    _preflight(source, field)
    try:
        return ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ScorerError("syntax", "Invalid expression syntax.", field=field,
                          position={"line": exc.lineno or 1, "column": exc.offset or 1}) from None
    except (RecursionError, ValueError, OverflowError, MemoryError, SystemError):
        raise ScorerError("complexity", "Expression cannot be parsed within resource limits.", field=field,
                          position={"line": 1, "column": 1}) from None


def _check_budget(trees: tuple[tuple[str, ast.Expression], ...]) -> None:
    count = 0
    for field, root in trees:
        stack = [(root, 1)]
        while stack:
            node, depth = stack.pop()
            count += 1
            if count > MAX_AST_NODES:
                raise _error("node_limit", "Combined AST node limit exceeded.", field, node)
            if depth > MAX_AST_DEPTH:
                raise _error("depth_limit", "AST depth limit exceeded.", field, node)
            stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))


def _build(node: ast.AST, field: str) -> Plan:
    def fail(message: str, code: str = "type") -> None:
        raise _error(code, message, field, node)

    def make(op: str, kind: str, args: tuple[Plan, ...] = (), value=None) -> Plan:
        pos = _position(node)
        return Plan(op, kind, args, value, **pos)

    def require(args: tuple[Plan, ...], kind: str) -> None:
        if any(arg.kind != kind for arg in args):
            fail("Operand type mismatch; nullable numbers require explicit coalesce.")

    if isinstance(node, ast.Constant):
        if type(node.value) not in (int, float):
            fail("Only decimal numbers and lowercase true/false literals are supported.", "literal")
        try:
            number = float(node.value)
        except (ValueError, OverflowError):
            fail("Numeric literal must be finite.", "non_finite")
        if not math.isfinite(number):
            fail("Numeric literal must be finite.", "non_finite")
        return make("literal", "number", value=number)
    if isinstance(node, ast.Name):
        if node.id in ("true", "false"):
            return make("literal", "boolean", value=node.id == "true")
        if node.id in FEATURE_TYPES:
            return make("feature", FEATURE_TYPES[node.id], value=node.id)
        fail("Unknown feature or constant.", "unknown_name")
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        args = (_build(node.left, field), _build(node.right, field))
        require(args, "number")
        return make(_BINARY[type(node.op)], "number", args)
    if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub, ast.Not):
        args = (_build(node.operand, field),)
        kind = "boolean" if isinstance(node.op, ast.Not) else "number"
        require(args, kind)
        return make({ast.UAdd: "positive", ast.USub: "negative", ast.Not: "not"}[type(node.op)], kind, args)
    if isinstance(node, ast.BoolOp) and type(node.op) in (ast.And, ast.Or):
        args = tuple(_build(value, field) for value in node.values)
        require(args, "boolean")
        return make("and" if isinstance(node.op, ast.And) else "or", "boolean", args)
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1 or type(node.ops[0]) not in _COMPARE:
            fail("Only single, supported comparisons are allowed.", "syntax")
        args = (_build(node.left, field), _build(node.comparators[0], field))
        op = _COMPARE[type(node.ops[0])]
        if op in ("==", "!="):
            if args[0].kind != args[1].kind or args[0].kind not in ("number", "boolean"):
                fail("Equality requires operands of the same non-null type.")
        else:
            require(args, "number")
        return make(op, "boolean", args)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTION_ARITY:
            fail("Only fixed whitelist functions may be called.", "function")
        name = node.func.id
        if node.keywords or len(node.args) != FUNCTION_ARITY[name]:
            fail("Invalid function signature; only the declared positional arguments are allowed.", "signature")
        args = tuple(_build(arg, field) for arg in node.args)
        if name == "is_missing":
            return make(name, "boolean", args)
        if name == "coalesce":
            base = args[0].kind.rstrip("?")
            if args[1].kind != base:
                fail("coalesce requires a non-null fallback of the same base type.")
            return make(name, base, args)
        if name == "where":
            require(args[:1], "boolean")
            if args[1].kind.rstrip("?") != args[2].kind.rstrip("?"):
                fail("where branches must have the same base type.")
            kind = args[1].kind.rstrip("?") + ("?" if any(a.kind.endswith("?") for a in args[1:]) else "")
            return make(name, kind, args)
        require(args, "number")
        return make(name, "number", args)
    fail("Unsupported expression construct.", "syntax")


def _validate(raw: object) -> ScorerProgram:
    # Reject non-JSON model/object inputs without invoking custom serialization.
    if type(raw) is not dict:
        raise ScorerError("schema", "Scorer must be an object.")
    if any(type(key) is not str or key not in ("language", "filter", "score") for key in raw):
        raise ScorerError("schema", "Scorer contains unsupported fields.")
    for key, value in raw.items():
        if type(value) is not str:
            raise ScorerError("schema", "Scorer fields must be strings.", field=key)
        # Bound allocations before UTF-8/JSON encoding (including hostile huge strings).
        if len(value) > MAX_PROGRAM_BYTES:
            raise ScorerError("program_size", "Scorer program exceeds byte limit.", status_code=413, limit=MAX_PROGRAM_BYTES)
    try:
        size = len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except UnicodeError:
        raise ScorerError("schema", "Scorer must contain valid UTF-8 text.") from None
    if size > MAX_PROGRAM_BYTES:
        raise ScorerError("program_size", "Scorer program exceeds byte limit.", status_code=413, limit=MAX_PROGRAM_BYTES, actual=size)
    try:
        program = ScorerProgram.model_validate(raw)
    except ValidationError as exc:
        # Never stringify a Pydantic error: it includes the untrusted input.
        loc = exc.errors(include_input=False, include_context=False, include_url=False)[0]["loc"]
        field = loc[0] if loc and loc[0] in ("language", "score", "filter") else "scorer"
        raise ScorerError("schema", "Invalid or missing scorer field.", field=field) from None
    return ScorerProgram(language=program.language, filter=program.filter.strip(), score=program.score.strip())


def compile_scorer(raw: object) -> CompiledScorer:
    program = _validate(raw)
    try:
        trees = (("filter", _parse(program.filter, "filter")), ("score", _parse(program.score, "score")))
        _check_budget(trees)
        filter_plan = _build(trees[0][1].body, "filter")
        score_plan = _build(trees[1][1].body, "score")
        if filter_plan.kind != "boolean":
            raise ScorerError("type", "Filter must return a boolean.", field="filter", position=filter_plan.position)
        if score_plan.kind != "number":
            raise ScorerError("type", "Score must return a non-null number.", field="score", position=score_plan.position)
        canonical = {"language": program.language, "feature_version": FEATURE_VERSION,
                     "filter": filter_plan.canonical(), "score": score_plan.canonical()}
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    except RecursionError:
        raise ScorerError("complexity", "Expression exceeds recursion safety limits.") from None
    return CompiledScorer(program, filter_plan, score_plan, digest)


def ranking_metadata(program: CompiledScorer, as_of_year: int) -> dict:
    return {"source": "scorer", "weights": None, "language": program.language,
            "feature_version": FEATURE_VERSION, "scorer_hash": program.scorer_hash,
            "as_of_year": as_of_year, "score_scale": "custom",
            "scorer": program.program.model_dump()}
