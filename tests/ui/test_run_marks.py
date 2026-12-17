"""Runs that wrote nothing to Dynamics show a yellow check with a tooltip."""

from __future__ import annotations

import json

from d365tool.ui.runview import BADGE, run_mark, run_view


def run(status: str, detail: dict) -> dict:
    return {"id": 1, "kind": "job", "status": status, "detail": json.dumps(detail)}


def test_dry_run_ok_is_yellow_with_title():
    v = run_view(run("planned", {"dry_run": True}), None)
    assert v["badge"] == "dry" and v["badge_title"].startswith("Dry run")


def test_local_only_ok_is_yellow_with_title():
    v = run_view(run("ok", {"local_only": True}), None)
    assert v["badge"] == "dry" and "Local files only" in v["badge_title"]


def test_real_run_stays_green_and_failures_stay_red():
    assert run_view(run("ok", {}), None)["badge"] == BADGE["ok"]
    assert run_view(run("failed", {"dry_run": True}), None)["badge"] == BADGE["failed"]


def test_run_mark():
    assert run_mark(run("ok", {"dry_run": True})) == "dry"
    assert run_mark(run("ok", {"local_only": True})) == "local"
    assert run_mark(run("ok", {})) is None
    assert run_mark({"detail": None}) is None
