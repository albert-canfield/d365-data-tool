"""Expressions and `{name}` templates over flow variables.

Expressions use the job expression language (`@name` for a variable, see
`jobs.expressions`): they are compiled to SQLite SQL and evaluated with the variables bound
as parameters, so nothing in an expression can reach the file system or run code.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Mapping
from typing import Any

from d365tool.jobs.expressions import Untranslatable, compile_expression, expression_vars
from d365tool.jobs.sqlfuncs import connect

TEMPLATE_RE = re.compile(r"\{\{|\}\}|\{([A-Za-z_]\w*)((?:\.\w+)*)\}")


class FlowExpressionError(ValueError):
    pass


def _bind(v: Any) -> Any:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, list | dict):
        return json.dumps(v, default=str, ensure_ascii=False)
    if v is None or isinstance(v, int | float | str | bytes):
        return v
    return str(v)


def compile_check(expression: str, names: Collection[str]) -> str:
    """The SQL for an expression; raises FlowExpressionError naming the problem."""
    try:
        sql, _ = compile_expression(expression, columns=[], vars=list(names))
    except Untranslatable as e:
        raise FlowExpressionError(f"{expression!r}: {e}") from None
    return sql


def evaluate(expression: str, values: Mapping[str, Any]) -> Any:
    """The value of an expression over `values` (raises FlowExpressionError)."""
    try:
        sql, _ = compile_expression(expression, columns=[], vars=dict(values))
    except Untranslatable as e:
        raise FlowExpressionError(f"{expression!r}: {e}") from None
    params = {k: _bind(values[k]) for k in expression_vars(sql) if k in values}
    con = connect()
    try:
        row = con.execute(f"SELECT {sql}", params).fetchone()
    except sqlite3.Error as e:
        raise FlowExpressionError(f"{expression!r}: {e}") from None
    finally:
        con.close()
    return row[0] if row else None


def truthy(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(v)


def condition(expression: str, values: Mapping[str, Any]) -> bool:
    return truthy(evaluate(expression, values))


def template_names(text: str) -> list[str]:
    """Variable names a `{name}` template uses (`{{` / `}}` are literal braces)."""
    return [m.group(1) for m in TEMPLATE_RE.finditer(text) if m.group(1)]


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list | dict):
        return json.dumps(v, default=str, ensure_ascii=False)
    return str(v)


def render(text: str, values: Mapping[str, Any]) -> str:
    """`text` with `{name}` / `{name.key}` replaced by variable values."""

    def sub(m: re.Match[str]) -> str:
        if m.group(0) == "{{":
            return "{"
        if m.group(0) == "}}":
            return "}"
        name = m.group(1)
        if name not in values:
            raise FlowExpressionError(f"{text!r}: no variable '{name}'")
        v = values[name]
        for key in [k for k in m.group(2).split(".") if k]:
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except ValueError:
                    pass
            if not isinstance(v, dict) or key not in v:
                raise FlowExpressionError(f"{text!r}: '{name}' has no '{key}'")
            v = v[key]
        return _text(v)

    return TEMPLATE_RE.sub(sub, text)


def render_value(v: Any, values: Mapping[str, Any]) -> Any:
    """Templates rendered inside strings, lists and dicts; other values unchanged."""
    if isinstance(v, str):
        return render(v, values)
    if isinstance(v, list):
        return [render_value(x, values) for x in v]
    if isinstance(v, dict):
        return {k: render_value(x, values) for k, x in v.items()}
    return v
