"""Files operating systems add next to real ones never reach the SSIS parser."""

from pathlib import Path

from d365tool.importers.ssis.inventory import _walk_files, is_junk


def test_appledouble_and_metadata_files_are_junk():
    for name in ("._Price.dtproj", ".DS_Store", "Thumbs.db", "desktop.ini"):
        assert is_junk(Path(name))
    assert not is_junk(Path("Price.dtproj"))


def test_walk_skips_junk_and_macosx_folders(tmp_path):
    (tmp_path / "pkg.dtsx").write_text("<x/>")
    (tmp_path / "._pkg.dtsx").write_bytes(b"\x00\x05\x16\x07")
    (tmp_path / "__MACOSX").mkdir()
    (tmp_path / "__MACOSX" / "pkg.dtsx").write_bytes(b"\x00")
    assert [p.name for p in _walk_files(tmp_path, ".dtsx")] == ["pkg.dtsx"]
