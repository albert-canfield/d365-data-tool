from __future__ import annotations


class SqlTranslationError(ValueError):
    """Base class for every error raised while translating SQL."""


class SqlParseError(SqlTranslationError):
    """The SQL text could not be parsed."""


class BindError(SqlTranslationError):
    """A table, column, relationship or option-set label could not be resolved."""


class UnsupportedSqlError(SqlTranslationError):
    """Valid SQL that the server cannot run and that would need local evaluation."""


class DmlGuardError(SqlTranslationError):
    """A data-changing statement was refused by a safety rule (e.g. DELETE without WHERE)."""
