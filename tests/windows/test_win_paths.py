"""Paths: backslashes in job files, names Windows rejects, case-insensitive collisions and
long paths."""

from __future__ import annotations

import asyncio
import ntpath
import zipfile
from pathlib import Path, PureWindowsPath

import pytest
from winsim import windows_valid_name

from d365tool import oscompat
from d365tool.oscompat import long_path, safe_name, unique_name, user_path


@pytest.mark.parametrize(
    "raw",
    [
        "CON",
        "con.txt",
        "Nul",
        "aux.tar.gz",
        "COM1.csv",
        "lpt9",
        "CON .csv",
        'a<b>c:d"e/f\\g|h?i*j',
        "report. ",
        "trailing...",
        "..",
        ".",
        "",
        "   ",
        "tab\there",
        "x" * 300 + ".csv",
        "Contoso: Accounts / 2024?",
    ],
)
@pytest.mark.parametrize("strict", [False, True])
def test_safe_name_is_valid_on_windows(raw, strict):
    out = safe_name(raw, strict=strict)
    assert windows_valid_name(out), (raw, out)
    assert len(out) <= oscompat.DEFAULT_NAME_LEN


def test_safe_name_keeps_ordinary_names_and_extensions():
    assert safe_name("people.csv") == "people.csv"
    assert safe_name("Contoso Accounts") == "Contoso Accounts"
    assert safe_name("Contoso Accounts", strict=True) == "Contoso_Accounts"
    assert safe_name("CON.csv") == "_CON.csv"
    long = safe_name("y" * 200 + ".csv", max_len=50)
    assert long.endswith(".csv") and len(long) == 50
    assert safe_name("..", default="job") == "job"


def test_unique_name_is_case_insensitive():
    taken: set[str] = set()
    assert unique_name("Accounts.json", taken) == "Accounts.json"
    assert unique_name("accounts.json", taken) == "accounts-2.json"
    assert unique_name("ACCOUNTS.json", taken) == "ACCOUNTS-3.json"


def test_backslash_relative_paths_work_on_posix(on_posix, tmp_path):
    assert user_path("data\\people.csv", tmp_path) == tmp_path / "data" / "people.csv"
    assert user_path("data/people.csv", tmp_path) == tmp_path / "data" / "people.csv"
    assert user_path("/abs/x.csv", tmp_path) == Path("/abs/x.csv")


def test_backslashes_are_left_to_windows(on_windows):
    # On Windows Path() parses backslashes natively; nothing is rewritten.
    assert str(user_path("data\\people.csv")) == "data\\people.csv"
    assert PureWindowsPath("data\\people.csv").parts == ("data", "people.csv")


def test_file_helpers_accept_backslashes(on_posix, tmp_path):
    from d365tool.connectors.storage import LocalFileSystem
    from d365tool.jobs.files import expand_files
    from d365tool.jobs.script import script_source
    from d365tool.jobs.transforms import ScriptStep

    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.csv").write_text("id\n1\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "clean.py").write_text("def process(row, ctx): return row\n", "utf-8")
    assert expand_files("in\\*.csv", tmp_path) == [tmp_path / "in" / "a.csv"]
    assert LocalFileSystem(tmp_path).exists("in\\a.csv")
    spec = ScriptStep.model_validate({"inputs": ["t"], "file": "scripts\\clean.py"})
    code, filename = script_source(spec, tmp_path)
    assert "def process" in code and Path(filename) == tmp_path / "scripts" / "clean.py"


def test_long_paths_get_the_extended_prefix(on_windows):
    deep = "C:\\Users\\me\\" + "\\".join(["folder"] * 40) + "\\run.log"
    assert len(deep) > oscompat.MAX_PATH
    out = long_path(deep)
    assert out.startswith("\\\\?\\C:\\") and out.endswith("\\run.log")
    unc = "\\\\server\\share\\" + "x" * 300
    assert long_path(unc).startswith("\\\\?\\UNC\\server\\share\\")
    assert long_path("C:\\short\\path.txt") == "C:\\short\\path.txt"
    assert long_path(out) == out
    assert ntpath.isabs(out)


def test_long_paths_untouched_elsewhere(on_posix):
    deep = "/x/" + "y" * 400
    assert long_path(deep) == deep


def test_store_file_for_a_device_name_profile(on_windows, home):
    from d365tool.config import store_path

    assert store_path("con").name == "_con.sqlite"
    assert store_path("dev").name == "dev.sqlite"


def test_store_file_names_unchanged_elsewhere(on_posix, home):
    from d365tool.config import store_path

    assert store_path("con").name == "con.sqlite"


def test_zip_members_with_windows_invalid_names(tmp_path):
    from d365tool.connectors.archive import extract, inner_name

    z = tmp_path / "in.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("CON.csv", "id\n1\n")
        zf.writestr("dir/a:b?.csv", "id\n2\n")
    got = extract(z, "zip", tmp_path / "out")
    assert [n for n, _ in got] == ["CON.csv", "dir/a:b?.csv"]
    for _, p in got:
        assert windows_valid_name(p.name) and p.is_file()
    assert windows_valid_name(inner_name("nul.gz", "gzip"))


def _job_run(tmp_path: Path, yaml_text: str):
    from d365tool.client import DataverseClient
    from d365tool.config import AuthMode, Profile
    from d365tool.jobs import load_job
    from d365tool.jobs.runner import RunOptions, run_job
    from d365tool.metadata.models import InMemoryMetadata
    from d365tool.store import Store

    class Tokens:
        async def get_token(self) -> str:
            return "tok"

        def invalidate(self) -> None:
            pass

        async def close(self) -> None:
            pass

    profile = Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)

    async def go():
        client = DataverseClient(profile, token_provider=Tokens(), http2=False)
        try:
            with Store(tmp_path / "store.sqlite") as store:
                return await run_job(
                    load_job(yaml_text),
                    profile_name="dev",
                    profile=profile,
                    store=store,
                    client=client,
                    options=RunOptions(base_dir=tmp_path / "work", log_root=tmp_path / "logs"),
                    metadata=InMemoryMetadata({}),
                )
        finally:
            await client.aclose()

    return asyncio.run(go())


def test_job_with_backslash_paths_and_an_awkward_name(on_posix, tmp_path):
    work = tmp_path / "work"
    (work / "data").mkdir(parents=True)
    (work / "data" / "people.csv").write_text("id,name\n1,Zoë\n", encoding="utf-8")
    job = """
job: "CON: people/export."
sources:
  people: {type: csv, path: "data\\\\people.csv"}
destinations:
  - {type: csv, from: people, path: "out\\\\people.csv"}
"""
    rep = _job_run(tmp_path, job)
    assert rep.status == "ok", rep.errors
    assert (work / "out" / "people.csv").read_text(encoding="utf-8-sig").splitlines() == [
        "id,name",
        "1,Zoë",
    ]
    job_folder = Path(rep.log_dir).parent
    assert job_folder.parent == (tmp_path / "logs").resolve()
    assert windows_valid_name(job_folder.name)
