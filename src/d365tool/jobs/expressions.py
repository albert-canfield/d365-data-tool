"""The expression language: SSIS-style expressions compiled to SQLite SQL.

Two entry points share one tokenizer and parser:

- `translate` reads SSIS (and KingswaySoft Premium Derived Column) expressions for the
  importer; column references go through the importer's resolver.
- `compile_expression` reads the job expression language that transform steps use
  (derived columns, split conditions). It is SSIS syntax plus a few conveniences:
  single-quoted strings, `=` / `<>`, `AND` / `OR` / `NOT`, `NULL`, `IIF`, `COALESCE`,
  `CONCAT`, `CONTAINS`, ... (see `FUNCTION_DOCS`).

Expressions are never pasted into SQL: they are parsed into a tree and the SQL is
rendered from that tree, so only quoted column names, escaped literals, `:var` bind
parameters, a fixed set of operators and the functions listed here can come out.
Anything else (an unknown function, column or character) is rejected.

Covers the subset seen in real packages: literals, column and variable references, casts,
arithmetic, comparisons, logical operators, the ternary `?:`, and the common string, math
and date functions. Anything else raises `Untranslatable`, and the caller records a TODO
with the original expression. Functions SQLite lacks (ceiling, findstring, ...) are
emitted as calls to `d365tool.jobs.sqlfuncs`, which the job runner registers.

The parser builds a small tree that is rendered with only the parentheses SQLite needs,
and with chained ternaries flattened into one multi-line CASE.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

# Value kinds used for `+` (concatenate vs add) and casts.
STR, NUM, BOOL, DATE, GUID, ANY = "str", "num", "bool", "date", "guid", "any"

SSIS_TYPES = {
    **dict.fromkeys(("str", "wstr", "text", "ntext"), STR),
    **dict.fromkeys(
        ("i1", "i2", "i4", "i8", "ui1", "ui2", "ui4", "ui8", "r4", "r8", "numeric", "decimal"),
        NUM,
    ),
    "cy": NUM,
    "bool": BOOL,
    **dict.fromkeys(
        ("dbDate", "dbTime", "dbTime2", "dbTimeStamp", "dbTimeStamp2", "dbTimeStampoffset"), DATE
    ),
    "date": DATE,
    "filetime": DATE,
    "guid": GUID,
}


def kind_of(ssis_type: str | None) -> str:
    return SSIS_TYPES.get(ssis_type or "", ANY)


class Untranslatable(Exception):
    pass


# Resolves a column reference to (SQL expression, kind). `ref` is a lineage id when
# `by_lineage` is true, else a column name as written in the friendly expression.
Resolver = Callable[[str, bool], tuple[str, str]]


def sql_string(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# SQL tree. Precedence: higher binds tighter (SQLite's order).
P_OR, P_AND, P_NOT, P_EQ, P_REL, P_BIT, P_ADD, P_MUL, P_CAT, P_UNARY, P_ATOM = range(1, 12)
ONE_LINE = 70


@dataclass
class Node:
    kind: str = ANY

    @property
    def prec(self) -> int:
        return P_ATOM

    def render(self) -> str:
        raise NotImplementedError


@dataclass
class Atom(Node):
    sql: str = ""

    def render(self) -> str:
        return self.sql


@dataclass
class Func(Node):
    name: str = ""
    args: list[Node] = field(default_factory=list)

    def render(self) -> str:
        parts = [a.render() for a in self.args]
        return f"{self.name}({', '.join(parts)})"


@dataclass
class Cast(Node):
    arg: Node = field(default_factory=Node)
    to: str = "TEXT"

    def render(self) -> str:
        return f"CAST({self.arg.render()} AS {self.to})"


def _wrap(n: Node, min_prec: int) -> str:
    s = n.render()
    return f"({s})" if n.prec < min_prec else s


@dataclass
class Bin(Node):
    op: str = ""
    left: Node = field(default_factory=Node)
    right: Node = field(default_factory=Node)
    level: int = P_ATOM

    @property
    def prec(self) -> int:
        return self.level

    def render(self) -> str:
        assoc = self.op in ("OR", "AND", "||", "+", "*")
        lmin = self.level if self.level not in (P_EQ, P_REL) else self.level + 1
        rmin = self.level if assoc else self.level + 1
        return f"{_wrap(self.left, lmin)} {self.op} {_wrap(self.right, rmin)}"


@dataclass
class Prefix(Node):
    op: str = ""
    arg: Node = field(default_factory=Node)

    @property
    def prec(self) -> int:
        return P_NOT if self.op == "NOT" else P_UNARY

    def render(self) -> str:
        if self.op == "NOT":
            inner = self.arg.render()
            return f"NOT {inner}" if self.arg.prec == P_ATOM else f"NOT ({inner})"
        return f"{self.op}{_wrap(self.arg, P_UNARY)}"


@dataclass
class IsNull(Node):
    arg: Node = field(default_factory=Node)

    @property
    def prec(self) -> int:
        return P_EQ

    def render(self) -> str:
        return f"{_wrap(self.arg, P_EQ + 1)} IS NULL"


@dataclass
class InList(Node):
    left: Node = field(default_factory=Node)
    values: list[Node] = field(default_factory=list)

    @property
    def prec(self) -> int:
        return P_EQ

    def render(self) -> str:
        vals = ", ".join(v.render() for v in self.values)
        return f"{_wrap(self.left, P_EQ + 1)} IN ({vals})"


def _literal(n: Node) -> bool:
    return isinstance(n, Atom) and (n.sql.startswith("'") or _is_number(n.sql))


def _equalities(n: Node) -> tuple[str, Node, list[Node]] | None:
    """(rendered column, column node, literals) when `n` is `col = lit` or `col IN (...)`."""
    if isinstance(n, Bin) and n.op == "=" and _literal(n.right) and not _literal(n.left):
        return n.left.render(), n.left, [n.right]
    if isinstance(n, InList):
        return n.left.render(), n.left, list(n.values)
    return None


def _is_real(n: Node) -> bool:
    if isinstance(n, Cast):
        return n.to == "REAL"
    if isinstance(n, Atom):
        return _is_number(n.sql) and any(ch in n.sql for ch in ".eE")
    if isinstance(n, Bin) and n.op in ("+", "-", "*", "/"):
        return _is_real(n.left) or _is_real(n.right)
    if isinstance(n, Case):
        return all(_is_real(v) for _, v in n.whens) and _is_real(n.other)
    return False


@dataclass
class Case(Node):
    whens: list[tuple[Node, Node]] = field(default_factory=list)
    other: Node = field(default_factory=Node)

    def render(self) -> str:
        parts = [(c.render(), v.render()) for c, v in self.whens]
        other = self.other.render()
        flat = "CASE " + " ".join(f"WHEN {c} THEN {v}" for c, v in parts) + f" ELSE {other} END"
        if len(flat) <= ONE_LINE and "\n" not in flat:
            return flat
        lines = ["CASE"]
        for c, v in parts:
            one = f"WHEN {c} THEN {v}"
            if len(one) <= ONE_LINE and "\n" not in one:
                lines.append(_indent(one, 2))
                continue
            lines.append(_indent(f"WHEN {c}", 2))
            lines.append(_indent(f"THEN {v}", 4))
        lines.append(_indent(f"ELSE {other}", 2))
        lines.append("END")
        return "\n".join(lines)


def _indent(text: str, n: int) -> str:
    pad = " " * n
    first, *rest = text.split("\n")
    return "\n".join([pad + first] + [pad + line for line in rest])


def atom(sql: str, kind: str = ANY) -> Atom:
    return Atom(kind=kind, sql=sql)


@dataclass
class Tok:
    kind: str  # num str ident col lin var op
    text: str
    pos: int


_OPS = ["==", "!=", "<=", ">=", "&&", "||", "<", ">", "!", "+", "-", "*", "/", "%", "?", ":"]
_OPS += ["(", ")", ",", "&", "|", "^", "~"]
_ESC = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_ESC |= {'"': '"', "\\": "\\", "0": "\0"}


_WORD_OPS = {"AND": "&&", "OR": "||", "NOT": "NOT"}


def tokenize(src: str, job: bool = False) -> list[Tok]:
    """Tokens of an SSIS expression; `job` adds the job language's extras ('text', =, <>,
    AND / OR / NOT) and drops lineage references."""
    toks: list[Tok] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c.isspace():
            i += 1
        elif job and c == "'":
            j, buf = i + 1, []
            while True:
                if j >= n:
                    raise Untranslatable("unterminated string literal")
                if src[j] == "'":
                    if src.startswith("''", j):
                        buf.append("'")
                        j += 2
                        continue
                    break
                buf.append(src[j])
                j += 1
            toks.append(Tok("str", "".join(buf), i))
            i = j + 1
        elif job and src.startswith("<>", i):
            toks.append(Tok("op", "!=", i))
            i += 2
        elif job and c == "=" and not src.startswith("==", i):
            toks.append(Tok("op", "==", i))
            i += 1
        elif job and src.startswith("#{", i):
            raise Untranslatable(f"unexpected '#' at {i}")
        elif src.startswith("#{", i):
            j = src.find("}", i)
            if j < 0:
                raise Untranslatable("unterminated #{...} reference")
            toks.append(Tok("lin", src[i + 2 : j], i))
            i = j + 1
        elif c == "@":
            m = re.match(r"@\[([^\]]+)\]|@([A-Za-z_]\w*)", src[i:])
            if not m:
                raise Untranslatable(f"bad variable reference at {i}")
            toks.append(Tok("var", m.group(1) or m.group(2), i))
            i += m.end()
        elif c == "[":
            j = src.find("]", i)
            if j < 0:
                raise Untranslatable("unterminated [column] reference")
            toks.append(Tok("col", src[i + 1 : j], i))
            i = j + 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and src[j] != '"':
                if src[j] == "\\" and j + 1 < n:
                    e = src[j + 1]
                    if e == "x" and re.match(r"[0-9a-fA-F]{4}", src[j + 2 : j + 6]):
                        buf.append(chr(int(src[j + 2 : j + 6], 16)))
                        j += 6
                        continue
                    buf.append(_ESC.get(e, e))
                    j += 2
                else:
                    buf.append(src[j])
                    j += 1
            if j >= n:
                raise Untranslatable("unterminated string literal")
            toks.append(Tok("str", "".join(buf), i))
            i = j + 1
        elif c.isdigit() or (c == "." and i + 1 < n and src[i + 1].isdigit()):
            m = re.match(r"(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?([lLuUfFmM]{0,2})", src[i:])
            if not m:
                raise Untranslatable(f"unexpected character '{c}'")
            toks.append(Tok("num", m.group(1) + (m.group(2) or ""), i))
            i += m.end()
        elif c.isalpha() or c == "_":
            m = re.match(r"[A-Za-z_]\w*", src[i:])
            if not m:
                raise Untranslatable(f"unexpected character '{c}'")
            word = m.group(0)
            if job and word.upper() in _WORD_OPS:
                toks.append(Tok("op", _WORD_OPS[word.upper()], i))
            else:
                toks.append(Tok("ident", word, i))
            i += m.end()
        else:
            for op in _OPS:
                if src.startswith(op, i):
                    toks.append(Tok("op", op, i))
                    i += len(op)
                    break
            else:
                raise Untranslatable(f"unexpected character '{c}'")
    return toks


_DATEPARTS = {
    **dict.fromkeys(("year", "yy", "yyyy"), "years"),
    **dict.fromkeys(("month", "mm", "m"), "months"),
    **dict.fromkeys(("day", "dd", "d", "dayofyear", "dy", "y"), "days"),
    **dict.fromkeys(("week", "wk", "ww"), "weeks"),
    **dict.fromkeys(("hour", "hh"), "hours"),
    **dict.fromkeys(("minute", "mi", "n"), "minutes"),
    **dict.fromkeys(("second", "ss", "s"), "seconds"),
}
_STRFTIME = {
    "years": "%Y",
    "months": "%m",
    "days": "%d",
    "hours": "%H",
    "minutes": "%M",
    "seconds": "%S",
}

_LEVELS = [["||"], ["&&"], ["|"], ["^"], ["&"], ["==", "!="], ["<", ">", "<=", ">="]]
_LEVELS += [["+", "-"], ["*", "/", "%"]]


class _Parser:
    def __init__(self, toks: list[Tok], resolve: Resolver):
        self.toks = toks
        self.i = 0
        self.resolve = resolve

    def peek(self, k: int = 0) -> Tok | None:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else None

    def take(self) -> Tok:
        t = self.peek()
        if t is None:
            raise Untranslatable("unexpected end of expression")
        self.i += 1
        return t

    def expect(self, op: str) -> None:
        t = self.take()
        if t.kind != "op" or t.text != op:
            raise Untranslatable(f"expected '{op}' at {t.pos}, got '{t.text}'")

    def at(self, op: str) -> bool:
        t = self.peek()
        return t is not None and t.kind == "op" and t.text == op

    def parse(self) -> Node:
        out = self.ternary()
        t = self.peek()
        if t is not None:
            raise Untranslatable(f"unexpected '{t.text}' at {t.pos}")
        return out

    def ternary(self) -> Node:
        cond = self.binary(0)
        if not self.at("?"):
            return cond
        self.take()
        a = self.ternary()
        self.expect(":")
        b = self.ternary()
        if a.kind == b.kind or _is_null(b):
            kind = a.kind
        else:
            kind = b.kind if _is_null(a) else ANY
        if isinstance(b, Case):
            return Case(kind=kind, whens=[(cond, a), *b.whens], other=b.other)
        return Case(kind=kind, whens=[(cond, a)], other=b)

    def binary(self, level: int) -> Node:
        if level == len(_LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while True:
            t = self.peek()
            if t is None or t.kind != "op" or t.text not in _LEVELS[level]:
                return left
            self.take()
            right = self.binary(level + 1)
            left = self.combine(t.text, left, right)

    def combine(self, op: str, a: Node, b: Node) -> Node:
        return combine(op, a, b)

    def unary(self) -> Node:
        t = self.peek()
        if t and t.kind == "op" and t.text in ("!", "-", "~"):
            self.take()
            v = self.unary()
            if t.text == "!":
                return Prefix(kind=BOOL, op="NOT", arg=v)
            if t.text == "-" and isinstance(v, Atom) and v.kind == NUM and _is_number(v.sql):
                return atom("-" + v.sql, NUM)
            return Prefix(kind=NUM, op=t.text, arg=v)
        if t and t.kind == "op" and t.text == "(":
            nxt = self.peek(1)
            if nxt and nxt.kind == "ident" and nxt.text.upper().startswith("DT_"):
                return self.cast()
        return self.primary()

    def cast(self) -> Node:
        self.expect("(")
        dt = self.take().text.upper()
        args: list[int] = []
        while self.at(","):
            self.take()
            a = self.take()
            if a.kind != "num":
                raise Untranslatable(f"bad {dt} cast argument")
            args.append(int(float(a.text)))
        self.expect(")")
        return cast_node(dt, args, self.unary())

    def primary(self) -> Node:
        t = self.take()
        if t.kind == "num":
            return atom(t.text, NUM)
        if t.kind == "str":
            return atom(sql_string(t.text), STR)
        if t.kind == "lin":
            return atom(*self.resolve(t.text, True))
        if t.kind == "var":
            return atom(var_sql(t.text))
        if t.kind == "col":
            if self.at("("):
                return self.call(t.text)
            return atom(*self.resolve(t.text, False))
        if t.kind == "ident":
            up = t.text.upper()
            if self.at("("):
                return self.call(t.text)
            if up == "TRUE":
                return atom("1", BOOL)
            if up == "FALSE":
                return atom("0", BOOL)
            return atom(*self.resolve(t.text, False))
        if t.kind == "op" and t.text == "(":
            v = self.ternary()
            self.expect(")")
            return v
        raise Untranslatable(f"unexpected '{t.text}' at {t.pos}")

    def args(self) -> list[Node]:
        self.expect("(")
        out: list[Node] = []
        if self.at(")"):
            self.take()
            return out
        while True:
            out.append(self.ternary())
            if self.at(","):
                self.take()
                continue
            self.expect(")")
            return out

    def call(self, name: str) -> Node:
        fn = name.upper()
        if fn == "NULL":
            self.expect("(")
            depth = 1
            while depth:
                t = self.take()
                if t.kind == "op" and t.text == "(":
                    depth += 1
                elif t.kind == "op" and t.text == ")":
                    depth -= 1
            return atom("NULL")
        a = self.args()
        if fn in ("DATEADD", "DATEDIFF", "DATEPART"):
            return date_call(fn, a)
        return call_node(fn, a)


def _is_null(n: Node) -> bool:
    return isinstance(n, Atom) and n.sql == "NULL"


def _is_number(s: str) -> bool:
    return bool(re.fullmatch(r"-?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s))


def combine(op: str, a: Node, b: Node) -> Node:
    if op == "||":
        ea, eb = _equalities(a), _equalities(b)
        if ea and eb and ea[0] == eb[0]:
            return InList(kind=BOOL, left=ea[1], values=ea[2] + eb[2])
        return Bin(kind=BOOL, op="OR", left=a, right=b, level=P_OR)
    if op == "&&":
        return Bin(kind=BOOL, op="AND", left=a, right=b, level=P_AND)
    if op in ("|", "&"):
        kind = BOOL if a.kind == BOOL and b.kind == BOOL else NUM
        return Bin(kind=kind, op=op, left=a, right=b, level=P_BIT)
    if op == "^":
        raise Untranslatable("bitwise XOR (^) has no SQLite operator")
    if op == "==":
        return Bin(kind=BOOL, op="=", left=a, right=b, level=P_EQ)
    if op == "!=":
        return Bin(kind=BOOL, op="<>", left=a, right=b, level=P_EQ)
    if op in ("<", ">", "<=", ">="):
        return Bin(kind=BOOL, op=op, left=a, right=b, level=P_REL)
    if op == "+":
        if STR in (a.kind, b.kind):
            return Bin(kind=STR, op="||", left=a, right=b, level=P_CAT)
        if a.kind == ANY and b.kind == ANY:
            raise Untranslatable("'+' between values of unknown type (add or concatenate?)")
        return Bin(kind=NUM, op="+", left=a, right=b, level=P_ADD)
    if op == "-":
        return Bin(kind=NUM, op="-", left=a, right=b, level=P_ADD)
    return Bin(kind=NUM, op=op, left=a, right=b, level=P_MUL)


def var_sql(name: str) -> str:
    ns, sep, var = name.partition("::")
    var = var if sep else ns
    ns = ns if sep else "User"
    if ns.lstrip("$").lower() not in ("user", "project", "package") or not re.fullmatch(
        r"[A-Za-z_]\w*", var
    ):
        raise Untranslatable(f"variable @[{name}] is not a user/project variable")
    return f":{var}"


def cast_node(dt: str, args: list[int], v: Node) -> Node:
    literal = isinstance(v, Atom) and _is_number(v.sql)
    if dt in ("DT_WSTR", "DT_STR", "DT_NTEXT", "DT_TEXT"):
        if v.kind == STR:
            return v
        return Cast(kind=STR, arg=v, to="TEXT")
    if dt in ("DT_R4", "DT_R8"):
        if literal:
            return atom(str(float(v.sql)), NUM)  # type: ignore[attr-defined]
        if _is_real(v):
            return v
        return Cast(kind=NUM, arg=v, to="REAL")
    if dt in ("DT_I1", "DT_I2", "DT_I4", "DT_I8", "DT_UI1", "DT_UI2", "DT_UI4", "DT_UI8"):
        if literal and re.fullmatch(r"-?\d+", v.sql):  # type: ignore[attr-defined]
            return v
        return Cast(kind=NUM, arg=v, to="INTEGER")
    if dt in ("DT_NUMERIC", "DT_DECIMAL", "DT_CY"):
        if dt == "DT_CY":
            scale = 4
        else:
            scale = (args[1] if len(args) > 1 else 0) if dt == "DT_NUMERIC" else (args or [0])[0]
        if literal:
            return v
        inner = v if v.kind == NUM else Cast(kind=NUM, arg=v, to="REAL")
        return Func(kind=NUM, name="round", args=[inner, atom(str(scale), NUM)])
    if dt == "DT_BOOL":
        if v.kind == BOOL:
            return v
        if v.kind == STR:
            return atom(f"lower({v.render()}) IN ('true', '1', '-1')", BOOL)
        return Bin(kind=BOOL, op="<>", left=v, right=atom("0", NUM), level=P_EQ)
    if dt == "DT_DBDATE":
        return Func(kind=DATE, name="date", args=[v])
    if dt in ("DT_DBTIMESTAMP", "DT_DBTIMESTAMP2", "DT_DATE", "DT_FILETIME"):
        return (
            v
            if v.kind == DATE and isinstance(v, Func) and v.name == "datetime"
            else Func(kind=DATE, name="datetime", args=[v])
        )
    if dt in ("DT_DBTIME", "DT_DBTIME2"):
        return Func(kind=DATE, name="time", args=[v])
    if dt == "DT_GUID":
        return atom(v.render(), GUID) if v.prec == P_ATOM else v
    raise Untranslatable(f"cast to {dt} is not supported")


def cast_sql(dt: str, args: list[int], sql: str, kind: str) -> tuple[str, str]:
    n = cast_node(dt, args, atom(sql, kind))
    return n.render(), n.kind


_SIMPLE: dict[str, tuple[str, str, int]] = {
    # SSIS name: (SQLite function, result kind, argument count)
    "TRIM": ("trim", STR, 1),
    "LTRIM": ("ltrim", STR, 1),
    "RTRIM": ("rtrim", STR, 1),
    "UPPER": ("upper", STR, 1),
    "LOWER": ("lower", STR, 1),
    "LEN": ("length", NUM, 1),
    "SUBSTRING": ("substr", STR, 3),
    "REPLACE": ("replace", STR, 3),
    "REPLACENULL": ("ifnull", ANY, 2),
    "FINDSTRING": ("findstring", NUM, 3),
    "REPLICATE": ("replicate", STR, 2),
    "REVERSE": ("reverse", STR, 1),
    "TOKEN": ("token", STR, 3),
    "TOKENCOUNT": ("tokencount", NUM, 2),
    "ROUND": ("round", NUM, 2),
    "CEILING": ("ceiling", NUM, 1),
    "FLOOR": ("floor", NUM, 1),
    "ABS": ("abs", NUM, 1),
    "SIGN": ("sign", NUM, 1),
    "POWER": ("power", NUM, 2),
    "SQRT": ("sqrt", NUM, 1),
    "EXP": ("exp", NUM, 1),
    "LN": ("ln", NUM, 1),
    "LOG": ("log10", NUM, 1),
}


def call_node(fn: str, a: list[Node]) -> Node:
    def need(k: int) -> None:
        if len(a) != k:
            raise Untranslatable(f"{fn} expects {k} argument(s), got {len(a)}")

    if fn == "ISNULL":
        need(1)
        return IsNull(kind=BOOL, arg=a[0])
    if fn in ("GETDATE", "GETUTCDATE"):
        need(0)
        if fn == "GETDATE":
            return Func(kind=DATE, name="datetime", args=[atom("'now'"), atom("'localtime'")])
        return Func(kind=DATE, name="datetime", args=[atom("'now'")])
    if fn == "LEFT":
        need(2)
        return Func(kind=STR, name="substr", args=[a[0], atom("1", NUM), a[1]])
    if fn == "RIGHT":
        need(2)
        return Func(kind=STR, name="substr", args=[a[0], Prefix(kind=NUM, op="-", arg=a[1])])
    if fn == "SQUARE":
        need(1)
        return Bin(kind=NUM, op="*", left=a[0], right=a[0], level=P_MUL)
    if fn in ("YEAR", "MONTH", "DAY"):
        need(1)
        fmt = {"YEAR": "%Y", "MONTH": "%m", "DAY": "%d"}[fn]
        return Cast(
            kind=NUM, arg=Func(name="strftime", args=[atom(f"'{fmt}'"), a[0]]), to="INTEGER"
        )
    if fn in _SIMPLE:
        name, kind, k = _SIMPLE[fn]
        need(k)
        if fn == "REPLACENULL":
            kind = a[0].kind if a[0].kind != ANY else a[1].kind
        return Func(kind=kind, name=name, args=a)
    raise Untranslatable(f"function {fn} is not supported")


def date_call(fn: str, a: list[Node]) -> Node:
    part = a[0].render() if a else ""
    if not (part.startswith("'") and part.endswith("'")):
        raise Untranslatable(f"{fn} needs a literal date part")
    unit = _DATEPARTS.get(part[1:-1].lower())
    if unit is None:
        raise Untranslatable(f"{fn} date part {part} is not supported")
    if fn == "DATEADD" and len(a) == 3:
        n = a[1]
        if unit == "weeks":
            n, unit = Bin(kind=NUM, op="*", left=n, right=atom("7", NUM), level=P_MUL), "days"
        modifier = Bin(kind=STR, op="||", left=n, right=atom(f"' {unit}'"), level=P_CAT)
        return Func(kind=DATE, name="datetime", args=[a[2], modifier])
    if fn == "DATEDIFF" and len(a) == 3:
        if unit != "days":
            raise Untranslatable(f"DATEDIFF by {unit} is not supported")
        days = Bin(
            kind=NUM,
            op="-",
            left=Func(name="julianday", args=[Func(name="date", args=[a[2]])]),
            right=Func(name="julianday", args=[Func(name="date", args=[a[1]])]),
            level=P_ADD,
        )
        return Cast(kind=NUM, arg=days, to="INTEGER")
    if fn == "DATEPART" and len(a) == 2 and unit in _STRFTIME:
        f = Func(name="strftime", args=[atom(f"'{_STRFTIME[unit]}'"), a[1]])
        return Cast(kind=NUM, arg=f, to="INTEGER")
    raise Untranslatable(f"{fn} form not supported")


def translate(expression: str, resolve: Resolver) -> tuple[str, str]:
    """SQLite SQL and value kind for an SSIS expression; raises Untranslatable."""
    toks = tokenize(expression)
    if not toks:
        raise Untranslatable("empty expression")
    node = _Parser(toks, resolve).parse()
    return node.render(), node.kind


# The job expression language


FUNCTION_DOCS: list[tuple[str, str, str]] = [
    # (name, signature, what it does)
    ("UPPER", "UPPER(text)", "Upper case."),
    ("LOWER", "LOWER(text)", "Lower case."),
    ("TRIM", "TRIM(text)", "Remove leading and trailing spaces (LTRIM / RTRIM: one side)."),
    ("LEFT", "LEFT(text, n)", "The first n characters."),
    ("RIGHT", "RIGHT(text, n)", "The last n characters."),
    ("SUBSTRING", "SUBSTRING(text, start, length)", "Part of a text; start is 1-based."),
    ("REPLACE", "REPLACE(text, find, with)", "Replace every occurrence."),
    ("LEN", "LEN(text)", "Number of characters."),
    ("FINDSTRING", "FINDSTRING(text, find, n)", "Position of the n-th occurrence; 0 if none."),
    ("CONTAINS", "CONTAINS(text, find)", "True when find occurs in text."),
    ("STARTSWITH", "STARTSWITH(text, prefix)", "True when text starts with prefix."),
    ("ENDSWITH", "ENDSWITH(text, suffix)", "True when text ends with suffix."),
    ("CONCAT", "CONCAT(a, b, ...)", "Join values as text; NULL counts as empty."),
    ("TOKEN", "TOKEN(text, delimiters, n)", "The n-th piece of text split on delimiters."),
    ("REVERSE", "REVERSE(text)", "Characters in reverse order."),
    ("REPLICATE", "REPLICATE(text, n)", "text repeated n times."),
    ("ROUND", "ROUND(number, digits)", "Round to digits decimals."),
    (
        "ROUND_HALF_UP",
        "ROUND_HALF_UP(number, 0.01)",
        "Decimal-safe rounding to a step (default 0.01); halves away from zero: 1.175 gives "
        "1.18. ROUND_HALF_EVEN, ROUND_HALF_DOWN too.",
    ),
    (
        "ROUND_UP",
        "ROUND_UP(number, 0.05)",
        "Round up (toward +infinity) to a step; ROUND_DOWN: toward -infinity; "
        "ROUND_TOWARD_ZERO, ROUND_AWAY_FROM_ZERO too.",
    ),
    (
        "ROUND_TO_STEP",
        "ROUND_TO_STEP(number, step, 'half_up')",
        "Round in a mode given as text: half_up, half_even, half_down, up, down, toward_zero, "
        "away_from_zero or none.",
    ),
    (
        "ROUND_TO_ENDING",
        "ROUND_TO_ENDING(price, 0.09, 'up')",
        "Price ending: 2.31 gives 2.39 (up), 2.29 (down) or the nearest; optional period.",
    ),
    ("CLAMP", "CLAMP(number, low, high)", "number kept between low and high; empty: no bound."),
    ("PCT_CHANGE", "PCT_CHANGE(old, new)", "Change in percent: (new - old) / old * 100."),
    (
        "ADD_PCT",
        "ADD_PCT(number, pct, 'half_up', 0.01)",
        "number plus pct percent, rounded (mode and step optional): ADD_PCT(2.00, 5) is 2.1.",
    ),
    (
        "ADD_AMOUNT",
        "ADD_AMOUNT(number, amount, 'half_up', 0.01)",
        "number plus amount in decimal, rounded (mode and step optional).",
    ),
    ("ABS", "ABS(number)", "Absolute value."),
    ("CEILING", "CEILING(number)", "Smallest integer not below number (FLOOR: largest not above)."),
    ("POWER", "POWER(number, exponent)", "number raised to exponent (SQRT, EXP, LN, LOG too)."),
    ("ISNULL", "ISNULL(value) / ISNULL(value, fallback)", "Test for NULL, or replace NULL."),
    ("REPLACENULL", "REPLACENULL(value, fallback)", "fallback when value is NULL."),
    ("COALESCE", "COALESCE(a, b, ...)", "The first value that is not NULL."),
    ("NULLIF", "NULLIF(a, b)", "NULL when a equals b, else a."),
    ("IIF", "IIF(condition, then, else)", "Pick a value; same as condition ? then : else."),
    ("GETDATE", "GETDATE()", "Current local date and time (NOW() too; GETUTCDATE(): UTC)."),
    ("TODAY", "TODAY()", "Current local date."),
    ("YEAR", "YEAR(date)", "Year number (MONTH, DAY too)."),
    ("DATEADD", 'DATEADD("day", n, date)', "Add n days / months / years / hours / ... to a date."),
    ("DATEDIFF", 'DATEDIFF("day", start, end)', "Whole days between two dates."),
    ("DATEPART", 'DATEPART("month", date)', "One part of a date as a number."),
    ("TO_TEXT", "TO_TEXT(value)", "Convert to text (TO_INT, TO_REAL, TO_DATE, TO_DATETIME too)."),
    (
        "PROPER",
        "PROPER(text)",
        "Capitalise each word: 'anne-marie o'neil' gives 'Anne-Marie O'Neil'.",
    ),
    ("PAD_LEFT", "PAD_LEFT(text, length, char)", "Pad on the left to length (PAD_RIGHT: right)."),
    ("REMOVE_ACCENTS", "REMOVE_ACCENTS(text)", "Letters without accents: 'Crème' gives 'Creme'."),
    ("REGEX_MATCH", "REGEX_MATCH(text, pattern)", "True when the regular expression matches."),
    ("REGEX_REPLACE", "REGEX_REPLACE(text, pattern, with)", "Replace matches; $1 is group 1."),
    ("REGEX_EXTRACT", "REGEX_EXTRACT(text, pattern, group)", "The first match (or group)."),
    (
        "FORMAT_NUMBER",
        "FORMAT_NUMBER(number, decimals, separator)",
        "Text like 1,234.50; separator '' for none, '.' for 1.234,50.",
    ),
    (
        "FORMAT_DATE",
        "FORMAT_DATE(date, 'dd/MM/yyyy')",
        "Date as text: yyyy MM dd HH mm ss, MMM, ddd.",
    ),
    ("HASH", "HASH(text, 'sha256')", "Hex hash: md5, sha1, sha256 or sha512."),
    ("NEW_GUID", "NEW_GUID()", "A new random GUID per row."),
    (
        "UUID5",
        "UUID5(namespace, text)",
        "A repeatable GUID from text (namespace dns, url or a GUID).",
    ),
    ("JSON_VALUE", "JSON_VALUE(json, '$.a.b')", "A value from JSON text; empty when missing."),
    ("ISNUMERIC", "ISNUMERIC(value)", "True for numbers and numeric text."),
    ("ISDATE", "ISDATE(value)", "True for ISO dates and date/times."),
    (
        "GREATEST",
        "GREATEST(a, b, ...)",
        "The largest value, ignoring empty ones (LEAST: smallest).",
    ),
    (
        "TZ_CONVERT",
        "TZ_CONVERT(datetime, 'UTC', 'Europe/London')",
        "Move a date/time between zones.",
    ),
    ("WEEK", "WEEK(date)", "ISO week number (QUARTER: 1 to 4)."),
    ("EOMONTH", "EOMONTH(date, months)", "Last day of the month, months later (0: same month)."),
    (
        "TO_HALF_WIDTH",
        "TO_HALF_WIDTH(text)",
        "Full-width letters as normal ones (TO_FULL_WIDTH, TO_HIRAGANA, TO_KATAKANA, "
        "BYTE_REVERSE too).",
    ),
    (
        "(DT_xx)",
        "(DT_I4)value",
        "SSIS casts: DT_WSTR, DT_I4, DT_I8, DT_R8, DT_NUMERIC, DT_BOOL, ...",
    ),
]

OPERATOR_DOCS = (
    "[Column] or Column, @var, 'text' or \"text\", numbers, TRUE / FALSE / NULL; "
    "+ - * / %; text + text joins; = or ==, <> or !=, < <= > >=; AND / &&, OR / ||, "
    "NOT / !; condition ? then : else. A column compared with a number is compared as a "
    "number (text from files included; as_number in the generated SQL)."
)

_CASTS = {
    "TO_TEXT": ("TEXT", STR),
    "TO_INT": ("INTEGER", NUM),
    "TO_REAL": ("REAL", NUM),
}


def _concat_part(n: Node) -> Node:
    return n if _literal(n) else Func(kind=STR, name="coalesce", args=[n, atom("''", STR)])


# Comparison operators the job language makes numeric when one side is a number.
_COMPARE = ("==", "!=", "<", ">", "<=", ">=")
AS_NUMBER = "as_number"


def _as_number(n: Node) -> Node:
    # Bind parameters (:var) keep the type of the job var's value.
    if n.kind != ANY or _is_null(n) or (isinstance(n, Atom) and n.sql.startswith(":")):
        return n
    return Func(kind=NUM, name=AS_NUMBER, args=[n])


class _JobParser(_Parser):
    def __init__(self, toks: list[Tok], resolve: Resolver, var_kinds: dict[str, str]):
        super().__init__(toks, resolve)
        self.var_kinds = var_kinds

    def binary(self, level: int) -> Node:
        # The word NOT binds like SQL's (looser than comparisons); `!` stays SSIS-tight.
        if level == 2 and self.at("NOT"):
            self.take()
            return Prefix(kind=BOOL, op="NOT", arg=self.binary(2))
        return super().binary(level)

    def combine(self, op: str, a: Node, b: Node) -> Node:
        if op in _COMPARE and NUM in (a.kind, b.kind):
            # Columns of unknown type are often text read from files; compare as numbers.
            a, b = _as_number(a), _as_number(b)
        if op in ("==", "!=") and (_is_null(a) or _is_null(b)):
            test = IsNull(kind=BOOL, arg=b if _is_null(a) else a)
            return test if op == "==" else Prefix(kind=BOOL, op="NOT", arg=test)
        if op == "+" and a.kind == ANY and b.kind == ANY:
            raise Untranslatable(
                "'+' between two values of unknown type: use CONCAT(a, b) to join text, "
                "or TO_REAL(a) + b to add numbers"
            )
        return combine(op, a, b)

    def primary(self) -> Node:
        t = self.peek()
        if t is not None and t.kind == "ident" and t.text.upper() == "NULL" and not self._call():
            self.take()
            return atom("NULL")
        if t is not None and t.kind == "var":
            self.take()
            sql = var_sql(t.text)
            return atom(sql, self.var_kinds.get(sql[1:], ANY))
        return super().primary()

    def _call(self) -> bool:
        nxt = self.peek(1)
        return nxt is not None and nxt.kind == "op" and nxt.text == "("

    def call(self, name: str) -> Node:
        fn = name.upper()
        if fn in ("NULL", "DATEADD", "DATEDIFF", "DATEPART"):
            return super().call(name)
        a = self.args()

        def need(k: int) -> None:
            if len(a) != k:
                raise Untranslatable(f"{fn} expects {k} argument(s), got {len(a)}")

        if fn == "IIF":
            need(3)
            return Case(
                kind=a[1].kind if a[1].kind == a[2].kind else ANY, whens=[(a[0], a[1])], other=a[2]
            )
        if fn == "ISNULL" and len(a) == 2:
            return Func(kind=a[0].kind if a[0].kind != ANY else a[1].kind, name="ifnull", args=a)
        if fn == "COALESCE":
            if len(a) < 2:
                raise Untranslatable("COALESCE expects at least 2 arguments")
            return Func(kind=ANY, name="coalesce", args=a)
        if fn == "NULLIF":
            need(2)
            return Func(kind=a[0].kind, name="nullif", args=a)
        if fn == "CONCAT":
            if not a:
                raise Untranslatable("CONCAT expects at least 1 argument")
            out: Node = _concat_part(a[0])
            for x in a[1:]:
                out = Bin(kind=STR, op="||", left=out, right=_concat_part(x), level=P_CAT)
            return out
        if fn == "CONTAINS":
            need(2)
            return Bin(
                kind=BOOL,
                op=">",
                left=Func(kind=NUM, name="instr", args=a),
                right=atom("0", NUM),
                level=P_REL,
            )
        if fn in ("STARTSWITH", "ENDSWITH"):
            need(2)
            length = Func(kind=NUM, name="length", args=[a[1]])
            if fn == "STARTSWITH":
                part = Func(kind=STR, name="substr", args=[a[0], atom("1", NUM), length])
            else:
                part = Func(
                    kind=STR, name="substr", args=[a[0], Prefix(kind=NUM, op="-", arg=length)]
                )
            return Bin(kind=BOOL, op="=", left=part, right=a[1], level=P_EQ)
        if fn in ("NOW", "TODAY"):
            need(0)
            name_ = "datetime" if fn == "NOW" else "date"
            return Func(kind=DATE, name=name_, args=[atom("'now'"), atom("'localtime'")])
        if fn in _CASTS:
            need(1)
            to, kind = _CASTS[fn]
            return Cast(kind=kind, arg=a[0], to=to)
        if fn in ("TO_DATE", "TO_DATETIME"):
            need(1)
            return Func(kind=DATE, name="date" if fn == "TO_DATE" else "datetime", args=a)
        if fn in JOB_FUNCTIONS:
            return job_function(fn, a)
        return call_node(fn, a)


# Job-language functions implemented in Python (d365tool.jobs.exprfuncs):
# name -> (SQLite function, result kind, fewest arguments, most arguments or None).
JOB_FUNCTIONS: dict[str, tuple[str, str, int, int | None]] = {
    "REGEX_MATCH": ("regex_match", BOOL, 2, 2),
    "REGEX_REPLACE": ("regex_replace", STR, 3, 3),
    "REGEX_EXTRACT": ("regex_extract", STR, 2, 3),
    "PROPER": ("proper", STR, 1, 1),
    "PAD_LEFT": ("pad_left", STR, 2, 3),
    "PAD_RIGHT": ("pad_right", STR, 2, 3),
    "FORMAT_NUMBER": ("format_number", STR, 2, 3),
    "FORMAT_DATE": ("format_date", STR, 2, 2),
    "HASH": ("hash_text", STR, 1, 2),
    "NEW_GUID": ("new_guid", STR, 0, 0),
    "UUID5": ("uuid5", STR, 2, 2),
    "JSON_VALUE": ("json_value", ANY, 2, 2),
    "ISNUMERIC": ("isnumeric", BOOL, 1, 1),
    "ISDATE": ("isdate", BOOL, 1, 1),
    "GREATEST": ("greatest", ANY, 2, None),
    "LEAST": ("least", ANY, 2, None),
    "REMOVE_ACCENTS": ("remove_accents", STR, 1, 1),
    "TZ_CONVERT": ("tz_convert", DATE, 3, 3),
    "WEEK": ("iso_week", NUM, 1, 1),
    "QUARTER": ("quarter", NUM, 1, 1),
    "EOMONTH": ("eomonth", DATE, 1, 2),
    "TO_HALF_WIDTH": ("to_half_width", STR, 1, 1),
    "TO_FULL_WIDTH": ("to_full_width", STR, 1, 1),
    "TO_HIRAGANA": ("to_hiragana", STR, 1, 1),
    "TO_KATAKANA": ("to_katakana", STR, 1, 1),
    "BYTE_REVERSE": ("byte_reverse", STR, 1, 1),
    "ROUND_HALF_UP": ("round_half_up", NUM, 1, 2),
    "ROUND_HALF_EVEN": ("round_half_even", NUM, 1, 2),
    "ROUND_HALF_DOWN": ("round_half_down", NUM, 1, 2),
    "ROUND_UP": ("round_up", NUM, 1, 2),
    "ROUND_DOWN": ("round_down", NUM, 1, 2),
    "ROUND_TOWARD_ZERO": ("round_toward_zero", NUM, 1, 2),
    "ROUND_AWAY_FROM_ZERO": ("round_away_from_zero", NUM, 1, 2),
    "ROUND_TO_STEP": ("round_to_step", NUM, 2, 3),
    "ROUND_TO_ENDING": ("round_to_ending", NUM, 2, 4),
    "CLAMP": ("clamp", NUM, 3, 3),
    "PCT_CHANGE": ("pct_change", NUM, 2, 2),
    "ADD_PCT": ("add_pct", NUM, 2, 4),
    "ADD_AMOUNT": ("add_amount", NUM, 2, 4),
}

# Rounding functions: (position of the step argument, position of the mode argument).
_ROUNDING_ARGS: dict[str, tuple[int | None, int | None]] = {
    **dict.fromkeys(
        (
            "ROUND_HALF_UP",
            "ROUND_HALF_EVEN",
            "ROUND_HALF_DOWN",
            "ROUND_UP",
            "ROUND_DOWN",
            "ROUND_TOWARD_ZERO",
            "ROUND_AWAY_FROM_ZERO",
        ),
        (1, None),
    ),
    "ROUND_TO_STEP": (1, 2),
    "ADD_PCT": (3, 2),
    "ADD_AMOUNT": (3, 2),
}


def _literal_text(n: Node) -> str | None:
    if isinstance(n, Atom) and n.sql.startswith("'") and n.sql.endswith("'"):
        return n.sql[1:-1].replace("''", "'")
    return None


def job_function(fn: str, a: list[Node]) -> Node:
    """A call to a Python-implemented function; settings written as literals (regex,
    time zone, hash algorithm, namespace, path) are checked here."""
    from d365tool.jobs import exprfuncs as ef

    name, kind, low, high = JOB_FUNCTIONS[fn]
    if len(a) < low or (high is not None and len(a) > high):
        want = str(low) if low == high else f"{low} to {high}" if high else f"{low} or more"
        raise Untranslatable(f"{fn} expects {want} argument(s), got {len(a)}")

    def lit(i: int) -> str | None:
        return _literal_text(a[i]) if i < len(a) else None

    if fn.startswith("REGEX_") and lit(1) is not None:
        try:
            ef.compile_regex(lit(1) or "")
        except re.error as e:
            raise Untranslatable(f"{fn}: invalid regular expression: {e}") from None
    if fn == "TZ_CONVERT":
        for i in (1, 2):
            tz = lit(i)
            if tz is not None and ef.time_zone(tz) is None:
                raise Untranslatable(f"TZ_CONVERT: unknown time zone '{tz}'")
    if fn == "HASH" and lit(1) is not None:
        algo = (lit(1) or "").lower().replace("-", "")
        if algo not in ef.HASH_ALGORITHMS:
            raise Untranslatable(f"HASH: algorithm must be one of {', '.join(ef.HASH_ALGORITHMS)}")
    if fn == "UUID5" and lit(0) is not None and ef.uuid_namespace(lit(0)) is None:
        raise Untranslatable("UUID5: namespace must be dns, url, oid, x500 or a GUID")
    if fn == "JSON_VALUE" and lit(1) is not None and ef.json_path(lit(1) or "") is None:
        raise Untranslatable(f"JSON_VALUE: '{lit(1)}' is not a JSON path like $.a.b[0]")
    if fn in _ROUNDING_ARGS or fn == "ROUND_TO_ENDING":
        _check_rounding(fn, a)
    if fn in ("GREATEST", "LEAST"):
        kinds = {x.kind for x in a if not _is_null(x)}
        kind = kinds.pop() if len(kinds) == 1 else ANY
    return Func(kind=kind, name=name, args=a)


def _literal_number(n: Node) -> str | None:
    if isinstance(n, Atom) and _is_number(n.sql):
        return n.sql
    return None


def _check_rounding(fn: str, a: list[Node]) -> None:
    """A step, mode, ending or period written as a literal is checked when compiling."""
    from d365tool.jobs import rounding as rd

    def lit_num(i: int) -> str | None:
        return _literal_number(a[i]) if i < len(a) else None

    def lit_text(i: int) -> str | None:
        return _literal_text(a[i]) if i < len(a) else None

    try:
        if fn == "ROUND_TO_ENDING":
            mode = lit_text(2)
            if mode is not None:
                rd.mode_name(fn, mode, rd.ENDING_MODES)
            ending, period = lit_num(1), lit_num(3)
            if ending is not None and (len(a) < 4 or period is not None):
                rd.round_to_ending(0, ending, "nearest", period)
            return
        step_at, mode_at = _ROUNDING_ARGS[fn]
        step = None if step_at is None else lit_num(step_at) or lit_text(step_at)
        if step is not None:
            rd.step_value(fn, step)
        if mode_at is not None and lit_text(mode_at) is not None:
            rd.mode_name(fn, lit_text(mode_at))
    except rd.RoundingError as e:
        raise Untranslatable(str(e)) from None


def value_kind(v: Any) -> str:
    if isinstance(v, bool):
        return BOOL
    if isinstance(v, int | float):
        return NUM
    return STR if isinstance(v, str) else ANY


def compile_expression(
    expression: str,
    columns: list[str] | None = None,
    vars: Collection[str] | Mapping[str, Any] | None = None,
    kinds: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """SQLite SQL and value kind for a job-language expression; raises Untranslatable.

    `columns`: the input's column names (None: unknown, any name is accepted and quoted).
    `vars`: the job's var names, or names -> values (None: not checked); numeric values
    make comparisons with them numeric. `kinds`: known column kinds (STR, NUM, ...);
    other columns are of unknown type, and a comparison of one with a number compares
    numerically (`as_number`), since text read from files sorts after every number."""
    by_lower = {c.lower(): c for c in columns or []}
    col_kinds = dict(kinds or {})
    var_kinds = {k: value_kind(v) for k, v in vars.items()} if isinstance(vars, Mapping) else {}

    def resolve(ref: str, by_lineage: bool) -> tuple[str, str]:
        if by_lineage:
            raise Untranslatable("lineage references are not supported")
        if columns is None:
            return quote_ident(ref), col_kinds.get(ref, ANY)
        name = ref if ref in (columns or []) else by_lower.get(ref.lower())
        if name is None:
            raise Untranslatable(f"unknown column [{ref}]")
        return quote_ident(name), col_kinds.get(name, ANY)

    toks = tokenize(expression or "", job=True)
    if not toks:
        raise Untranslatable("empty expression")
    node = _JobParser(toks, resolve, var_kinds).parse()
    sql = node.render()
    if vars is not None:
        for v in re.findall(r":([A-Za-z_]\w*)", _strip_strings(sql)):
            if v not in vars:
                raise Untranslatable(f"unknown variable @{v}")
    return sql, node.kind


def _strip_strings(sql: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def expression_vars(sql: str) -> set[str]:
    """`:name` bind parameters a compiled expression uses."""
    return set(re.findall(r":([A-Za-z_]\w*)", _strip_strings(sql)))
