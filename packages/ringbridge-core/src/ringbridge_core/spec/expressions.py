"""Follow-up conditions: small boolean expressions over a call's outcome (#22).

    outcome == 'booked'
    outcome in ('booked', 'rescheduled') and not urgent
    outcome == 'no_answer' and attempt < 3

Parsed with Python's own parser, then walked here with only these allowed: names, string,
number and boolean literals (`true`, `false`, `none` in any case), tuples and lists of them,
`and`, `or`, `not`, and comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, `is`,
`is not`). No
calls, attributes, indexing or arithmetic, so a spec can't run code. A name that has no value
for a call (a field the extraction left null) is `None`, and ordering against `None` is false.
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Callable, Mapping
from typing import Any

_CONSTANTS = {"true": True, "false": False, "none": None}
_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}


class ExpressionError(ValueError):
    """The expression isn't one this module allows."""


def parse(expr: str) -> ast.expr:
    try:
        tree = ast.parse(expr.strip(), mode="eval").body
    except SyntaxError as e:
        raise ExpressionError(f"not a valid condition: {e.msg}") from None
    _check(tree)
    return tree


def names(expr: str) -> list[str]:
    """The variables an expression reads, in order of first use."""
    out: list[str] = []
    for node in ast.walk(parse(expr)):
        if isinstance(node, ast.Name) and node.id.lower() not in _CONSTANTS and node.id not in out:
            out.append(node.id)
    return out


def evaluate(expr: str, variables: Mapping[str, Any]) -> bool:
    return bool(_eval(parse(expr), variables))


def _check(node: ast.AST) -> None:
    allowed = (
        ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.Compare, ast.Name, ast.Load,
        ast.Constant, ast.Tuple, ast.List, *_COMPARE,
    )  # fmt: skip
    for child in ast.walk(node):
        if not isinstance(child, allowed):
            raise ExpressionError(f"{type(child).__name__.lower()} is not allowed in a condition")
        if isinstance(child, ast.Constant) and not isinstance(
            child.value, str | int | float | bool | type(None)
        ):
            raise ExpressionError("only text, numbers and true/false/none are allowed")


def _eval(node: ast.expr, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        key = node.id.lower()
        return _CONSTANTS[key] if key in _CONSTANTS else env.get(node.id)
    if isinstance(node, ast.Tuple | ast.List):
        return tuple(_eval(e, env) for e in node.elts)
    if isinstance(node, ast.UnaryOp):  # only `not`, by _check
        return not _eval(node.operand, env)
    if isinstance(node, ast.BoolOp):
        values = (_eval(v, env) for v in node.values)
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env)
        for op, right_node in zip(node.ops, node.comparators, strict=True):
            right = _eval(right_node, env)
            try:
                ok = _COMPARE[type(op)](left, right)
            except TypeError:  # ordering against None or across types
                return False
            if not ok:
                return False
            left = right
        return True
    raise ExpressionError(f"{type(node).__name__.lower()} is not allowed")  # pragma: no cover
