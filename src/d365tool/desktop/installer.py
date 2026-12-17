"""Download a release for this platform, verify it, and hand over to a detached installer.

macOS: the `.app.zip` is unpacked next to the running bundle and a small shell script, started
in its own session, waits for this process to exit, swaps the bundles (keeping a backup until
the new one is in place) and opens the new app.

Windows: the Inno Setup installer runs silently, closes the app if needed and starts it again
(`/RELAUNCH=1`, see packaging/windows/installer.iss).
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from d365tool.desktop import APP_NAME, is_frozen, logs_dir
from d365tool.desktop.updates import Asset, Release

TEMP_PREFIX = "d365-update-"
SUMS_NAMES = ("SHA256SUMS", "SHA256SUMS.txt")
CHUNK = 256 * 1024
ATTEMPTS = 4
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
HEADERS = {"User-Agent": "d365tool-desktop"}
WINDOWS_ARGS = (
    "/VERYSILENT",
    "/SUPPRESSMSGBOXES",
    "/NORESTART",
    "/CLOSEAPPLICATIONS",
    "/RELAUNCH=1",
)
SHA_LINE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")

Progress = Callable[[int, int], None]


class UpdateError(Exception):
    """An update that could not be downloaded, verified or started; the app is unchanged."""


# choosing and checking files


def pick_asset(
    assets: list[Asset], system: str | None = None, machine: str | None = None
) -> Asset | None:
    """The file that updates this platform: the macOS `.app.zip` for this CPU, or the
    Windows `Setup.exe` (x64, which also runs on Windows on Arm)."""
    system = system or sys.platform
    machine = (machine if machine is not None else platform.machine()).lower()
    if system == "darwin":
        arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(
            machine
        )
        if arch is None:
            return None
        suffix = f"-macos-{arch}.app.zip"
        return next((a for a in assets if a.name.lower().endswith(suffix)), None)
    if system == "win32":
        setups = [a for a in assets if a.name.lower().endswith("setup.exe")]
        return next((a for a in setups if "x64" in a.name.lower()), None) or next(
            iter(setups), None
        )
    return None


def sums_asset(assets: list[Asset]) -> Asset | None:
    return next((a for a in assets if a.name in SUMS_NAMES), None)


def parse_sums(text: str) -> dict[str, str]:
    """`sha256sum` output (`<hex>  <name>`, or `<hex> *<name>` for binary mode) by file name."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = SHA_LINE.match(line.strip())
        if m:
            out[Path(m.group(2).replace("\\", "/")).name] = m.group(1).lower()
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def verify(path: Path, expected: str) -> None:
    actual = sha256_file(path)
    if actual != expected.lower():
        raise UpdateError(
            f"The downloaded file {path.name} does not match its published checksum "
            f"(expected {expected[:12]}…, got {actual[:12]}…). Nothing was installed."
        )


# downloading


def download(
    url: str,
    dest: Path,
    size: int = 0,
    progress: Progress | None = None,
    client: httpx.Client | None = None,
    attempts: int = ATTEMPTS,
) -> Path:
    """Stream `url` to `dest`. A dropped connection resumes from the bytes already written
    (HTTP Range) instead of starting over."""
    part = dest.with_name(dest.name + ".part")
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True)
    last: Exception | None = None
    try:
        for attempt in range(attempts):
            done = part.stat().st_size if part.exists() else 0
            headers = {"Range": f"bytes={done}-"} if done else {}
            try:
                with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code == 416 and size and done == size:
                        break
                    if resp.status_code not in (200, 206):
                        raise UpdateError(f"The download failed (HTTP {resp.status_code}).")
                    if resp.status_code == 200:
                        done = 0
                    total = size or done + int(resp.headers.get("content-length") or 0)
                    with part.open("ab" if done else "wb") as f:
                        for chunk in resp.iter_bytes(CHUNK):
                            f.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, total)
                if not size or done >= size:
                    break
            except httpx.TransportError as e:
                last = e
                time.sleep(min(2**attempt, 8) if attempt + 1 < attempts else 0)
        else:
            raise UpdateError(f"The download did not finish ({last or 'connection closed'}).")
    finally:
        if own:
            client.close()
    if size and part.stat().st_size != size:
        raise UpdateError("The download was incomplete.")
    part.replace(dest)
    return dest


def fetch_text(url: str, client: httpx.Client | None = None) -> str:
    try:
        if client is not None:
            resp = client.get(url)
        else:
            resp = httpx.get(url, timeout=TIMEOUT, headers=HEADERS, follow_redirects=True)
    except httpx.HTTPError as e:
        raise UpdateError(f"Could not download the checksum file ({e}).") from e
    if resp.status_code != 200:
        raise UpdateError(f"Could not download the checksum file (HTTP {resp.status_code}).")
    return resp.text


def cleanup_stale(root: Path | None = None, max_age: float = 24 * 3600) -> None:
    """Remove download folders left by earlier updates (the Windows installer runs from one)."""
    root = root or Path(tempfile.gettempdir())
    cutoff = time.time() - max_age
    for d in root.glob(TEMP_PREFIX + "*"):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def fetch_release(
    release: Release,
    progress: Progress | None = None,
    system: str | None = None,
    machine: str | None = None,
    workdir: Path | None = None,
    client: httpx.Client | None = None,
) -> Path:
    """Download this platform's file from `release` and verify it against the release's
    SHA256SUMS. Returns the verified file; on any failure the folder is removed."""
    asset = pick_asset(release.assets, system, machine)
    if asset is None:
        raise UpdateError(f"Release {release.version} has no download for this computer.")
    sums = sums_asset(release.assets)
    if sums is None:
        raise UpdateError(
            f"Release {release.version} publishes no checksums, so it can't be verified."
        )
    expected = parse_sums(fetch_text(sums.url, client)).get(asset.name)
    if not expected:
        raise UpdateError(
            f"The checksum file of release {release.version} does not list {asset.name}."
        )
    if workdir is None:
        cleanup_stale()
        workdir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    try:
        path = download(asset.url, workdir / asset.name, asset.size, progress, client)
        verify(path, expected)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return path


# installing


def app_bundle(executable: str | None = None) -> Path | None:
    """The `.app` folder the running executable is inside (macOS)."""
    exe = Path(executable or sys.executable)
    for p in exe.parents:
        if p.suffix == ".app" and (p / "Contents").is_dir():
            return p
    return None


def unsupported_reason(
    system: str | None = None, executable: str | None = None, frozen: bool | None = None
) -> str | None:
    """Why this copy can't update itself (the user then gets the release page), or None."""
    system = system or sys.platform
    if not (is_frozen() if frozen is None else frozen):
        return "This copy runs from source; update it with git and uv."
    if system == "win32":
        return None
    if system != "darwin":
        return "Automatic updates are available on macOS and Windows."
    bundle = app_bundle(executable)
    if bundle is None:
        return f"{APP_NAME} could not find its app bundle."
    if "/AppTranslocation/" in str(bundle):
        return (
            f"macOS is running {APP_NAME} from a temporary read-only location. Move it to the "
            "Applications folder, open it from there, then check for updates again."
        )
    if not (os.access(bundle.parent, os.W_OK) and os.access(bundle, os.W_OK)):
        return (
            f"Your account can't change {bundle.parent}. Download the new version from the "
            f"release page and replace the app."
        )
    return None


def mac_script(pid: int, app: Path, new_app: Path, staging: Path, workdir: Path) -> str:
    """Shell script that swaps `app` for `new_app` once `pid` has exited, then opens it.

    If either move fails the old app is put back and opened. The script removes the staging
    and download folders when it is done.
    """
    q = shlex.quote
    backup = app.with_name(f".{app.name}.old-{pid}")
    return f"""#!/bin/sh
APP={q(str(app))}
NEW={q(str(new_app))}
BACKUP={q(str(backup))}
STAGING={q(str(staging))}
WORK={q(str(workdir))}
cleanup() {{ rm -rf "$STAGING" "$WORK"; }}
i=0
while kill -0 {pid} 2>/dev/null; do
  i=$((i + 1))
  if [ "$i" -gt 600 ]; then echo "the app did not quit; update cancelled"; cleanup; exit 1; fi
  sleep 0.2
done
xattr -dr com.apple.quarantine "$NEW" 2>/dev/null
if ! mv "$APP" "$BACKUP"; then
  echo "could not move the old app aside; update cancelled"
  cleanup; open "$APP"; exit 1
fi
if mv "$NEW" "$APP"; then
  rm -rf "$BACKUP"
  echo "updated $APP"
  cleanup; open "$APP"; exit 0
fi
echo "could not move the new app in; restoring the old one"
rm -rf "$APP"
mv "$BACKUP" "$APP"
cleanup; open "$APP"; exit 1
"""


def install_macos(zip_path: Path, bundle: Path, pid: int | None = None) -> None:
    """Unpack the new app next to `bundle` (same volume, so the swap is a rename) and start
    the helper script. The caller quits the app straight after."""
    pid = os.getpid() if pid is None else pid
    workdir = zip_path.parent
    staging = Path(tempfile.mkdtemp(prefix=f".{TEMP_PREFIX}", dir=bundle.parent))
    try:
        subprocess.run(
            ["ditto", "-x", "-k", str(zip_path), str(staging)],
            check=True,
            capture_output=True,
            timeout=600,
        )
        new_app = staging / bundle.name
        if not new_app.is_dir():
            apps = list(staging.glob("*.app"))
            if len(apps) != 1:
                raise UpdateError("The downloaded archive does not contain the app.")
            new_app = apps[0]
        zip_path.unlink(missing_ok=True)
        script = workdir / "update.sh"
        script.write_text(mac_script(pid, bundle, new_app, staging, workdir), encoding="utf-8")
        _detach(["/bin/sh", str(script)])
    except (OSError, subprocess.SubprocessError, UpdateError) as e:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(workdir, ignore_errors=True)
        if isinstance(e, UpdateError):
            raise
        raise UpdateError(f"Could not prepare the new version ({e}).") from e


def windows_command(installer: Path, log: Path | None = None) -> list[str]:
    cmd = [str(installer), *WINDOWS_ARGS]
    if log is not None:
        cmd.append(f"/LOG={log}")
    return cmd


def install_windows(installer: Path) -> None:
    try:
        _detach(windows_command(installer, logs_dir() / "update-install.log"))
    except OSError as e:
        shutil.rmtree(installer.parent, ignore_errors=True)
        raise UpdateError(f"Could not start the installer ({e}).") from e


def install(path: Path, system: str | None = None) -> None:
    """Start installing the verified download; the app must quit right after this returns."""
    system = system or sys.platform
    reason = unsupported_reason(system)
    if reason:
        raise UpdateError(reason)
    if system == "darwin":
        bundle = app_bundle()
        assert bundle is not None
        install_macos(path, bundle)
    else:
        install_windows(path)


def _detach(cmd: list[str]) -> None:
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        subprocess.Popen(cmd, creationflags=flags, close_fds=True)  # noqa: S603
        return
    log = (logs_dir() / "update.log").open("ab")
    try:
        subprocess.Popen(  # noqa: S603
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log.close()
