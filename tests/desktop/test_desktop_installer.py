from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from d365tool.desktop import RELEASES_API, installer, updates
from d365tool.desktop.updates import Asset, Release

BASE = "https://example.test/dl/v0.5.0/"
NAMES = [
    "D365DataTools-0.5.0-macos-arm64.app.zip",
    "D365DataTools-0.5.0-macos-arm64.dmg",
    "D365DataTools-0.5.0-macos-x86_64.app.zip",
    "D365DataTools-0.5.0-macos-x86_64.dmg",
    "D365DataTools-0.5.0-windows-x64-Setup.exe",
    "SHA256SUMS.txt",
]
ASSETS = [Asset(n, BASE + n) for n in NAMES]


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("darwin", "arm64", "D365DataTools-0.5.0-macos-arm64.app.zip"),
        ("darwin", "x86_64", "D365DataTools-0.5.0-macos-x86_64.app.zip"),
        ("win32", "AMD64", "D365DataTools-0.5.0-windows-x64-Setup.exe"),
        ("win32", "ARM64", "D365DataTools-0.5.0-windows-x64-Setup.exe"),
        ("darwin", "ppc", None),
        ("linux", "x86_64", None),
    ],
)
def test_pick_asset(system, machine, expected):
    got = installer.pick_asset(ASSETS, system, machine)
    assert (got.name if got else None) == expected


def test_pick_asset_unversioned_setup_and_missing_zip():
    assets = [Asset("D365DataTools-Setup.exe", "u"), Asset("x.dmg", "u")]
    assert installer.pick_asset(assets, "win32", "AMD64").name == "D365DataTools-Setup.exe"
    assert installer.pick_asset(assets, "darwin", "arm64") is None
    assert installer.sums_asset(ASSETS).name == "SHA256SUMS.txt"
    assert installer.sums_asset(assets) is None


def test_parse_sums():
    a, b = "a" * 64, "B" * 64
    text = f"{a}  one.zip\n{b} *dir/two.exe\nnot a line\n\n{'c' * 10}  short\n"
    assert installer.parse_sums(text) == {"one.zip": a, "two.exe": "b" * 64}


def test_verify(tmp_path):
    f = tmp_path / "f.bin"
    f.write_bytes(b"hello")
    good = hashlib.sha256(b"hello").hexdigest()
    installer.verify(f, good.upper())
    with pytest.raises(installer.UpdateError, match="does not match"):
        installer.verify(f, "0" * 64)


def test_release_assets_parsed():
    rel = updates.Release("1", "u", assets=updates._assets([{"name": "x"}, "bad"]))
    assert rel.assets == []
    got = updates._assets([{"name": "a.zip", "browser_download_url": "https://x/a", "size": 3}])
    assert got == [Asset("a.zip", "https://x/a", 3)]


@respx.mock
def test_fetch_latest_includes_assets():
    respx.get(RELEASES_API).mock(
        return_value=httpx.Response(
            200,
            json={
                "tag_name": "v0.5.0",
                "html_url": "https://h",
                "assets": [{"name": "SHA256SUMS.txt", "browser_download_url": BASE + "s"}],
            },
        )
    )
    rel = updates.fetch_latest(RELEASES_API)
    assert rel.assets == [Asset("SHA256SUMS.txt", BASE + "s")]


def _release(payload: bytes, sums: str | None, name: str = NAMES[0]) -> Release:
    respx.get(BASE + name).mock(return_value=httpx.Response(200, content=payload))
    assets = [Asset(name, BASE + name, len(payload))]
    if sums is not None:
        respx.get(BASE + "SHA256SUMS.txt").mock(return_value=httpx.Response(200, text=sums))
        assets.append(Asset("SHA256SUMS.txt", BASE + "SHA256SUMS.txt"))
    return Release("0.5.0", "https://h", assets=assets)


@respx.mock
def test_fetch_release_verifies(tmp_path):
    payload = b"x" * 1000
    rel = _release(payload, f"{hashlib.sha256(payload).hexdigest()}  {NAMES[0]}\n")
    seen = []
    path = installer.fetch_release(
        rel, lambda d, t: seen.append((d, t)), "darwin", "arm64", workdir=tmp_path
    )
    assert path.read_bytes() == payload and seen[-1] == (1000, 1000)
    assert not (tmp_path / (NAMES[0] + ".part")).exists()


@respx.mock
def test_fetch_release_refuses_bad_checksum(tmp_path):
    rel = _release(b"tampered", f"{'0' * 64}  {NAMES[0]}\n")
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(installer.UpdateError, match="does not match"):
        installer.fetch_release(rel, None, "darwin", "arm64", workdir=work)
    assert not work.exists()


@respx.mock
def test_fetch_release_refuses_missing_checksum(tmp_path):
    with pytest.raises(installer.UpdateError, match="no checksums"):
        installer.fetch_release(_release(b"x", None), None, "darwin", "arm64", workdir=tmp_path)
    rel = _release(b"x", f"{'0' * 64}  other.zip\n")
    with pytest.raises(installer.UpdateError, match="does not list"):
        installer.fetch_release(rel, None, "darwin", "arm64", workdir=tmp_path)
    with pytest.raises(installer.UpdateError, match="no download"):
        installer.fetch_release(rel, None, "linux", "x86_64", workdir=tmp_path)


@respx.mock
def test_download_resumes_after_a_dropped_connection(tmp_path, monkeypatch):
    monkeypatch.setattr(installer.time, "sleep", lambda s: None)
    url = BASE + "big.zip"
    payload = bytes(range(256)) * 40
    part = tmp_path / "big.zip.part"
    part.write_bytes(payload[:1000])
    calls = []

    def reply(request):
        calls.append(request.headers.get("range"))
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        start = int(request.headers["range"].split("=")[1].rstrip("-"))
        return httpx.Response(206, content=payload[start:])

    respx.get(url).mock(side_effect=reply)
    out = installer.download(url, tmp_path / "big.zip", size=len(payload))
    assert out.read_bytes() == payload
    assert calls == ["bytes=1000-", "bytes=1000-"]


@respx.mock
def test_download_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr(installer.time, "sleep", lambda s: None)
    respx.get(BASE + "f").mock(side_effect=httpx.ConnectError("offline"))
    with pytest.raises(installer.UpdateError, match="did not finish"):
        installer.download(BASE + "f", tmp_path / "f", attempts=2)
    respx.get(BASE + "g").mock(return_value=httpx.Response(404))
    with pytest.raises(installer.UpdateError, match="HTTP 404"):
        installer.download(BASE + "g", tmp_path / "g")


def test_cleanup_stale(tmp_path):
    import os

    old = tmp_path / (installer.TEMP_PREFIX + "old")
    new = tmp_path / (installer.TEMP_PREFIX + "new")
    old.mkdir()
    new.mkdir()
    os.utime(old, (0, 0))
    installer.cleanup_stale(tmp_path)
    assert not old.exists() and new.exists()


def test_not_frozen_never_installs(monkeypatch, tmp_path):
    monkeypatch.setattr(installer, "is_frozen", lambda: False)
    assert "source" in installer.unsupported_reason("darwin")
    assert "source" in installer.unsupported_reason("win32")
    with pytest.raises(installer.UpdateError, match="source"):
        installer.install(tmp_path / "x.zip", "darwin")


def _bundle(root: Path) -> Path:
    app = root / "Applications" / "D365 Data Tools.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    return app


def test_app_bundle_and_reasons(tmp_path, monkeypatch):
    app = _bundle(tmp_path)
    exe = str(app / "Contents" / "MacOS" / "D365 Data Tools")
    assert installer.app_bundle(exe) == app
    assert installer.app_bundle(str(tmp_path / "python")) is None
    assert installer.unsupported_reason("darwin", exe, frozen=True) is None
    assert installer.unsupported_reason("win32", exe, frozen=True) is None
    assert "macOS and Windows" in installer.unsupported_reason("linux", exe, frozen=True)
    assert "bundle" in installer.unsupported_reason("darwin", str(tmp_path / "x"), frozen=True)
    monkeypatch.setattr(installer.os, "access", lambda p, m: False)
    assert "can't change" in installer.unsupported_reason("darwin", exe, frozen=True)
    moved = _bundle(tmp_path / "AppTranslocation" / "X")
    exe2 = str(moved / "Contents" / "MacOS" / "D365 Data Tools")
    assert "Applications folder" in installer.unsupported_reason("darwin", exe2, frozen=True)


def test_mac_script():
    app = Path("/Applications/D365 Data Tools.app")
    new = Path("/Applications/.d365-update-x/D365 Data Tools.app")
    script = installer.mac_script(4321, app, new, new.parent, Path("/tmp/d365-update-y"))
    assert "kill -0 4321" in script
    assert "APP='/Applications/D365 Data Tools.app'" in script
    assert "BACKUP='/Applications/.D365 Data Tools.app.old-4321'" in script
    assert 'xattr -dr com.apple.quarantine "$NEW"' in script
    assert 'mv "$APP" "$BACKUP"' in script and 'mv "$NEW" "$APP"' in script
    assert 'mv "$BACKUP" "$APP"' in script  # restore on failure
    assert script.count('open "$APP"') == 3
    sh = shutil.which("sh")
    if sh:
        subprocess.run([sh, "-n"], input=script, text=True, check=True)  # syntax only


def test_install_macos_unpacks_next_to_bundle(tmp_path, monkeypatch):
    app = _bundle(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    zip_path = work / "new.app.zip"
    zip_path.write_bytes(b"zip")
    ran, started = [], []

    def fake_run(cmd, **kw):
        ran.append(cmd)
        (Path(cmd[-1]) / app.name / "Contents").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(installer.subprocess, "run", fake_run)
    monkeypatch.setattr(installer, "_detach", started.append)
    installer.install_macos(zip_path, app, pid=99)
    assert ran[0][:3] == ["ditto", "-x", "-k"] and Path(ran[0][-1]).parent == app.parent
    assert started == [["/bin/sh", str(work / "update.sh")]]
    script = (work / "update.sh").read_text()
    assert "kill -0 99" in script and str(app.parent) in script
    assert not zip_path.exists()


def test_install_macos_failure_cleans_up(tmp_path, monkeypatch):
    app = _bundle(tmp_path)
    work = tmp_path / "work"
    work.mkdir()

    def fail(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(installer.subprocess, "run", fail)
    with pytest.raises(installer.UpdateError, match="Could not prepare"):
        installer.install_macos(work / "x.zip", app, pid=1)
    assert not work.exists()
    assert [p.name for p in app.parent.iterdir()] == [app.name]


def test_windows_command():
    exe = Path("C:/Temp/d365-update-1/D365DataTools-0.5.0-windows-x64-Setup.exe")
    cmd = installer.windows_command(exe, Path("C:/logs/update-install.log"))
    assert cmd[0] == str(exe)
    assert cmd[1:6] == [
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        "/RELAUNCH=1",
    ]
    assert cmd[-1].startswith("/LOG=")


def test_installer_script_relaunches_after_silent_update():
    iss = (Path(__file__).parents[2] / "packaging" / "windows" / "installer.iss").read_text()
    assert "Check: RelaunchRequested" in iss and "{param:RELAUNCH|0}" in iss
