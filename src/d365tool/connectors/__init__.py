"""Connectors the job runner reads from and writes to besides Dataverse entities.

Each module is I/O for one kind of endpoint (files, HTTP, SQL Server, Dataverse change
tracking / audit / metadata) and returns plain `(columns, rows)` tables.
"""
