"""Convert SSIS C# script code to Python (simplification; the C# keeps running as it is).

The common subset of Script Component / Script Task code is converted to a Python script
step: PreExecute -> `setup(ctx)`, Input0_ProcessInputRow -> `process(row, ctx)`,
CreateNewOutputRows -> `create_rows(ctx)`, PostExecute -> `finish(ctx)` (Script Task:
Main -> `process(rows, ctx)`). `Row.X` becomes `row["X"]`, `Variables.X` / `Dts.Variables`
become `ctx.vars`, files go through `ctx.open_file` / `ctx.write_file` (mapped paths).
What is not converted is kept as `# TODO(C#): <original line>` and counted in the report,
which also suggests built-in transforms for recognised patterns. VB.NET goes through the
same converter after `vb_to_python` rewrites it as C#.
"""

from __future__ import annotations

import ast
import builtins
import keyword
import re
from dataclasses import dataclass, field
from typing import Any

import tree_sitter_c_sharp as tscs
from tree_sitter import Language, Node, Parser

_LANG = Language(tscs.language())
TODO_MARK = "TODO(C#)"

STATEMENTS = {
    "local_declaration_statement",
    "expression_statement",
    "if_statement",
    "for_statement",
    "foreach_statement",
    "while_statement",
    "do_statement",
    "switch_statement",
    "return_statement",
    "break_statement",
    "continue_statement",
    "throw_statement",
    "try_statement",
    "using_statement",
    "local_function_statement",
    "lock_statement",
    "goto_statement",
    "labeled_statement",
    "yield_statement",
    "checked_statement",
    "unsafe_statement",
    "fixed_statement",
}
RESERVED = (
    set(keyword.kwlist)
    | set(dir(builtins))
    | {"row", "rows", "ctx", "os", "re", "math", "shutil", "glob", "datetime", "timedelta"}
    | {"Decimal", "date", "time", "traceback"}
)
NUMERIC = {"int", "long", "short", "byte", "decimal", "double", "float", "uint", "ulong", "sbyte"}
INTEGRAL = {"int", "long", "short", "byte", "uint", "ulong", "sbyte", "ushort"}
STRING_RESULT = {
    "Trim", "TrimStart", "TrimEnd", "ToUpper", "ToLower", "ToUpperInvariant", "ToLowerInvariant",
    "Substring", "Replace", "PadLeft", "PadRight", "ToString", "Insert", "Remove", "Normalize",
}  # fmt: skip
EXCEPTIONS = {
    "Exception": "Exception",
    "SystemException": "Exception",
    "ApplicationException": "RuntimeError",
    "InvalidOperationException": "RuntimeError",
    "ArgumentException": "ValueError",
    "ArgumentNullException": "ValueError",
    "ArgumentOutOfRangeException": "ValueError",
    "FormatException": "ValueError",
    "InvalidCastException": "TypeError",
    "KeyNotFoundException": "KeyError",
    "IndexOutOfRangeException": "IndexError",
    "FileNotFoundException": "FileNotFoundError",
    "DirectoryNotFoundException": "FileNotFoundError",
    "IOException": "OSError",
    "NotImplementedException": "NotImplementedError",
    "NotSupportedException": "NotImplementedError",
    "DivideByZeroException": "ZeroDivisionError",
    "OverflowException": "OverflowError",
    "NullReferenceException": "AttributeError",
}
DATE_TOKENS = [
    ("yyyy", "%Y"), ("yy", "%y"), ("MMMM", "%B"), ("MMM", "%b"), ("MM", "%m"),
    ("dddd", "%A"), ("ddd", "%a"), ("dd", "%d"), ("HH", "%H"), ("hh", "%I"),
    ("mm", "%M"), ("ss", "%S"), ("tt", "%p"),
]  # fmt: skip
ENCODINGS = {
    "UTF8": "utf-8-sig",
    "Default": "utf-8",
    "ASCII": "ascii",
    "Unicode": "utf-16",
    "UTF32": "utf-32",
    "Latin1": "latin-1",
}


class Untranslatable(Exception):
    pass


@dataclass
class Todo:
    line: int
    text: str
    reason: str


@dataclass
class Translation:
    python: str
    statements: int = 0
    converted: int = 0
    todos: list[Todo] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    kind: str = "component"
    output: str = "sync"
    mark: str = TODO_MARK

    @property
    def percent(self) -> int:
        return 100 if not self.statements else round(100 * self.converted / self.statements)

    @property
    def needs_review(self) -> int:
        return len(self.todos)

    @property
    def ok(self) -> bool:
        return not self.warnings

    def report(self) -> str:
        lines = [
            f"Converted {self.converted} of {self.statements} statements ({self.percent}%); "
            f"{self.needs_review} need review."
        ]
        for w in self.warnings:
            lines.append(f"warning: {w}")
        if self.todos:
            lines.append("")
            lines.append(f"To review (search for {self.mark}):")
            for t in self.todos:
                lines.append(f"  line {t.line}: {t.text}  ({t.reason})")
        if self.hints:
            lines.append("")
            lines.append("Simpler without code:")
            for h in self.hints:
                lines.append(f"  - {h}")
        return "\n".join(lines)


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()
    s = re.sub(r"[^a-z0-9_]", "_", s)
    if not s or s[0].isdigit():
        s = "v_" + s
    return s + "_" if s in RESERVED else s


def upper_snake(name: str) -> str:
    return snake(name).rstrip("_").upper()


def ssis_ident(name: str) -> str:
    s = "".join(ch for ch in name if ch.isalnum())
    return "_" + s if not s or s[0].isdigit() else s


def py_str(v: str) -> str:
    if "\\" in v and not v.endswith("\\") and '"' not in v and all(ch.isprintable() for ch in v):
        return 'r"' + v + '"'
    r = repr(v)
    if r.startswith("'") and '"' not in v:
        r = '"' + r[1:-1].replace("\\'", "'") + '"'
    return r


def _fstring_text(v: str) -> str:
    body = py_str(v)
    if body.startswith("r"):
        body = repr(v)
        if body.startswith("'") and '"' not in v:
            body = '"' + body[1:-1].replace("\\'", "'") + '"'
    inner = body[1:-1]
    if body[0] == "'":
        inner = inner.replace('"', '\\"').replace("\\'", "'")
    return inner.replace("{", "{{").replace("}", "}}")


def number_spec(fmt: str) -> str | None:
    """A Python format spec for a .NET numeric format, or None."""
    f = fmt.strip()
    m = re.fullmatch(r"([NnFf])(\d?)", f)
    if m:
        n = m.group(2) or "2"
        return f",.{n}f" if m.group(1) in "Nn" else f".{n}f"
    m = re.fullmatch(r"[Dd](\d*)", f)
    if m:
        return f"0{m.group(1)}d" if m.group(1) else "d"
    m = re.fullmatch(r"(#,##)?0(?:\.(0+))?", f)
    if m:
        return ("," if m.group(1) else "") + f".{len(m.group(2) or '')}f"
    m = re.fullmatch(r"(0+)", f)
    if m:
        return f"0{len(f)}.0f"
    return None


def date_spec(fmt: str) -> str | None:
    out, i = "", 0
    while i < len(fmt):
        for tok, py in DATE_TOKENS:
            if fmt.startswith(tok, i):
                out += py
                i += len(tok)
                break
        else:
            ch = fmt[i]
            if ch.isalpha():
                return None
            out += "%%" if ch == "%" else ch
            i += 1
    return out


@dataclass
class Func:
    cs: str
    py: str
    params: list[str]
    returns: str | None
    entry: bool = False
    uses_ctx: bool = False
    calls: set[str] = field(default_factory=set)
    lines: list[str] = field(default_factory=list)
    globals_: set[str] = field(default_factory=set)
    comments: list[str] = field(default_factory=list)


class Converter:
    mark = TODO_MARK
    language = "C#"

    def __init__(
        self,
        source: str,
        *,
        kind: str | None,
        output: str | None,
        columns: list[str] | None,
        column_types: dict[str, str] | None,
    ):
        self.src = source.encode("utf-8")
        self.lines = source.splitlines()
        self.kind = kind
        self.output = output
        self.columns = {ssis_ident(c).lower(): c for c in (columns or [])}
        self.col_types = {ssis_ident(k).lower(): v.lower() for k, v in (column_types or {}).items()}
        self.imports: set[str] = set()
        self.helpers: set[str] = set()
        self.todos: list[Todo] = []
        self.total = 0
        self.failed = 0
        self.fields: dict[str, tuple[str, str | None, bool]] = {}  # cs -> (py, type, const)
        self.field_lines: list[str] = []
        self.funcs: dict[str, Func] = {}
        self.order: list[str] = []
        self.scopes: list[dict[str, tuple[str, str | None]]] = []
        self.fn: Func | None = None
        self.row_param = "Row"
        self.buffers: dict[str, str] = {}  # Output0Buffer -> python var
        self.notes: list[str] = []
        self.line_offset = 0
        self.uid = 0
        self.facts: dict[str, Any] = {
            "dict_fields": set(),
            "writes_file": False,
            "row_sets": 0,
            "stateful": False,
            "index_columns": False,
            "dict_reads": 0,
            "dict_fills_setup": False,
            "early_return": False,
        }

    # tree helpers

    def t(self, n: Node | None) -> str:
        return "" if n is None else self.src[n.start_byte : n.end_byte].decode("utf-8")

    def line(self, n: Node) -> int:
        return n.start_point[0] + 1 - self.line_offset

    def source_lines(self, n: Node) -> list[str]:
        """The original code of a node (for TODO comments), stripped, without blank lines."""
        return [ln.strip() for ln in self.t(n).splitlines() if ln.strip()]

    def member_reason(self, mem: Node) -> str:
        return mem.type.replace("_", " ")

    def fail(self, why: str) -> Untranslatable:
        return Untranslatable(why)

    def uniq(self, base: str) -> str:
        self.uid += 1
        return f"{base}_{self.uid}" if self.uid > 1 else base

    def use_ctx(self) -> None:
        if self.fn is not None:
            self.fn.uses_ctx = True

    def imp(self, *names: str) -> None:
        self.imports.update(names)

    # names and types

    def declare(self, cs: str, typ: str | None) -> str:
        py = snake(cs)
        if cs == self.row_param:
            py = "row"
        self.scopes[-1][cs] = (py, typ)
        return py

    def lookup(self, cs: str) -> tuple[str, str | None, str] | None:
        for sc in reversed(self.scopes):
            if cs in sc:
                return sc[cs][0], sc[cs][1], "local"
        if cs in self.fields:
            py, typ, _ = self.fields[cs]
            return py, typ, "field"
        return None

    def type_text(self, n: Node | None) -> str | None:
        if n is None:
            return None
        s = re.sub(r"\s+", "", self.t(n))
        if s in ("var", ""):
            return None
        return s.replace("String", "string").replace("Int32", "int").replace("Boolean", "bool")

    def elem_type(self, typ: str | None) -> str | None:
        if not typ:
            return None
        if typ.endswith("[]"):
            return typ[:-2]
        m = re.match(r"(?:List|HashSet|IEnumerable|IList|ICollection|Queue|Stack)<(.+)>$", typ)
        if m:
            return m.group(1)
        m = re.match(r"(?:Dictionary|IDictionary|SortedDictionary)<(.+)>$", typ)
        if m:
            return f"KeyValuePair<{m.group(1)}>"
        if typ == "string":
            return "char"
        return None

    def dict_types(self, typ: str | None) -> tuple[str | None, str | None]:
        m = re.match(r"(?:Dictionary|IDictionary|SortedDictionary|KeyValuePair)<(.+)>$", typ or "")
        if not m:
            return None, None
        depth, parts, cur = 0, [], ""
        for ch in m.group(1):
            if ch == "<":
                depth += 1
            elif ch == ">":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        parts.append(cur)
        return (parts[0], parts[1]) if len(parts) == 2 else (None, None)

    def is_dict(self, typ: str | None) -> bool:
        return bool(typ and re.match(r"(I|Sorted)?Dictionary<", typ))

    def is_list(self, typ: str | None) -> bool:
        return bool(typ and (typ.endswith("[]") or re.match(r"(I)?List<|IEnumerable<", typ)))

    def is_set(self, typ: str | None) -> bool:
        return bool(typ and typ.startswith("HashSet<"))

    def col_type(self, prop: str) -> str | None:
        t = self.col_types.get(prop.lower())
        return {"datetime": "DateTime", "date": "DateTime", "boolean": "bool"}.get(t or "", t)

    def typeof(self, n: Node) -> str | None:
        k = n.type
        if k in ("string_literal", "verbatim_string_literal", "interpolated_string_expression"):
            return "string"
        if k == "raw_string_literal":
            return "string"
        if k == "character_literal":
            return "char"
        if k == "integer_literal":
            return "long" if self.t(n).lower().endswith("l") else "int"
        if k == "real_literal":
            low = self.t(n).lower()
            return "decimal" if low.endswith("m") else "double"
        if k == "boolean_literal":
            return "bool"
        if k == "parenthesized_expression":
            return self.typeof(n.named_children[0])
        if k == "identifier":
            got = self.lookup(self.t(n))
            return got[1] if got else None
        if k == "cast_expression":
            return self.type_text(n.child_by_field_name("type"))
        if k in ("object_creation_expression", "array_creation_expression"):
            return self.type_text(n.child_by_field_name("type"))
        if k == "conditional_expression":
            return self.typeof(n.child_by_field_name("consequence")) or self.typeof(
                n.child_by_field_name("alternative")
            )
        if k == "binary_expression":
            op = self.t(n.child_by_field_name("operator"))
            if op in ("==", "!=", "<", ">", "<=", ">=", "&&", "||"):
                return "bool"
            a = self.typeof(n.child_by_field_name("left"))
            b = self.typeof(n.child_by_field_name("right"))
            if op == "+" and "string" in (a, b) or (op == "+" and "char" in (a, b)):
                return "string"
            if op == "??":
                return a or b
            for t in ("decimal", "double", "float", "long", "int"):
                if t in (a, b):
                    return t
            return a or b
        if k == "prefix_unary_expression":
            return "bool" if self.t(n).startswith("!") else self.typeof(n.named_children[0])
        if k == "member_access_expression":
            obj = n.child_by_field_name("expression")
            name = self.t(n.child_by_field_name("name"))
            ot = self.t(obj)
            if ot == self.row_param:
                if name.endswith("_IsNull"):
                    return "bool"
                return self.col_type(name)
            if name in ("Length", "Count", "Year", "Month", "Day", "Hour", "Minute", "Second"):
                return "int"
            if ot in ("string", "String") and name == "Empty":
                return "string"
            if ot == "Environment" and name == "NewLine":
                return "string"
            if ot == "DateTime":
                return "DateTime"
            if name == "Key":
                return self.dict_types(self.typeof(obj))[0]
            if name == "Value":
                return self.dict_types(self.typeof(obj))[1]
            return None
        if k == "element_access_expression":
            ot = self.typeof(n.child_by_field_name("expression"))
            if self.is_dict(ot):
                return self.dict_types(ot)[1]
            return self.elem_type(ot)
        if k == "invocation_expression":
            fn = n.child_by_field_name("function")
            if fn.type == "member_access_expression":
                name = self.t(fn.child_by_field_name("name"))
                target = self.t(fn.child_by_field_name("expression"))
                if target in ("string", "String") or name in STRING_RESULT:
                    return (
                        "string"
                        if name not in ("IsNullOrEmpty", "IsNullOrWhiteSpace")
                        else ("bool")
                    )
                if target == "Convert":
                    return {
                        "ToInt32": "int", "ToInt64": "long", "ToDecimal": "decimal",
                        "ToDouble": "double", "ToString": "string", "ToBoolean": "bool",
                        "ToDateTime": "DateTime", "ToInt16": "short",
                    }.get(name)  # fmt: skip
                if name in ("Parse",) and target in NUMERIC | {"Int32", "Decimal", "Double"}:
                    return {"Int32": "int", "Decimal": "decimal", "Double": "double"}.get(
                        target, target
                    )
                if name in ("IndexOf", "LastIndexOf", "Count", "Compare"):
                    return "int"
                if name in ("Contains", "StartsWith", "EndsWith", "Any", "All", "ContainsKey"):
                    return "bool"
                if name in ("Split",):
                    return "string[]"
                if name == "ToArray":
                    el = self.elem_type(self.typeof(fn.child_by_field_name("expression")))
                    return f"{el}[]" if el else None
                if name in ("ToList", "Where", "OrderBy", "OrderByDescending", "Distinct"):
                    inner = self.typeof(fn.child_by_field_name("expression"))
                    el = self.elem_type(inner)
                    return f"List<{el}>" if el else None
                if target == "Math":
                    args = self.args(n)
                    return self.typeof(args[0]) if args else "double"
                if target == "DateTime" or name.startswith("Add"):
                    return "DateTime"
            elif fn.type == "identifier":
                f = self.funcs.get(self.t(fn))
                return f.returns if f else None
        return None

    def stringy(self, n: Node) -> bool:
        return self.typeof(n) in ("string", "char")

    def args(self, call: Node, refs: bool = False) -> list[Node]:
        al = call.child_by_field_name("arguments")
        if al is None:
            return []
        out = []
        for a in al.named_children:
            if a.type == "argument":
                kids = [c for c in a.named_children if c.type != "name_colon"]
                if not refs and any(c.type in ("ref", "out") for c in a.children):
                    raise self.fail("ref/out argument")
                if kids:
                    out.append(kids[-1])
        return out

    def ex(self, n: Node) -> str:
        return self.exp(n)[0]

    def wrap(self, n: Node, prec: int) -> str:
        text, p = self.exp(n)
        return f"({text})" if p < prec else text

    # expressions: (python text, precedence)

    def exp(self, n: Node) -> tuple[str, int]:
        k = n.type
        handler = getattr(self, "x_" + k, None)
        if handler is None:
            raise self.fail(f"{k.replace('_', ' ')} is not converted")
        return handler(n)

    def x_parenthesized_expression(self, n: Node) -> tuple[str, int]:
        return self.exp(n.named_children[0])

    def x_integer_literal(self, n: Node) -> tuple[str, int]:
        return re.sub(r"[uUlL]+$", "", self.t(n)), 20

    def x_real_literal(self, n: Node) -> tuple[str, int]:
        s = self.t(n)
        if s[-1] in "mM":
            self.imp("decimal")
            return f'Decimal("{s[:-1]}")', 20
        s = s.rstrip("dDfF")
        if s.startswith("."):
            s = "0" + s
        if s.endswith("."):
            s += "0"
        return s, 20

    def x_boolean_literal(self, n: Node) -> tuple[str, int]:
        return ("True" if self.t(n) == "true" else "False"), 20

    def x_null_literal(self, n: Node) -> tuple[str, int]:
        return "None", 20

    def string_value(self, n: Node) -> str:
        k = n.type
        if k == "verbatim_string_literal":
            return self.t(n)[2:-1].replace('""', '"')
        if k == "raw_string_literal":
            raise self.fail("raw string literal")
        out = ""
        for c in n.children:
            if c.type in ("string_literal_content", "string_content", "character_literal_content"):
                out += self.t(c)
            elif c.type == "escape_sequence":
                out += self.unescape(self.t(c))
        if k == "character_literal" and not out:
            out = self.t(n)[1:-1]
        return out

    def unescape(self, esc: str) -> str:
        simple = {
            "\\n": "\n", "\\r": "\r", "\\t": "\t", "\\\\": "\\", '\\"': '"', "\\'": "'",
            "\\0": "\0", "\\a": "\a", "\\b": "\b", "\\f": "\f", "\\v": "\v",
        }  # fmt: skip
        if esc in simple:
            return simple[esc]
        if esc[:2] in ("\\u", "\\x", "\\U"):
            return chr(int(esc[2:], 16))
        return esc[1:]

    def x_string_literal(self, n: Node) -> tuple[str, int]:
        return py_str(self.string_value(n)), 20

    x_verbatim_string_literal = x_string_literal

    def x_character_literal(self, n: Node) -> tuple[str, int]:
        return py_str(self.string_value(n)), 20

    def x_this_expression(self, n: Node) -> tuple[str, int]:
        raise self.fail("'this' on its own")

    def fparts(self, n: Node) -> list[str]:
        """f-string body parts for an operand of a string concatenation."""
        if n.type in ("string_literal", "verbatim_string_literal", "character_literal"):
            return [_fstring_text(self.string_value(n))]
        if n.type == "interpolated_string_expression":
            return self.interp_parts(n)
        if n.type == "parenthesized_expression" and n.named_children[0].type in (
            "string_literal",
            "interpolated_string_expression",
        ):
            return self.fparts(n.named_children[0])
        return ["{" + self.ex(n) + "}"]

    def interp_parts(self, n: Node) -> list[str]:
        if self.t(n).startswith("$@") or self.t(n).startswith("@$"):
            raise self.fail("verbatim interpolated string")
        parts = []
        for c in n.children:
            if c.type in ("string_content", "string_literal_content"):
                parts.append(_fstring_text(self.t(c)))
            elif c.type == "escape_sequence":
                parts.append(_fstring_text(self.unescape(self.t(c))))
            elif c.type == "interpolation":
                kids = [x for x in c.named_children if x.type not in ("interpolation_brace",)]
                expr = next(
                    x
                    for x in kids
                    if x.type
                    not in ("interpolation_format_clause", "interpolation_alignment_clause")
                )
                fmt = next((x for x in kids if x.type == "interpolation_format_clause"), None)
                align = next((x for x in kids if x.type == "interpolation_alignment_clause"), None)
                text = self.ex(expr)
                spec = ""
                if fmt is not None:
                    f = self.t(fmt)[1:]
                    if self.typeof(expr) == "DateTime" or re.search(r"yy|dd|HH|MM", f):
                        ds = date_spec(f)
                        if ds is None:
                            raise self.fail(f"date format {f!r}")
                        spec = ds
                    else:
                        ns = number_spec(f)
                        if ns is None:
                            self.imp("csrt:cs_format")
                            text, spec = f"cs_format({text}, {py_str(f)})", ""
                        else:
                            spec = ns
                if align is not None:
                    w = self.t(align)[1:].strip()
                    spec = (("<" + w.lstrip("-")) if w.startswith("-") else (">" + w)) + spec
                if text.startswith("{"):
                    text = " " + text
                parts.append("{" + text + (":" + spec if spec else "") + "}")
        return parts

    def x_interpolated_string_expression(self, n: Node) -> tuple[str, int]:
        body = "".join(self.interp_parts(n))
        return (f'f"{body}"' if "{" in body.replace("{{", "") else f'"{body}"'), 20

    def x_identifier(self, n: Node) -> tuple[str, int]:
        name = self.t(n)
        got = self.lookup(name)
        if got is not None:
            return got[0], 20
        if name in self.buffers:
            return self.buffers[name], 20
        raise self.fail(f"unknown name {name}")

    def x_prefix_unary_expression(self, n: Node) -> tuple[str, int]:
        op = self.t(n)[:1]
        inner = n.named_children[0]
        if op == "!":
            if inner.type == "invocation_expression":
                fn = inner.child_by_field_name("function")
                if fn.type == "member_access_expression" and self.t(
                    fn.child_by_field_name("name")
                ) in ("Contains", "ContainsKey"):
                    text, _ = self.exp(inner)
                    if (
                        " in " in text
                        and text.count(" in ") == 1
                        and "(" not in text.split(" in ")[0]
                    ):
                        a, b = text.split(" in ")
                        return f"{a} not in {b}", 5
            text, p = self.exp(inner)
            if p == 4 and text.startswith("not "):
                return text[4:], 15
            return "not " + (f"({text})" if p < 4 else text), 4
        if op == "-":
            return "-" + self.wrap(inner, 12), 12
        if op == "+":
            return self.wrap(inner, 12), 12
        if op == "~":
            return "~" + self.wrap(inner, 12), 12
        raise self.fail("++/-- inside an expression")

    def x_postfix_unary_expression(self, n: Node) -> tuple[str, int]:
        if self.t(n).endswith("!"):
            return self.exp(n.named_children[0])
        raise self.fail("++/-- inside an expression")

    PREC = {
        "||": 2, "&&": 3, "==": 5, "!=": 5, "<": 5, ">": 5, "<=": 5, ">=": 5,
        "|": 6, "^": 7, "&": 8, "<<": 9, ">>": 9, "+": 10, "-": 10, "*": 11, "/": 11, "%": 11,
    }  # fmt: skip

    def concat_operands(self, n: Node) -> list[Node]:
        if (
            n.type == "binary_expression"
            and self.t(n.child_by_field_name("operator")) == "+"
            and self.typeof(n) == "string"
        ):
            return self.concat_operands(n.child_by_field_name("left")) + [
                n.child_by_field_name("right")
            ]
        return [n]

    def x_binary_expression(self, n: Node) -> tuple[str, int]:
        op = self.t(n.child_by_field_name("operator"))
        left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
        if op == "+" and self.typeof(n) == "string":
            ops = self.concat_operands(n)
            if all(self.stringy(o) for o in ops) and not any(
                o.type in ("string_literal", "verbatim_string_literal", "character_literal")
                or o.type == "interpolated_string_expression"
                for o in ops
            ):
                return " + ".join(self.wrap(o, 11) for o in ops), 10
            body = "".join(p for o in ops for p in self.fparts(o))
            return f'f"{body}"', 20
        if op == "??":
            a = self.ex(left)
            return f"{a} if {a} is not None else {self.wrap(right, 2)}", 1
        if op in ("==", "!=") and (right.type == "null_literal" or left.type == "null_literal"):
            other = left if right.type == "null_literal" else right
            return f"{self.wrap(other, 6)} {'is' if op == '==' else 'is not'} None", 5
        if op == "is":
            raise self.fail("'is' type test")
        if op == "as":
            raise self.fail("'as' cast")
        py = {"&&": "and", "||": "or"}.get(op, op)
        p = self.PREC.get(op)
        if p is None:
            raise self.fail(f"operator {op}")
        if op == "/" and self.typeof(left) in INTEGRAL and self.typeof(right) in INTEGRAL:
            py = "//"
        if op in ("==", "!=") and (
            (self.typeof(left) == "char" and right.type == "character_literal")
            or (self.typeof(right) == "char")
        ):
            pass
        return f"{self.wrap(left, p)} {py} {self.wrap(right, p + 1)}", p

    def x_is_pattern_expression(self, n: Node) -> tuple[str, int]:
        pat = n.child_by_field_name("pattern")
        e = n.child_by_field_name("expression")
        if pat.type == "constant_pattern" and self.t(pat) == "null":
            return f"{self.wrap(e, 6)} is None", 5
        if pat.type == "negated_pattern" and self.t(pat).replace(" ", "") == "notnull":
            return f"{self.wrap(e, 6)} is not None", 5
        raise self.fail("pattern matching")

    def x_conditional_expression(self, n: Node) -> tuple[str, int]:
        c = n.child_by_field_name("condition")
        a = n.child_by_field_name("consequence")
        b = n.child_by_field_name("alternative")
        return f"{self.wrap(a, 2)} if {self.wrap(c, 2)} else {self.wrap(b, 1)}", 1

    def x_cast_expression(self, n: Node) -> tuple[str, int]:
        typ = self.type_text(n.child_by_field_name("type")) or ""
        v = n.child_by_field_name("value")
        inner = self.ex(v)
        if typ in INTEGRAL:
            vt = self.typeof(v)
            if vt in ("double", "float", "decimal"):
                return f"int({inner})", 20
            return (inner, self.exp(v)[1]) if vt in INTEGRAL else (f"int({inner})", 20)
        if typ in ("double", "float"):
            return f"float({inner})", 20
        if typ == "decimal":
            self.imp("decimal")
            return f"Decimal(str({inner}))", 20
        if typ == "string":
            return (inner, self.exp(v)[1]) if self.stringy(v) else (f"str({inner})", 20)
        if typ == "bool":
            return f"bool({inner})", 20
        if typ in ("object", "DateTime", "dynamic"):
            return self.exp(v)
        raise self.fail(f"cast to {typ}")

    def x_lambda_expression(self, n: Node) -> tuple[str, int]:
        names = self.lambda_params(n)
        self.scopes.append({})
        try:
            py = [self.declare(p, None) for p in names]
            body = n.child_by_field_name("body")
            if body.type == "block":
                raise self.fail("lambda with a block body")
            return f"lambda {', '.join(py)}: {self.ex(body)}", 0
        finally:
            self.scopes.pop()

    def lambda_params(self, n: Node) -> list[str]:
        p = n.child_by_field_name("parameters")
        if p is None:
            return []
        if p.type in ("implicit_parameter", "identifier"):
            return [self.t(p)]
        return [self.t(c.child_by_field_name("name")) for c in p.named_children]

    def comprehension(self, lam: Node, elem: str | None) -> tuple[str, str]:
        """(loop variable, body) for a one-parameter lambda in a comprehension."""
        if lam.type != "lambda_expression":
            raise self.fail("LINQ call without a lambda")
        names = self.lambda_params(lam)
        if len(names) != 1:
            raise self.fail("LINQ lambda with several parameters")
        body = lam.child_by_field_name("body")
        if body.type == "block":
            raise self.fail("lambda with a block body")
        self.scopes.append({})
        try:
            var = self.declare(names[0], elem)
            return var, self.ex(body)
        finally:
            self.scopes.pop()

    def x_element_access_expression(self, n: Node) -> tuple[str, int]:
        obj = n.child_by_field_name("expression")
        sub = n.child_by_field_name("subscript")
        idx = [c for c in sub.named_children if c.type == "argument"]
        if len(idx) != 1:
            raise self.fail("multi-dimensional index")
        key = idx[0].named_children[-1]
        ot = self.t(obj).replace(" ", "")
        if ot in ("Dts.Variables", "Variables") or ot.endswith(".Variables"):
            self.use_ctx()
            return f"ctx.vars[{py_str(self.var_name(key))}]", 20
        if ot in ("Dts.Connections",):
            self.use_ctx()
            return f"ctx.connections[{self.ex(key)}]", 20
        if (
            obj.type == "member_access_expression"
            and self.t(obj.child_by_field_name("name")) == "Groups"
        ):
            return (
                f"{self.wrap(obj.child_by_field_name('expression'), 15)}.group({self.ex(key)})",
                15,
            )
        return f"{self.wrap(obj, 15)}[{self.ex(key)}]", 15

    def var_name(self, key: Node) -> str:
        if key.type not in ("string_literal", "verbatim_string_literal"):
            raise self.fail("variable name that is not a literal")
        name = self.string_value(key)
        return name.split("::")[-1]

    def x_member_access_expression(self, n: Node) -> tuple[str, int]:
        obj = n.child_by_field_name("expression")
        name = self.t(n.child_by_field_name("name"))
        ot = self.t(obj).replace(" ", "")
        if ot == self.row_param and self.lookup(ot) and self.lookup(ot)[0] == "row":
            col = self.column(name[:-7] if name.endswith("_IsNull") else name)
            if name.endswith("_IsNull"):
                return f"row[{py_str(col)}] is None", 5
            return f"row[{py_str(col)}]", 15
        if ot == "Variables":
            self.use_ctx()
            return f"ctx.vars[{py_str(name)}]", 15
        if ot in self.buffers:
            return (
                f"{self.buffers[ot]}[{py_str(name[:-7] if name.endswith('_IsNull') else name)}]"
                + (" is None" if name.endswith("_IsNull") else ""),
                (5 if name.endswith("_IsNull") else 15),
            )
        if ot == "Connections":
            self.use_ctx()
            return f"ctx.connections[{py_str(name)}]", 15
        if (
            obj.type == "member_access_expression"
            and self.t(obj.child_by_field_name("expression")) == "Connections"
        ):
            if name in ("ConnectionString",):
                return self.exp(obj)
        if obj.type == "element_access_expression" and name == "Value":
            return self.exp(obj)
        if obj.type == "element_access_expression" and name == "ConnectionString":
            return self.exp(obj)
        if obj.type == "this_expression":
            got = self.lookup(name)
            if got:
                return got[0], 20
            raise self.fail(f"this.{name}")
        static = self.static_member(ot, name)
        if static is not None:
            return static, 20
        typ = self.typeof(obj)
        if name in ("Length", "Count"):
            return f"len({self.ex(obj)})", 20
        if name in ("Key", "Value") and typ and typ.startswith("KeyValuePair"):
            return f"{self.wrap(obj, 15)}[{0 if name == 'Key' else 1}]", 15
        if name == "Key":
            return f"{self.wrap(obj, 15)}.key", 15
        if name in ("Year", "Month", "Day", "Hour", "Minute", "Second", "Days", "Hours"):
            return f"{self.wrap(obj, 15)}.{name.lower()}", 15
        if name == "Millisecond":
            return f"{self.wrap(obj, 15)}.microsecond // 1000", 11
        if name == "Date":
            return f"{self.wrap(obj, 15)}.replace(hour=0, minute=0, second=0, microsecond=0)", 15
        if name in ("TotalDays", "TotalHours", "TotalMinutes", "TotalSeconds"):
            div = {"TotalDays": 86400, "TotalHours": 3600, "TotalMinutes": 60}.get(name)
            base = f"{self.wrap(obj, 15)}.total_seconds()"
            return (f"{base} / {div}", 11) if div else (base, 15)
        if name == "Message":
            return f"str({self.ex(obj)})", 20
        if name == "Success" and typ == "Match":
            return f"{self.wrap(obj, 6)} is not None", 5
        if name == "Value" and typ in ("Match", "Group"):
            return f"{self.wrap(obj, 15)}.group(0)", 15
        if name in ("Keys", "Values"):
            return f"{self.wrap(obj, 15)}.{name.lower()}()", 15
        if name == "HasValue":
            return f"{self.wrap(obj, 6)} is not None", 5
        if name == "Value" and typ and typ.endswith("?"):
            return self.exp(obj)
        raise self.fail(f"member {name}")

    def column(self, prop: str) -> str:
        return self.columns.get(prop.lower(), prop)

    def static_member(self, ot: str, name: str) -> str | None:
        if ot in ("string", "String") and name == "Empty":
            return '""'
        if ot == "DBNull" and name == "Value":
            return "None"
        if ot == "Environment" and name == "NewLine":
            return '"\\n"'
        if ot == "Math" and name in ("PI", "E"):
            self.imp("math")
            return f"math.{name.lower()}"
        if ot in ("int", "Int32") and name in ("MaxValue", "MinValue"):
            return "2147483647" if name == "MaxValue" else "-2147483648"
        if ot in ("long", "Int64") and name in ("MaxValue", "MinValue"):
            return "9223372036854775807" if name == "MaxValue" else "-9223372036854775808"
        if ot == "DateTime":
            self.imp("datetime")
            if name == "Now":
                return "datetime.now()"
            if name == "Today":
                return "datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)"
            if name == "UtcNow":
                self.imp("UTC")
                return "datetime.now(UTC).replace(tzinfo=None)"
            if name in ("MinValue", "MaxValue"):
                return f"datetime.{name[:3].lower()}"
        if ot == "TimeSpan" and name == "Zero":
            self.imp("timedelta")
            return "timedelta(0)"
        if ot == "Guid" and name == "Empty":
            return '"00000000-0000-0000-0000-000000000000"'
        if ot in ("CultureInfo", "StringComparison", "MidpointRounding", "StringSplitOptions"):
            return f"__{ot}.{name}__"
        if ot in ("CultureInfo.InvariantCulture", "CultureInfo.CurrentCulture"):
            return f"__CultureInfo.{name}__"
        if ot == "Encoding":
            return f"__enc:{ENCODINGS.get(name, 'utf-8')}__"
        if ot == "RegexOptions":
            self.imp("re")
            return {"IgnoreCase": "re.IGNORECASE", "Multiline": "re.MULTILINE"}.get(name, "0")
        if ot in ("ScriptResults", "DTSExecResult") or ot.endswith("DTSExecResult"):
            return f"__result:{name}__"
        return None

    def x_object_creation_expression(self, n: Node) -> tuple[str, int]:
        typ = self.type_text(n.child_by_field_name("type")) or ""
        args = self.args(n)
        init = n.child_by_field_name("initializer")
        if init is None:
            init = next((c for c in n.named_children if c.type == "initializer_expression"), None)
        base = re.sub(r"<.*", "", typ)
        if base in ("List", "IList", "Queue", "Stack"):
            if init is not None:
                return "[" + ", ".join(self.ex(c) for c in init.named_children) + "]", 20
            if args and self.typeof(args[0]) not in ("int", "long"):
                return f"list({self.ex(args[0])})", 20
            return "[]", 20
        if base == "HashSet":
            if init is not None:
                return "{" + ", ".join(self.ex(c) for c in init.named_children) + "}", 20
            return (f"set({self.ex(args[0])})" if args else "set()"), 20
        if base in ("Dictionary", "SortedDictionary"):
            if init is not None:
                items = []
                for c in init.named_children:
                    kv = c.named_children
                    if c.type != "initializer_expression" or len(kv) != 2:
                        raise self.fail("dictionary initializer")
                    items.append(f"{self.ex(kv[0])}: {self.ex(kv[1])}")
                return "{" + ", ".join(items) + "}", 20
            return "{}", 20
        if base == "StringBuilder":
            raise self.fail("StringBuilder (build a list and join it)")
        if base in ("StreamWriter",):
            return self.open_writer(args), 15
        if base == "StreamReader":
            self.use_ctx()
            enc = self.encoding(args[1]) if len(args) > 1 else "utf-8-sig"
            return f'ctx.open_file({self.ex(args[0])}, "r", encoding="{enc}")', 15
        if base in ("UTF8Encoding",):
            bom = bool(args) and self.t(args[0]) == "true"
            return f"__enc:{'utf-8-sig' if bom else 'utf-8'}__", 20
        if base == "DateTime":
            self.imp("datetime")
            return f"datetime({', '.join(self.ex(a) for a in args)})", 20
        if base == "TimeSpan":
            self.imp("timedelta")
            if len(args) == 3:
                h, m, s = (self.ex(a) for a in args)
                return f"timedelta(hours={h}, minutes={m}, seconds={s})", 20
            raise self.fail("TimeSpan constructor")
        if base == "Regex":
            self.imp("re")
            flags = f", {self.ex(args[1])}" if len(args) > 1 else ""
            return f"re.compile({self.ex(args[0])}{flags})", 20
        if base in EXCEPTIONS or base.endswith("Exception"):
            exc = EXCEPTIONS.get(base, "Exception")
            return f"{exc}({', '.join(self.ex(a) for a in args[:1])})", 20
        if base in ("object",):
            return "object()", 20
        if base in ("string", "String") and len(args) == 2:
            return f"{self.wrap(args[0], 15)} * {self.wrap(args[1], 12)}", 11
        raise self.fail(f"new {typ}")

    def x_implicit_object_creation_expression(self, n: Node) -> tuple[str, int]:
        raise self.fail("target-typed new()")

    def x_array_creation_expression(self, n: Node) -> tuple[str, int]:
        init = next((c for c in n.named_children if c.type == "initializer_expression"), None)
        if init is not None:
            return "[" + ", ".join(self.ex(c) for c in init.named_children) + "]", 20
        typ = n.child_by_field_name("type")
        rank = typ.child_by_field_name("rank") if typ is not None else None
        sizes = [c for c in (rank.named_children if rank is not None else [])]
        if len(sizes) == 1:
            el = self.type_text(typ.child_by_field_name("type"))
            zero = "0" if el in NUMERIC else ("False" if el == "bool" else "None")
            return f"[{zero}] * {self.wrap(sizes[0], 12)}", 11
        raise self.fail("array creation")

    def x_implicit_array_creation_expression(self, n: Node) -> tuple[str, int]:
        init = next(c for c in n.named_children if c.type == "initializer_expression")
        return "[" + ", ".join(self.ex(c) for c in init.named_children) + "]", 20

    def x_initializer_expression(self, n: Node) -> tuple[str, int]:
        return "[" + ", ".join(self.ex(c) for c in n.named_children) + "]", 20

    def x_default_expression(self, n: Node) -> tuple[str, int]:
        typ = self.type_text(n.child_by_field_name("type"))
        return ("0" if typ in NUMERIC else "False" if typ == "bool" else "None"), 20

    def encoding(self, n: Node) -> str:
        text = self.ex(n)
        m = re.fullmatch(r"__enc:(.+)__", text)
        if not m:
            raise self.fail("encoding")
        return m.group(1)

    def open_writer(self, args: list[Node], append: str | None = None) -> str:
        self.use_ctx()
        self.facts["writes_file"] = True
        if not args:
            raise self.fail("StreamWriter without a path")
        mode = '"w"'
        if append is not None:
            mode = append
        elif len(args) > 1:
            a = self.t(args[1])
            mode = (
                '"a"'
                if a == "true"
                else '"w"'
                if a == "false"
                else f'"a" if {self.ex(args[1])} else "w"'
            )
        enc = self.encoding(args[2]) if len(args) > 2 else "utf-8"
        return f'ctx.open_file({self.ex(args[0])}, {mode}, encoding="{enc}")'

    def path(self, n: Node) -> str:
        self.use_ctx()
        return f"ctx.path({self.ex(n)})"

    # calls

    def x_invocation_expression(self, n: Node) -> tuple[str, int]:
        fn = n.child_by_field_name("function")
        target_text = (
            self.t(fn.child_by_field_name("expression")).replace(" ", "")
            if fn.type == "member_access_expression"
            else ""
        )
        events = target_text == "ComponentMetaData" or target_text.endswith("Dts.Events")
        args = self.args(n, refs=events)
        if fn.type == "identifier":
            name = self.t(fn)
            if name in self.funcs:
                assert self.fn is not None
                self.fn.calls.add(name)
                return f"⟪{name}⟫({', '.join(self.ex(a) for a in args)})", 15
            raise self.fail(f"call to {name}")
        if fn.type == "generic_name":
            raise self.fail("generic method call")
        if fn.type != "member_access_expression":
            raise self.fail("call")
        target = fn.child_by_field_name("expression")
        name = self.t(fn.child_by_field_name("name"))
        tt = self.t(target).replace(" ", "")
        if target.type == "this_expression" and name in self.funcs:
            assert self.fn is not None
            self.fn.calls.add(name)
            return f"⟪{name}⟫({', '.join(self.ex(a) for a in args)})", 15
        got = self.static_call(tt, name, args, n)
        if got is not None:
            return got
        return self.method_call(target, name, args)

    def static_call(self, tt: str, name: str, args: list[Node], n: Node) -> tuple[str, int] | None:
        a = [self.ex(x) for x in args] if tt in (
            "Math", "Convert", "string", "String", "Console", "Path", "int", "Int32", "long",
            "Int64", "decimal", "Decimal", "double", "Double", "bool", "Boolean", "Directory",
        ) else None  # fmt: skip
        if tt in ("string", "String"):
            assert a is not None
            if name == "IsNullOrEmpty":
                return f"not {self.wrap(args[0], 4)}", 4
            if name == "IsNullOrWhiteSpace":
                return f'not ({a[0]} or "").strip()', 4
            if name == "Join":
                items = args[1:]
                if len(items) == 1:
                    seq = self.ex(items[0])
                    if seq.startswith("list(") and seq.endswith(")") and seq.count("(") == 1:
                        seq = seq[5:-1]
                    et = self.elem_type(self.typeof(items[0]))
                    if et in ("string", "char"):
                        return f"{self.wrap(args[0], 15)}.join({seq})", 15
                    return f"{self.wrap(args[0], 15)}.join(str(x) for x in {seq})", 15
                return (
                    f"{self.wrap(args[0], 15)}.join([{', '.join(self.ex(x) for x in items)}])",
                    15,
                )
            if name == "Format":
                return self.string_format(args), 20
            if name == "Concat":
                body = "".join(p for o in args for p in self.fparts(o))
                return f'f"{body}"', 20
            if name == "Equals":
                return f"{self.wrap(args[0], 6)} == {self.wrap(args[1], 6)}", 5
            raise self.fail(f"string.{name}")
        if tt == "Math":
            assert a is not None
            if name in ("Max", "Min", "Abs"):
                return f"{name.lower()}({', '.join(a)})", 20
            if name in ("Ceiling", "Floor", "Sqrt", "Truncate", "Log10", "Exp"):
                self.imp("math")
                py = {"Ceiling": "ceil", "Floor": "floor", "Truncate": "trunc"}.get(
                    name, name.lower()
                )
                return f"math.{py}({a[0]})", 20
            if name == "Pow":
                return f"{self.wrap(args[0], 14)} ** {self.wrap(args[1], 13)}", 13
            if name == "Round":
                rest = [x for x in a[1:] if not x.startswith("__MidpointRounding")]
                if any(x == "__MidpointRounding.AwayFromZero__" for x in a):
                    self.imp("csrt:round_half_up")
                    return f"round_half_up({', '.join([a[0], *rest])})", 20
                return f"round({', '.join([a[0], *rest])})", 20
            raise self.fail(f"Math.{name}")
        if tt == "Convert":
            assert a is not None
            if name in ("ToInt32", "ToInt64", "ToInt16"):
                if self.typeof(args[0]) in ("double", "float", "decimal"):
                    return f"int(round({a[0]}))", 20
                return f"int({a[0]})", 20
            if name == "ToDecimal":
                self.imp("decimal")
                if self.typeof(args[0]) == "decimal":
                    return self.exp(args[0])
                return f"Decimal(str({a[0]}))", 20
            if name == "ToDouble":
                return f"float({a[0]})", 20
            if name == "ToString":
                if len(args) > 1:
                    return self.to_string(args[0], args[1])
                return f"str({a[0]})", 20
            if name == "ToBoolean":
                return f"bool({a[0]})", 20
            if name == "ToDateTime":
                self.imp("csrt:parse_datetime")
                return f"parse_datetime({a[0]})", 20
            raise self.fail(f"Convert.{name}")
        if tt in (
            "int",
            "Int32",
            "long",
            "Int64",
            "decimal",
            "Decimal",
            "double",
            "Double",
            "bool",
            "Boolean",
        ):
            assert a is not None
            conv = {"int": "int", "Int32": "int", "long": "int", "Int64": "int", "double": "float",
                    "Double": "float", "decimal": "Decimal", "Decimal": "Decimal", "bool": "bool",
                    "Boolean": "bool"}[tt]  # fmt: skip
            if name == "Parse":
                if conv == "Decimal":
                    self.imp("decimal")
                if conv == "bool":
                    return f'{self.wrap(args[0], 15)}.strip().lower() == "true"', 5
                return f"{conv}({a[0]})", 20
            if name == "TryParse":
                raise self.fail("TryParse outside an if or assignment")
            raise self.fail(f"{tt}.{name}")
        if tt == "DateTime":
            self.imp("datetime")
            a = [self.ex(x) for x in args]
            if name == "Parse":
                self.imp("csrt:parse_datetime")
                return f"parse_datetime({a[0]})", 20
            if name == "ParseExact":
                fmt = args[1]
                if fmt.type != "string_literal":
                    raise self.fail("ParseExact with a computed format")
                ds = date_spec(self.string_value(fmt))
                if ds is None:
                    raise self.fail("date format")
                return f"datetime.strptime({a[0]}, {py_str(ds)})", 20
            if name == "DaysInMonth":
                self.imp("calendar")
                return f"calendar.monthrange({a[0]}, {a[1]})[1]", 15
            raise self.fail(f"DateTime.{name}")
        if tt == "TimeSpan" and name.startswith("From"):
            self.imp("timedelta")
            unit = name[4:].lower()
            return f"timedelta({unit}={self.ex(args[0])})", 20
        if tt in ("Console",):
            assert a is not None
            if name in ("WriteLine", "Write"):
                return f"print({', '.join(a)})", 20
        if tt in ("MessageBox", "System.Windows.Forms.MessageBox") and name == "Show":
            self.use_ctx()
            return f"ctx.log({self.ex(args[0])})", 20
        if tt == "ComponentMetaData" or tt.endswith("Dts.Events"):
            self.use_ctx()
            if name == "FireError":
                return f"ctx.error({self.ex(args[2])})", 20
            if name in ("FireInformation", "FireWarning"):
                return f"ctx.log({self.ex(args[2])})", 20
            if name == "FireProgress":
                return f"ctx.log({self.ex(args[0])})", 20
            raise self.fail(f"{tt}.{name}")
        if tt == "Dts" and name == "Log":
            self.use_ctx()
            return f"ctx.log({self.ex(args[0])})", 20
        if tt == "Regex":
            self.imp("re")
            a = [self.ex(x) for x in args]
            flags = (
                f", flags={a[-1]}"
                if len(args) > 2 and name != "Replace" or (name == "Replace" and len(args) > 3)
                else ""
            )
            if name == "IsMatch":
                return f"re.search({a[1]}, {a[0]}{flags}) is not None", 5
            if name == "Match":
                return f"re.search({a[1]}, {a[0]}{flags})", 15
            if name == "Matches":
                return f"list(re.finditer({a[1]}, {a[0]}{flags}))", 20
            if name == "Replace":
                rep = self.regex_replacement(args[2])
                return f"re.sub({a[1]}, {rep}, {a[0]}{flags})", 15
            if name == "Split":
                return f"re.split({a[1]}, {a[0]}{flags})", 15
            raise self.fail(f"Regex.{name}")
        if tt == "File":
            self.use_ctx()
            self.facts["writes_file"] = self.facts["writes_file"] or name.startswith(
                ("Write", "Append")
            )
            a = [self.ex(x) for x in args]
            if name == "Exists":
                self.imp("os")
                return f"os.path.exists({self.path(args[0])})", 15
            if name == "WriteAllText":
                return f"ctx.write_file({', '.join(a[:2])})", 15
            if name == "AppendAllText":
                return f"ctx.write_file({', '.join(a[:2])}, append=True)", 15
            if name == "WriteAllLines":
                return f'ctx.write_file({a[0]}, "".join(f"{{x}}\\n" for x in {a[1]}))', 15
            if name == "ReadAllText":
                return f"ctx.read_file({a[0]})", 15
            if name == "ReadAllLines":
                return f"ctx.read_file({a[0]}).splitlines()", 15
            if name == "Delete":
                self.imp("os")
                return f"os.remove({self.path(args[0])})", 15
            if name in ("Copy", "Move"):
                self.imp("shutil")
                fn = "copyfile" if name == "Copy" else "move"
                return f"shutil.{fn}({self.path(args[0])}, {self.path(args[1])})", 15
            if name == "CreateText":
                return self.open_writer(args[:1], '"w"'), 15
            if name == "AppendText":
                return self.open_writer(args[:1], '"a"'), 15
            raise self.fail(f"File.{name}")
        if tt == "Directory":
            self.imp("os")
            if name == "Exists":
                return f"os.path.isdir({self.path(args[0])})", 15
            if name == "CreateDirectory":
                return f"os.makedirs({self.path(args[0])}, exist_ok=True)", 15
            if name == "GetFiles":
                self.imp("glob")
                pattern = self.ex(args[1]) if len(args) > 1 else '"*"'
                return f"sorted(glob.glob(os.path.join({self.path(args[0])}, {pattern})))", 20
            raise self.fail(f"Directory.{name}")
        if tt == "Path":
            self.imp("os")
            assert a is not None
            if name == "Combine":
                return f"os.path.join({', '.join(a)})", 15
            if name == "GetDirectoryName":
                return f"os.path.dirname({self.path(args[0])})", 15
            if name == "GetFileName":
                return f"os.path.basename({self.path(args[0])})", 15
            if name == "GetExtension":
                return f"os.path.splitext({a[0]})[1]", 15
            if name == "GetFileNameWithoutExtension":
                return f"os.path.splitext(os.path.basename({self.path(args[0])}))[0]", 15
            raise self.fail(f"Path.{name}")
        if tt == "Guid" and name == "NewGuid":
            self.imp("uuid")
            return "uuid.uuid4()", 15
        if tt == "base" and name in (
            "PreExecute", "PostExecute", "CreateNewOutputRows", "AcquireConnections",
            "ReleaseConnections",
        ):  # fmt: skip
            return "", 20
        if tt in self.buffers:
            raise self.fail(f"{tt}.{name} inside an expression")
        return None

    def regex_replacement(self, n: Node) -> str:
        if n.type in ("string_literal", "verbatim_string_literal"):
            v = self.string_value(n)
            v = re.sub(r"\$(\d+)", r"\\\1", v).replace("$$", "$")
            return py_str(v)
        return self.ex(n)

    def string_format(self, args: list[Node]) -> str:
        fmt = args[0]
        if fmt.type not in ("string_literal", "verbatim_string_literal"):
            raise self.fail("string.Format with a computed format")
        text = self.string_value(fmt)
        vals = args[1:]
        out = ""
        pos = 0
        for m in re.finditer(r"\{\{|\}\}|\{(\d+)(,-?\d+)?(?::([^}]*))?\}", text):
            out += _fstring_text(text[pos : m.start()])
            pos = m.end()
            if m.group(0) in ("{{", "}}"):
                out += m.group(0)
                continue
            i = int(m.group(1))
            if i >= len(vals):
                raise self.fail("string.Format index")
            expr = self.ex(vals[i])
            spec = ""
            if m.group(3):
                f = m.group(3)
                if self.typeof(vals[i]) == "DateTime" or re.search(r"yy|dd|HH", f):
                    ds = date_spec(f)
                    if ds is None:
                        raise self.fail("date format")
                    spec = ds
                else:
                    ns = number_spec(f)
                    if ns is None:
                        self.imp("csrt:cs_format")
                        expr = f"cs_format({expr}, {py_str(f)})"
                    else:
                        spec = ns
            if m.group(2):
                w = m.group(2)[1:]
                spec = (("<" + w[1:]) if w.startswith("-") else (">" + w)) + spec
            if expr.startswith("{"):
                expr = " " + expr
            out += "{" + expr + (":" + spec if spec else "") + "}"
        out += _fstring_text(text[pos:])
        return f'f"{out}"'

    def to_string(self, obj: Node, fmt: Node | None) -> tuple[str, int]:
        if fmt is None:
            if self.stringy(obj):
                return self.exp(obj)
            return f"str({self.ex(obj)})", 20
        if fmt.type not in ("string_literal", "verbatim_string_literal"):
            raise self.fail("ToString with a computed format")
        f = self.string_value(fmt)
        if self.typeof(obj) == "DateTime" or re.search(r"yy|dd|HH|MM", f):
            ds = date_spec(f)
            if ds is None:
                raise self.fail(f"date format {f!r}")
            return f"{self.wrap(obj, 15)}.strftime({py_str(ds)})", 15
        ns = number_spec(f)
        if ns is None:
            self.imp("csrt:cs_format")
            return f"cs_format({self.ex(obj)}, {py_str(f)})", 20
        return f'f"{{{self.ex(obj)}:{ns}}}"', 20

    def method_call(self, target: Node, name: str, args: list[Node]) -> tuple[str, int]:
        typ = self.typeof(target)
        tt = self.t(target)
        if tt == "Connections" or (
            target.type == "member_access_expression"
            and self.t(target.child_by_field_name("expression")) == "Connections"
        ):
            if name == "AcquireConnection":
                return self.exp(target)
        if target.type == "element_access_expression" and name == "AcquireConnection":
            return self.exp(target)
        obj = self.wrap(target, 15)
        a = [self.ex(x) for x in args]
        if name == "ToString":
            fmt = next(
                (x for x in args if self.t(x) not in ("CultureInfo.InvariantCulture",)), None
            )
            return self.to_string(target, fmt if args else None)
        if name == "Equals" and args:
            if len(args) > 1 and "IgnoreCase" in self.t(args[1]):
                return f"{obj}.lower() == {self.wrap(args[0], 15)}.lower()", 5
            return f"{obj} == {self.wrap(args[0], 6)}", 5
        if name == "GetType":
            raise self.fail("GetType")
        # files
        if typ in ("StreamWriter", "TextWriter") or name in ("WriteLine",):
            if name == "WriteLine":
                if not args:
                    return f'{obj}.write("\\n")', 15
                if args[0].type in ("string_literal", "verbatim_string_literal"):
                    return f"{obj}.write({py_str(self.string_value(args[0]) + chr(10))})", 15
                if args[0].type == "interpolated_string_expression" or (
                    args[0].type == "binary_expression" and self.typeof(args[0]) == "string"
                ):
                    body = (
                        "".join(self.fparts(args[0]))
                        if args[0].type == "interpolated_string_expression"
                        else None
                    )
                    if body is not None:
                        return f'{obj}.write(f"{body}\\n")', 15
                if self.stringy(args[0]):
                    return f'{obj}.write({self.wrap(args[0], 11)} + "\\n")', 15
                return f'{obj}.write(f"{{{a[0]}}}\\n")', 15
            if name == "Write":
                return (
                    f"{obj}.write({a[0]})" if self.stringy(args[0]) else f"{obj}.write(str({a[0]}))"
                ), 15
            if name in ("Flush", "Close", "Dispose"):
                return f"{obj}.{'flush' if name == 'Flush' else 'close'}()", 15
        if typ == "StreamReader":
            if name == "ReadToEnd":
                return f"{obj}.read()", 15
            if name in ("Close", "Dispose"):
                return f"{obj}.close()", 15
            raise self.fail(f"StreamReader.{name}")
        # strings
        str_like = typ in ("string", "char") or (typ is None and name in (
            "Trim", "TrimStart", "TrimEnd", "ToUpper", "ToLower", "ToUpperInvariant",
            "ToLowerInvariant", "Substring", "StartsWith", "EndsWith", "PadLeft", "PadRight",
            "Split", "IndexOf", "LastIndexOf", "Replace",
        ))  # fmt: skip
        if str_like:
            if name in ("Trim", "TrimStart", "TrimEnd"):
                py = {"Trim": "strip", "TrimStart": "lstrip", "TrimEnd": "rstrip"}[name]
                chars = "".join(self.string_value(x) for x in args if x.type == "character_literal")
                if len(chars) != len(args):
                    raise self.fail(f"{name} with these arguments")
                return f"{obj}.{py}({py_str(chars) if chars else ''})", 15
            if name in ("ToUpper", "ToUpperInvariant"):
                return f"{obj}.upper()", 15
            if name in ("ToLower", "ToLowerInvariant"):
                return f"{obj}.lower()", 15
            if name == "Substring":
                if len(a) == 1:
                    return f"{obj}[{a[0]}:]", 15
                start = a[0]
                end = (
                    a[1] if start == "0" else f"{self.wrap(args[0], 10)} + {self.wrap(args[1], 11)}"
                )
                return f"{obj}[{start if start != '0' else ''}:{end}]", 15
            if name == "Replace":
                return f"{obj}.replace({a[0]}, {a[1]})", 15
            if name == "Contains":
                return f"{self.wrap(args[0], 6)} in {self.wrap(target, 6)}", 5
            if name in ("StartsWith", "EndsWith"):
                if len(args) > 1 and "IgnoreCase" in self.t(args[1]):
                    return f"{obj}.lower().{name.lower()}({self.wrap(args[0], 15)}.lower())", 15
                return f"{obj}.{name.lower()}({a[0]})", 15
            if name in ("IndexOf", "LastIndexOf"):
                if len(args) != 1:
                    raise self.fail(f"{name} with a start index")
                return f"{obj}.{'find' if name == 'IndexOf' else 'rfind'}({a[0]})", 15
            if name in ("PadLeft", "PadRight"):
                py = "rjust" if name == "PadLeft" else "ljust"
                return f"{obj}.{py}({', '.join(a)})", 15
            if name == "Split":
                return self.split(obj, args), 15
            if name == "ToCharArray":
                return f"list({self.ex(target)})", 20
            if name == "Insert":
                return f"{obj}[:{a[0]}] + {a[1]} + {obj}[{a[0]}:]", 10
            if name == "Remove":
                if len(a) == 1:
                    return f"{obj}[:{a[0]}]", 15
                return (
                    f"{obj}[:{a[0]}] + {obj}[{self.wrap(args[0], 10)} + {self.wrap(args[1], 11)}:]",
                    10,
                )
            if name == "CompareTo":
                raise self.fail("CompareTo")
        # regex objects
        if typ == "Regex":
            if name == "IsMatch":
                return f"{obj}.search({a[0]}) is not None", 5
            if name == "Match":
                return f"{obj}.search({a[0]})", 15
            if name == "Replace":
                return f"{obj}.sub({self.regex_replacement(args[1])}, {a[0]})", 15
        # dates
        if typ == "DateTime" or name in ("AddDays", "AddHours", "AddMinutes", "AddSeconds"):
            if name in ("AddDays", "AddHours", "AddMinutes", "AddSeconds", "AddMilliseconds"):
                self.imp("timedelta")
                unit = name[3:].lower()
                return f"{self.wrap(target, 10)} + timedelta({unit}={a[0]})", 10
            if name in ("AddMonths", "AddYears"):
                self.imp("csrt:add_months")
                n = a[0] if name == "AddMonths" else f"12 * {self.wrap(args[0], 11)}"
                return f"add_months({self.ex(target)}, {n})", 20
            if name == "Subtract":
                return f"{self.wrap(target, 10)} - {self.wrap(args[0], 11)}", 10
        # collections
        if name in ("Add", "Remove", "Clear", "Contains", "ContainsKey", "ContainsValue",
                    "AddRange", "Insert", "RemoveAt", "Sort", "Reverse", "IndexOf",
                    "TryGetValue", "Enqueue", "Dequeue", "Push", "Pop", "Peek"):  # fmt: skip
            return self.collection_call(target, obj, typ, name, args, a)
        linq = self.linq(target, typ, name, args)
        if linq is not None:
            return linq
        raise self.fail(f"method {name}")

    def split(self, obj: str, args: list[Node]) -> str:
        seps: list[str] = []
        drop_empty = False
        for x in args:
            if x.type in ("character_literal", "string_literal", "verbatim_string_literal"):
                seps.append(self.string_value(x))
            elif x.type in ("array_creation_expression", "implicit_array_creation_expression"):
                init = next(c for c in x.named_children if c.type == "initializer_expression")
                for c in init.named_children:
                    if c.type not in ("character_literal", "string_literal"):
                        raise self.fail("Split separators")
                    seps.append(self.string_value(c))
            elif "RemoveEmptyEntries" in self.t(x):
                drop_empty = True
            elif "StringSplitOptions" in self.t(x):
                continue
            else:
                raise self.fail("Split arguments")
        if not seps:
            base = f"{obj}.split()"
            return base
        if len(seps) == 1:
            base = f"{obj}.split({py_str(seps[0])})"
        else:
            self.imp("re")
            pattern = "|".join(re.escape(s) for s in seps)
            base = f"re.split({py_str(pattern)}, {obj})"
        return f"[p for p in {base} if p]" if drop_empty else base

    def collection_call(
        self, target: Node, obj: str, typ: str | None, name: str, args: list[Node], a: list[str]
    ) -> tuple[str, int]:
        is_dict = self.is_dict(typ)
        is_set = self.is_set(typ)
        if name == "Add":
            if len(a) == 2 or is_dict:
                if is_dict:
                    self.facts["dict_writes"] = True
                return f"{obj}[{a[0]}] = {a[1]}", 0
            return (f"{obj}.add({a[0]})" if is_set else f"{obj}.append({a[0]})"), 15
        if name == "AddRange":
            return f"{obj}.extend({a[0]})", 15
        if name == "Clear":
            return f"{obj}.clear()", 15
        if name in ("Contains", "ContainsKey"):
            self.facts["dict_reads"] += 1 if (is_dict or name == "ContainsKey") else 0
            return f"{self.wrap(args[0], 6)} in {self.wrap(target, 6)}", 5
        if name == "ContainsValue":
            return f"{self.wrap(args[0], 6)} in {obj}.values()", 5
        if name == "Remove":
            if is_dict:
                return f"{obj}.pop({a[0]}, None)", 15
            if is_set:
                return f"{obj}.discard({a[0]})", 15
            return f"{obj}.remove({a[0]})", 15
        if name == "RemoveAt":
            return f"del {obj}[{a[0]}]", 0
        if name == "Insert":
            return f"{obj}.insert({a[0]}, {a[1]})", 15
        if name == "Sort" and not args:
            return f"{obj}.sort()", 15
        if name == "Reverse" and not args:
            return f"{obj}.reverse()", 15
        if name == "IndexOf":
            return f"{obj}.index({a[0]}) if {self.wrap(args[0], 6)} in {obj} else -1", 1
        if name in ("Enqueue", "Push"):
            return f"{obj}.append({a[0]})", 15
        if name == "Dequeue":
            return f"{obj}.pop(0)", 15
        if name == "Pop":
            return f"{obj}.pop()", 15
        if name == "Peek":
            return f"{obj}[-1]" if typ and typ.startswith("Stack") else f"{obj}[0]", 15
        raise self.fail(f"{name} here")

    def linq(
        self, target: Node, typ: str | None, name: str, args: list[Node]
    ) -> tuple[str, int] | None:
        el = self.elem_type(typ)
        src = self.ex(target)
        if name in ("ToList", "ToArray") and not args:
            if (src.startswith("[") and src.endswith("]")) or src.startswith(("sorted(", "list(")):
                return src, 20
            return f"list({src})", 20
        if name == "ToDictionary" and len(args) == 2:
            v, k = self.comprehension(args[0], el)
            v2, val = self.comprehension(args[1], el)
            val = re.sub(rf"\b{re.escape(v2)}\b", v, val)
            return f"{{{k}: {val} for {v} in {src}}}", 20
        if name == "ToHashSet":
            return f"set({src})", 20
        if name == "Where":
            v, body = self.comprehension(args[0], el)
            return f"[{v} for {v} in {src} if {body}]", 20
        if name == "Select":
            m = re.fullmatch(r"\[(\w+) for \1 in (.+) if (.+)\]", src)
            v, body = self.comprehension(args[0], el)
            if m and m.group(1) == v:
                return f"[{body} for {v} in {m.group(2)} if {m.group(3)}]", 20
            return f"[{body} for {v} in {src}]", 20
        if name in ("Any", "All"):
            if not args:
                return (f"len({src}) > 0" if name == "Any" else "True"), 5
            v, body = self.comprehension(args[0], el)
            return f"{name.lower()}({body} for {v} in {src})", 20
        if name == "Count":
            if not args:
                return f"len({src})", 20
            v, body = self.comprehension(args[0], el)
            return f"sum(1 for {v} in {src} if {body})", 20
        if name in ("Sum", "Min", "Max", "Average"):
            fn = {"Average": "statistics.mean"}.get(name, name.lower())
            if name == "Average":
                self.imp("statistics")
            if not args:
                return f"{fn}({src})", 20
            v, body = self.comprehension(args[0], el)
            return f"{fn}({body} for {v} in {src})", 20
        if name in ("First", "FirstOrDefault", "Last", "LastOrDefault", "Single"):
            seq = src
            if args:
                v, body = self.comprehension(args[0], el)
                seq = f"[{v} for {v} in {src} if {body}]"
            if name in ("First", "Single"):
                return f"{seq}[0]", 15
            if name == "Last":
                return f"{seq}[-1]", 15
            idx = "0" if name == "FirstOrDefault" else "-1"
            return f"({seq} or [None])[{idx}]", 15
        if name in ("OrderBy", "OrderByDescending"):
            v, body = self.comprehension(args[0], el)
            rev = ", reverse=True" if name == "OrderByDescending" else ""
            return f"sorted({src}, key=lambda {v}: {body}{rev})", 20
        if name == "Distinct" and not args:
            return f"list(dict.fromkeys({src}))", 20
        if name == "GroupBy" and len(args) == 1:
            v, body = self.comprehension(args[0], el)
            self.imp("csrt:group_by")
            return f"group_by({src}, lambda {v}: {body})", 20
        if name in ("Skip", "Take"):
            n = self.ex(args[0])
            return (f"{src}[{n}:]" if name == "Skip" else f"{src}[:{n}]"), 15
        if name == "Concat" and len(args) == 1:
            return f"{self.wrap(target, 10)} + list({self.ex(args[0])})", 10
        return None

    # statements

    def stmts(self, n: Node, ind: int) -> list[str]:
        """Lines for a statement or a block (at least `pass`)."""
        items = n.named_children if n.type == "block" else [n]
        return self.block_of(items, ind)

    def block_of(self, stmts: list[Node], ind: int) -> list[str]:
        out: list[str] = []
        prev: Node | None = None
        for s in stmts:
            if (
                s.type == "comment"
                and prev is not None
                and prev.type != "comment"
                and s.start_point[0] == prev.end_point[0]
                and out
                and not out[-1].rstrip().endswith(":")
                and "#" not in out[-1]
            ):
                out[-1] += "  " + self.comment(s, 0)[0]
                prev = s
                continue
            lines = self.stmt_safe(s, ind)
            if (
                lines
                and out
                and lines == out[-len(lines) :]
                and lines[-1].strip().endswith(".close()")
            ):
                lines = []
            pad = "    " * ind
            if (
                out
                and out[-1].startswith(pad + "raise")
                and lines[:1]
                and (lines[0].startswith(pad + "return"))
            ):
                lines = []
            out += lines
            prev = s
        if not any(not ln.strip().startswith("#") for ln in out):
            out.append("    " * ind + "pass")
        return out

    def stmt_safe(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        if n.type == "comment":
            return self.comment(n, ind)
        if n.type.startswith("preproc"):
            return []
        if n.type in ("empty_statement",):
            return []
        if n.type == "block":
            return [ln for c in n.named_children for ln in self.stmt_safe(c, ind)]
        self.total += 1
        saved = (len(self.todos), set(self.imports), self.uid)
        try:
            return self.stmt(n, ind)
        except Untranslatable as e:
            del self.todos[saved[0] :]
            inner = sum(1 for _ in self.walk_statements(n)) - 1
            self.total += inner
            self.failed += inner + 1
            text_lines = self.source_lines(n) or [""]
            self.todos.append(Todo(self.line(n), text_lines[0], str(e)))
            out = [f"{pad}# {self.mark}: {text_lines[0]}  ({e})"]
            out += [f"{pad}#     {ln}" for ln in text_lines[1:30]]
            if len(text_lines) > 30:
                out.append(f"{pad}#     ...")
            return out

    def walk_statements(self, n: Node):  # noqa: ANN201
        if n.type in STATEMENTS:
            yield n
        for c in n.named_children:
            yield from self.walk_statements(c)

    def comment(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        text = self.t(n)
        if text.startswith("//"):
            body = text[2:]
            if body.startswith("/"):
                body = body.lstrip("/")
            return [f"{pad}#{body.rstrip()}" if body.startswith(" ") else f"{pad}# {body.rstrip()}"]
        lines = text[2:-2].splitlines()
        return [f"{pad}# {ln.strip().lstrip('*').strip()}".rstrip() for ln in lines if ln.strip()]

    def stmt(self, n: Node, ind: int) -> list[str]:
        handler = getattr(self, "s_" + n.type, None)
        if handler is None:
            raise self.fail(f"{n.type.replace('_', ' ')}")
        return handler(n, ind)

    def s_local_declaration_statement(self, n: Node, ind: int) -> list[str]:
        decl = next(c for c in n.named_children if c.type == "variable_declaration")
        if any(self.t(c) == "const" for c in n.children if c.type == "modifier"):
            pass
        return self.declaration(decl, ind)

    def declaration(self, decl: Node, ind: int, module: bool = False) -> list[str]:
        pad = "    " * ind
        typ = self.type_text(decl.child_by_field_name("type"))
        out = []
        for d in decl.named_children:
            if d.type != "variable_declarator":
                continue
            name = self.t(d.child_by_field_name("name"))
            init = self.initializer(d)
            vtyp = typ or (self.typeof(init) if init is not None else None)
            if init is not None and init.type == "invocation_expression":
                vtyp = vtyp or self.typeof(init)
            value = self.ex(init) if init is not None else self.default_value(typ)
            if value.startswith("__"):
                raise self.fail("value")
            py = self.declare(name, vtyp) if not module else None
            out.append(f"{pad}{py} = {value}")
        return out

    def initializer(self, d: Node) -> Node | None:
        seen_eq = False
        for c in d.children:
            if c.type == "=":
                seen_eq = True
            elif seen_eq and c.is_named:
                if c.type == "equals_value_clause":
                    return c.named_children[0]
                return c
        for c in d.named_children:
            if c.type == "equals_value_clause":
                return c.named_children[0]
        return None

    def default_value(self, typ: str | None) -> str:
        if typ in NUMERIC:
            return "0"
        if typ == "bool":
            return "False"
        return "None"

    def s_expression_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        e = n.named_children[0]
        if e.type == "assignment_expression":
            return self.assignment(e, ind)
        if e.type in ("postfix_unary_expression", "prefix_unary_expression"):
            text = self.t(e)
            op = "+=" if "++" in text else "-=" if "--" in text else None
            if op is None:
                raise self.fail("expression statement")
            target = e.named_children[0]
            return [f"{pad}{self.target(target)} {op} 1"]
        if e.type == "invocation_expression":
            special = self.special_call_stmt(e, ind)
            if special is not None:
                return special
            text = self.ex(e)
            if not text:
                return []
            if text.startswith("__result:"):
                return []
            return [f"{pad}{text}"]
        raise self.fail("expression statement")

    def special_call_stmt(self, e: Node, ind: int) -> list[str] | None:
        pad = "    " * ind
        fn = e.child_by_field_name("function")
        if fn.type != "member_access_expression":
            return None
        target = self.t(fn.child_by_field_name("expression"))
        name = self.t(fn.child_by_field_name("name"))
        if target in self.buffers or (target.endswith("Buffer") and name == "AddRow"):
            var = self.buffers.get(target) or self.buffer_var(target)
            self.use_ctx()
            if name == "AddRow":
                out_name = self.output_name(target)
                arg = f"{py_str(out_name)}" if out_name else ""
                self.scopes[-1][target] = (var, "OutputRow")
                return [f"{pad}{var} = ctx.add_row({arg})"]
            if name in ("SetEndOfRowset",):
                return []
            raise self.fail(f"{target}.{name}")
        if name == "TryGetValue":
            raise self.fail("TryGetValue outside an if")
        return None

    def buffer_var(self, target: str) -> str:
        base = target[: -len("Buffer")] if target.endswith("Buffer") else target
        var = snake(base)
        self.buffers[target] = var
        return var

    def output_name(self, target: str) -> str | None:
        """None for the step's main output, else the output name (extra outputs)."""
        base = target[: -len("Buffer")]
        main = getattr(self, "main_output", None)
        if main is None or ssis_ident(main).lower() == base.lower():
            return None
        return base

    def target(self, n: Node) -> str:
        if n.type == "identifier":
            name = self.t(n)
            got = self.lookup(name)
            if got is None:
                raise self.fail(f"unknown name {name}")
            if got[2] == "field" and self.fn is not None:
                self.fn.globals_.add(got[0])
                self.facts["stateful"] = True
            return got[0]
        if n.type == "member_access_expression":
            obj = n.child_by_field_name("expression")
            name = self.t(n.child_by_field_name("name"))
            if obj.type == "this_expression":
                return self.target(n.child_by_field_name("name"))
            ot = self.t(obj)
            if ot == self.row_param:
                self.facts["row_sets"] += 1
                if name.endswith("_IsNull"):
                    raise self.fail("setting _IsNull (assign None instead)")
                return f"row[{py_str(self.column(name))}]"
            if ot in self.buffers:
                return f"{self.buffers[ot]}[{py_str(name)}]"
            if ot == "Variables":
                self.use_ctx()
                return f"ctx.vars[{py_str(name)}]"
            if ot == "Dts" and name == "TaskResult":
                return "__taskresult__"
        if n.type == "element_access_expression":
            return self.ex(n)
        text, p = self.exp(n)
        if p < 15:
            raise self.fail("assignment target")
        return text

    def assignment(self, e: Node, ind: int) -> list[str]:
        pad = "    " * ind
        op = self.t(e.child_by_field_name("operator"))
        left = e.child_by_field_name("left")
        right = e.child_by_field_name("right")
        if left.type == "member_access_expression" and self.t(left).replace(" ", "").endswith(
            "_IsNull"
        ):
            obj = self.t(left.child_by_field_name("expression"))
            col = self.t(left.child_by_field_name("name"))[: -len("_IsNull")]
            if right.type == "boolean_literal" and self.t(right) == "true":
                if obj == self.row_param:
                    self.facts["row_sets"] += 1
                    return [f"{pad}row[{py_str(self.column(col))}] = None"]
                if obj in self.buffers:
                    return [f"{pad}{self.buffers[obj]}[{py_str(col)}] = None"]
            raise self.fail("setting _IsNull")
        tgt = self.target(left)
        if tgt == "__taskresult__":
            value = self.ex(right)
            if "Failure" in value:
                return [f'{pad}raise RuntimeError("the script task reported failure")']
            return [f"{pad}# Dts.TaskResult = {self.t(right)}"]
        if op == "??=":
            return [f"{pad}if {tgt} is None:", f"{pad}    {tgt} = {self.ex(right)}"]
        value = self.ex(right)
        if value.startswith("__"):
            raise self.fail("value")
        if op in ("=", "+=", "-=", "*=", "/=", "%=", "|=", "&=", "^=", "<<=", ">>="):
            if op == "+=" and self.typeof(left) == "string" and not self.stringy(right):
                value = f"str({value})"
            if op == "/=" and self.typeof(left) in INTEGRAL and self.typeof(right) in INTEGRAL:
                op = "//="
            return [f"{pad}{tgt} {op} {value}"]
        raise self.fail(f"operator {op}")

    def s_if_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        out: list[str] = []
        cond_node = n.child_by_field_name("condition")
        pre, cond = self.condition(cond_node, ind)
        out += pre
        out.append(f"{pad}if {cond}:")
        out += self.stmts(n.child_by_field_name("consequence"), ind + 1)
        alt = n.child_by_field_name("alternative")
        while alt is not None:
            if alt.type == "if_statement":
                pre2, c2 = self.condition(alt.child_by_field_name("condition"), ind)
                if pre2:
                    out.append(f"{pad}else:")
                    out += self.stmts(alt, ind + 1)
                    break
                out.append(f"{pad}elif {c2}:")
                out += self.stmts(alt.child_by_field_name("consequence"), ind + 1)
                alt = alt.child_by_field_name("alternative")
            else:
                out.append(f"{pad}else:")
                out += self.stmts(alt, ind + 1)
                break
        return out

    def condition(self, n: Node, ind: int) -> tuple[list[str], str]:
        """(statements before, condition) — TryGetValue / TryParse become two steps."""
        pad = "    " * ind
        neg = False
        inner = n
        if n.type == "prefix_unary_expression" and self.t(n).startswith("!"):
            neg, inner = True, n.named_children[0]
        if inner.type == "invocation_expression":
            fn = inner.child_by_field_name("function")
            if fn.type == "member_access_expression":
                name = self.t(fn.child_by_field_name("name"))
                al = inner.child_by_field_name("arguments")
                raw = [a for a in al.named_children if a.type == "argument"]
                if name == "TryGetValue" and len(raw) == 2:
                    target = fn.child_by_field_name("expression")
                    key = self.ex(raw[0].named_children[-1])
                    out_name, out_type = self.out_arg(raw[1])
                    vt = self.dict_types(self.typeof(target))[1] or out_type
                    py = (
                        self.declare(out_name, vt)
                        if out_name not in [k for s in self.scopes for k in s]
                        else self.lookup(out_name)[0]
                    )
                    d = self.wrap(target, 15)
                    self.facts["dict_reads"] += 1
                    return [f"{pad}{py} = {d}.get({key})"], (
                        f"{key} not in {d}" if neg else f"{key} in {d}"
                    )
                tt = self.t(fn.child_by_field_name("expression"))
                if name == "TryParse" and len(raw) == 2:
                    helper = {"int": "try_int", "Int32": "try_int", "long": "try_int",
                              "decimal": "try_decimal", "Decimal": "try_decimal",
                              "double": "try_float", "Double": "try_float",
                              "DateTime": "try_datetime"}.get(tt)  # fmt: skip
                    if helper is None:
                        raise self.fail(f"{tt}.TryParse")
                    self.imp(f"csrt:{helper}")
                    out_name, _ = self.out_arg(raw[1])
                    known = self.lookup(out_name)
                    py = known[0] if known else self.declare(out_name, tt.lower())
                    ok = self.declare(self.uniq("parsed"), "bool")
                    src = self.ex(raw[0].named_children[-1])
                    return [f"{pad}{ok}, {py} = {helper}({src})"], (f"not {ok}" if neg else ok)
        return [], self.ex(n)

    def out_arg(self, arg: Node) -> tuple[str, str | None]:
        text = self.t(arg).strip()
        m = re.match(r"out\s+(?:(var|[\w<>,\[\]\s]+?)\s+)?(\w+)$", text)
        if not m:
            raise self.fail("out argument")
        typ = m.group(1)
        return m.group(2), (None if typ in (None, "var") else typ.replace(" ", ""))

    def s_while_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        pre, cond = self.condition(n.child_by_field_name("condition"), ind)
        if pre:
            raise self.fail("TryParse in a loop condition")
        return [f"{pad}while {cond}:"] + self.stmts(n.child_by_field_name("body"), ind + 1)

    def s_do_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        body = self.stmts(n.child_by_field_name("body"), ind + 1)
        if any(re.match(r"\s*continue\b", ln) for ln in body):
            raise self.fail("continue in a do-while loop")
        cond = self.ex(n.child_by_field_name("condition"))
        return [f"{pad}while True:"] + body + [f"{pad}    if not ({cond}):", f"{pad}        break"]

    def s_for_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        init = n.child_by_field_name("initializer")
        cond = n.child_by_field_name("condition")
        upd = n.child_by_field_name("update")
        body = n.child_by_field_name("body")
        simple = self.simple_range(init, cond, upd, body)
        if simple is not None:
            var, typ, rng = simple
            self.scopes.append({})
            try:
                py = self.declare(var, typ)
                return [f"{pad}for {py} in {rng}:"] + self.stmts(body, ind + 1)
            finally:
                self.scopes.pop()
        out: list[str] = []
        self.scopes.append({})
        try:
            if init is not None:
                if init.type == "variable_declaration":
                    out += self.declaration(init, ind)
                else:
                    out += self.s_expression_statement(_Wrap(init), ind)  # type: ignore[arg-type]
            c = self.ex(cond) if cond is not None else "True"
            inner = self.stmts(body, ind + 1)
            if any(re.match(r"\s*continue\b", ln) for ln in inner):
                raise self.fail("continue in a for loop that is not a simple range")
            step = self.s_expression_statement(_Wrap(upd), ind + 1) if upd is not None else []
            return out + [f"{pad}while {c}:"] + inner + step
        finally:
            self.scopes.pop()

    def simple_range(
        self, init: Node | None, cond: Node | None, upd: Node | None, body: Node
    ) -> tuple[str, str | None, str] | None:
        if init is None or init.type != "variable_declaration" or cond is None or upd is None:
            return None
        decls = [d for d in init.named_children if d.type == "variable_declarator"]
        if len(decls) != 1:
            return None
        var = self.t(decls[0].child_by_field_name("name"))
        start_node = self.initializer(decls[0])
        if start_node is None or cond.type != "binary_expression":
            return None
        if self.t(cond.child_by_field_name("left")) != var:
            return None
        op = self.t(cond.child_by_field_name("operator"))
        ut = self.t(upd).replace(" ", "")
        if ut in (f"{var}++", f"++{var}", f"{var}+=1"):
            step = 1
        elif ut in (f"{var}--", f"--{var}", f"{var}-=1"):
            step = -1
        else:
            return None
        if re.search(rf"\b{re.escape(var)}\s*(=[^=]|\+\+|--|\+=|-=)", self.t(body)):
            return None
        start = self.ex(start_node)
        bound_node = cond.child_by_field_name("right")
        bound = self.ex(bound_node)
        if step == 1 and op == "<":
            rng = f"range({bound})" if start == "0" else f"range({start}, {bound})"
        elif step == 1 and op == "<=":
            end = str(int(bound) + 1) if bound.isdigit() else f"{self.wrap(bound_node, 10)} + 1"
            rng = f"range({start}, {end})"
        elif step == -1 and op == ">=":
            end = (
                str(int(bound) - 1)
                if bound.lstrip("-").isdigit()
                else f"{self.wrap(bound_node, 10)} - 1"
            )
            rng = f"range({start}, {end}, -1)"
        elif step == -1 and op == ">":
            rng = f"range({start}, {bound}, -1)"
        else:
            return None
        typ = self.type_text(init.child_by_field_name("type")) or "int"
        return var, typ, rng

    def s_foreach_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        left = n.child_by_field_name("left")
        right = n.child_by_field_name("right")
        typ = self.type_text(n.child_by_field_name("type"))
        src_t = self.typeof(right)
        src = self.ex(right)
        self.scopes.append({})
        try:
            if left.type != "identifier":
                raise self.fail("foreach deconstruction")
            name = self.t(left)
            if self.is_dict(src_t) and (typ is None or typ.startswith("KeyValuePair")):
                k, v = self.dict_types(src_t)
                kp = self.declare(name, f"KeyValuePair<{k},{v}>")
                return [f"{pad}for {kp} in {self.wrap(right, 15)}.items():"] + self.stmts(
                    n.child_by_field_name("body"), ind + 1
                )
            py = self.declare(name, typ or self.elem_type(src_t))
            return [f"{pad}for {py} in {src}:"] + self.stmts(n.child_by_field_name("body"), ind + 1)
        finally:
            self.scopes.pop()

    def s_switch_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        value = self.ex(n.child_by_field_name("value"))
        body = n.child_by_field_name("body")
        out: list[str] = []
        first = True
        default: list[Node] | None = None
        carry: list[str] = []
        for sec in body.named_children:
            if sec.type == "comment":
                continue
            labels: list[str] = carry
            carry = []
            is_default = False
            stmts: list[Node] = []
            for c in sec.named_children:
                if c.type == "constant_pattern":
                    labels.append(self.ex(c.named_children[0]))
                elif c.type in ("switch_label", "case_switch_label"):
                    vals = [x for x in c.named_children]
                    if vals:
                        labels.append(
                            self.ex(
                                vals[0].named_children[0]
                                if vals[0].type == "constant_pattern"
                                else vals[0]
                            )
                        )
                elif c.type in ("default_switch_label",):
                    is_default = True
                elif c.type.endswith("pattern") or c.type == "when_clause":
                    raise self.fail("switch with patterns")
                else:
                    stmts.append(c)
            if any(self.t(c).strip() == "default" for c in sec.children if not c.is_named):
                is_default = True
            if not stmts and not is_default:
                carry = labels
                continue
            stmts = self.strip_break(stmts)
            if is_default and not labels:
                default = stmts
                continue
            cond = (
                f"{value} == {labels[0]}"
                if len(labels) == 1
                else f"{value} in ({', '.join(labels)})"
            )
            out.append(f"{pad}{'if' if first else 'elif'} {cond}:")
            out += self.block_of(stmts, ind + 1)
            first = False
        if default is not None:
            if first:
                return self.block_of(default, ind)
            out.append(f"{pad}else:")
            out += self.block_of(default, ind + 1)
        return out

    def strip_break(self, stmts: list[Node]) -> list[Node]:
        while stmts and stmts[-1].type == "comment":
            stmts = stmts[:-1]
        if stmts and stmts[-1].type == "break_statement":
            stmts = stmts[:-1]
        if any(s.type == "break_statement" for s in stmts):
            raise self.fail("break in the middle of a case")
        return stmts

    def s_return_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        assert self.fn is not None
        val = n.named_children[0] if n.named_children else None
        if self.fn.entry and self.fn.py == "process" and self.kind == "component":
            self.facts["early_return"] = True
            return [f"{pad}return row" if self.output == "sync" else f"{pad}return"]
        if self.fn.entry and self.kind == "task":
            return [f"{pad}return ctx.vars"]
        if val is None:
            return [f"{pad}return"]
        return [f"{pad}return {self.ex(val)}"]

    def s_break_statement(self, n: Node, ind: int) -> list[str]:
        return ["    " * ind + "break"]

    def s_continue_statement(self, n: Node, ind: int) -> list[str]:
        return ["    " * ind + "continue"]

    def s_throw_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        if not n.named_children:
            return [f"{pad}raise"]
        e = n.named_children[0]
        if e.type == "object_creation_expression":
            return [f"{pad}raise {self.ex(e)}"]
        return [f"{pad}raise {self.ex(e)}"]

    def s_try_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        out = [f"{pad}try:"] + self.stmts(n.child_by_field_name("body"), ind + 1)
        has_handler = False
        for c in n.named_children:
            if c.type == "catch_clause":
                has_handler = True
                decl = next((x for x in c.named_children if x.type == "catch_declaration"), None)
                self.scopes.append({})
                try:
                    if decl is None:
                        out.append(f"{pad}except Exception:")
                    else:
                        typ = self.type_text(decl.child_by_field_name("type")) or "Exception"
                        exc = EXCEPTIONS.get(typ.split(".")[-1], "Exception")
                        name = decl.child_by_field_name("name")
                        if name is not None:
                            py = self.declare(self.t(name), "Exception")
                            out.append(f"{pad}except {exc} as {py}:")
                        else:
                            out.append(f"{pad}except {exc}:")
                    if any(x.type == "catch_filter_clause" for x in c.named_children):
                        raise self.fail("exception filter")
                    body = next(x for x in c.named_children if x.type == "block")
                    out += self.stmts(body, ind + 1)
                finally:
                    self.scopes.pop()
            elif c.type == "finally_clause":
                has_handler = True
                body = next(x for x in c.named_children if x.type == "block")
                out.append(f"{pad}finally:")
                out += self.stmts(body, ind + 1)
        if not has_handler:
            raise self.fail("try without catch")
        return out

    def s_using_statement(self, n: Node, ind: int) -> list[str]:
        pad = "    " * ind
        decl = next((c for c in n.named_children if c.type == "variable_declaration"), None)
        body = n.child_by_field_name("body")
        self.scopes.append({})
        try:
            if decl is None:
                raise self.fail("using without a declaration")
            items = []
            for d in decl.named_children:
                if d.type != "variable_declarator":
                    continue
                typ = self.type_text(decl.child_by_field_name("type"))
                init = self.initializer(d)
                assert init is not None
                vt = typ or self.typeof(init)
                py = self.declare(self.t(d.child_by_field_name("name")), vt)
                items.append(f"{self.ex(init)} as {py}")
            return [f"{pad}with {', '.join(items)}:"] + self.stmts(body, ind + 1)
        finally:
            self.scopes.pop()

    # top level

    def find_class(self, root: Node) -> Node | None:
        best = None
        for c in root.named_children:
            if c.type == "class_declaration":
                name = self.t(c.child_by_field_name("name"))
                if name == "ScriptMain":
                    return c
                best = best or c
            elif c.type in (
                "namespace_declaration",
                "file_scoped_namespace_declaration",
                "declaration_list",
            ):
                inner = self.find_class(c)
                if inner is not None:
                    if self.t(inner.child_by_field_name("name")) == "ScriptMain":
                        return inner
                    best = best or inner
        if best is None:
            body = root.child_by_field_name("body")
            if body is not None:
                return self.find_class(body)
        return best

    def run(self) -> Translation:
        parser = Parser(_LANG)
        tree = parser.parse(self.src)
        cls = self.find_class(tree.root_node)
        if cls is None:
            wrapped = "class ScriptMain {\n" + self.src.decode("utf-8") + "\n}\n"
            self.src = wrapped.encode("utf-8")
            self.line_offset = 1
            tree = parser.parse(self.src)
            cls = self.find_class(tree.root_node)
        assert cls is not None
        base = self.t(
            cls.child_by_field_name("bases")
            or next((c for c in cls.named_children if c.type == "base_list"), None)
        )
        if self.kind is None:
            self.kind = (
                "task"
                if "VSTARTScriptObjectModelBase" in base
                or re.search(r"\bvoid\s+Main\s*\(", self.t(cls))
                else "component"
            )
        body = cls.child_by_field_name("body")
        members = list(body.named_children)
        text = self.t(cls)
        if self.output is None:
            self.output = "async" if re.search(r"\w+Buffer\.AddRow\s*\(", text) else "sync"
        m = re.search(r"\b(\w+)Buffer\.AddRow\s*\(", text)
        self.main_output = m.group(1) if m else None
        self.scopes = [{}]
        # pass 1: fields and method signatures
        for mem in members:
            if mem.type == "field_declaration":
                self.field_decl(mem, register_only=True)
            elif mem.type == "method_declaration":
                self.method_sig(mem)
            elif mem.type == "property_declaration":
                self.property(mem, register_only=True)
        self.fn = Func("<module>", "<module>", [], None)
        pending: list[str] = []
        chunks: list[tuple[str, list[str]]] = []  # (kind, lines)
        for mem in members:
            if mem.type == "comment":
                pending += self.comment(mem, 0)
            elif mem.type.startswith("preproc"):
                continue
            elif mem.type == "field_declaration":
                lines = pending + self.field_decl(mem)
                pending = []
                chunks.append(("field", lines))
            elif mem.type == "property_declaration":
                lines = pending + self.property(mem)
                pending = []
                chunks.append(("field", lines))
            elif mem.type == "method_declaration":
                f = self.method(mem)
                if f is not None:
                    f.comments = pending
                pending = []
            elif (
                mem.type == "enum_declaration"
                and self.t(mem.child_by_field_name("name")) == "ScriptResults"
            ):
                pending = []
            else:
                self.total += 1
                self.failed += 1
                first = (self.source_lines(mem) or [""])[0]
                self.todos.append(Todo(self.line(mem), first, self.member_reason(mem)))
                chunks.append(("field", pending + [f"# {self.mark}: {first}"]))
                pending = []
        return self.render(chunks)

    def field_decl(self, mem: Node, register_only: bool = False) -> list[str]:
        mods = {self.t(c) for c in mem.children if c.type == "modifier"}
        decl = next(c for c in mem.named_children if c.type == "variable_declaration")
        typ = self.type_text(decl.child_by_field_name("type"))
        const = "const" in mods or ({"static", "readonly"} <= mods and typ in NUMERIC | {"string"})
        out = []
        for d in decl.named_children:
            if d.type != "variable_declarator":
                continue
            cs = self.t(d.child_by_field_name("name"))
            py = upper_snake(cs) if const else snake(cs)
            if register_only:
                self.fields[cs] = (py, typ, const)
                if self.is_dict(typ):
                    self.facts["dict_fields"].add(cs)
                continue
            self.total += 1
            init = self.initializer(d)
            try:
                value = self.ex(init) if init is not None else self.default_value(typ)
                if value.startswith("__"):
                    raise self.fail("value")
                out.append(f"{py} = {value}")
            except Untranslatable as e:
                self.failed += 1
                line = (self.source_lines(mem) or [""])[0]
                self.todos.append(Todo(self.line(mem), line, str(e)))
                out.append(f"{py} = None  # {self.mark}: {line}  ({e})")
        return out

    def property(self, mem: Node, register_only: bool = False) -> list[str]:
        cs = self.t(mem.child_by_field_name("name"))
        typ = self.type_text(mem.child_by_field_name("type"))
        accessors = self.t(mem)
        if register_only:
            self.fields[cs] = (snake(cs), typ, False)
            return []
        self.total += 1
        if re.search(r"\{\s*get\s*;\s*(private\s+)?set\s*;\s*\}", accessors):
            return [f"{snake(cs)} = {self.default_value(typ)}"]
        self.failed += 1
        first = (self.source_lines(mem) or [""])[0]
        self.todos.append(Todo(self.line(mem), first, "property"))
        return [f"# {self.mark}: {first}  (property with a body)"]

    def entry_name(self, name: str) -> str | None:
        if self.kind == "task":
            return "process" if name == "Main" else None
        if name == "PreExecute":
            return "setup"
        if name == "PostExecute":
            return "finish"
        if name == "CreateNewOutputRows":
            return "create_rows"
        if name.endswith("_ProcessInputRow"):
            return "process"
        return None

    def method_sig(self, mem: Node) -> None:
        name = self.t(mem.child_by_field_name("name"))
        entry = self.entry_name(name)
        params = mem.child_by_field_name("parameters")
        names = [
            self.t(p.child_by_field_name("name"))
            for p in (params.named_children if params is not None else [])
            if p.type == "parameter"
        ]
        returns = self.type_text(
            mem.child_by_field_name("returns") or mem.child_by_field_name("type")
        )
        py = entry or snake(name)
        self.funcs[name] = Func(
            name, py, names, None if returns == "void" else returns, entry=entry is not None
        )

    def method(self, mem: Node) -> Func | None:
        name = self.t(mem.child_by_field_name("name"))
        f = self.funcs[name]
        self.fn = f
        self.order.append(name)
        body = mem.child_by_field_name("body")
        params = mem.child_by_field_name("parameters")
        plist = [
            p
            for p in (params.named_children if params is not None else [])
            if p.type == "parameter"
        ]
        self.scopes = [{}]
        self.uid = 0
        if f.entry and f.py == "process" and self.kind == "component" and plist:
            self.row_param = self.t(plist[0].child_by_field_name("name"))
            self.scopes[-1][self.row_param] = ("row", "Row")
        else:
            for p in plist:
                if any(
                    c.type == "parameter_modifier" or self.t(c) in ("ref", "out", "params")
                    for c in p.children
                ):
                    f.lines = ["    " + f"# {self.mark}: ref/out parameters"]
                    self.total += 1
                    self.failed += 1
                    self.todos.append(
                        Todo(
                            self.line(mem),
                            (self.source_lines(mem) or [""])[0],
                            "ref/out parameters",
                        )
                    )
                    f.lines.append("    raise NotImplementedError")
                    return f
                self.declare(
                    self.t(p.child_by_field_name("name")),
                    self.type_text(p.child_by_field_name("type")),
                )
        if f.entry and f.py == "process" and self.kind == "component":
            pass
        if name.endswith("_ProcessInput") or name in ("AcquireConnections", "ReleaseConnections"):
            pass
        if body is None:
            arrow = next(
                (c for c in mem.named_children if c.type == "arrow_expression_clause"), None
            )
            if arrow is None:
                return f
            self.total += 1
            try:
                f.lines = [f"    return {self.ex(arrow.named_children[0])}"]
            except Untranslatable as e:
                self.failed += 1
                self.todos.append(Todo(self.line(arrow), self.t(arrow), str(e)))
                f.lines = [f"    # {self.mark}: {self.t(arrow)}", "    raise NotImplementedError"]
            return f
        lines = self.stmts(body, 1)
        if f.entry and f.py == "process" and self.kind == "component" and self.output == "sync":
            if not lines or not lines[-1].strip().startswith("return"):
                lines = [ln for ln in lines if ln.strip() != "pass"] or []
                lines.append("    return row")
        if f.entry and self.kind == "task":
            if not lines or not lines[-1].strip().startswith(("return", "raise")):
                lines = [ln for ln in lines if ln.strip() != "pass"]
                lines.append("    return ctx.vars")
        if name.endswith("_ProcessInput") and not f.entry:
            self.todos.append(
                Todo(self.line(mem), f"{name}(...)", "a ProcessInput override (buffer loop)")
            )
            self.failed += 1
            self.total += 1
        f.lines = lines
        return f

    def render(self, chunks: list[tuple[str, list[str]]]) -> Translation:
        need_ctx: set[str] = {n for n, f in self.funcs.items() if f.uses_ctx or f.entry}
        changed = True
        while changed:
            changed = False
            for n, f in self.funcs.items():
                if n not in need_ctx and f.calls & need_ctx:
                    need_ctx.add(n)
                    changed = True
        body: list[str] = []
        consts = [
            ln
            for kind, lines in chunks
            for ln in lines
            if kind == "field" and re.match(r"[A-Z][A-Z0-9_]* = ", ln)
        ]
        others = [ln for kind, lines in chunks for ln in lines if ln not in consts]
        if consts:
            body += consts + [""]
        if others:
            body += others + [""]
        order = self.order
        for name in order:
            f = self.funcs[name]
            params = [snake(p) for p in f.params]
            if f.entry:
                if f.py == "process":
                    params = ["rows", "ctx"] if self.kind == "task" else ["row", "ctx"]
                else:
                    params = ["ctx"]
            elif name in need_ctx:
                params = ["ctx", *params]
            body.append("")
            body += f.comments
            body.append(f"def {f.py}({', '.join(params)}):")
            if f.globals_:
                body.append(f"    global {', '.join(sorted(f.globals_))}")
            body += f.lines or ["    pass"]
            body.append("")
        text = "\n".join(body)

        def call(m: re.Match[str]) -> str:
            name = m.group(1)
            f = self.funcs[name]
            if name in need_ctx and not f.entry:
                return f"{f.py}(ctx, " if m.group(2) != ")" else f"{f.py}(ctx)"
            return f"{f.py}(" + (")" if m.group(2) == ")" else "")

        text = re.sub(r"⟪(\w+)⟫\((\)?)", call, text)
        text = re.sub(r"\n{3,}", "\n\n\n", text).strip("\n") + "\n"
        review = (
            f"Review the lines marked {self.mark}; the {self.language} version is kept as "
            "`original:`."
            if self.todos
            else f"The {self.language} version is kept as `original:`."
        )
        head = [
            f'"""Converted from {self.language} by `d365 script convert` (SSIS script '
            "compatibility).",
            "",
            review,
            '"""',
            "",
        ]
        std = sorted(
            i
            for i in self.imports
            if ":" not in i and i not in ("decimal", "datetime", "timedelta", "UTC")
        )
        imports = [f"import {i}" for i in std]
        dt = [n for n in ("UTC", "datetime", "timedelta") if n in self.imports]
        if dt:
            imports.append(f"from datetime import {', '.join(dt)}")
        if "decimal" in self.imports:
            imports.append("from decimal import Decimal")
        helpers = sorted(i.split(":", 1)[1] for i in self.imports if i.startswith("csrt:"))
        if helpers:
            imports += ["", f"from d365tool.translate.csrt import {', '.join(helpers)}"]
        code = "\n".join(head + imports + ([""] if imports else []) + [""]) + text
        code = re.sub(r"\n{4,}", "\n\n\n", code)
        warnings = []
        try:
            ast.parse(code)
        except SyntaxError as e:
            warnings.append(f"the converted code does not parse (line {e.lineno}: {e.msg})")
        tr = Translation(
            python=code,
            statements=self.total,
            converted=self.total - self.failed,
            todos=self.todos,
            warnings=warnings,
            kind=self.kind or "component",
            output=self.output or "sync",
            mark=self.mark,
        )
        tr.hints = self.pattern_hints()
        return tr

    def pattern_hints(self) -> list[str]:
        f = self.facts
        hints = []
        text = self.src.decode("utf-8")
        loops_slots = bool(re.search(r'"\w*_"\s*\+\s*\w+\s*\+\s*"_', text)) or bool(
            re.search(r"for\s*\([^;]*;\s*\w+\s*<=?\s*Max\w*", text)
        )
        if f["dict_fields"] and f["writes_file"]:
            hints.append(
                "groups rows in a dictionary and writes a CSV: an `aggregate` transform (or a "
                "SQL step with GROUP BY) followed by a CSV destination does this without code"
            )
        if loops_slots:
            hints.append(
                "spreads each group's items over numbered columns (item_1_..., item_2_...): a "
                "`pivot` transform (with a row_number per group) makes those columns"
            )
        if f["dict_reads"] and not f["writes_file"]:
            hints.append(
                "looks values up in a dictionary: a `lookup` transform (or a SQL join) against "
                "a source holding those values replaces it"
            )
        if f["row_sets"] and not f["stateful"] and not f["writes_file"] and not f["dict_fields"]:
            hints.append(
                "sets columns from expressions on each row: a `derived_column` transform does "
                "the same"
            )
        if f["early_return"] and not f["stateful"] and self.output != "sync":
            hints.append("drops rows on a condition: a `conditional_split` transform does that")
        return hints


class _Wrap:
    """Lets a bare expression go through the expression-statement path."""

    def __init__(self, n: Node):
        self.named_children = [n]
        self.type = "expression_statement"


def translate(
    source: str,
    *,
    language: str = "csharp",
    kind: str | None = None,
    output: str | None = None,
    columns: list[str] | None = None,
    column_types: dict[str, str] | None = None,
) -> Translation:
    """Python for SSIS C# (or VB.NET) script code, with a report of what needs review."""
    if language == "vb":
        from d365tool.translate.vb_to_python import translate_vb

        return translate_vb(
            source, kind=kind, output=output, columns=columns, column_types=column_types
        )
    conv = Converter(source, kind=kind, output=output, columns=columns, column_types=column_types)
    return conv.run()
