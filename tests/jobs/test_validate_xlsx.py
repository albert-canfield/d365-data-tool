"""Offline validation reads a workbook source's header row (`header_row`, `sheet`), so the
steps after it are checked."""

from __future__ import annotations

import openpyxl

from d365tool.jobs.models import Job
from d365tool.jobs.validate import check_structure


def workbook(path, title_row: bool = True) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    if title_row:
        ws.append(["Price list"])
    ws.append(["product_code", " price_per_unit "])
    ws.append([1, 0.82])
    wb.save(path)


def job(header_row: int, column: str = "price_per_unit") -> Job:
    return Job.model_validate(
        {
            "job": "contoso-prices",
            "sources": {
                "prices": {"type": "xlsx", "path": "prices.xlsx", "header_row": header_row}
            },
            "steps": [{"name": "p", "sql": f"SELECT product_code, {column} FROM prices"}],
        }
    )


def messages(findings) -> list[str]:
    return [f"{f.level} {f.where}: {f.message}" for f in findings]


def test_the_header_row_is_read_and_steps_are_checked(tmp_path):
    workbook(tmp_path / "prices.xlsx")
    findings, _ = check_structure(job(2), base_dir=tmp_path)
    assert not any("not checked" in m for m in messages(findings)), messages(findings)


def test_a_wrong_column_after_a_workbook_source_is_reported(tmp_path):
    workbook(tmp_path / "prices.xlsx")
    findings, _ = check_structure(job(2, column="price"), base_dir=tmp_path)
    assert any("no such column: price" in m for m in messages(findings)), messages(findings)


def test_reading_the_title_row_as_the_header_is_caught(tmp_path):
    workbook(tmp_path / "prices.xlsx")
    findings, _ = check_structure(job(1), base_dir=tmp_path)
    assert any("product_code" in m for m in messages(findings)), messages(findings)
