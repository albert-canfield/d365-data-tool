"""Completion context for the SQL editor (pure: no I/O).

A light tokenizer works out what belongs at the cursor (a table, a column of a table in
scope, an option-set label, or a keyword); the caller fills in names from metadata.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TOKEN = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<comment>--[^\n]*|/\*.*?(?:\*/|\Z))
  | (?P<str>[Nn]?'(?:[^']|'')*(?:'|\Z))
  | (?P<qident>\[[^\]]*(?:\]|\Z)|"[^"]*(?:"|\Z))
  | (?P<num>\d+(?:\.\d+)?)
  | (?P<ident>[A-Za-z_@#][\w@#$]*)
  | (?P<op><>|!=|>=|<=|[=<>])
  | (?P<punct>[.,();*+\-/%])
  | (?P<other>.)
    """,
    re.S | re.X,
)

KEYWORDS = [
    "SELECT", "TOP", "DISTINCT", "FROM", "WHERE", "AND", "OR", "NOT", "IN", "LIKE",
    "BETWEEN", "IS NULL", "IS NOT NULL", "JOIN", "INNER JOIN", "LEFT JOIN", "LEFT OUTER JOIN",
    "ON", "AS", "GROUP BY", "HAVING", "ORDER BY", "ASC", "DESC", "EXISTS", "CASE", "WHEN",
    "THEN", "ELSE", "END", "NULL", "UNION", "UNION ALL", "WITH", "INSERT INTO", "VALUES",
    "UPDATE", "SET", "DELETE FROM", "OFFSET", "FETCH NEXT",
]  # fmt: skip

FUNCTIONS = [
    "COUNT(*)", "COUNT(", "SUM(", "AVG(", "MIN(", "MAX(", "COALESCE(", "ISNULL(", "NULLIF(",
    "IIF(", "CAST(", "CONVERT(", "UPPER(", "LOWER(", "LEN(", "LTRIM(", "RTRIM(", "TRIM(",
    "LEFT(", "RIGHT(", "SUBSTRING(", "REPLACE(", "CHARINDEX(", "CONCAT(", "ROUND(", "ABS(",
    "FLOOR(", "CEILING(", "YEAR(", "MONTH(", "DAY(", "DATEPART(", "DATEADD(", "DATEDIFF(",
    "GETDATE()", "GETUTCDATE()", "STRING_AGG(", "ROW_NUMBER() OVER (",
]  # fmt: skip

# Words that end a table reference, so they are never read as its alias.
_RESERVED = {
    "where", "join", "inner", "left", "right", "full", "outer", "cross", "on", "group",
    "order", "having", "union", "set", "values", "select", "from", "with", "as", "and",
    "or", "not", "apply", "offset", "fetch", "option", "output", "except", "intersect",
}  # fmt: skip

_TABLE_KEYWORDS = {"from", "join", "update", "into"}
_ATTR_CLAUSES = {"select", "where", "on", "group by", "having", "order by", "set"}
_CLAUSES = _ATTR_CLAUSES | _TABLE_KEYWORDS | {"values"}


@dataclass
class Token:
    kind: str
    text: str
    start: int
    end: int

    @property
    def low(self) -> str:
        return self.text.lower()

    @property
    def name(self) -> str:
        """Identifier text without [ ] or " " quoting."""
        if self.kind == "qident":
            return self.text[1:].rstrip('"]') if len(self.text) > 1 else ""
        return self.text


@dataclass
class TableRef:
    entity: str  # as written (logical or entity set name)
    alias: str | None = None

    @property
    def ref(self) -> str:
        return self.alias or self.entity


@dataclass
class SqlContext:
    """What to complete: `kind` is entity, attribute, value, keyword or none."""

    kind: str
    prefix: str = ""
    start: int = 0
    end: int = 0
    clause: str | None = None
    tables: list[TableRef] = field(default_factory=list)
    qualifier: str | None = None  # the `alias` in `alias.col`
    attribute: str | None = None  # value context: the column compared
    attribute_qualifier: str | None = None
    in_string: bool = False
    # value context: what to offer when the column has no option labels
    fallback: str | None = None

    def scope(self) -> list[TableRef]:
        """Tables whose columns apply: the qualified one, or every table in scope."""
        q = self.qualifier or self.attribute_qualifier
        if not q:
            return self.tables
        ql = q.lower()
        hit = [t for t in self.tables if (t.alias or "").lower() == ql]
        return hit or [t for t in self.tables if t.entity.lower() == ql]


def tokenize(sql: str) -> list[Token]:
    out = []
    for m in _TOKEN.finditer(sql):
        kind = m.lastgroup or "other"
        out.append(Token(kind, m.group(), m.start(), m.end()))
    return out


def _significant(tokens: list[Token]) -> list[Token]:
    return [t for t in tokens if t.kind not in ("ws", "comment")]


def _statement(tokens: list[Token], pos: int) -> list[Token]:
    """Tokens of the `;`-separated statement the cursor is in."""
    start, end = 0, len(tokens)
    for i, t in enumerate(tokens):
        if t.text == ";":
            if t.end <= pos:
                start = i + 1
            elif t.start >= pos:
                end = i
                break
    return tokens[start:end]


def _clause_word(sig: list[Token], i: int) -> str | None:
    """The clause keyword at sig[i] (joining GROUP BY / ORDER BY), else None."""
    low = sig[i].low if sig[i].kind == "ident" else ""
    if low in ("by",) and i > 0 and sig[i - 1].low in ("group", "order"):
        return f"{sig[i - 1].low} by"
    if low in _CLAUSES:
        return low
    return None


def tables_in_scope(sig: list[Token], skip: Token | None = None) -> list[TableRef]:
    """Table references after FROM / JOIN / UPDATE / INTO (and commas in a FROM list)."""
    out: list[TableRef] = []
    i, n = 0, len(sig)
    in_from = False
    while i < n:
        t = sig[i]
        low = t.low if t.kind == "ident" else ""
        starts = low in _TABLE_KEYWORDS or (in_from and t.text == ",")
        if low in _CLAUSES and low not in ("from", "join"):
            in_from = False
        if low in ("from", "join"):
            in_from = True
        if not starts or i + 1 >= n:
            i += 1
            continue
        j = i + 1
        tab = sig[j]
        if tab.kind not in ("ident", "qident") or tab is skip or tab.low in _RESERVED:
            i += 1
            continue
        # schema.table: keep the last part
        while j + 2 < n and sig[j + 1].text == "." and sig[j + 2].kind in ("ident", "qident"):
            j += 2
            tab = sig[j]
        if tab is skip:
            i = j + 1
            continue
        alias = None
        k = j + 1
        if k < n and sig[k].low == "as":
            k += 1
        if k < n and sig[k].kind in ("ident", "qident") and sig[k].low not in _RESERVED:
            if sig[k] is not skip:
                alias = sig[k].name
            k += 1
        if tab.name:
            out.append(TableRef(tab.name, alias))
        i = k
    return out


def _value_target(prev: list[Token]) -> tuple[str, str | None] | None:
    """(column, qualifier) when the cursor is the right side of `col =` or in `col IN (...`."""

    def column_before(idx: int) -> tuple[str, str | None] | None:
        if idx < 0 or prev[idx].kind not in ("ident", "qident"):
            return None
        col = prev[idx].name
        if idx >= 2 and prev[idx - 1].text == "." and prev[idx - 2].kind in ("ident", "qident"):
            return col, prev[idx - 2].name
        return col, None

    if not prev:
        return None
    last = prev[-1]
    if last.kind == "op" and last.text in ("=", "<>", "!="):
        return column_before(len(prev) - 2)
    if last.text in ("(", ","):
        i = len(prev) - 1
        while i >= 0 and prev[i].text == ",":
            if i - 1 < 0 or prev[i - 1].kind not in ("str", "num"):
                return None
            i -= 2
        if i < 0 or prev[i].text != "(":
            return None
        i -= 1
        if i < 0 or prev[i].low != "in":
            return None
        i -= 1
        if i >= 0 and prev[i].low == "not":
            i -= 1
        return column_before(i)
    return None


def sql_context(sql: str, pos: int) -> SqlContext:
    pos = max(0, min(pos, len(sql)))
    tokens = _statement(tokenize(sql), pos)
    cur: Token | None = None
    for t in tokens:
        if t.start < pos <= t.end:
            cur = t
            break
    prefix, start, end, in_string = "", pos, pos, False
    if cur is not None:
        if cur.kind == "comment":
            if pos < cur.end or not cur.text.endswith("*/") or cur.text.startswith("--"):
                return SqlContext("none", start=pos, end=pos)
            cur = None
        elif cur.kind == "str":
            closed = len(cur.text) > 1 and cur.text.endswith("'") and not cur.text.endswith("''")
            if pos < cur.end or not closed:
                prefix, start, end, in_string = sql[cur.start : pos], cur.start, cur.end, True
            else:
                return SqlContext("none", start=pos, end=pos)
        elif cur.kind in ("ident", "qident"):
            prefix, start, end = sql[cur.start : pos], cur.start, cur.end
        else:
            cur = None
    sig = _significant(tokens)
    prev = [t for t in sig if t.end <= start]
    tables = tables_in_scope(sig, skip=cur)
    clause = None
    depth = 0
    for i in range(len(prev) - 1, -1, -1):
        t = prev[i]
        if t.text == ")":
            depth += 1
        elif t.text == "(":
            depth = max(0, depth - 1)
        elif depth == 0 and (word := _clause_word(prev, i)):
            clause = word
            break
    ctx = SqlContext("keyword", prefix, start, end, clause, tables, in_string=in_string)
    last = prev[-1] if prev else None
    if in_string:
        ctx.kind = "none"
    elif (
        len(prev) >= 2
        and last is not None
        and last.text == "."
        and prev[-2].kind
        in (
            "ident",
            "qident",
        )
    ):
        ctx.kind = "attribute"
        ctx.qualifier = prev[-2].name
    elif last is not None and last.kind == "ident" and last.low in _TABLE_KEYWORDS:
        ctx.kind = "entity"
    elif last is not None and last.text == "," and clause == "from":
        ctx.kind = "entity"
    elif clause in _ATTR_CLAUSES:
        ctx.kind = "attribute"
    target = _value_target(prev)
    if target is not None:
        ctx.attribute, ctx.attribute_qualifier = target
        ctx.fallback = ctx.kind
        ctx.kind = "value"
    return ctx


def fuzzy_score(query: str, *texts: str | None) -> int:
    """Higher is better; 0 means no match. Prefix beats word start beats substring."""
    q = query.lower()
    if not q:
        return 1
    best = 0
    for raw in texts:
        if not raw:
            continue
        t = raw.lower()
        if t == q:
            s = 1000
        elif t.startswith(q):
            s = 800 - min(len(t), 200)
        elif any(w.startswith(q) for w in re.split(r"[\s_\-.()]+", t) if w):
            s = 600 - min(len(t), 200)
        elif q in t:
            s = 400 - t.index(q)
        else:
            s = _subsequence(q, t)
        best = max(best, s)
    return best


def _subsequence(q: str, t: str) -> int:
    i = 0
    gaps = 0
    last = -1
    for ch in q:
        j = t.find(ch, i)
        if j < 0:
            return 0
        if last >= 0:
            gaps += j - last - 1
        last = j
        i = j + 1
    return max(1, 200 - gaps * 5 - len(t))
