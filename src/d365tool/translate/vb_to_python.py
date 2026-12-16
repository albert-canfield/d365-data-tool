"""Convert SSIS VB.NET script code to Python (the VB.NET keeps running as it is).

VB.NET is rewritten statement by statement into the equivalent C#, one C# line per VB line
so line numbers stay the same, and that goes through the C# converter: both languages give
the same kind of Python (`setup` / `process` / `create_rows` / `finish`, `row["X"]`,
`ctx.vars`, the same transform hints). What can't be rewritten or converted is kept as
`# TODO(VB): <original line>` and counted in the report.

Covered: Dim / Const / fields, Sub / Function, If / ElseIf / Else (block and one-line),
For ... To ... Step, For Each, While, Do ... Loop (While / Until), Select Case (values,
ranges, Is), Try / Catch / Finally, Using, Exit / Continue / Return / Throw, the string,
conversion and date functions SSIS scripts use (Left, Right, Mid, Len, InStr, Replace,
Trim, UCase, CInt, CStr, CDate, IsNothing, IsDBNull, IsNumeric, Format, DateAdd, ...),
`&` concatenation, line continuations, `Row.X` / `Row.X_IsNull`, `Me.Variables`,
`Dts.Variables(...)`, `ComponentMetaData.Fire...`. Not covered (TODO): With blocks, ReDim,
On Error / GoTo, Like, late binding, events and properties with bodies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from d365tool.translate import csharp_to_python as cs

TODO_MARK = "TODO(VB)"

# C# operator precedence (higher binds tighter).
TERNARY, COALESCE, OR, AND, BOR, XOR, BAND, EQ, REL, SHIFT, ADD, MUL, UNARY, PRIMARY = range(1, 15)

TOKEN = re.compile(
    r"""
    (?P<ws>[ \t]+)
  | (?P<str>"(?:[^"]|"")*"[cC]?)
  | (?P<date>\#[^#]+\#)
  | (?P<num>&[Hh][0-9A-Fa-f]+[A-Za-z]*|&[Oo][0-7]+|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?
        (?:UI|UL|US|ui|ul|us|[DdRrFfLlSsIi@])?(?![\w]))
  | (?P<id>\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*\$?)
  | (?P<op><>|<=|>=|<<=|>>=|<<|>>|&=|\+=|-=|\*=|/=|\\=|\^=|:=|[-+*/\\^&=<>(){},.:!?])
    """,
    re.X,
)

TYPES = {
    "string": ("string", "string"),
    "integer": ("int", "int"),
    "int32": ("int", "int"),
    "uinteger": ("uint", "int"),
    "long": ("long", "long"),
    "int64": ("long", "long"),
    "ulong": ("ulong", "long"),
    "short": ("short", "int"),
    "int16": ("short", "int"),
    "byte": ("byte", "int"),
    "sbyte": ("sbyte", "int"),
    "decimal": ("decimal", "decimal"),
    "double": ("double", "double"),
    "single": ("float", "double"),
    "boolean": ("bool", "bool"),
    "date": ("DateTime", "date"),
    "datetime": ("DateTime", "date"),
    "object": ("object", None),
    "char": ("char", "char"),
}
INTEGRAL = {"int", "long"}
CONVERT = {
    "cint": ("Convert.ToInt32", "int"),
    "clng": ("Convert.ToInt64", "long"),
    "cshort": ("Convert.ToInt16", "int"),
    "cbyte": ("Convert.ToByte", "int"),
    "cdbl": ("Convert.ToDouble", "double"),
    "csng": ("Convert.ToDouble", "double"),
    "cdec": ("Convert.ToDecimal", "decimal"),
    "cstr": ("Convert.ToString", "string"),
    "cbool": ("Convert.ToBoolean", "bool"),
    "cdate": ("Convert.ToDateTime", "date"),
}
TYPE_CONVERT = {
    "int": "cint",
    "long": "clng",
    "short": "cshort",
    "byte": "cbyte",
    "double": "cdbl",
    "float": "csng",
    "decimal": "cdec",
    "string": "cstr",
    "bool": "cbool",
    "DateTime": "cdate",
}
CONSTANTS = {
    "vbcrlf": '"\\r\\n"',
    "vbnewline": '"\\r\\n"',
    "vblf": '"\\n"',
    "vbcr": '"\\r"',
    "vbtab": '"\\t"',
    "vbnullstring": '""',
    "vbback": '"\\b"',
    "vbformfeed": '"\\f"',
    "vbverticaltab": '"\\v"',
    "vbnullchar": '"\\0"',
}
CONTROL_CHARS = {
    "crlf": '"\\r\\n"',
    "newline": '"\\r\\n"',
    "lf": '"\\n"',
    "cr": '"\\r"',
    "tab": '"\\t"',
    "quote": '"\\""',
    "nullchar": '"\\0"',
    "back": '"\\b"',
    "formfeed": '"\\f"',
    "verticaltab": '"\\v"',
}
VB_MODULES = {"microsoft.visualbasic", "strings", "conversion", "dateandtime", "interaction"}
BUILTINS = {
    "left", "right", "mid", "len", "trim", "ltrim", "rtrim", "ucase", "lcase", "instr",
    "instrrev", "replace", "split", "join", "strreverse", "space", "chr", "chrw", "asc", "ascw",
    "isnumeric", "val", "isnothing", "isdbnull", "isdate", "isarray", "now", "today", "year",
    "month", "day", "hour", "minute", "second", "weekday", "format", "formatnumber", "dateadd",
    "datediff", "dateserial", "msgbox", "iif", "cobj", "ubound", "lbound", "strcomp", "lset",
    "rset", "timeofday", "dateValue", "datevalue",
    *CONVERT,
}  # fmt: skip
NOARG_METHODS = {
    "trim", "trimstart", "trimend", "toupper", "tolower", "toupperinvariant",
    "tolowerinvariant", "tostring", "addrow", "close", "flush", "clear", "toarray", "tolist",
    "dispose", "readline", "readtoend", "peek", "tochararray", "distinct", "first",
    "firstordefault", "last", "lastordefault", "reverse", "getupperbound", "sum", "max", "min",
    "average", "any", "setendofrowset", "nextrow", "endofrowset", "preexecute", "postexecute",
    "createnewoutputrows", "tolocaltime", "touniversaltime", "toshortdatestring",
    "tolongdatestring", "toshorttimestring", "newguid", "getfilename",
}  # fmt: skip
# The usual spelling of .NET names, so case-insensitive VB code reads as C# expects.
CANON = {
    n.lower(): n
    for n in """
    Trim TrimStart TrimEnd ToUpper ToLower ToUpperInvariant ToLowerInvariant Substring Replace
    Contains StartsWith EndsWith IndexOf LastIndexOf Length Count Add AddRange Remove RemoveAt
    ContainsKey ContainsValue TryGetValue Keys Values Key Value Split ToString PadLeft PadRight
    Insert Equals Format Join IsNullOrEmpty IsNullOrWhiteSpace Empty Concat Compare ToCharArray
    Variables Connections ComponentMetaData FireInformation FireError FireWarning FireProgress
    Dts Events TaskResult Log AddRow SetEndOfRowset NextRow EndOfRowset PreExecute PostExecute
    CreateNewOutputRows ConnectionString AcquireConnection ReleaseConnection
    Now Today UtcNow Year Month Day Hour Minute Second Millisecond DayOfWeek DayOfYear Date
    AddDays AddMonths AddYears AddHours AddMinutes AddSeconds TotalDays TotalHours
    TotalMinutes TotalSeconds Days Hours Minutes Seconds Parse TryParse MinValue MaxValue
    Math Round Floor Ceiling Abs Max Min Pow Sqrt Truncate Sign
    Convert ToInt32 ToInt64 ToInt16 ToDecimal ToDouble ToBoolean ToDateTime ToByte ToSingle
    String DateTime TimeSpan Guid NewGuid File Directory Path Exists ReadAllText WriteAllText
    AppendAllText ReadAllLines WriteAllLines Delete Copy Move CreateDirectory GetFiles Combine
    GetFileName GetFileNameWithoutExtension GetExtension GetDirectoryName
    StreamWriter StreamReader Write WriteLine ReadLine ReadToEnd Close Flush Dispose Peek
    Encoding UTF8 ASCII Unicode Default Regex IsMatch Match Matches Success Groups
    Console MessageBox Show Environment NewLine List Dictionary HashSet KeyValuePair
    Where Select OrderBy OrderByDescending ThenBy GroupBy Any All Sum Average First
    FirstOrDefault Last LastOrDefault Distinct ToList ToArray Skip Take Message
    CultureInfo InvariantCulture CurrentCulture StringComparison OrdinalIgnoreCase Ordinal
    MidpointRounding AwayFromZero ToEven StringSplitOptions RemoveEmptyEntries DBNull
    Exception ArgumentException FormatException InvalidOperationException
    ScriptResults Success Failure DTSExecResult Row Item Chars
    """.split()
}
CS_ONLY_KEYWORDS = {
    "lock", "checked", "unchecked", "fixed", "base", "this", "out", "ref", "params", "internal",
    "implicit", "explicit", "extern", "unsafe", "volatile", "sizeof", "stackalloc", "foreach",
    "switch", "null", "void", "float", "uint", "ulong", "ushort", "sbyte", "int", "bool",
    "sealed", "abstract", "virtual", "override", "struct", "break", "var",
}  # fmt: skip
MODIFIERS = {
    "public": "public",
    "private": "private",
    "protected": "protected",
    "friend": "internal",
    "overrides": "override",
    "overridable": "virtual",
    "shared": "static",
    "readonly": "readonly",
    "const": "const",
    "partial": "partial",
    "notinheritable": "sealed",
    "mustinherit": "abstract",
    "overloads": "",
    "shadows": "",
    "notoverridable": "",
    "withevents": "",
    "dim": "",
    "static": "",
    "async": "",
    "iterator": "",
    "default": "",
    "widening": "",
    "narrowing": "",
}
OPENERS = ("if", "for", "while", "do", "select", "try", "using", "with", "synclock")
STATEMENT_WORDS = {
    "case", "else", "next", "loop", "do", "try", "finally", "return", "end", "wend", "exit",
    "continue", "stop", "throw", "then", "catch",
}  # fmt: skip


class VbFail(Exception):
    pass


@dataclass
class Tok:
    kind: str  # str, date, num, id, op, end
    text: str

    @property
    def low(self) -> str:
        return self.text.lower() if self.kind == "id" else self.text


END = Tok("end", "")


def tokenize(code: str) -> list[Tok]:
    out: list[Tok] = []
    pos = 0
    while pos < len(code):
        m = TOKEN.match(code, pos)
        if m is None:
            raise VbFail(f"can't read {code[pos : pos + 12]!r}")
        pos = m.end()
        kind = m.lastgroup or ""
        if kind == "ws":
            continue
        text = m.group(0)
        if kind == "id":
            text = text.strip("[]").rstrip("$")
        out.append(Tok(kind, text))
    return out


def split_comment(line: str) -> tuple[str, str | None]:
    """(code, comment) of one physical line; `'` and REM start a comment outside strings."""
    in_str = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_str = not in_str
        elif ch in "'‘’" and not in_str:
            return line[:i].rstrip(), line[i + 1 :].lstrip("'").strip()
    m = re.match(r"(\s*)REM(\s|$)(.*)", line, re.I)
    if m:
        return "", m.group(3).strip()
    return line.rstrip(), None


@dataclass
class Logical:
    first: int  # 0-based physical line
    last: int
    code: str
    comment: str | None


def logical_lines(lines: list[str]) -> list[Logical]:
    out: list[Logical] = []
    i = 0
    while i < len(lines):
        code, comment = split_comment(lines[i])
        first = i
        while code.strip() and i + 1 < len(lines):
            nxt, more = split_comment(lines[i + 1])
            stripped = code.rstrip()
            explicit = re.search(r"(^|\s)_$", stripped) is not None
            implicit = (
                re.search(r"[,({&+\-*/\\=<>]$|:=$", stripped) is not None
                and not stripped.lstrip().startswith("<")
                or re.search(r"\b(?:And|Or|AndAlso|OrElse|Xor|Is|IsNot|Like|Mod)$", stripped, re.I)
                is not None
                or nxt.lstrip().startswith((")", "}"))
            )
            if not (explicit or implicit) or not nxt.strip() and not explicit:
                break
            if explicit:
                stripped = stripped[:-1].rstrip()
            code = stripped + " " + nxt.strip()
            if more:
                comment = f"{comment} {more}" if comment else more
            i += 1
        out.append(Logical(first, i, code.strip(), comment))
        i += 1
    return out


def split_statements(code: str) -> list[str]:
    """Statements of one logical line (`:` separates them); a one-line If keeps the rest."""
    parts: list[str] = []
    depth = 0
    in_str = False
    start = 0
    i = 0
    while i < len(code):
        ch = code[i]
        if ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch in "({":
                depth += 1
            elif ch in ")}":
                depth -= 1
            elif ch == ":" and depth == 0 and code[i + 1 : i + 2] != "=":
                piece = code[start:i].strip()
                if re.match(r"(?i)if\b.*\bthen\s+\S", piece):
                    break
                parts.append(piece)
                start = i + 1
        i += 1
    parts.append(code[start:].strip())
    return [p for p in parts if p]


def cs_string(value: str) -> str:
    if "\\" in value or '"' in value:
        return '@"' + value.replace('"', '""') + '"'
    return '"' + value + '"'


def cs_char(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


@dataclass
class E:
    """A converted expression: C# text, precedence, VB-ish value type, pending call."""

    text: str
    prec: int = PRIMARY
    vt: str | None = None
    callee: tuple[Any, ...] | None = None
    literal: bool = False


def wrap(e: E, prec: int) -> str:
    return f"({e.text})" if e.prec < prec else e.text


@dataclass
class Block:
    kind: str
    line: int
    opener: str = ""
    clauses: list[tuple[int, str]] = field(default_factory=list)
    todo: bool = False
    data: dict[str, Any] = field(default_factory=dict)


class Rewriter:
    """VB.NET source -> C# source with the same line numbers."""

    def __init__(self, source: str, column_types: dict[str, str] | None):
        self.phys = source.splitlines()
        self.out = [""] * len(self.phys)
        self.canon: dict[str, str] = {}
        self.funcs: dict[str, tuple[str, str | None]] = {}  # low -> (name, return vt)
        self.fields: dict[str, str | None] = {}
        self.locals: dict[str, str | None] = {}
        self.col_types = {
            cs.ssis_ident(k).lower(): self._col_vt(v) for k, v in (column_types or {}).items()
        }
        self.row: str | None = None
        self.stack: list[Block] = []
        self.pending_open = False
        self.reasons: dict[str, str] = {}
        self.toks: list[Tok] = []
        self.pos = 0
        self.line = 0
        self.last_new = ""
        self.open_next = False
        self.saw_class = False

    @staticmethod
    def _col_vt(t: str) -> str | None:
        t = t.lower()
        for keys, vt in (
            (("int", "int32", "integer", "short", "byte", "i4", "i2"), "int"),
            (("long", "int64", "bigint", "i8"), "long"),
            (("decimal", "numeric", "money", "currency"), "decimal"),
            (("double", "float", "real", "single", "r8", "r4"), "double"),
            (("bool", "boolean"), "bool"),
            (("datetime", "date", "timestamp", "dbtimestamp"), "date"),
            (("string", "wstr", "str", "text"), "string"),
        ):
            if t in keys:
                return vt
        return None

    # driver

    def run(self) -> str:
        logical = logical_lines(self.phys)
        self._pass(logical)  # collects names declared anywhere (functions used before)
        self.out = [""] * len(self.phys)
        self.stack, self.locals, self.row = [], {}, None
        self.pending_open = False
        self.reasons = {}
        self._pass(logical)
        tail = []
        if self.pending_open:
            tail.append("{")
        tail += ["}" for b in self.stack if b.kind not in ("skip", "property?")]
        if not self.saw_class and self.out:
            # A snippet of members: wrap it on its first line so line numbers stay.
            self.out[0] = "class ScriptMain { " + self.out[0]
            tail.append("}")
        return "\n".join(self.out + tail) + "\n"

    def _pass(self, logical: list[Logical]) -> None:
        for lg in logical:
            line = lg.first
            self.line = line
            if not lg.code:
                if lg.comment is not None and not self._skipping():
                    self.put(line, "// " + lg.comment)
                continue
            m = re.match(r"^([A-Za-z_]\w*):(\s|$)", lg.code)
            if m and m.group(1).lower() not in STATEMENT_WORDS and not self._skipping():
                self.put(line, self.todo("a line label (GoTo)"))
                continue
            for stmt in split_statements(lg.code):
                if self._property_pending(stmt):
                    continue
                if self._skipping():
                    self.skip_line(stmt)
                    continue
                try:
                    text = self.statement(stmt)
                except VbFail as e:
                    text = self.todo(str(e))
                except (IndexError, ValueError, KeyError) as e:
                    text = self.todo(f"not read ({e})")
                self.put(line, text)
            if lg.comment is not None and not self._skipping():
                self.put(line, "// " + lg.comment)

    def _property_pending(self, stmt: str) -> bool:
        """After `Property X As T`: Get / Set make it a property with a body (a TODO),
        anything else an auto property. True when `stmt` was used up here."""
        if not self.stack or self.stack[-1].kind != "property?":
            return False
        b = self.stack.pop()
        head = b.data["head"]
        if re.match(r"(?i)^(?:(?:public|private|protected|friend)\s+)?(?:get|set)\b", stmt):
            body = f"{head} {{ get {{ return default({b.data['type']}); }} }}"
            self.out[b.line] = self.out[b.line].replace(head, body, 1)
            self.stack.append(Block("skip", b.line, data={"end": "property"}))
            return True
        self.out[b.line] = self.out[b.line].replace(head, head + " { get; set; }", 1)
        return False

    def put(self, line: int, text: str) -> None:
        if not text:
            return
        if self.pending_open and not text.startswith("//"):
            text = "{ " + text
            self.pending_open = False
        cur = self.out[line]
        self.out[line] = f"{cur} {text}" if cur else text
        if self.open_next:
            self.pending_open, self.open_next = True, False

    def todo(self, reason: str) -> str:
        """A statement (or, outside methods, a class member) the C# converter reports as
        a TODO with `reason`."""
        if not self.in_method():
            name = f"VbTodo{len(self.reasons) + 1}"
            self.reasons[name] = reason
            return f"class {name} {{ }}"
        return f"__vbTodo({cs_string(reason)});"

    def in_method(self) -> bool:
        return any(b.kind in ("sub", "function") for b in self.stack)

    def _skipping(self) -> bool:
        return bool(self.stack) and self.stack[-1].kind == "skip"

    def skip_line(self, code: str) -> None:
        if re.match(rf"(?i)^end\s+{self.stack[-1].data['end']}\b", code):
            self.stack.pop()

    # tokens

    def start(self, code: str) -> None:
        self.toks = tokenize(code)
        self.pos = 0

    def peek(self, k: int = 0) -> Tok:
        i = self.pos + k
        return self.toks[i] if i < len(self.toks) else END

    def next(self) -> Tok:
        t = self.peek()
        self.pos += 1
        return t

    def at(self, *words: str) -> bool:
        t = self.peek()
        return (t.kind == "id" and t.low in words) or (t.kind == "op" and t.text in words)

    def accept(self, *words: str) -> bool:
        if self.at(*words):
            self.pos += 1
            return True
        return False

    def expect(self, *words: str) -> Tok:
        if not self.at(*words):
            raise VbFail(f"expected {' or '.join(words)}")
        return self.next()

    def done(self) -> bool:
        return self.pos >= len(self.toks)

    def rest_text(self) -> str:
        return " ".join(t.text for t in self.toks[self.pos :])

    def ident(self) -> str:
        t = self.next()
        if t.kind != "id":
            raise VbFail(f"expected a name, got {t.text!r}")
        return t.text

    # names

    def name(self, raw: str, member: bool = False) -> str:
        low = raw.lower()
        if member:
            return CANON.get(low) or raw
        else:
            got = self.canon.get(low) or CANON.get(low) or raw
        if got.lower() in CS_ONLY_KEYWORDS:
            got += "_"
        return got

    def declare(self, raw: str, vt: str | None, *, field_: bool = False) -> str:
        low = raw.lower()
        self.canon.setdefault(low, raw)
        if field_:
            self.fields[low] = vt
        else:
            self.locals[low] = vt
        return self.name(raw)

    def var_type(self, low: str) -> tuple[bool, str | None]:
        if low in self.locals:
            return True, self.locals[low]
        if low in self.fields:
            return True, self.fields[low]
        return False, None

    # types

    def parse_type(self) -> tuple[str, str | None]:
        """(C# type, value type) of `Name[.Name][(Of ...)][()]` at the cursor."""
        parts = [self.ident()]
        while self.at(".") and self.peek(1).kind == "id":
            self.next()
            parts.append(self.ident())
        dotted = ".".join(parts)
        low = dotted.lower()
        for prefix in (
            "system.collections.generic.",
            "system.collections.",
            "system.io.",
            "system.text.regularexpressions.",
            "system.text.",
            "system.globalization.",
            "system.",
        ):
            if low.startswith(prefix):
                dotted = dotted[len(prefix) :]
                low = dotted.lower()
                break
        if low in TYPES:
            text, vt = TYPES[low]
        else:
            text, vt = self.name(dotted, member=True), None
            base = text.split(".")[-1].lower()
            vt = {"list": "list", "dictionary": "dict", "sorteddictionary": "dict"}.get(base)
            vt = vt or {"hashset": "set", "arraylist": "list", "hashtable": "dict"}.get(base)
            if base == "stringbuilder":
                vt = "builder"
        if self.at("(") and self.peek(1).kind == "id" and self.peek(1).low == "of":
            self.next()
            self.next()
            args = [self.parse_type()[0]]
            while self.accept(","):
                args.append(self.parse_type()[0])
            self.expect(")")
            text = f"{text}<{', '.join(args)}>"
        while self.at("(") and self.peek(1).text == ")":
            self.next()
            self.next()
            text += "[]"
            vt = "array"
        if self.accept("?"):
            text += "?"
        return text, vt

    # expressions

    def expr(self) -> E:
        return self.p_or()

    def binop(self, left: E, op: str, right: E, prec: int, vt: str | None) -> E:
        return E(f"{wrap(left, prec)} {op} {wrap(right, prec + 1)}", prec, vt)

    def p_or(self) -> E:
        e = self.p_and()
        while self.at("orelse", "or", "xor"):
            op = self.next().low
            r = self.p_and()
            if op == "xor":
                e = self.binop(e, "^", r, XOR, "bool")
            else:
                e = self.binop(e, "||", r, OR, "bool")
        return e

    def p_and(self) -> E:
        e = self.p_not()
        while self.at("andalso", "and"):
            self.next()
            e = self.binop(e, "&&", self.p_not(), AND, "bool")
        return e

    def p_not(self) -> E:
        if self.accept("not"):
            inner = self.p_not()
            return E(
                "!" + (inner.text if inner.prec >= PRIMARY else f"({inner.text})"), UNARY, "bool"
            )
        return self.p_cmp()

    def p_cmp(self) -> E:
        e = self.p_concat()
        while True:
            t = self.peek()
            if t.kind == "op" and t.text in ("=", "<>", "<", ">", "<=", ">="):
                self.next()
                r = self.p_concat()
                op = {"=": "==", "<>": "!="}.get(t.text, t.text)
                e = self.binop(e, op, r, EQ if op in ("==", "!=") else REL, "bool")
            elif self.at("is", "isnot"):
                neg = self.next().low == "isnot"
                r = self.p_concat()
                e = self.binop(e, "!=" if neg else "==", r, EQ, "bool")
            elif self.at("like"):
                raise VbFail("the Like operator")
            else:
                return e

    def p_concat(self) -> E:
        ops = [self.p_shift()]
        while self.at("&"):
            self.next()
            ops.append(self.p_shift())
        if len(ops) == 1:
            return ops[0]
        parts = [wrap(o, ADD + 1) for o in ops]
        if not (ops[0].literal and ops[0].vt == "string"):
            parts.insert(0, '""')
        return E(" + ".join(parts), ADD, "string")

    def p_shift(self) -> E:
        e = self.p_add()
        while self.at("<<", ">>"):
            op = self.next().text
            e = self.binop(e, op, self.p_add(), SHIFT, e.vt)
        return e

    def p_add(self) -> E:
        e = self.p_mod()
        while self.at("+", "-"):
            op = self.next().text
            r = self.p_mod()
            if op == "+" and "string" in (e.vt, r.vt):
                e = self.binop(e, "+", r, ADD, "string")
            else:
                e = self.binop(e, op, r, ADD, self.num_vt(e, r))
        return e

    @staticmethod
    def num_vt(a: E, b: E) -> str | None:
        if a.vt == "date" or b.vt == "date":
            return "date" if a.vt != b.vt else None
        for t in ("decimal", "double", "long", "int"):
            if t in (a.vt, b.vt):
                return t
        return None

    def p_mod(self) -> E:
        e = self.p_idiv()
        while self.at("mod"):
            self.next()
            r = self.p_idiv()
            e = self.binop(e, "%", r, MUL, self.num_vt(e, r))
        return e

    def p_idiv(self) -> E:
        e = self.p_mul()
        while self.at("\\"):
            self.next()
            r = self.p_mul()
            if e.vt in INTEGRAL and r.vt in INTEGRAL:
                e = self.binop(e, "/", r, MUL, "long" if "long" in (e.vt, r.vt) else "int")
            else:
                e = E(f"(long)({wrap(e, MUL)} / {wrap(r, MUL + 1)})", UNARY, "long")
        return e

    def p_mul(self) -> E:
        e = self.p_unary()
        while self.at("*", "/"):
            op = self.next().text
            r = self.p_unary()
            if op == "/":
                if e.vt in INTEGRAL and r.vt in INTEGRAL:
                    e = E(f"(double){wrap(e, UNARY)} / {wrap(r, MUL + 1)}", MUL, "double")
                else:
                    vt = self.num_vt(e, r)
                    e = self.binop(e, "/", r, MUL, "double" if vt in INTEGRAL else vt)
            else:
                e = self.binop(e, "*", r, MUL, self.num_vt(e, r))
        return e

    def p_unary(self) -> E:
        if self.at("-", "+"):
            op = self.next().text
            inner = self.p_unary()
            return E(op + wrap(inner, UNARY), UNARY, inner.vt)
        return self.p_pow()

    def p_pow(self) -> E:
        e = self.postfix()
        while self.at("^"):
            self.next()
            r = self.p_unary()
            e = E(f"Math.Pow({e.text}, {r.text})", PRIMARY, "double")
        return e

    def args(self) -> list[E]:
        """Arguments up to the closing parenthesis (the opening one is consumed)."""
        out: list[E] = []
        if self.accept(")"):
            return out
        if self.at("of"):
            raise VbFail("a generic method call")
        while True:
            if self.peek().kind == "id" and self.peek(1).text == ":=":
                raise VbFail("named arguments")
            if self.at(",", ")"):
                raise VbFail("omitted arguments")
            out.append(self.finalize(self.expr()))
            if self.accept(")"):
                return out
            self.expect(",")

    def postfix(self) -> E:
        e = self.primary()
        while True:
            if self.at("."):
                self.next()
                e = self.member(self.finalize(e), self.ident())
            elif self.at("("):
                self.next()
                e = self.apply(e, self.args())
            elif self.at("!"):
                raise VbFail("the ! dictionary lookup")
            else:
                return e

    def finalize(self, e: E) -> E:
        """An expression used as a value: a method or function named without
        parentheses is called."""
        if e.callee is None:
            return e
        kind = e.callee[0]
        if kind == "func":
            return E(
                f"{e.callee[1]}()", PRIMARY, self.funcs.get(e.callee[1].lower(), ("", None))[1]
            )
        if kind == "builtin":
            return self.builtin(e.callee[1], [])
        if kind == "member" and e.callee[2].lower() in NOARG_METHODS:
            return E(e.text + "()", PRIMARY, self.method_vt(e.callee[2], e.callee[1]))
        return E(e.text, e.prec, e.vt, None, e.literal)

    def primary(self) -> E:
        t = self.next()
        if t.kind == "str":
            if t.text[-1] in "cC" and t.text[-2] == '"':
                return E(cs_char(t.text[1:-2].replace('""', '"')), PRIMARY, "char", literal=True)
            return E(cs_string(t.text[1:-1].replace('""', '"')), PRIMARY, "string", literal=True)
        if t.kind == "num":
            return self.number(t.text)
        if t.kind == "date":
            return self.date_literal(t.text[1:-1])
        if t.kind == "op":
            if t.text == "(":
                inner = self.finalize(self.expr())
                self.expect(")")
                return E(f"({inner.text})", PRIMARY, inner.vt, literal=inner.literal)
            if t.text == "{":
                items = self.brace_items()
                return E("new[] {" + ", ".join(i.text for i in items) + "}", PRIMARY, "array")
            if t.text == ".":
                raise VbFail("a member of a With block")
            raise VbFail(f"unexpected {t.text!r}")
        if t.kind != "id":
            raise VbFail("expression")
        low = t.low
        if low == "nothing":
            return E("null", PRIMARY, "nothing")
        if low in ("true", "false"):
            return E(low, PRIMARY, "bool")
        if low in ("me", "myclass"):
            if self.accept("."):
                return self.ident_expr(self.ident())
            return E("this", PRIMARY)
        if low == "mybase":
            return E("base", PRIMARY)
        if low == "new":
            return self.new_expr()
        if low == "if" and self.at("("):
            self.next()
            a = self.args()
            if len(a) == 3:
                return E(
                    f"{wrap(a[0], COALESCE)} ? {wrap(a[1], COALESCE)} : {wrap(a[2], TERNARY)}",
                    TERNARY,
                    a[1].vt or a[2].vt,
                )
            if len(a) == 2:
                return E(f"{wrap(a[0], OR)} ?? {wrap(a[1], COALESCE)}", COALESCE, a[0].vt)
            raise VbFail("If()")
        if low in ("ctype", "directcast", "trycast") and self.at("("):
            return self.cast(low)
        if low in ("gettype", "typeof", "addressof", "nameof"):
            raise VbFail(f"{t.text}")
        if low in ("function", "sub") and self.at("("):
            return self.lambda_(low)
        if low in ("from", "aggregate") and self.peek().kind == "id":
            raise VbFail("a LINQ query expression")
        return self.ident_expr(t.text)

    def brace_items(self) -> list[E]:
        items: list[E] = []
        if self.accept("}"):
            return items
        while True:
            if self.at("{"):
                self.next()
                inner = self.brace_items()
                items.append(E("{ " + ", ".join(i.text for i in inner) + " }", PRIMARY))
            else:
                items.append(self.finalize(self.expr()))
            if self.accept("}"):
                return items
            self.expect(",")

    def number(self, text: str) -> E:
        if text[0] == "&":
            digits = re.sub(r"[^0-9A-Fa-f]+$", "", text[2:])
            if text[1] in "Hh":
                return E("0x" + digits, PRIMARY, "int")
            return E(str(int(digits, 8)), PRIMARY, "int")
        m = re.fullmatch(r"(.*?)(UI|UL|US|[DdRrFfLlSsIi@])?", text)
        assert m is not None
        body, suffix = m.group(1), (m.group(2) or "").upper()
        real = "." in body or "e" in body.lower()
        if suffix in ("D", "@"):
            return E(body + "m", PRIMARY, "decimal")
        if suffix == "R":
            return E(body + ("d" if real else ".0"), PRIMARY, "double")
        if suffix == "F":
            return E(body + "f", PRIMARY, "double")
        if suffix == "L":
            return E(body + "L", PRIMARY, "long")
        if real:
            return E(body, PRIMARY, "double")
        return E(body, PRIMARY, "long" if int(body) > 2**31 - 1 else "int")

    def date_literal(self, text: str) -> E:
        text = text.strip()
        for fmt in (
            "%m/%d/%Y %I:%M:%S %p",
            "%m/%d/%Y %H:%M:%S",
            "%m/%d/%Y %I:%M %p",
            "%m/%d/%Y %H:%M",
            "%m/%d/%Y",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
        ):
            try:
                d = datetime.strptime(text, fmt)
            except ValueError:
                continue
            parts = [d.year, d.month, d.day]
            if d.hour or d.minute or d.second:
                parts += [d.hour, d.minute, d.second]
            return E(f"new DateTime({', '.join(map(str, parts))})", PRIMARY, "date")
        raise VbFail(f"date literal #{text}#")

    def new_expr(self) -> E:
        ctext, vt = self.parse_type()
        self.last_new = ctext
        is_array = ctext.endswith("[]")
        args: list[E] = []
        if self.at("(") and not is_array:
            self.next()
            args = self.args()
            if self.at("{"):
                is_array = True
                ctext += "[]"
                vt = "array"
                self.last_new = ctext
        if self.at("{"):
            self.next()
            items = self.brace_items()
            if not is_array:
                raise VbFail("an initializer")
            return E(f"new {ctext} {{{', '.join(i.text for i in items)}}}", PRIMARY, vt)
        if self.accept("from"):
            self.expect("{")
            items = self.brace_items()
            body = ", ".join(i.text for i in items)
            return E(f"new {ctext} {{ {body} }}", PRIMARY, vt)
        if self.accept("with"):
            raise VbFail("an object initializer (With {...})")
        if ctext.lower() in ("stringbuilder", "system.text.stringbuilder"):
            vt = "builder"
        return E(f"new {ctext}({', '.join(a.text for a in args)})", PRIMARY, vt)

    def cast(self, how: str) -> E:
        self.expect("(")
        value = self.finalize(self.expr())
        self.expect(",")
        ctext, vt = self.parse_type()
        self.expect(")")
        if how == "trycast":
            raise VbFail("TryCast")
        conv = TYPE_CONVERT.get(ctext)
        if how == "ctype" and conv:
            fn, cvt = CONVERT[conv]
            return E(f"{fn}({value.text})", PRIMARY, cvt)
        return E(
            f"(({ctext}){wrap(value, UNARY)})",
            PRIMARY,
            vt or TYPES.get(ctext.lower(), ("", None))[1],
        )

    def lambda_(self, kind: str) -> E:
        if kind == "sub":
            raise VbFail("a Sub lambda")
        self.expect("(")
        params = []
        if not self.accept(")"):
            while True:
                self.accept("byval")
                p = self.ident()
                if self.accept("as"):
                    self.parse_type()
                params.append(p)
                if self.accept(")"):
                    break
                self.expect(",")
        saved = dict(self.locals)
        for p in params:
            self.locals[p.lower()] = None
            self.canon.setdefault(p.lower(), p)
        body = self.finalize(self.expr())
        self.locals = saved
        head = params[0] if len(params) == 1 else "(" + ", ".join(params) + ")"
        return E(f"{head} => {body.text}", TERNARY)

    def ident_expr(self, raw: str) -> E:
        low = raw.lower()
        known, vt = self.var_type(low)
        if known:
            if vt == "row":
                return E(self.name(raw), PRIMARY, "row")
            return E(self.name(raw), PRIMARY, vt)
        if low in self.funcs:
            return E(self.funcs[low][0], PRIMARY, self.funcs[low][1], ("func", self.funcs[low][0]))
        if low in CONSTANTS:
            return E(CONSTANTS[low], PRIMARY, "string", literal=True)
        if low in BUILTINS:
            return E(raw, PRIMARY, None, ("builtin", low))
        if low in TYPES and self.at("."):
            return E(TYPES[low][0], PRIMARY)
        if low in ("variables", "readonlyvariables", "readwritevariables", "connections"):
            return E(
                "Variables" if low != "connections" else "Connections",
                PRIMARY,
                None,
                ("vars", low),
            )
        if low == "controlchars" and self.at("."):
            self.next()
            name = self.ident().lower()
            if name not in CONTROL_CHARS:
                raise VbFail(f"ControlChars.{name}")
            return E(CONTROL_CHARS[name], PRIMARY, "string", literal=True)
        vb_module = (
            low in VB_MODULES
            and self.at(".")
            or (low == "microsoft" and self.at(".") and self.peek(1).low == "visualbasic")
        )
        if vb_module:
            if low == "microsoft":
                self.next()
                self.next()
            if self.accept("."):
                inner = self.ident()
                while inner.lower() in VB_MODULES and self.accept("."):
                    inner = self.ident()
                return self.ident_expr(inner)
        return E(self.name(raw), PRIMARY, None, ("unknown", self.name(raw)))

    def member(self, obj: E, raw: str) -> E:
        low = raw.lower()
        if low.endswith("_isnull") and len(low) > 7:
            name = self.name(raw[:-7], member=True) + "_IsNull"
        else:
            name = self.name(raw, member=True)
        if obj.text == "Dts" and low in ("variables", "connections"):
            return E(f"Dts.{name}", PRIMARY, None, ("vars", "dts" + low))
        vt: str | None = None
        if obj.vt == "row":
            vt = "bool" if name.endswith("_IsNull") else self.col_types.get(low)
        elif low in ("length", "count"):
            vt = "int"
        elif low in ("year", "month", "day", "hour", "minute", "second", "millisecond", "days"):
            vt = "int"
        elif low in ("now", "today", "utcnow", "date", "minvalue", "maxvalue") and obj.text in (
            "DateTime",
            "Date",
        ):
            vt = "date"
        elif low == "message":
            vt = "string"
        elif low in ("empty", "newline") and obj.text in ("string", "String", "Environment"):
            vt = "string"
        if obj.text == "Date":
            obj = E("DateTime", PRIMARY)
        return E(f"{wrap(obj, PRIMARY)}.{name}", PRIMARY, vt, ("member", obj, name))

    def method_vt(self, name: str, obj: E) -> str | None:
        low = name.lower()
        if low in (
            "trim", "trimstart", "trimend", "toupper", "tolower", "substring", "replace",
            "tostring", "padleft", "padright", "insert", "remove", "toupperinvariant",
            "tolowerinvariant", "format", "join", "concat", "getfilename", "combine",
            "getextension", "readtoend", "readline", "readalltext",
        ):  # fmt: skip
            return "string" if not (low == "remove" and obj.vt in ("list", "dict")) else None
        if low in ("contains", "startswith", "endswith", "containskey", "isnullorempty", "exists"):
            return "bool"
        if low in ("indexof", "lastindexof", "compare", "toint32"):
            return "int"
        if low in ("split",):
            return "array"
        if low.startswith("add") and obj.vt == "date":
            return "date"
        if low in ("parse",):
            return {"int": "int", "long": "long", "decimal": "decimal", "double": "double"}.get(
                obj.text, "date" if obj.text == "DateTime" else None
            )
        return None

    def apply(self, e: E, args: list[E]) -> E:
        a = ", ".join(x.text for x in args)
        if e.callee is None:
            if len(args) != 1:
                raise VbFail("an index with more than one position")
            vt = "char" if e.vt == "string" else None
            return E(f"{wrap(e, PRIMARY)}[{a}]", PRIMARY, vt)
        kind = e.callee[0]
        if kind == "builtin":
            return self.builtin(e.callee[1], args)
        if kind == "func":
            name = e.callee[1]
            return E(f"{name}({a})", PRIMARY, self.funcs.get(name.lower(), ("", None))[1])
        if kind == "vars":
            if len(args) != 1:
                raise VbFail("Variables(...)")
            what = "Connections" if e.callee[1].endswith("connections") else "Variables"
            return E(f"Dts.{what}[{a}]", PRIMARY)
        if kind == "unknown":
            return E(f"{e.callee[1]}({a})", PRIMARY)
        obj, name = e.callee[1], e.callee[2]
        low = name.lower()
        if low in ("item", "chars"):
            return E(f"{wrap(obj, PRIMARY)}[{a}]", PRIMARY, "char" if low == "chars" else None)
        if low in ("tryparse", "trygetvalue", "tryparseexact") and args:
            a = ", ".join([x.text for x in args[:-1]] + ["out " + args[-1].text])
        return E(f"{wrap(obj, PRIMARY)}.{name}({a})", PRIMARY, self.method_vt(name, obj))

    def builtin(self, name: str, args: list[E]) -> E:
        def need(n: int, most: int | None = None) -> None:
            if len(args) < n or len(args) > (most if most is not None else n):
                raise VbFail(f"{name}() with {len(args)} argument(s)")

        def obj(i: int = 0) -> str:
            return wrap(args[i], PRIMARY)

        def minus1(x: E) -> str:
            if re.fullmatch(r"\d+", x.text):
                return str(int(x.text) - 1)
            return f"{wrap(x, ADD)} - 1"

        if name in CONVERT:
            need(1)
            fn, vt = CONVERT[name]
            return E(f"{fn}({args[0].text})", PRIMARY, vt)
        if name == "cobj":
            need(1)
            return args[0]
        if name == "left":
            need(2)
            return E(f"{obj()}.Substring(0, {args[1].text})", PRIMARY, "string")
        if name == "right":
            need(2)
            return E(
                f"{obj()}.Substring({obj()}.Length - {wrap(args[1], ADD + 1)})", PRIMARY, "string"
            )
        if name == "mid":
            need(2, 3)
            if len(args) == 2:
                return E(f"{obj()}.Substring({minus1(args[1])})", PRIMARY, "string")
            return E(f"{obj()}.Substring({minus1(args[1])}, {args[2].text})", PRIMARY, "string")
        if name == "len":
            need(1)
            return E(f"{obj()}.Length", PRIMARY, "int")
        simple = {
            "trim": "Trim",
            "ltrim": "TrimStart",
            "rtrim": "TrimEnd",
            "ucase": "ToUpper",
            "lcase": "ToLower",
        }
        if name in simple:
            need(1)
            return E(f"{obj()}.{simple[name]}()", PRIMARY, "string")
        if name == "instr":
            need(2, 3)
            if len(args) == 2:
                return E(f"({obj()}.IndexOf({args[1].text}) + 1)", PRIMARY, "int")
            return E(f"VbRt.Instr({', '.join(x.text for x in args)})", PRIMARY, "int")
        if name == "instrrev":
            need(2)
            return E(f"({obj()}.LastIndexOf({args[1].text}) + 1)", PRIMARY, "int")
        if name == "replace":
            need(3)
            return E(f"{obj()}.Replace({args[1].text}, {args[2].text})", PRIMARY, "string")
        if name == "split":
            need(1, 2)
            sep = args[1].text if len(args) == 2 else '" "'
            if re.fullmatch(r'"."', sep):
                sep = "'" + sep[1] + "'"
            return E(f"{obj()}.Split({sep})", PRIMARY, "array")
        if name == "join":
            need(1, 2)
            sep = args[1].text if len(args) == 2 else '" "'
            return E(f"string.Join({sep}, {args[0].text})", PRIMARY, "string")
        if name in ("isnothing", "isdbnull"):
            need(1)
            return E(f"({wrap(args[0], EQ)} == null)", PRIMARY, "bool")
        if name in ("isnumeric", "val", "chr", "chrw", "asc", "ascw", "space", "strreverse"):
            need(1)
            vt = {"isnumeric": "bool", "val": "double", "asc": "int", "ascw": "int"}.get(
                name, "string"
            )
            return E(f"VbRt.{name.rstrip('w').title()}({args[0].text})", PRIMARY, vt)
        if name in ("now", "today"):
            need(0)
            return E(f"DateTime.{'Now' if name == 'now' else 'Today'}", PRIMARY, "date")
        if name in ("year", "month", "day", "hour", "minute", "second"):
            need(1)
            return E(f"{obj()}.{name.title()}", PRIMARY, "int")
        if name == "format":
            need(1, 2)
            if len(args) == 1:
                return E(f"{obj()}.ToString()", PRIMARY, "string")
            return E(f"{obj()}.ToString({args[1].text})", PRIMARY, "string")
        if name == "formatnumber":
            need(1, 2)
            digits = args[1].text if len(args) == 2 else "2"
            if not digits.isdigit():
                raise VbFail("FormatNumber with a computed number of digits")
            return E(f'{obj()}.ToString("N{digits}")', PRIMARY, "string")
        if name == "iif":
            need(3)
            return E(
                f"{wrap(args[0], COALESCE)} ? {wrap(args[1], COALESCE)} : {wrap(args[2], TERNARY)}",
                TERNARY,
                args[1].vt or args[2].vt,
            )
        if name == "msgbox":
            need(1, 3)
            return E(f"MessageBox.Show({args[0].text})", PRIMARY)
        if name == "dateadd":
            need(3)
            unit = args[0].text.strip('@"').lower()
            method = {
                "d": "AddDays", "y": "AddDays", "h": "AddHours", "n": "AddMinutes",
                "s": "AddSeconds", "m": "AddMonths", "yyyy": "AddYears", "ww": "AddDays",
                "q": "AddMonths",
            }.get(unit)  # fmt: skip
            if method is None or not args[0].literal:
                raise VbFail("DateAdd with this interval")
            n = args[1].text
            if unit == "ww":
                n = f"7 * {wrap(args[1], MUL + 1)}"
            elif unit == "q":
                n = f"3 * {wrap(args[1], MUL + 1)}"
            elif method == "AddYears":
                method, n = "AddMonths", f"12 * {wrap(args[1], MUL + 1)}"
            return E(f"{obj(2)}.{method}({n})", PRIMARY, "date")
        if name == "datediff":
            need(3)
            unit = args[0].text.strip('@"').lower()
            a, b = obj(1), obj(2)
            if unit in ("d", "y"):
                return E(f"({b}.Date - {a}.Date).Days", PRIMARY, "int")
            total = {"h": "TotalHours", "n": "TotalMinutes", "s": "TotalSeconds"}.get(unit)
            if total is None or not args[0].literal:
                raise VbFail("DateDiff with this interval")
            return E(f"(long)({b} - {a}).{total}", UNARY, "long")
        if name == "dateserial":
            need(3)
            return E(f"new DateTime({', '.join(x.text for x in args)})", PRIMARY, "date")
        raise VbFail(f"{name}()")

    def value(self) -> E:
        return self.finalize(self.expr())

    # statements

    def statement(self, code: str) -> str:
        code = re.sub(r"^(<[^<>]*(?:<[^<>]*>[^<>]*)*>\s*)+", "", code).strip()
        if not code or code.startswith("#"):
            return ""
        line = self.line
        self.start(code)
        t = self.peek()
        low = t.low if t.kind == "id" else t.text
        nxt = self.peek(1).low if self.peek(1).kind == "id" else ""
        if low == "end" and nxt:
            return self.end_block(nxt, line)
        if low == "end":
            raise VbFail("End (ends the program)")
        if low in ("option", "imports"):
            return ""
        if low in ("inherits", "implements"):
            if low == "inherits" and self.pending_open:
                self.next()
                base, _ = self.parse_type()
                self.pending_open = False
                return f": {base} {{"
            return ""
        if low == "elseif" or low == "else" and nxt == "if":
            return self.elseif(line)
        if low == "else":
            return self.else_(line)
        if low == "case":
            return self.case(line)
        if low in ("catch", "finally"):
            return self.catch(line)
        if low == "next":
            return self.next_(line)
        if low == "loop":
            return self.loop(line)
        if low == "wend":
            return self.close("while")
        if low == "namespace":
            self.stack.append(Block("namespace", line))
            return f"namespace {self.rest_text().replace(' ', '')} {{"
        if self.stack and self.stack[-1].kind == "enum":
            return self.enum_member()
        decl = self.declaration_head()
        if decl is not None:
            return decl
        if not self.in_method():
            raise VbFail("a statement outside a Sub or Function")
        return self.body_statement(low, code, line)

    def declaration_head(self) -> str | None:
        """Class, Sub / Function, Property, Enum and field / local declarations."""
        save = self.pos
        mods: list[str] = []
        while self.peek().kind == "id" and self.peek().low in MODIFIERS:
            mods.append(self.next().low)
        t = self.peek()
        word = t.low if t.kind == "id" else ""
        if word in ("class", "module"):
            self.next()
            name = self.ident()
            self.declare(name, None, field_=True)
            self.saw_class = True
            self.stack.append(Block("class", self.line))
            self.open_next = True
            cmods = [MODIFIERS[m] for m in mods if MODIFIERS.get(m) and m != "partial"]
            cmods += ["partial"] if "partial" in mods else []
            return " ".join([*cmods, "class", self.name(name)])
        if word in ("sub", "function"):
            try:
                return self.method_head(mods, word)
            except VbFail as e:
                self.stack.append(Block("skip", self.line, data={"end": word}))
                return self.todo(str(e))
        if word == "property":
            return self.property_head(mods)
        if word == "enum":
            self.next()
            name = self.ident()
            self.stack.append(Block("enum", self.line))
            return f"enum {self.name(name)} {{"
        if word in ("event", "delegate", "declare", "custom", "operator"):
            return self.todo(f"{t.text} declaration")
        if word in ("structure", "interface"):
            self.stack.append(Block("skip", self.line, data={"end": word}))
            return self.todo(f"a {t.text}")
        if mods and t.kind == "id":
            if "static" in mods and self.in_method():
                raise VbFail("Static local variables")
            return self.dim(mods)
        self.pos = save
        return None

    def method_head(self, mods: list[str], word: str) -> str:
        self.next()
        name = self.ident()
        self.locals = {}
        self.row = None
        plist: list[tuple[str, str, str | None]] = []
        if self.accept("("):
            if not self.accept(")"):
                while True:
                    byref = False
                    while self.at("byval", "byref", "optional", "paramarray"):
                        w = self.next().low
                        if w == "byref":
                            byref = True
                        elif w in ("optional", "paramarray"):
                            raise VbFail("Optional / ParamArray parameters")
                    pname = self.ident()
                    ptype, pvt = "object", None
                    if self.at("(") and self.peek(1).text == ")":
                        self.next()
                        self.next()
                        ptype, pvt = "object[]", "array"
                    if self.accept("as"):
                        ptype, pvt2 = self.parse_type()
                        pvt = pvt2 if pvt is None else pvt
                    plist.append((pname, ("ref " if byref else "") + ptype, pvt))
                    if self.accept(")"):
                        break
                    self.expect(",")
        ret, rvt = "void", None
        if word == "function":
            ret = "object"
            if self.accept("as"):
                ret, rvt = self.parse_type()
        if not self.done() and not self.at("handles", "implements"):
            raise VbFail(f"unexpected {self.peek().text!r}")
        if "mustoverride" in mods:
            raise VbFail("MustOverride")
        self.funcs.setdefault(name.lower(), (name, rvt))
        self.canon.setdefault(name.lower(), name)
        is_row = name.lower().endswith("_processinputrow") and plist
        params = []
        for i, (pname, ptype, pvt) in enumerate(plist):
            if is_row and i == 0:
                self.row = self.declare(pname, "row")
            else:
                self.declare(pname, pvt)
            params.append(f"{ptype} {self.name(pname)}")
        cmods = " ".join(MODIFIERS[m] for m in mods if MODIFIERS.get(m))
        self.stack.append(Block("sub" if word == "sub" else "function", self.line))
        head = f"{cmods} {ret} {self.funcs[name.lower()][0]}({', '.join(params)})".strip()
        return head + " {"

    def property_head(self, mods: list[str]) -> str:
        self.next()
        name = self.ident()
        if self.accept("(") and not self.accept(")"):
            raise VbFail("a property with parameters")
        ptype, pvt = "object", None
        if self.accept("as"):
            ptype, pvt = self.parse_type()
        self.declare(name, pvt, field_=True)
        cmods = " ".join(MODIFIERS[m] for m in mods if MODIFIERS.get(m) and m != "readonly")
        head = f"{cmods or 'public'} {ptype} {self.name(name)}"
        if self.accept("="):
            return f"{head} {{ get; set; }} = {self.value().text};"
        if not self.done():
            raise VbFail(f"unexpected {self.peek().text!r}")
        if "readonly" in mods or "writeonly" in mods:
            self.stack.append(Block("skip", self.line, data={"end": "property"}))
            return f"{head} {{ get {{ return default({ptype}); }} }}"
        self.stack.append(Block("property?", self.line, data={"head": head, "type": ptype}))
        return head

    def dim(self, mods: list[str]) -> str:
        """Field or local declarations: `a, b As T = x, c As New T(...)`."""
        field_ = not self.in_method()
        out: list[str] = []
        group: list[tuple[str, str | None]] = []  # names waiting for a type
        while True:
            name = self.ident()
            size: E | None = None
            array = False
            if self.accept("("):
                array = True
                if not self.accept(")"):
                    size = self.value()
                    if self.at(","):
                        raise VbFail("multi-dimensional arrays")
                    self.expect(")")
            self.accept("?")
            ctext, vt, init = None, None, None
            if self.accept("as"):
                if self.accept("new"):
                    e = self.new_expr()
                    ctext, vt, init = self.last_new, e.vt, e
                else:
                    ctext, vt = self.parse_type()
            if array and ctext is not None:
                ctext += "[]"
                vt = "array"
            if self.accept("="):
                init = self.value()
                if ctext is None:
                    vt = init.vt
                if init.text.startswith("new[] ") and ctext:
                    init = E(f"new {ctext} {init.text[6:]}", PRIMARY, "array")
            if size is not None:
                el = ctext[:-2] if ctext else "object"
                n = str(int(size.text) + 1) if size.text.isdigit() else f"{wrap(size, ADD)} + 1"
                init = E(f"new {el}[{n}]", PRIMARY, "array")
                ctext = ctext or "object[]"
            if ctext is None and init is None:
                group.append((name, None))
            else:
                for gname, _ in group:
                    out.append(self.one_decl(gname, ctext or "object", vt, None, field_, mods))
                group = []
                out.append(
                    self.one_decl(
                        name, ctext or ("var" if not field_ else "object"), vt, init, field_, mods
                    )
                )
            if not self.accept(","):
                break
        for gname, _ in group:
            out.append(self.one_decl(gname, "object", None, None, field_, mods))
        if not self.done():
            raise VbFail(f"unexpected {self.peek().text!r}")
        return " ".join(out)

    def one_decl(
        self,
        name: str,
        ctext: str,
        vt: str | None,
        init: E | None,
        field_: bool,
        mods: list[str],
    ) -> str:
        if field_ and ctext == "var":
            ctext = "object"
        cname = self.declare(name, vt, field_=field_)
        value = f" = {init.text}" if init is not None else ""
        if not field_:
            if "const" in mods:
                return f"const {ctext} {cname}{value};"
            return f"{ctext} {cname}{value};"
        cmods = [MODIFIERS[m] for m in mods if MODIFIERS.get(m)]
        if not any(m in ("public", "private", "protected", "internal") for m in cmods):
            cmods.insert(0, "private")
        return f"{' '.join(cmods)} {ctext} {cname}{value};"

    def enum_member(self) -> str:
        name = self.ident()
        if self.accept("="):
            return f"{self.name(name)} = {self.value().text},"
        return f"{self.name(name)},"

    # blocks

    def end_block(self, what: str, line: int) -> str:
        kinds = {
            "if": "if", "sub": "sub", "function": "function", "class": "class",
            "module": "class", "namespace": "namespace", "while": "while", "select": "select",
            "try": "try", "using": "using", "with": "with", "synclock": "synclock",
            "enum": "enum", "property": "property?",
        }  # fmt: skip
        kind = kinds.get(what)
        if kind is None:
            raise VbFail(f"End {what}")
        if kind == "property?" and self.stack and self.stack[-1].kind == "property?":
            self.stack.pop()
            return ""
        if kind == "class" and self.pending_open:
            self.pending_open = False
            self.stack.pop()
            return "{ }"
        if kind == "select":
            b = self.stack[-1] if self.stack else None
            if b is None or b.kind != "select":
                raise VbFail("End Select without Select")
            self.stack.pop()
            return "}" if b.data.get("cases") or b.todo else ""
        return self.close(kind)

    def close(self, kind: str) -> str:
        if not self.stack or self.stack[-1].kind != kind:
            raise VbFail(f"the end of a {kind.title()} block without its start")
        b = self.stack.pop()
        if kind in ("sub", "function"):
            self.locals = {}
        if b.kind == "do" and not b.data.get("cond"):
            return "} while (true);"
        return "}"

    def open_block(self, kind: str, line: int, text: str, **data: Any) -> str:
        self.stack.append(Block(kind, line, opener=text, data=data))
        return text

    def open_todo(self, kind: str, line: int, reason: str, **data: Any) -> str:
        text = f"checked {{ __vbTodo({cs_string(reason)});"
        b = Block(kind, line, opener=text, todo=True, data=data)
        self.stack.append(b)
        return text

    def fail_block(self, b: Block, reason: str) -> None:
        """Turn an open block into a TODO (also what it already wrote)."""
        if b.todo:
            return
        text = f"checked {{ __vbTodo({cs_string(reason)});"
        self.out[b.line] = self.out[b.line].replace(b.opener, text, 1)
        for ln, clause in b.clauses:
            self.out[ln] = self.out[ln].replace(clause, "", 1)
        b.todo = True
        b.opener = text

    def clause(self, b: Block, line: int, text: str) -> str:
        b.clauses.append((line, text))
        return text

    def top(self, *kinds: str) -> Block:
        if not self.stack or self.stack[-1].kind not in kinds:
            raise VbFail(f"no {'/'.join(k.title() for k in kinds)} block open here")
        return self.stack[-1]

    def cond_until(self, word: str) -> E:
        """An expression up to the keyword `word` (consumed)."""
        depth = 0
        end = None
        for i in range(self.pos, len(self.toks)):
            tk = self.toks[i]
            if tk.kind == "op" and tk.text in "({":
                depth += 1
            elif tk.kind == "op" and tk.text in ")}":
                depth -= 1
            elif depth == 0 and tk.kind == "id" and tk.low == word:
                end = i
                break
        if end is None:
            raise VbFail(f"no {word}")
        saved = self.toks
        self.toks = saved[:end]
        e = self.value()
        if not self.done():
            raise VbFail(f"unexpected {self.peek().text!r}")
        self.toks = saved
        self.pos = end + 1
        return e

    def body_statement(self, low: str, code: str, line: int) -> str:
        if low == "if":
            return self.if_(code, line)
        if low == "for":
            return self.for_(line)
        if low in ("while",):
            self.next()
            try:
                c = self.value()
            except VbFail as e:
                return self.open_todo("while", line, str(e))
            return self.open_block("while", line, f"while ({c.text}) {{")
        if low == "do":
            return self.do(line)
        if low == "select":
            return self.select(line)
        if low == "try":
            return self.open_block("try", line, "try {")
        if low == "using":
            return self.using(line)
        if low in ("with", "synclock"):
            return self.open_todo(low, line, f"a {self.peek().text} block")
        if low == "return":
            self.next()
            if self.done():
                return "return;"
            return f"return {self.value().text};"
        if low == "exit":
            self.next()
            what = self.ident().lower()
            if what in ("sub", "function", "property"):
                return "return;"
            if what in ("for", "do", "while"):
                return "break;"
            raise VbFail(f"Exit {what}")
        if low == "continue":
            return "continue;"
        if low == "throw":
            self.next()
            if self.done():
                return "throw;"
            return f"throw {self.value().text};"
        if low in ("redim", "erase", "on", "resume", "goto", "raiseevent", "addhandler",
                   "removehandler", "stop", "error", "mid", "yield", "await", "gosub"):  # fmt: skip
            raise VbFail(f"{self.peek().text} statement")
        if low == "call":
            self.next()
        return self.simple(code)

    def simple(self, code: str) -> str:
        """An assignment or a call."""
        depth = 0
        assign = None
        for i in range(self.pos, len(self.toks)):
            tk = self.toks[i]
            if tk.kind == "op" and tk.text in "({":
                depth += 1
            elif tk.kind == "op" and tk.text in ")}":
                depth -= 1
            elif depth == 0 and tk.kind == "op" and tk.text in (
                "=", "+=", "-=", "*=", "/=", "\\=", "&=", "^=", "<<=", ">>=",
            ):  # fmt: skip
                assign = i
                break
        if assign is None:
            e = self.postfix()
            if not self.done():
                raise VbFail(f"unexpected {self.peek().text!r}")
            if e.callee is not None and e.callee[0] == "unknown":
                return e.text + "();"
            e = self.finalize(e)
            if not e.text.endswith(")"):
                raise VbFail("a statement that is only a value")
            return e.text + ";"
        saved = self.toks
        self.toks = saved[:assign]
        target = self.postfix()
        if not self.done():
            raise VbFail("assignment target")
        if target.callee is not None and target.callee[0] == "func":
            raise VbFail("setting the function's return value by its name")
        self.toks = saved
        self.pos = assign
        op = self.next().text
        value = self.value()
        if not self.done():
            raise VbFail(f"unexpected {self.peek().text!r}")
        tt = target.text
        if op == "&=":
            right = value.text if value.vt == "string" else f'"" + {wrap(value, ADD + 1)}'
            return f"{tt} += {right};"
        if op == "\\=":
            if target.vt in INTEGRAL and value.vt in INTEGRAL:
                return f"{tt} /= {value.text};"
            return f"{tt} = (long)({tt} / {wrap(value, MUL + 1)});"
        if op == "/=" and target.vt in INTEGRAL and value.vt in INTEGRAL:
            return f"{tt} = (double){tt} / {wrap(value, MUL + 1)};"
        if op == "^=":
            return f"{tt} = Math.Pow({tt}, {value.text});"
        return f"{tt} {op} {value.text};"

    def if_(self, code: str, line: int) -> str:
        self.next()
        try:
            c = self.cond_until("then")
        except VbFail as e:
            if re.search(r"(?i)\bthen\s*$", code):
                return self.open_todo("if", line, str(e))
            raise
        if self.done():
            return self.open_block("if", line, f"if ({c.text}) {{")
        # one-line If: If c Then a : b Else c
        rest = self.toks[self.pos :]
        depth = 0
        split = len(rest)
        for i, tk in enumerate(rest):
            if tk.kind == "op" and tk.text in "({":
                depth += 1
            elif tk.kind == "op" and tk.text in ")}":
                depth -= 1
            elif depth == 0 and tk.kind == "id" and tk.low == "else":
                split = i
                break
        then_part = " ".join(t.text for t in rest[:split])
        else_part = " ".join(t.text for t in rest[split + 1 :]) if split < len(rest) else None
        out = f"if ({c.text}) {{ {self.inline(then_part, line)} }}"
        if else_part is not None:
            out += f" else {{ {self.inline(else_part, line)} }}"
        return out

    def inline(self, code: str, line: int) -> str:
        saved = (self.toks, self.pos)
        try:
            out = []
            for stmt in split_statements(code):
                self.start(stmt)
                t = self.peek()
                low = t.low if t.kind == "id" else t.text
                if low in OPENERS and low != "if" or low == "end":
                    raise VbFail(f"{t.text} in a one-line If")
                out.append(self.statement(stmt))
            return " ".join(out)
        finally:
            self.toks, self.pos = saved

    def elseif(self, line: int) -> str:
        b = self.top("if")
        if not self.accept("elseif"):
            self.next()
            self.next()
        if b.todo:
            return ""
        try:
            c = self.cond_until("then")
        except VbFail as e:
            self.fail_block(b, str(e))
            return ""
        return self.clause(b, line, f"}} else if ({c.text}) {{")

    def else_(self, line: int) -> str:
        b = self.top("if")
        if b.todo:
            return ""
        return self.clause(b, line, "} else {")

    def for_(self, line: int) -> str:
        self.next()
        if self.accept("each"):
            var = self.ident()
            ctext, vt = "var", None
            if self.accept("as"):
                ctext, vt = self.parse_type()
            self.expect("in")
            try:
                coll = self.value()
            except VbFail as e:
                return self.open_todo("for", line, str(e))
            name = self.declare(var, vt)
            return self.open_block("for", line, f"foreach ({ctext} {name} in {coll.text}) {{", n=1)
        var = self.ident()
        known, kvt = self.var_type(var.lower())
        ctext = None
        if self.accept("as"):
            ctext, kvt = self.parse_type()
        self.expect("=")
        try:
            start = self.cond_until("to")
            saved = self.toks
            step_at = None
            depth = 0
            for i in range(self.pos, len(saved)):
                tk = saved[i]
                if tk.kind == "op" and tk.text in "({":
                    depth += 1
                elif tk.kind == "op" and tk.text in ")}":
                    depth -= 1
                elif depth == 0 and tk.kind == "id" and tk.low == "step":
                    step_at = i
            if step_at is not None:
                self.toks = saved[:step_at]
            end = self.value()
            self.toks = saved
            step = "1"
            if step_at is not None:
                self.pos = step_at + 1
                step_e = self.value()
                step = step_e.text.replace(" ", "")
                if not re.fullmatch(r"[-+]?\d+", step):
                    raise VbFail("a For loop with a Step that isn't a whole number")
        except VbFail as e:
            return self.open_todo("for", line, str(e))
        n = int(step)
        if n == 0:
            return self.open_todo("for", line, "Step 0")
        if not known or ctext is not None:
            name = self.declare(var, kvt or "int")
            init = f"{ctext or 'int'} {name} = {start.text}"
        else:
            name = self.name(var)
            init = f"{name} = {start.text}"
        cmp = "<=" if n > 0 else ">="
        inc = (
            f"{name}++"
            if n == 1
            else f"{name}--"
            if n == -1
            else (f"{name} += {n}" if n > 0 else f"{name} -= {-n}")
        )
        return self.open_block("for", line, f"for ({init}; {name} {cmp} {end.text}; {inc}) {{", n=1)

    def next_(self, line: int) -> str:
        self.next()
        count = 1
        if not self.done():
            count = 1 + sum(1 for t in self.toks[self.pos :] if t.text == ",")
        out = []
        for _ in range(count):
            out.append(self.close("for"))
        return " ".join(out)

    def do(self, line: int) -> str:
        self.next()
        if self.done():
            return self.open_block("do", line, "do {", cond=False)
        word = self.next().low
        try:
            c = self.value()
        except VbFail as e:
            return self.open_todo("do", line, str(e), cond=True)
        if word == "while":
            return self.open_block("do", line, f"while ({c.text}) {{", cond=True)
        if word == "until":
            return self.open_block("do", line, f"while (!({c.text})) {{", cond=True)
        raise VbFail(f"Do {word}")

    def loop(self, line: int) -> str:
        b = self.top("do")
        self.next()
        if self.done():
            self.stack.pop()
            return "}" if b.data.get("cond") or b.todo else "} while (true);"
        if b.data.get("cond"):
            raise VbFail("a condition on both Do and Loop")
        word = self.next().low
        try:
            c = self.value()
        except VbFail as e:
            self.fail_block(b, str(e))
            self.stack.pop()
            return "}"
        self.stack.pop()
        if b.todo:
            return "}"
        if word == "while":
            return f"}} while ({c.text});"
        if word == "until":
            return f"}} while (!({c.text}));"
        raise VbFail(f"Loop {word}")

    def select(self, line: int) -> str:
        self.next()
        self.accept("case")
        try:
            sel = self.value()
        except VbFail as e:
            return self.open_todo("select", line, str(e))
        self.stack.append(Block("select", line, data={"sel": sel, "cases": 0}))
        return ""

    def case(self, line: int) -> str:
        b = self.top("select")
        self.next()
        if b.todo:
            return ""
        sel: E = b.data["sel"]
        if self.accept("else"):
            if not b.data["cases"]:
                b.data["cases"] = 1
                b.opener = "if (true) {"
                b.line = line
                return "if (true) {"
            return self.clause(b, line, "} else {")
        conds = []
        try:
            while True:
                if self.accept("is") or self.at("<", ">", "<=", ">=", "=", "<>"):
                    op = self.next().text
                    op = {"=": "==", "<>": "!="}.get(op, op)
                    v = self.value()
                    conds.append(f"{wrap(sel, REL + 1)} {op} {wrap(v, REL + 1)}")
                else:
                    depth = 0
                    to_at = None
                    for i in range(self.pos, len(self.toks)):
                        tk = self.toks[i]
                        if tk.kind == "op" and tk.text in "({":
                            depth += 1
                        elif tk.kind == "op" and tk.text in ")}":
                            depth -= 1
                        elif depth == 0 and tk.kind == "op" and tk.text == ",":
                            break
                        elif depth == 0 and tk.kind == "id" and tk.low == "to":
                            to_at = i
                            break
                    if to_at is not None:
                        lo = self.cond_until("to")
                        hi = self.value()
                        s = wrap(sel, REL + 1)
                        conds.append(f"{s} >= {wrap(lo, REL + 1)} && {s} <= {wrap(hi, REL + 1)}")
                    else:
                        v = self.value()
                        conds.append(f"{wrap(sel, EQ + 1)} == {wrap(v, EQ + 1)}")
                if not self.accept(","):
                    break
            if not self.done():
                raise VbFail(f"unexpected {self.peek().text!r}")
        except VbFail as e:
            if not b.data["cases"]:
                b.data["cases"] = 1
                b.line = line
                return self.open_existing_todo(b, str(e))
            self.fail_block(b, str(e))
            return ""
        cond = " || ".join(f"({c})" if " && " in c and len(conds) > 1 else c for c in conds)
        if not b.data["cases"]:
            b.data["cases"] = 1
            b.line = line
            b.opener = f"if ({cond}) {{"
            return b.opener
        return self.clause(b, line, f"}} else if ({cond}) {{")

    def open_existing_todo(self, b: Block, reason: str) -> str:
        b.todo = True
        b.opener = f"checked {{ __vbTodo({cs_string(reason)});"
        return b.opener

    def catch(self, line: int) -> str:
        b = self.top("try")
        word = self.next().low
        if b.todo:
            return ""
        if word == "finally":
            return self.clause(b, line, "} finally {")
        if self.done():
            return self.clause(b, line, "} catch {")
        var = self.ident()
        ctext = "Exception"
        if self.accept("as"):
            ctext, _ = self.parse_type()
        if self.at("when"):
            self.fail_block(b, "Catch ... When")
            return ""
        name = self.declare(var, None)
        return self.clause(b, line, f"}} catch ({ctext} {name}) {{")

    def using(self, line: int) -> str:
        self.next()
        try:
            var = self.ident()
            if self.accept("as"):
                if self.accept("new"):
                    e = self.new_expr()
                    ctext = self.last_new
                else:
                    ctext, _ = self.parse_type()
                    self.expect("=")
                    e = self.value()
            else:
                self.expect("=")
                e = self.value()
                ctext = "var"
            if not self.done():
                raise VbFail("Using with more than one resource")
        except VbFail as err:
            return self.open_todo("using", line, str(err))
        name = self.declare(var, None)
        return self.open_block("using", line, f"using ({ctext} {name} = {e.text}) {{")


class VbConverter(cs.Converter):
    """The C# converter reading rewritten VB.NET: TODOs show the VB lines."""

    mark = TODO_MARK
    language = "VB.NET"

    def __init__(self, vb_source: str, rewriter: Rewriter, csharp: str, **kw: Any):
        super().__init__(csharp, **kw)
        self.vb_lines = vb_source.splitlines()
        self.rw = rewriter

    def source_lines(self, n: Any) -> list[str]:
        a = n.start_point[0] - self.line_offset
        b = n.end_point[0] - self.line_offset
        lines = [ln.strip() for ln in self.vb_lines[max(a, 0) : b + 1] if ln.strip()]
        return lines or super().source_lines(n)

    def member_reason(self, mem: Any) -> str:
        if mem.type == "class_declaration":
            name = self.t(mem.child_by_field_name("name"))
            if name in self.rw.reasons:
                return self.rw.reasons[name]
        return super().member_reason(mem)

    @staticmethod
    def _reason(text: str) -> str | None:
        m = re.search(r'__vbTodo\(@?"((?:[^"]|"")*)"\)', text)
        return m.group(1).replace('""', '"') if m else None

    def stmt(self, n: Any, ind: int) -> list[str]:
        if n.type in ("checked_statement", "expression_statement"):
            head = self.t(n)[:400]
            if head.startswith(("checked { __vbTodo(", "checked {__vbTodo(", "__vbTodo(")):
                raise cs.Untranslatable(self._reason(head) or "not converted")
        return super().stmt(n, ind)

    def x_invocation_expression(self, n: Any) -> tuple[str, int]:
        fn = n.child_by_field_name("function")
        if fn is not None and self.t(fn) == "__vbTodo":
            raise cs.Untranslatable(self._reason(self.t(n)) or "not converted")
        return super().x_invocation_expression(n)

    def static_call(self, tt: str, name: str, args: list[Any], n: Any) -> tuple[str, int] | None:
        if tt == "VbRt":
            a = [self.ex(x) for x in args]
            if name == "Isnumeric":
                self.imp("csrt:is_numeric")
                return f"is_numeric({a[0]})", 15
            if name == "Val":
                self.imp("csrt:vb_val")
                return f"vb_val({a[0]})", 15
            if name == "Chr":
                return f"chr({a[0]})", 15
            if name == "Instr":
                start, _, part = a
                return f"{self.wrap(args[1], 15)}.find({part}, {start} - 1) + 1", 10
            if name == "Asc":
                return f"ord({self.wrap(args[0], 15)}[0])", 15
            if name == "Space":
                return f'" " * {self.wrap(args[0], 12)}', 11
            if name == "Strreverse":
                return f"{self.wrap(args[0], 15)}[::-1]", 15
            raise cs.Untranslatable(f"{name}()")
        return super().static_call(tt, name, args, n)


def to_csharp(source: str, column_types: dict[str, str] | None = None) -> tuple[str, Rewriter]:
    """C# with the same line numbers as `source` (VB.NET), and the rewriter that made it."""
    rw = Rewriter(source, column_types)
    return rw.run(), rw


def translate_vb(
    source: str,
    *,
    kind: str | None = None,
    output: str | None = None,
    columns: list[str] | None = None,
    column_types: dict[str, str] | None = None,
) -> cs.Translation:
    """Python for SSIS VB.NET script code, with a report of what needs review."""
    csharp, rw = to_csharp(source, column_types)
    conv = VbConverter(
        source, rw, csharp, kind=kind, output=output, columns=columns, column_types=column_types
    )
    return conv.run()
