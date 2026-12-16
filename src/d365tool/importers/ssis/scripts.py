"""Recover and summarise SSIS Script Component source code."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from d365tool.importers.ssis.inventory import Component

_GENERATED = ("BufferWrapper.cs", "ComponentWrapper.cs")
_OVERRIDES = ("PreExecute", "PostExecute", "CreateNewOutputRows", "ProcessInput")


@dataclass
class ScriptInfo:
    language: str
    files: dict[str, str] = field(default_factory=dict)  # user-written source files
    main: str | None = None  # name of the main file
    has_binary: bool = False
    read_only_vars: list[str] = field(default_factory=list)
    read_write_vars: list[str] = field(default_factory=list)
    methods: list[str] = field(default_factory=list)
    file_paths: list[str] = field(default_factory=list)
    throws: int = 0
    lines: int = 0
    writes_files: bool = False

    @property
    def recovered(self) -> bool:
        return bool(self.files)

    def summary(self) -> str:
        parts = [f"{self.language} script component"]
        if not self.recovered:
            parts.append("source not stored in the package (compiled binary only)")
            return "; ".join(parts)
        parts.append(f"{self.lines} lines in {self.main}")
        if self.methods:
            parts.append("overrides " + ", ".join(self.methods))
        if self.writes_files:
            parts.append("writes files itself (StreamWriter/File.*)")
        if self.file_paths:
            parts.append("hard-coded paths: " + ", ".join(self.file_paths))
        if self.throws:
            parts.append(f"{self.throws} validation error(s) thrown")
        if self.read_only_vars or self.read_write_vars:
            parts.append("variables: " + ", ".join(self.read_only_vars + self.read_write_vars))
        return "; ".join(parts)


def analyse(c: Component) -> ScriptInfo:
    lang = c.properties.get("ScriptLanguage") or "CSharp"
    low = lang.lower()
    info = ScriptInfo(
        language="C#"
        if "sharp" in low
        else "VB"
        if "basic" in low or low.startswith("vb")
        else lang
    )
    src = c.array_properties.get("SourceCode", [])
    # Triplets of (file name, encoding, content).
    for i in range(0, len(src) - 2, 3):
        name, content = src[i], src[i + 2]
        if name.lower().endswith((".cs", ".vb")) and not name.endswith(_GENERATED):
            if "Properties\\" in name or "Properties/" in name:
                continue
            info.files[name] = content
    info.has_binary = bool(c.array_properties.get("BinaryCode"))
    info.read_only_vars = _split(c.properties.get("ReadOnlyVariables"))
    info.read_write_vars = _split(c.properties.get("ReadWriteVariables"))
    if info.files:
        info.main = next((n for n in info.files if n.lower().startswith("main.")), None) or next(
            iter(info.files)
        )
        code = "\n".join(info.files.values())
        info.lines = len(info.files[info.main].splitlines())
        info.methods = [
            m
            for m in re.findall(r"override\s+\w+\s+(\w+)\s*\(", code)
            if m in _OVERRIDES or m.endswith("_ProcessInputRow") or m.endswith("_ProcessInput")
        ]
        paths = set(re.findall(r'@"([A-Za-z]:\\[^"]+)"', code))
        paths |= {
            p.replace("\\\\", "\\")
            for p in re.findall(r'(?<!@)"([A-Za-z]:\\\\(?:[^"\\]|\\.)*)"', code)
        }
        if info.language == "VB":
            paths |= set(re.findall(r'"([A-Za-z]:\\[^"]*)"', code))
        info.file_paths = sorted(paths)
        info.throws = len(re.findall(r"\bthrow\s+new\b", code))
        info.writes_files = bool(re.search(r"\bStreamWriter\b|\bFile\.(Write|Append)", code))
    return info


def _split(v: str | None) -> list[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]
