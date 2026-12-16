"""Per-run log folder: operations.csv, rejected.csv, summary.csv and run.log."""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from d365tool.oscompat import atomic_output

OPS_COLUMNS = [
    "timestamp",
    "run_id",
    "profile",
    "entity",
    "action",
    "match_key",
    "record_id",
    "result",
    "http_status",
    "retries",
    "duration_ms",
    "message",
]
SUMMARY_COLUMNS = [
    "job",
    "profile",
    "user",
    "start",
    "end",
    "rows_read",
    "created",
    "updated",
    "upserted",
    "deleted",
    "skipped",
    "failed",
    "throttling_waits_s",
    "throttled_requests",
    "requests",
    "peak_concurrency",
    "status",
    "run_id",
    "plan_id",
    "entity",
    "action",
    "unchanged",
    "executed",
    "impersonated_user",
]
ERROR_COLUMNS = ["error_code", "error_message"]


def iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts, UTC) if ts is not None else datetime.now(UTC)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _cell(v: Any) -> Any:
    return "" if v is None else v


def trim_partial_line(path: Path, chunk: int = 1 << 16) -> None:
    """Cut a half-written last line (a run killed mid-write) off a log that a resumed run
    appends to, so its rows start on a line of their own."""
    try:
        size = path.stat().st_size
    except OSError:
        return
    if not size:
        return
    with path.open("rb+") as fh:
        fh.seek(size - 1)
        if fh.read(1) == b"\n":
            return
        end = size
        while end > 0:
            start = max(0, end - chunk)
            fh.seek(start)
            nl = fh.read(end - start).rfind(b"\n")
            if nl >= 0:
                fh.truncate(start + nl + 1)
                return
            end = start
        fh.truncate(0)


class RunLogs:
    def __init__(
        self,
        folder: Path,
        run_id: int,
        profile: str,
        entity: str,
        input_columns: list[str],
    ):
        self.folder = folder
        self.run_id = run_id
        self.profile = profile
        self.entity = entity
        folder.mkdir(parents=True, exist_ok=True)
        self._ops_fh, self._ops = self._open("operations.csv", OPS_COLUMNS)
        rej_cols = [c for c in input_columns if c not in ERROR_COLUMNS] + ERROR_COLUMNS
        self._rej_fh, self._rej = self._open("rejected.csv", rej_cols)
        self._log_fh = (folder / "run.log").open("a", encoding="utf-8")

    def _open(self, name: str, cols: list[str]) -> tuple[TextIO, csv.DictWriter[str]]:
        path = self.folder / name
        trim_partial_line(path)
        new = not path.exists() or path.stat().st_size == 0
        fh = path.open("a", newline="", encoding="utf-8")
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        if new:
            w.writeheader()
        return fh, w

    def op(
        self,
        action: str,
        match_key: str,
        record_id: str | None,
        result: str,
        http_status: int | None,
        retries: int,
        duration_ms: int,
        message: str,
    ) -> None:
        self._ops.writerow(
            {
                "timestamp": iso(),
                "run_id": self.run_id,
                "profile": self.profile,
                "entity": self.entity,
                "action": action,
                "match_key": match_key,
                "record_id": _cell(record_id),
                "result": result,
                "http_status": _cell(http_status),
                "retries": retries,
                "duration_ms": duration_ms,
                "message": message,
            }
        )

    def rejected(self, source: dict[str, Any], code: str, message: str) -> None:
        row = {k: _cell(v) for k, v in source.items()}
        row["error_code"] = code
        row["error_message"] = message
        self._rej.writerow(row)

    def log(self, message: str) -> None:
        self._log_fh.write(f"{iso()} {message}\n")

    def flush(self) -> None:
        for fh in (self._ops_fh, self._rej_fh, self._log_fh):
            fh.flush()

    def write_summary(self, summary: dict[str, Any]) -> None:
        with (
            atomic_output(self.folder / "summary.csv") as tmp,
            tmp.open("w", newline="", encoding="utf-8") as fh,
        ):
            w = csv.DictWriter(fh, fieldnames=SUMMARY_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerow({k: _cell(summary.get(k)) for k in SUMMARY_COLUMNS})

    def close(self) -> None:
        for fh in (self._ops_fh, self._rej_fh, self._log_fh):
            fh.close()
