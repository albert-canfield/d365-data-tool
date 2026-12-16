"""Small helpers that keep file, console and process handling the same on Windows, macOS
and Linux.

Windows differences handled here:

- Console and redirected output default to a legacy code page (cp1252/cp437), which cannot
  encode characters such as ✓ or →.
- A file that another process has open (an antivirus scan, the search indexer, a second
  reader) cannot be replaced or deleted for a short while; those calls are retried.
- File names may not contain `<>:"/\\|?*` or control characters, end with a dot or a
  space, or be a device name such as CON, NUL or COM1 (with any extension).
- Paths longer than 260 characters need the `\\\\?\\` prefix unless long paths are
  enabled in the registry.
- `os.kill(pid, 0)` is not a liveness probe there: it terminates the process.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.5)
MAX_PATH = 260
DEFAULT_NAME_LEN = 80

_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])$", re.I)
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_NOT_WORD = re.compile(r"[^\w.-]+")


def is_windows() -> bool:
    return sys.platform == "win32"


# names and paths


def safe_name(
    text: object, *, default: str = "item", max_len: int = DEFAULT_NAME_LEN, strict: bool = False
) -> str:
    """`text` as one file or folder name that is valid on every OS.

    Characters Windows rejects become `_` (with `strict`, everything but letters, digits,
    `.`, `-` and `_` does), trailing dots and spaces go, device names (CON, NUL, COM1...)
    get a leading `_`, and the result is cut to `max_len` keeping a short extension."""
    s = str(text)
    s = (_NOT_WORD if strict else _INVALID).sub("_", s)
    s = s.strip().rstrip(". ")
    if not s.strip("._"):
        s = default
    if _RESERVED.match(s.partition(".")[0].rstrip(" ")):
        s = "_" + s
    if len(s) > max_len:
        stem, ext = os.path.splitext(s)
        if ext and len(ext) <= 16 and len(ext) < max_len:
            s = stem[: max_len - len(ext)].rstrip(". ") + ext
        else:
            s = s[:max_len].rstrip(". ")
    return s or default


def unique_name(name: str, taken: set[str]) -> str:
    """`name`, or `name-2`, `name-3`... so no two names in `taken` differ only by case (as
    on Windows and macOS file systems). Adds the result to `taken` (keep it casefolded)."""
    stem, ext = os.path.splitext(name)
    out, n = name, 1
    while out.casefold() in taken:
        n += 1
        out = f"{stem}-{n}{ext}"
    taken.add(out.casefold())
    return out


def user_path(text: str | os.PathLike[str], base: Path | None = None) -> Path:
    """A path written in a job file or on the command line.

    `~` is expanded, a relative path resolves against `base`, and backslashes count as
    separators on every OS, so `data\\people.csv` written on Windows works on macOS too."""
    s = os.fspath(text)
    if not is_windows() and "\\" in s:
        s = s.replace("\\", "/")
    p = Path(s).expanduser()
    if base is not None and not p.is_absolute():
        p = base / p
    return p


def long_path(path: str | os.PathLike[str]) -> str:
    """On Windows, an absolute path of 260+ characters with the `\\\\?\\` prefix that lifts
    the MAX_PATH limit; anything else unchanged."""
    s = os.fspath(path)
    if not is_windows() or len(s) < MAX_PATH or s.startswith("\\\\?\\"):
        return s
    import ntpath

    s = ntpath.normpath(s)
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s[2:]
    if ntpath.isabs(s):
        return "\\\\?\\" + s
    return s


# files


def retry_locked[T](fn: Callable[[], T], delays: Iterable[float] = RETRY_DELAYS) -> T:
    """Call `fn`, retrying with a short backoff while Windows reports the file in use
    (another process has it open). Elsewhere a failure is raised at once."""
    for delay in (*delays, None):
        try:
            return fn()
        except PermissionError:
            if delay is None or not is_windows():
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def replace_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """`os.replace`, retried while the target is briefly locked on Windows."""
    retry_locked(lambda: os.replace(src, dst))


def unlink_file(path: str | os.PathLike[str], missing_ok: bool = True) -> None:
    retry_locked(lambda: Path(path).unlink(missing_ok=missing_ok))


def atomic_write_text(
    path: Path, text: str, *, encoding: str = "utf-8", newline: str = "\n"
) -> None:
    """Write through a temporary file in the same folder, then replace `path`. Line endings
    are `newline` on every OS (not CRLF on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def atomic_output(path: Path, *, copy_existing: bool = False) -> Iterator[Path]:
    """A temporary path next to `path` to write a whole file to; it replaces `path` when
    the block succeeds and is removed when it fails, so a crash or an error never leaves a
    truncated `path`. `copy_existing` starts the temporary file as a copy of `path` (for an
    append)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The real extension last: some writers (openpyxl) go by it.
    fd, name = tempfile.mkstemp(
        prefix=f".{path.stem[:60]}.", suffix=f".part{path.suffix}", dir=path.parent
    )
    os.close(fd)
    tmp = Path(name)
    try:
        if copy_existing and path.exists():
            shutil.copyfile(path, tmp)
        else:
            tmp.unlink()
        yield tmp
        if tmp.exists():
            _fsync_file(tmp)
            replace_file(tmp, path)
    finally:
        try:
            unlink_file(tmp)
        except OSError:
            pass


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb+") as fh:
            os.fsync(fh.fileno())
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """`atomic_write_text` for bytes."""
    with atomic_output(path) as tmp:
        tmp.write_bytes(data)


class FileLock:
    """An exclusive, non-blocking lock on a file, held until `release()`. The operating
    system drops it when the process ends however it ends (a crash, a kill), so a lock is
    never left stale. A short note about the holder is kept in the file for messages."""

    _OFFSET = 1 << 30  # Windows locks a byte range; past the note, so it stays readable.

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, note: str = "") -> bool:
        """Take the lock; False when another holder has it."""
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(20):
            fd = os.open(long_path(self.path), os.O_RDWR | os.O_CREAT, 0o644)
            try:
                got = _try_lock(fd, self._OFFSET)
            except BaseException:
                os.close(fd)
                raise
            if not got:
                os.close(fd)
                return False
            if not _same_file(fd, self.path):
                # The holder before us removed the file as we opened it; lock the new one.
                _unlock(fd, self._OFFSET)
                os.close(fd)
                continue
            self._fd = fd
            self.write_note(note)
            return True
        return False

    def write_note(self, note: str) -> None:
        if self._fd is None:
            return
        try:
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, note.encode("utf-8"))
        except OSError:
            pass

    def note(self) -> str:
        """What the holder wrote when it took the lock ('' when unreadable)."""
        try:
            return self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        if os.name != "nt":
            # Removed while still locked, so nobody can lock this file in between.
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            _unlock(fd, self._OFFSET)
        finally:
            os.close(fd)
        if os.name == "nt":
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass  # another process opened it meanwhile

    def __enter__(self) -> FileLock:
        if not self.acquire():
            raise BlockingIOError(f"{self.path} is locked")
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _try_lock(fd: int, offset: int) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, offset, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as e:
        if e.errno in (11, 35):  # EAGAIN / EWOULDBLOCK
            return False
        raise
    return True


def _unlock(fd: int, offset: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, offset, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _same_file(fd: int, path: Path) -> bool:
    if os.name == "nt":
        return True
    try:
        a, b = os.fstat(fd), os.stat(path)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _clear_readonly(func: Callable[..., Any], p: str, exc: BaseException) -> None:
    if isinstance(exc, FileNotFoundError):
        return
    if isinstance(exc, PermissionError):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
            return
        except OSError:
            pass
    raise exc


def remove_tree(path: str | os.PathLike[str], delays: Iterable[float] = RETRY_DELAYS) -> bool:
    """Delete a folder and everything in it; True when it is gone.

    On Windows read-only files are made writable first, long paths get the `\\\\?\\`
    prefix, and a file another process holds open is retried for a moment."""
    target = long_path(os.path.abspath(path))
    for delay in (*delays, None):
        try:
            shutil.rmtree(target, onexc=_clear_readonly)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if delay is None or not is_windows():
                break
            time.sleep(delay)
    return not os.path.exists(target)


# console and processes


def ensure_utf8_stdio(streams: Iterable[Any] | None = None) -> None:
    """On Windows, switch stdout/stderr to UTF-8 so printing ✓, → or box drawing to a
    legacy console code page or a redirected file cannot raise UnicodeEncodeError."""
    if not is_windows():
        return
    for s in streams if streams is not None else (sys.stdout, sys.stderr):
        enc = str(getattr(s, "encoding", "") or "").lower().replace("-", "").replace("_", "")
        if enc == "utf8":
            continue
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


CREATE_NO_WINDOW = 0x08000000


def no_window_flags() -> int:
    """`creationflags` that keep a child process from opening a console window on Windows
    (the desktop app has none of its own); 0 elsewhere."""
    return CREATE_NO_WINDOW if is_windows() else 0


def end_process(proc: Any, grace: float = 5.0) -> None:
    """End a child process: ask it to stop (SIGTERM; on Windows TerminateProcess, which is
    immediate) and kill it if it is still running after `grace` seconds."""
    import subprocess

    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()


def merge_env(base: dict[str, str], extra: dict[str, str]) -> dict[str, str]:
    """`base` updated with `extra`. On Windows names are case-insensitive, so `Path` in
    `extra` replaces `PATH` rather than adding a second entry."""
    if not is_windows():
        return {**base, **extra}
    out = dict(base)
    lower = {k.upper(): k for k in out}
    for k, v in extra.items():
        old = lower.get(k.upper())
        if old is not None and old != k:
            del out[old]
        out[k] = v
        lower[k.upper()] = k
    return out


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5


def _win_pid_alive(
    pid: int, kernel32: Any = None, get_last_error: Callable[[], int] | None = None
) -> bool:
    import ctypes

    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        get_last_error = ctypes.get_last_error  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # Access denied means the process exists but belongs to someone else.
        return bool(get_last_error) and get_last_error() == ERROR_ACCESS_DENIED  # type: ignore[misc]
    try:
        code = ctypes.c_uint32()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int | None) -> bool:
    """Whether a process with this id exists on this machine. Never signals the process
    (on Windows `os.kill(pid, 0)` would terminate it)."""
    if not pid or pid <= 0:
        return False
    if is_windows():
        return _win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# cloud-only files (iCloud "Optimise Mac storage", OneDrive Files On-Demand)

SF_DATALESS = 0x40000000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
DOWNLOAD_RETRY_AFTER = 60.0
MAX_DOWNLOAD_THREADS = 4
MAX_FOLDER_DOWNLOADS = 200

_download_lock = threading.Lock()
_download_requested: dict[str, float] = {}
_download_slots = threading.BoundedSemaphore(MAX_DOWNLOAD_THREADS)
_brctl: list[str | None] = []


def is_dataless(path: str | os.PathLike[str]) -> bool:
    """Whether a file or folder is a cloud-only placeholder whose contents are not on this
    machine (reading it blocks until the provider downloads it). Never triggers a download.

    macOS: iCloud Drive's SF_DATALESS flag. Windows: OneDrive's recall-on-data-access
    attribute. Elsewhere always False."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    if sys.platform == "darwin":
        return bool(getattr(st, "st_flags", 0) & SF_DATALESS)
    if is_windows():
        return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)
    return False


def _brctl_download() -> str | None:
    """`brctl` when this macOS still has its `download` command (removed in later releases)."""
    if not _brctl:
        import subprocess

        exe = shutil.which("brctl")
        found = None
        if exe:
            try:
                out = subprocess.run(
                    [exe, "help"], capture_output=True, text=True, timeout=5, check=False
                )
                if re.search(r"^\s*download\b", out.stdout + out.stderr, re.M):
                    found = exe
            except (OSError, subprocess.SubprocessError):
                found = None
        _brctl.append(found)
    return _brctl[0]


def _download(path: str) -> None:
    try:
        exe = _brctl_download() if sys.platform == "darwin" else None
        if exe:
            import subprocess

            try:
                subprocess.run(
                    [exe, "download", path],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=600,
                    check=False,
                )
                return
            except (OSError, subprocess.SubprocessError):
                pass
        _materialise(path)
    finally:
        _download_slots.release()


def _materialise(path: str) -> None:
    """Read the first byte of every cloud-only file at `path` so the provider downloads it."""
    if not os.path.isdir(path):
        _read_one_byte(path)
        return
    n = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for f in filenames:
            p = os.path.join(dirpath, f)
            if n >= MAX_FOLDER_DOWNLOADS:
                return
            if is_dataless(p):
                n += 1
                _read_one_byte(p)


def _read_one_byte(path: str) -> None:
    try:
        with open(path, "rb") as fh:
            fh.read(1)
    except OSError:
        pass


def request_download(path: str | os.PathLike[str], *, force: bool = False) -> bool:
    """Ask the cloud provider to download a cloud-only file or folder, without waiting.

    Runs in a background thread: `brctl download` where macOS still has it, otherwise the
    file is read (which makes the provider fetch it). Repeat requests for the same path
    within a minute are ignored unless `force`. True when a download was started."""
    key = os.fspath(path)
    now = time.monotonic()
    with _download_lock:
        last = _download_requested.get(key)
        if not force and last is not None and now - last < DOWNLOAD_RETRY_AFTER:
            return False
        if not _download_slots.acquire(blocking=False):
            return False
        if len(_download_requested) > 5000:
            _download_requested.clear()
        _download_requested[key] = now
    threading.Thread(target=_download, args=(key,), name="cloud-download", daemon=True).start()
    return True


def wait_until_local(path: str | os.PathLike[str], timeout: float, poll: float = 0.2) -> bool:
    """Request a cloud-only file and wait up to `timeout` seconds for it; True once local."""
    if not is_dataless(path):
        return True
    request_download(path)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        time.sleep(min(poll, max(0.0, end - time.monotonic())))
        if not is_dataless(path):
            return True
    return False
