"""Finding hard-coded Windows paths in script code and following them through a path map."""

from __future__ import annotations

from pathlib import Path

import pytest

from d365tool.scripts.paths import (
    describe_paths,
    find_windows_paths,
    folder_of,
    match,
    suggest_map,
)

CS = r"""
var a = @"C:\Contoso\Exports\out.csv";
var b = "D:\\Drop\\in.txt";
var c = @"\\fileserver\share\in.csv";
var d = "\\\\fileserver\\share\\x\\y.csv";
var e = "not a path";
var f = "C:relative-not-absolute";
"""
VB = r'''Dim a As String = "C:\Contoso\Exports\out.csv"
Dim u = "\\fileserver\share\a.txt"
Dim n = "hello"'''
PY = r"""
a = r"C:\Contoso\Exports\out.csv"
b = "D:\\Drop\\in.txt"
c = r'\\fileserver\share\x.csv'
d = "C:/forward/x.csv"
"""


def test_csharp_drive_letters_and_unc():
    assert find_windows_paths(CS, "csharp") == [
        "C:\\Contoso\\Exports\\out.csv",
        "D:\\Drop\\in.txt",
        "\\\\fileserver\\share\\in.csv",
        "\\\\fileserver\\share\\x\\y.csv",
    ]


def test_vb_and_python():
    assert find_windows_paths(VB, "vb") == [
        "C:\\Contoso\\Exports\\out.csv",
        "\\\\fileserver\\share\\a.txt",
    ]
    assert find_windows_paths(PY, "python") == [
        "C:\\Contoso\\Exports\\out.csv",
        "D:\\Drop\\in.txt",
        "\\\\fileserver\\share\\x.csv",
    ]


@pytest.mark.parametrize(
    ("path", "folder"),
    [
        ("C:\\Contoso\\Exports\\out.csv", "C:\\Contoso\\Exports\\"),
        ("C:\\Contoso\\Exports\\", "C:\\Contoso\\Exports\\"),
        ("C:/Contoso/Exports/out.csv", "C:\\Contoso\\Exports\\"),
        ("\\\\fileserver\\share\\in.csv", "\\\\fileserver\\share\\"),
        ("C:\\x.csv", "C:\\"),
    ],
)
def test_folder_of(path, folder):
    assert folder_of(path) == folder


def test_match_is_case_insensitive_and_longest_first():
    pm = {"C:\\Contoso\\": "files", "c:\\contoso\\exports": "files/exports"}
    assert match("C:\\CONTOSO\\Exports\\a.csv", pm) == (
        "c:\\contoso\\exports",
        "files/exports",
        "a.csv",
    )
    assert match("C:\\Contoso\\Other\\b.csv", pm)[1:] == ("files", "Other\\b.csv")
    assert match("D:\\Elsewhere\\c.csv", pm) is None


def test_describe_paths(tmp_path: Path):
    project = tmp_path / "proj"
    base = project / "pkg"
    paths = find_windows_paths(CS) + ["E:\\Other\\z.csv"]
    pm = suggest_map(find_windows_paths(CS), "../files")
    pm["D:\\Drop\\"] = str(tmp_path / "shared")
    rows = {r.path: r for r in describe_paths(paths, pm, base, project)}
    out = rows["C:\\Contoso\\Exports\\out.csv"]
    assert (out.target, out.inside, out.mapped) == ("../files/out.csv", True, True)
    assert rows["\\\\fileserver\\share\\x\\y.csv"].target == "../files/y.csv"
    drop = rows["D:\\Drop\\in.txt"]
    assert drop.inside is False and drop.target == str(tmp_path / "shared" / "in.txt")
    z = rows["E:\\Other\\z.csv"]
    assert not z.mapped and z.target is None and z.folder == "E:\\Other\\"
    escape = describe_paths(
        ["C:\\Contoso\\Exports\\o.csv"], {"C:\\Contoso\\": "../.."}, base, project
    )
    assert escape[0].inside is False


def test_suggest_map_uses_folders_once():
    assert suggest_map(
        ["C:\\Out\\a.csv", "c:\\out\\b.csv", "C:\\Out\\", "\\\\srv\\share\\c.csv"], "files"
    ) == {"C:\\Out\\": "files", "\\\\srv\\share\\": "files"}
