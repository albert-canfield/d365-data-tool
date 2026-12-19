"""Revert: undo a real run with the same safety as a run (dry run first, explicit
confirmation, nothing silent).

- `data`: what a real run keeps to be undone (`revert-data.sqlite` in its run folder);
- `plan`: the revert plan (what undoing would write; records changed since are skipped);
- `apply`: writing the plan for real;
- `workbook`: the revert review workbook and change files;
- `service`: revert dry runs and real reverts as runs in run history;
- `status`: whether a run can be reverted, and the marks run history shows.
"""
