"""Translate SQLite SQL expressions (as job steps write them) into SSIS expressions.

The inverse of `d365tool.importers.ssis.expressions` for the subset it produces: columns,
literals, `:var` parameters, arithmetic, `||`, comparisons, AND / OR / NOT, IS NULL, IN,
CASE, casts, and the string, math and date functions the importer emits. Anything else
raises `NotMappable` and the caller falls back to a placeholder component.

Each expression is rendered twice: with `#{lineage}` column references (the `Expression`
property SSIS executes) and with `[name]` references (the `FriendlyExpression` it shows).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlglot import exp

from d365tool.importers.ssis.expressions import ANY, BOOL, DATE, GUID, NUM, STR

WSTR = "(DT_WSTR, 4000)"


class NotMappable(Exception):
    pass


@dataclass(frozen=True)
class ColRef:
    """A column visible to an expression: its lineage id, SSIS name and value kind."""

    lineage: str
    name: str
    kind: str


# Resolves a column by (name, table qualifier or None).
ColResolver = Callable[[str, str | None], ColRef]


@dataclass
class Rendered:
    expr: str  # with #{lineage} references
    friendly: str  # with [name] references
    kind: str
    columns: list[ColRef]

    @property
    def is_literal(self) -> bool:
        return not self.columns


@dataclass
class _E:
    a: str
    f: str
    kind: str
    atom: bool = True  # needs no parentheses when used as an operand


def _bin(left: _E, op: str, right: _E, kind: str) -> _E:
    return _E(f"{_p(left).a} {op} {_p(right).a}", f"{_p(left).f} {op} {_p(right).f}", kind, False)


def _p(e: _E) -> _E:
    return e if e.atom else _E(f"({e.a})", f"({e.f})", e.kind, True)


def _call(name: str, args: list[_E], kind: str) -> _E:
    return _E(
        f"{name}({', '.join(a.a for a in args)})", f"{name}({', '.join(a.f for a in args)})", kind
    )


def _lit(text: str, kind: str) -> _E:
    return _E(text, text, kind)


def _cast(prefix: str, e: _E, kind: str) -> _E:
    inner = _p(e)
    return _E(f"{prefix}{inner.a}", f"{prefix}{inner.f}", kind)


def ssis_string(s: str) -> str:
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


_DATEPART = {"%Y": "YEAR", "%m": "MONTH", "%d": "DAY"}
_DATEPART_NAME = {"%H": "hour", "%M": "minute", "%S": "second"}
_UNITS = {
    "years": "year",
    "year": "year",
    "months": "month",
    "month": "month",
    "days": "day",
    "day": "day",
    "hours": "hour",
    "hour": "hour",
    "minutes": "minute",
    "minute": "minute",
    "seconds": "second",
    "second": "second",
}

# SQLite function -> (SSIS function, result kind, argument count or None for any).
_FUNCS: dict[str, tuple[str, str, int | None]] = {
    "trim": ("TRIM", STR, 1),
    "ltrim": ("LTRIM", STR, 1),
    "rtrim": ("RTRIM", STR, 1),
    "upper": ("UPPER", STR, 1),
    "lower": ("LOWER", STR, 1),
    "length": ("LEN", NUM, 1),
    "replace": ("REPLACE", STR, 3),
    "findstring": ("FINDSTRING", NUM, 3),
    "replicate": ("REPLICATE", STR, 2),
    "reverse": ("REVERSE", STR, 1),
    "token": ("TOKEN", STR, 3),
    "tokencount": ("TOKENCOUNT", NUM, 2),
    "ceiling": ("CEILING", NUM, 1),
    "ceil": ("CEILING", NUM, 1),
    "floor": ("FLOOR", NUM, 1),
    "abs": ("ABS", NUM, 1),
    "sign": ("SIGN", NUM, 1),
    "power": ("POWER", NUM, 2),
    "pow": ("POWER", NUM, 2),
    "sqrt": ("SQRT", NUM, 1),
    "exp": ("EXP", NUM, 1),
    "ln": ("LN", NUM, 1),
    "log10": ("LOG", NUM, 1),
}


def _cast_type(dt: exp.DataType) -> tuple[str, str]:
    t = dt.this
    T = exp.DataType.Type
    if t in (T.TEXT, T.VARCHAR, T.NVARCHAR, T.CHAR, T.NCHAR):
        return WSTR, STR
    if t in (T.DOUBLE, T.FLOAT, T.DECFLOAT):
        return "(DT_R8)", NUM
    if t in (T.INT, T.BIGINT, T.SMALLINT, T.TINYINT):
        return "(DT_I8)", NUM
    if t in (T.DECIMAL,):
        params = [p.this.this if isinstance(p.this, exp.Literal) else None for p in dt.expressions]
        if len(params) == 2 and all(params):
            return f"(DT_NUMERIC, {params[0]}, {params[1]})", NUM
        return "(DT_R8)", NUM
    if t in (T.BOOLEAN,):
        return "(DT_BOOL)", BOOL
    raise NotMappable(f"CAST to {dt.sql('sqlite')} is not supported")


class _Translator:
    def __init__(self, resolve: ColResolver, var_kinds: dict[str, str]):
        self.resolve = resolve
        self.var_kinds = var_kinds
        self.columns: list[ColRef] = []

    def run(self, node: exp.Expression) -> _E:
        method = getattr(self, f"x_{type(node).__name__.lower()}", None)
        if method is None:
            raise NotMappable(f"{node.sql('sqlite')}: {type(node).__name__} is not supported")
        return method(node)

    def operand(self, node: exp.Expression, want: str) -> _E:
        e = self.run(node)
        if want == STR and e.kind != STR:
            return _cast(WSTR, e, STR)
        if want == NUM and e.kind in (STR, ANY):
            return _cast("(DT_R8)", e, NUM)
        return e

    # Atoms

    def x_column(self, n: exp.Column) -> _E:
        ref = self.resolve(n.name, n.table or None)
        self.columns.append(ref)
        return _E("#{" + ref.lineage + "}", "[" + ref.name + "]", ref.kind)

    def x_literal(self, n: exp.Literal) -> _E:
        if n.is_string:
            return _lit(ssis_string(n.this), STR)
        return _lit(n.this, NUM)

    def x_null(self, n: exp.Null) -> _E:
        return _lit(f"NULL{WSTR}", ANY)

    def x_boolean(self, n: exp.Boolean) -> _E:
        return _lit("TRUE" if n.this else "FALSE", BOOL)

    def x_placeholder(self, n: exp.Placeholder) -> _E:
        name = n.name
        if not name:
            raise NotMappable("positional ? parameters are not supported")
        return _lit(f"@[$Project::{name}]", self.var_kinds.get(name, ANY))

    def x_paren(self, n: exp.Paren) -> _E:
        return _p(self.run(n.this))

    def x_neg(self, n: exp.Neg) -> _E:
        inner = self.operand(n.this, NUM)
        if isinstance(n.this, exp.Literal):
            return _lit("-" + inner.a, NUM)
        return _E("-" + _p(inner).a, "-" + _p(inner).f, NUM)

    # Operators

    def x_dpipe(self, n: exp.DPipe) -> _E:
        return _bin(self.operand(n.this, STR), "+", self.operand(n.expression, STR), STR)

    def _arith(self, n: exp.Binary, op: str) -> _E:
        return _bin(self.operand(n.this, NUM), op, self.operand(n.expression, NUM), NUM)

    def x_add(self, n: exp.Add) -> _E:
        return self._arith(n, "+")

    def x_sub(self, n: exp.Sub) -> _E:
        return self._arith(n, "-")

    def x_mul(self, n: exp.Mul) -> _E:
        return self._arith(n, "*")

    def x_div(self, n: exp.Div) -> _E:
        return self._arith(n, "/")

    def x_mod(self, n: exp.Mod) -> _E:
        return self._arith(n, "%")

    def x_bitwiseand(self, n: exp.BitwiseAnd) -> _E:
        a, b = self.run(n.this), self.run(n.expression)
        return _bin(a, "&", b, BOOL if a.kind == b.kind == BOOL else NUM)

    def x_bitwiseor(self, n: exp.BitwiseOr) -> _E:
        a, b = self.run(n.this), self.run(n.expression)
        return _bin(a, "|", b, BOOL if a.kind == b.kind == BOOL else NUM)

    def _compare(self, n: exp.Binary, op: str) -> _E:
        a, b = self.run(n.this), self.run(n.expression)
        if a.kind == NUM and b.kind == STR and _is_column(n.expression):
            b = _cast("(DT_R8)", b, NUM)
        elif b.kind == NUM and a.kind == STR and _is_column(n.this):
            a = _cast("(DT_R8)", a, NUM)
        return _bin(a, op, b, BOOL)

    def x_eq(self, n: exp.EQ) -> _E:
        return self._compare(n, "==")

    def x_neq(self, n: exp.NEQ) -> _E:
        return self._compare(n, "!=")

    def x_gt(self, n: exp.GT) -> _E:
        return self._compare(n, ">")

    def x_gte(self, n: exp.GTE) -> _E:
        return self._compare(n, ">=")

    def x_lt(self, n: exp.LT) -> _E:
        return self._compare(n, "<")

    def x_lte(self, n: exp.LTE) -> _E:
        return self._compare(n, "<=")

    def x_and(self, n: exp.And) -> _E:
        return _bin(self.run(n.this), "&&", self.run(n.expression), BOOL)

    def x_or(self, n: exp.Or) -> _E:
        return _bin(self.run(n.this), "||", self.run(n.expression), BOOL)

    def x_not(self, n: exp.Not) -> _E:
        inner = n.this
        if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
            e = self.x_is(inner)
            return _E("!" + e.a, "!" + e.f, BOOL)
        e = _p(self.run(inner))
        return _E("!" + e.a, "!" + e.f, BOOL)

    def x_is(self, n: exp.Is) -> _E:
        if not isinstance(n.expression, exp.Null):
            raise NotMappable("IS between two values is only supported in joins")
        return _call("ISNULL", [self.run(n.this)], BOOL)

    def x_in(self, n: exp.In) -> _E:
        if n.args.get("query") or not n.expressions:
            raise NotMappable("IN (subquery) is not supported")
        left = self.run(n.this)
        parts = [_bin(left, "==", self.run(v), BOOL) for v in n.expressions]
        out = parts[0]
        for p in parts[1:]:
            out = _bin(out, "||", p, BOOL)
        return out

    def x_case(self, n: exp.Case) -> _E:
        operand = n.this
        whens: list[tuple[_E, _E]] = []
        for i in n.args.get("ifs") or []:
            cond = self.run(i.this)
            if operand is not None:
                cond = _bin(self.run(operand), "==", cond, BOOL)
            whens.append((cond, self.run(i.args["true"])))
        default = n.args.get("default")
        other = self.run(default) if default is not None else _lit(f"NULL{WSTR}", ANY)
        kinds = {v.kind for _, v in whens} | {other.kind}
        kinds.discard(ANY)
        kind = kinds.pop() if len(kinds) == 1 else ANY
        a, f = other.a, other.f
        if not other.atom:
            a, f = f"({a})", f"({f})"
        for cond, val in reversed(whens):
            c, v = _p(cond), _p(val)
            a = f"{c.a} ? {v.a} : {a}"
            f = f"{c.f} ? {v.f} : {f}"
        return _E(a, f, kind, False)

    def x_if(self, n: exp.If) -> _E:
        return self.x_case(exp.Case(ifs=[n], default=n.args.get("false")))

    def x_cast(self, n: exp.Cast) -> _E:
        inner = n.this
        to = n.args["to"]
        if (
            to.this in (exp.DataType.Type.INT, exp.DataType.Type.BIGINT)
            and isinstance(inner, exp.TimeToStr)
            and isinstance(inner.args.get("format"), exp.Literal)
        ):
            fmt = inner.args["format"].this
            arg = inner.this
            if isinstance(arg, exp.TsOrDsToTimestamp):
                arg = arg.this
            if fmt in _DATEPART:
                return _call(_DATEPART[fmt], [self.run(arg)], NUM)
            if fmt in _DATEPART_NAME:
                return _call(
                    "DATEPART", [_lit(ssis_string(_DATEPART_NAME[fmt]), STR), self.run(arg)], NUM
                )
        if to.this in (exp.DataType.Type.INT, exp.DataType.Type.BIGINT) and isinstance(
            inner, exp.Sub
        ):
            dd = _datediff(inner)
            if dd is not None:
                return _call(
                    "DATEDIFF", [_lit('"day"', STR), self.run(dd[0]), self.run(dd[1])], NUM
                )
        prefix, kind = _cast_type(to)
        return _cast(prefix, self.run(inner), kind)

    def x_coalesce(self, n: exp.Coalesce) -> _E:
        args = [n.this, *n.expressions]
        if len(args) < 2:
            raise NotMappable("COALESCE needs two arguments")
        out = self.run(args[-1])
        for a in reversed(args[:-1]):
            first = self.run(a)
            out = _call("REPLACENULL", [first, out], first.kind if first.kind != ANY else out.kind)
        return out

    def x_round(self, n: exp.Round) -> _E:
        d = n.args.get("decimals")
        args = [self.run(n.this), self.run(d) if d is not None else _lit("0", NUM)]
        return _call("ROUND", args, NUM)

    def _simple(self, name: str, args: list[exp.Expression]) -> _E:
        if name not in _FUNCS:
            raise NotMappable(f"function {name} is not supported")
        ssis, kind, count = _FUNCS[name]
        if count is not None and len(args) != count:
            raise NotMappable(f"{name} expects {count} argument(s)")
        return _call(ssis, [self.run(a) for a in args], kind)

    def x_upper(self, n: exp.Upper) -> _E:
        return self._simple("upper", [n.this])

    def x_lower(self, n: exp.Lower) -> _E:
        return self._simple("lower", [n.this])

    def x_length(self, n: exp.Length) -> _E:
        return self._simple("length", [n.this])

    def x_trim(self, n: exp.Trim) -> _E:
        if n.expression is not None:
            raise NotMappable("TRIM with characters is not supported")
        pos = (n.args.get("position") or "").upper()
        return self._simple({"LEADING": "ltrim", "TRAILING": "rtrim"}.get(pos, "trim"), [n.this])

    def x_abs(self, n: exp.Abs) -> _E:
        return self._simple("abs", [n.this])

    def x_ceil(self, n: exp.Ceil) -> _E:
        return self._simple("ceiling", [n.this])

    def x_floor(self, n: exp.Floor) -> _E:
        return self._simple("floor", [n.this])

    def x_sqrt(self, n: exp.Sqrt) -> _E:
        return self._simple("sqrt", [n.this])

    def x_exp(self, n: exp.Exp) -> _E:
        return self._simple("exp", [n.this])

    def x_ln(self, n: exp.Ln) -> _E:
        return self._simple("ln", [n.this])

    def x_pow(self, n: exp.Pow) -> _E:
        return self._simple("power", [n.this, n.expression])

    def x_sign(self, n: exp.Sign) -> _E:
        return self._simple("sign", [n.this])

    def x_log(self, n: exp.Log) -> _E:
        if n.expression is None:
            return self._simple("ln", [n.this])
        base = n.this
        if isinstance(base, exp.Literal) and base.this == "10":
            return self._simple("log10", [n.expression])
        raise NotMappable("LOG with a base other than 10 is not supported")

    def x_replace(self, n: exp.Replace) -> _E:
        return self._simple("replace", [n.this, n.expression, n.args["replacement"]])

    def x_substring(self, n: exp.Substring) -> _E:
        start, length = n.args.get("start"), n.args.get("length")
        if length is None and isinstance(start, exp.Neg):
            return _call("RIGHT", [self.run(n.this), self.run(start.this)], STR)
        if length is None:
            s = self.run(n.this)
            return _call("SUBSTRING", [s, self.run(start), _call("LEN", [s], NUM)], STR)
        return _call("SUBSTRING", [self.run(n.this), self.run(start), self.run(length)], STR)

    def x_date(self, n: exp.Date) -> _E:
        if n.expressions:
            raise NotMappable("date() with modifiers is not supported")
        return _cast("(DT_DBDATE)", self.run(n.this), DATE)

    def x_anonymous(self, n: exp.Anonymous) -> _E:
        name = str(n.this).lower()
        args = list(n.expressions)
        if name == "datetime":
            return self._datetime(args)
        if name == "time" and len(args) == 1:
            return _cast("(DT_DBTIME)", self.run(args[0]), DATE)
        if name == "date" and len(args) == 1:
            return _cast("(DT_DBDATE)", self.run(args[0]), DATE)
        if name == "ifnull" and len(args) == 2:
            return self.x_coalesce(exp.Coalesce(this=args[0], expressions=[args[1]]))
        return self._simple(name, args)

    def _datetime(self, args: list[exp.Expression]) -> _E:
        lits = [a.this for a in args if isinstance(a, exp.Literal) and a.is_string]
        if len(args) == 1 and lits == ["now"]:
            return _call("GETUTCDATE", [], DATE)
        if len(args) == 2 and lits == ["now", "localtime"]:
            return _call("GETDATE", [], DATE)
        if len(args) == 1:
            return _cast("(DT_DBTIMESTAMP)", self.run(args[0]), DATE)
        if len(args) == 2 and isinstance(args[1], exp.DPipe):
            unit = args[1].expression
            if isinstance(unit, exp.Literal) and unit.is_string:
                u = _UNITS.get(unit.this.strip().lower())
                if u:
                    return _call(
                        "DATEADD",
                        [_lit(ssis_string(u), STR), self.run(args[1].this), self.run(args[0])],
                        DATE,
                    )
        raise NotMappable("datetime() form is not supported")


def _is_column(n: exp.Expression) -> bool:
    return isinstance(n, exp.Column)


def _datediff(n: exp.Sub) -> tuple[exp.Expression, exp.Expression] | None:
    """(start, end) when `n` is julianday(date(end)) - julianday(date(start))."""

    def inner(x: exp.Expression) -> exp.Expression | None:
        if isinstance(x, exp.Anonymous) and str(x.this).lower() == "julianday":
            if len(x.expressions) == 1:
                d = x.expressions[0]
                if isinstance(d, exp.Date):
                    return d.this
                if isinstance(d, exp.Anonymous) and str(d.this).lower() == "date":
                    return d.expressions[0] if d.expressions else None
        return None

    end, start = inner(n.this), inner(n.expression)
    if end is None or start is None:
        return None
    return start, end


def to_ssis(
    node: exp.Expression, resolve: ColResolver, var_kinds: dict[str, str] | None = None
) -> Rendered:
    """Render a sqlglot expression as an SSIS expression; raises NotMappable."""
    t = _Translator(resolve, var_kinds or {})
    e = t.run(node)
    seen: dict[str, ColRef] = {}
    for c in t.columns:
        seen.setdefault(c.lineage, c)
    return Rendered(e.a, e.f, e.kind, list(seen.values()))


KIND_TYPES: dict[str, tuple[str, dict[str, str]]] = {
    STR: ("wstr", {"length": "4000"}),
    NUM: ("r8", {}),
    BOOL: ("bool", {}),
    DATE: ("dbTimeStamp", {}),
    GUID: ("guid", {}),
    ANY: ("wstr", {"length": "4000"}),
}
