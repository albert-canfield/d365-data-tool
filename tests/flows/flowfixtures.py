"""Helpers for flow tests: load a flow from YAML text and run it with local fakes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from d365tool.jobs.execution import LocalRunControl
from d365tool.jobs.flow_runner import (
    FlowOptions,
    FlowReport,
    FlowServices,
    JobRequest,
    JobResult,
    load_flow,
    run_flow,
)


def flow_of(text: str):
    return load_flow(text)


class FakeServices(FlowServices):
    """No mail, databases or web APIs: records what tasks asked for."""

    def __init__(self, base: Path):
        super().__init__(base)
        self.mails: list[Any] = []
        self.sql: list[tuple[str, str, str, list[Any]]] = []
        self.sql_result: tuple[list[str], list[list[Any]], int] = ([], [], 0)
        self.kinds: dict[str, str] = {}

    def connection_kind(self, name: str) -> str:
        return self.kinds.get(name, "sqlserver")

    def send_mail(self, connection: str, message: Any) -> None:
        self.mails.append((connection, message))

    def run_sql(self, kind, connection, query, params):
        self.sql.append((kind, connection, query, list(params)))
        return self.sql_result


class FakeJobs:
    """A job launcher that records requests and answers with canned results."""

    def __init__(self, results: dict[str, JobResult] | None = None):
        self.calls: list[JobRequest] = []
        self.results = results or {}
        self.next_id = 100

    async def __call__(self, req: JobRequest) -> JobResult:
        self.calls.append(req)
        self.next_id += 1
        res = self.results.get(req.path.name)
        if res is None:
            res = JobResult(status="planned" if req.dry_run else "ok", rows_written=3)
        res = JobResult(**{**res.__dict__, "run_id": self.next_id})
        return res


def run(
    text: str,
    base: Path,
    *,
    control: LocalRunControl | None = None,
    services: FlowServices | None = None,
    jobs: FakeJobs | None = None,
    **opts: Any,
) -> FlowReport:
    flow = flow_of(text)
    return asyncio.run(
        run_flow(
            flow,
            control=control or LocalRunControl("t"),
            options=FlowOptions(base_dir=base, log_root=base / "logs", **opts),
            services=services or FakeServices(base),
            launcher=jobs or FakeJobs(),
        )
    )


def statuses(rep: FlowReport) -> dict[str, str]:
    return {p: r.status for p, r in rep.tasks.items()}
