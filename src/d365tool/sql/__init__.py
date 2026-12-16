"""SQL → FetchXML / OData translator, local SQLite planner, FetchXML → SQL (pure: no I/O)."""

from d365tool.sql.dml import DmlStatement, is_dml, parse_dml
from d365tool.sql.errors import (
    BindError,
    DmlGuardError,
    SqlParseError,
    SqlTranslationError,
    UnsupportedSqlError,
)
from d365tool.sql.plan import LocalRemainder, OutputColumn, ServerScan, TranslatedQuery
from d365tool.sql.reverse import FetchXmlSql, fetchxml_entities, fetchxml_to_query, fetchxml_to_sql
from d365tool.sql.translator import describe, explain, translate

__all__ = [
    "BindError",
    "DmlGuardError",
    "DmlStatement",
    "FetchXmlSql",
    "LocalRemainder",
    "OutputColumn",
    "ServerScan",
    "SqlParseError",
    "SqlTranslationError",
    "TranslatedQuery",
    "UnsupportedSqlError",
    "describe",
    "explain",
    "fetchxml_entities",
    "fetchxml_to_query",
    "fetchxml_to_sql",
    "is_dml",
    "parse_dml",
    "translate",
]
