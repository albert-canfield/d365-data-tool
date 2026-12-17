"""Transform and script step definitions (the `transform:` and `script:` keys of a step).

A transform is a form-shaped description of a common data-flow operation (derived
column, conditional split, lookup, sort, aggregate, ...). It compiles to SQL
(`d365tool.jobs.compile`) that runs like any SQL step, so a transform can always be
turned into a plain SQL step. Expressions use the job expression language
(`d365tool.jobs.expressions`).

Inputs name tables: a source, a step, a named destination, or one output of a
multi-output step as `<step>.<output>` (the table `<step>__<output>`).
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
OUTPUT_SEP = "__"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


def table_ref(ref: str) -> str:
    """`<step>.<output>` as its table name `<step>__<output>`; other names unchanged."""
    a, dot, b = ref.strip().partition(".")
    if dot and NAME_RE.match(a) and NAME_RE.match(b):
        return a + OUTPUT_SEP + b
    return ref.strip()


def not_bool(v: object) -> object:
    """Names that YAML read as booleans get a clear error instead of 'not a string'."""
    if isinstance(v, bool):
        word = "true" if v else "false"
        raise ValueError(
            f"got the boolean {word}: YAML reads true / false (and, in older tools, yes / no "
            f"/ on / off) as booleans. Put the name in quotes, e.g. name: '{word}'"
        )
    return v


Name = Annotated[str, BeforeValidator(not_bool)]


def _name(v: str) -> str:
    if not NAME_RE.match(v):
        raise ValueError(f"'{v}' is not a valid name (letters, digits, underscore)")
    return v


Input = Annotated[
    str,
    Field(
        description="Table to read: a source, step or named destination; `step.output` for "
        "one output of a split or lookup."
    ),
]


class DerivedColumn(_Model):
    """Add columns, or replace existing ones, with expressions (SSIS Derived Column)."""

    type: Literal["derived_column"] = Field(description="Derived column.")
    input: Input
    columns: dict[str, str] = Field(
        description="Column name -> expression. A name the input already has is replaced in "
        "place; a new name is added at the end. Every expression reads the input's values."
    )

    @field_validator("columns")
    @classmethod
    def _names(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("derived_column needs at least one column")
        for k in v:
            if not k.strip():
                raise ValueError("a derived column needs a name")
        return v


class SplitOutput(_Model):
    name: Name = Field(description="Output name; its table is `<step>__<name>`.")
    condition: str = Field(description="Expression; rows where it is true go to this output.")

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        return _name(v)


class ConditionalSplit(_Model):
    """Route rows to named outputs by ordered conditions (SSIS Conditional Split).

    A row goes to the first output whose condition is true, else to the default output.
    The step's own table holds every row with an `_output` column naming its output."""

    type: Literal["conditional_split"] = Field(description="Conditional split.")
    input: Input
    outputs: list[SplitOutput] = Field(
        description="Conditions in evaluation order, each with an output name."
    )
    default_output: Name = Field("default", description="Output for rows that match no condition.")

    @field_validator("default_output")
    @classmethod
    def _valid_default_output(cls, v: str) -> str:
        return _name(v)

    @model_validator(mode="after")
    def _unique(self) -> ConditionalSplit:
        if not self.outputs:
            raise ValueError("conditional_split needs at least one output")
        names = [o.name.lower() for o in self.outputs] + [self.default_output.lower()]
        if len(set(names)) != len(names):
            raise ValueError("conditional_split output names must be unique")
        return self


class Lookup(_Model):
    """Join each input row to a reference table on key columns (SSIS Lookup).

    Outputs: the step's table (matched rows; every row when no_match is null),
    `<step>__matched`, and `<step>__unmatched` when no_match is redirect."""

    type: Literal["lookup"] = Field(description="Lookup.")
    input: Input
    reference: str = Field(description="Reference table (a source or step) to look up in.")
    keys: dict[str, str] = Field(description="Input column -> reference column to match on.")
    columns: dict[str, str] = Field(
        default_factory=dict,
        description="Output column -> reference column to copy. Empty: every reference "
        "column that isn't a key and isn't already in the input.",
    )
    match: Literal["first", "all", "error"] = Field(
        "first",
        description="Several reference rows match: use the first, return one row per match, "
        "or fail the step.",
    )
    no_match: Literal["null", "redirect", "error"] = Field(
        "null",
        description="No reference row matches: keep the row with empty lookup columns, send "
        "it to the unmatched output, or fail the step.",
    )
    ignore_case: bool = Field(False, description="Compare text keys without regard to case.")

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("lookup needs at least one key")
        return v


class Sort(_Model):
    """Order rows (SSIS Sort); optionally drop rows that repeat every column."""

    type: Literal["sort"] = Field(description="Sort.")
    input: Input
    by: list[str] = Field(
        description="Sort columns in order; add ' desc' for descending, e.g. 'amount desc'."
    )
    remove_duplicates: bool = Field(False, description="Drop rows identical in every column.")

    @field_validator("by")
    @classmethod
    def _by(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("sort needs at least one column")
        for item in v:
            parse_sort_key(item)
        return v


def parse_sort_key(item: str) -> tuple[str, bool]:
    """('column', descending) for 'column', 'column asc' or 'column desc'."""
    parts = item.strip().rsplit(None, 1)
    if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
        return parts[0].strip(), parts[1].lower() == "desc"
    if not item.strip():
        raise ValueError("empty sort column")
    return item.strip(), False


AGG_FUNCTIONS = ("count", "count_all", "count_distinct", "sum", "avg", "min", "max")


class Aggregation(_Model):
    name: str = Field(description="Output column name.")
    function: Literal["count", "count_all", "count_distinct", "sum", "avg", "min", "max"] = Field(
        description="count: non-empty values; count_all: rows; count_distinct: distinct values."
    )
    column: str | None = Field(None, description="Input column (not used by count_all).")

    @model_validator(mode="after")
    def _col(self) -> Aggregation:
        if self.function != "count_all" and not self.column:
            raise ValueError(f"{self.function} needs a column")
        return self


class Aggregate(_Model):
    """Group rows and compute counts, sums, averages, minimums and maximums (SSIS Aggregate)."""

    type: Literal["aggregate"] = Field(description="Aggregate.")
    input: Input
    group_by: list[str] = Field(
        default_factory=list, description="Columns to group by; empty: one row for all input."
    )
    aggregations: list[Aggregation] = Field(
        default_factory=list, description="Computed columns, after the group-by columns."
    )

    @model_validator(mode="after")
    def _some(self) -> Aggregate:
        if not self.group_by and not self.aggregations:
            raise ValueError("aggregate needs group_by columns or aggregations")
        return self


class MergeJoin(_Model):
    """Join two tables on key columns (SSIS Merge Join; no sorting needed)."""

    type: Literal["merge_join"] = Field(description="Merge join.")
    left: str = Field(description="Left table.")
    right: str = Field(description="Right table.")
    join: Literal["inner", "left", "full"] = Field(
        "inner", description="inner: matching rows; left: every left row; full: every row."
    )
    keys: dict[str, str] = Field(description="Left column -> right column to join on.")
    left_columns: list[str] = Field(
        default_factory=list, description="Left columns to output; empty: all."
    )
    right_columns: list[str] = Field(
        default_factory=list,
        description="Right columns to output; empty: all whose names the left output lacks.",
    )
    nulls_equal: bool = Field(False, description="Treat empty keys on both sides as a match.")

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("merge_join needs at least one key")
        return v


class UnionAll(_Model):
    """Stack the rows of several tables (SSIS Union All)."""

    type: Literal["union_all"] = Field(description="Union all.")
    inputs: list[str] = Field(description="Tables to combine, in order.")
    columns: list[str] = Field(
        default_factory=list, description="Output columns; empty: the first input's columns."
    )
    mapping: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description="Per input: output column -> input column, where the names differ. "
        "Unmapped output columns read the same-named input column, or are empty.",
    )

    @field_validator("inputs")
    @classmethod
    def _two(cls, v: list[str]) -> list[str]:
        if len(v) < 2:
            raise ValueError("union_all needs at least two inputs")
        return v


CONVERT_TYPES = ("text", "integer", "real", "decimal", "boolean", "date", "datetime", "time")


class Conversion(_Model):
    column: str = Field(description="Input column to convert.")
    to: Literal["text", "integer", "real", "decimal", "boolean", "date", "datetime", "time"] = (
        Field(description="Target type.")
    )
    name: str | None = Field(
        None, description="Output column; empty: replace the input column in place."
    )
    scale: int | None = Field(None, ge=0, le=28, description="Decimal places (decimal).")


class DataConversion(_Model):
    """Convert column types (SSIS Data Conversion); `type: cast` is the same."""

    type: Literal["data_conversion", "cast"] = Field(description="Data conversion.")
    input: Input
    conversions: list[Conversion] = Field(description="Columns to convert.")

    @field_validator("conversions")
    @classmethod
    def _some(cls, v: list[Conversion]) -> list[Conversion]:
        if not v:
            raise ValueError("data_conversion needs at least one conversion")
        return v


class Pivot(_Model):
    """Turn the values of one column into columns (SSIS Pivot)."""

    type: Literal["pivot"] = Field(description="Pivot.")
    input: Input
    keys: list[str] = Field(description="Columns that identify an output row.")
    pivot_column: str = Field(description="Column whose values become column names.")
    value_column: str = Field(description="Column whose values fill the new columns.")
    values: list[str] = Field(description="Pivot values to turn into columns, in order.")
    aggregate: Literal["max", "min", "sum", "avg", "count"] = Field(
        "max", description="How several values for one cell combine."
    )
    prefix: str = Field("", description="Text put before each new column name.")
    names: dict[str, str] = Field(
        default_factory=dict,
        description="Pivot value -> column name, where it isn't prefix + value.",
    )

    @field_validator("values")
    @classmethod
    def _some(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("pivot needs at least one value")
        return v


class Unpivot(_Model):
    """Turn columns into rows (SSIS Unpivot)."""

    type: Literal["unpivot"] = Field(description="Unpivot.")
    input: Input
    columns: list[str] = Field(description="Columns to turn into rows.")
    keep: list[str] = Field(
        default_factory=list,
        description="Columns copied to every output row; empty: all the others.",
    )
    name_column: str = Field("attribute", description="Output column with the column name.")
    value_column: str = Field("value", description="Output column with the value.")
    skip_nulls: bool = Field(True, description="Leave out empty values.")
    labels: dict[str, str] = Field(
        default_factory=dict,
        description="Column -> text put in the name column, where it isn't the column name.",
    )

    @field_validator("columns")
    @classmethod
    def _some(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("unpivot needs at least one column")
        return v


class RowCount(_Model):
    """Pass rows through and store their number in a job var (SSIS Row Count)."""

    type: Literal["row_count"] = Field(description="Row count.")
    input: Input
    variable: Name = Field(description="Job var that receives the count; later steps read :var.")

    @field_validator("variable")
    @classmethod
    def _valid_variable(cls, v: str) -> str:
        return _name(v)


class SelectColumns(_Model):
    """Keep, drop, rename and reorder columns."""

    type: Literal["select_columns"] = Field(description="Select columns.")
    input: Input
    columns: list[str] = Field(
        default_factory=list, description="Columns to keep, in output order; empty: all."
    )
    drop: list[str] = Field(default_factory=list, description="Columns to leave out.")
    rename: dict[str, str] = Field(default_factory=dict, description="Old name -> new name.")


class Distinct(_Model):
    """Remove duplicate rows."""

    type: Literal["distinct"] = Field(description="Distinct.")
    input: Input
    columns: list[str] = Field(
        default_factory=list,
        description="Columns that define a duplicate (the first row of each is kept); "
        "empty: every column.",
    )


class Sample(_Model):
    """Keep the first N rows, or a repeatable random sample (SSIS Row / Percentage Sampling)."""

    type: Literal["sample"] = Field(description="Sample.")
    input: Input
    rows: int | None = Field(None, ge=0, description="Number of rows to keep.")
    percent: float | None = Field(None, gt=0, le=100, description="Percentage of rows to keep.")
    random: bool = Field(
        False, description="Pick rows at random (repeatable with the seed) instead of the first."
    )
    seed: int = Field(0, description="Random seed; the same seed picks the same rows.")

    @model_validator(mode="after")
    def _one(self) -> Sample:
        if (self.rows is None) == (self.percent is None):
            raise ValueError("sample needs exactly one of rows or percent")
        return self


def _unique_names(names: list[str], what: str) -> None:
    low = [n.lower() for n in names]
    if len(set(low)) != len(low):
        raise ValueError(f"{what}: a name is used twice")


COMPARE_OUTPUTS = ("new", "changed", "unchanged", "missing")


class Compare(_Model):
    """Compare two tables by key columns (diff): new, changed, unchanged and missing rows.

    Outputs `<step>__new` (input rows whose key isn't in compare_to), `__changed`,
    `__unchanged` and `__missing` (compare_to rows whose key isn't in the input, with
    compare_to's columns). The step's own table holds the input rows plus the missing ones,
    with a `_status` column. Keys should be unique on each side."""

    type: Literal["compare"] = Field(description="Compare (diff).")
    input: Input
    compare_to: str = Field(
        description="Table with the existing data, e.g. records read from the target."
    )
    keys: list[str] = Field(description="Columns that identify a row; both tables have them.")
    columns: list[str] = Field(
        default_factory=list,
        description="Columns compared; empty: every non-key column both tables have.",
    )
    ignore_case: bool = Field(False, description="Compare text, keys included, ignoring case.")
    ignore_whitespace: bool = Field(
        False, description="Ignore leading, trailing and repeated spaces in text."
    )
    empty_as_null: bool = Field(
        True, description="Treat empty text as empty (NULL), as Dataverse stores it."
    )
    changes_column: str | None = Field(
        None,
        description="Add this column to changed rows, listing the changed columns "
        "(comma-separated); empty: not added.",
    )

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("compare needs at least one key column")
        return v


FINGERPRINT_ALGORITHMS = ("sha256", "md5")


class Fingerprint(_Model):
    """Add a hash of chosen columns, for change detection (a stable, documented form).

    Each value is written as text (NULL as `\\N`, numbers without their type so 5, 5.0 and
    '5' agree), `\\` and `|` are escaped, the values are joined with `|` in column order and
    hashed; see `d365tool.jobs.datafuncs`."""

    type: Literal["fingerprint"] = Field(description="Fingerprint (row hash).")
    input: Input
    columns: list[str] = Field(
        default_factory=list, description="Columns hashed, in this order; empty: every column."
    )
    name: str = Field("_hash", description="Output column with the hash.")
    algorithm: Literal["sha256", "md5"] = Field("sha256", description="Hash function.")
    trim: bool = Field(True, description="Ignore leading and trailing spaces in text.")
    ignore_case: bool = Field(False, description="Hash text without regard to case.")
    normalize_numbers: bool = Field(
        True, description="Numeric text hashes like the number ('5.00' like 5)."
    )
    empty_as_null: bool = Field(True, description="Empty text hashes like an empty value.")


MASK_STRATEGIES = (
    "fake_name",
    "fake_email",
    "fake_phone",
    "hash",
    "redact",
    "partial",
    "shift_date",
    "random_number_in_range",
    "null",
)


class MaskRule(_Model):
    column: str = Field(description="Column to mask (replaced in place).")
    strategy: Literal[
        "fake_name",
        "fake_email",
        "fake_phone",
        "hash",
        "redact",
        "partial",
        "shift_date",
        "random_number_in_range",
        "null",
    ] = Field(description="How the value is replaced.")
    part: Literal["full", "first", "last"] = Field(
        "full", description="fake_name: a full name, or only a first or last name."
    )
    keep_domain: bool = Field(False, description="fake_email: keep the original domain.")
    keep_country_code: bool = Field(
        False, description="fake_phone: keep the international prefix (+44)."
    )
    text: str = Field("***", description="redact: the text every value becomes.")
    keep_first: int = Field(0, ge=0, description="partial: characters kept at the start.")
    keep_last: int = Field(0, ge=0, description="partial: characters kept at the end.")
    mask_char: str = Field("*", min_length=1, max_length=1, description="partial: mask character.")
    days: int = Field(30, ge=1, description="shift_date: largest shift in days, either way.")
    key_column: str | None = Field(
        None, description="shift_date: column whose value picks the shift (e.g. the id)."
    )
    min: float = Field(0, description="random_number_in_range: smallest value.")
    max: float = Field(100, description="random_number_in_range: largest value.")
    decimals: int = Field(0, ge=0, le=10, description="random_number_in_range: decimals.")


SEED_RE = re.compile(r"^(keychain:[^/\s]+/\S+|env:[A-Za-z_]\w*|@[A-Za-z_]\w*)$")


class Mask(_Model):
    """Mask or anonymise columns (copying production data to a test environment).

    Repeatable: the same value gives the same result in every run and table, derived with
    HMAC-SHA256 from a secret seed; empty values stay empty (except strategy null)."""

    type: Literal["mask"] = Field(description="Mask (anonymise).")
    input: Input
    columns: list[MaskRule] = Field(description="Columns to mask and how.")
    seed: str = Field(
        "env:D365TOOL_MASK_SEED",
        description="Secret that makes the output repeatable: keychain:<service>/<name>, "
        "env:NAME or @var.",
    )

    @field_validator("seed")
    @classmethod
    def _seed(cls, v: str) -> str:
        if not SEED_RE.match(v.strip()):
            raise ValueError(
                "seed must be a reference, not the secret: keychain:<service>/<name>, "
                "env:NAME or @var"
            )
        return v.strip()

    @field_validator("columns")
    @classmethod
    def _cols(cls, v: list[MaskRule]) -> list[MaskRule]:
        if not v:
            raise ValueError("mask needs at least one column")
        _unique_names([r.column for r in v], "mask columns")
        return v


RULES = (
    "required",
    "email",
    "phone",
    "uk_postcode",
    "vat",
    "regex",
    "range",
    "length",
    "in_list",
)


class Rule(_Model):
    column: str = Field(description="Column checked.")
    rule: Literal[
        "required", "email", "phone", "uk_postcode", "vat", "regex", "range", "length", "in_list"
    ] = Field(description="The check; every rule but required passes empty values.")
    pattern: str | None = Field(None, description="regex: the whole value must match it.")
    min: float | str | None = Field(
        None,
        description="range: lowest value (a number or an ISO date); length: fewest characters.",
    )
    max: float | str | None = Field(
        None, description="range: highest value; length: most characters."
    )
    values: list[str] = Field(default_factory=list, description="in_list: allowed values.")
    ignore_case: bool = Field(False, description="in_list / regex: ignore case.")
    message: str | None = Field(
        None, description="Text in the errors column; default: column: rule."
    )

    @model_validator(mode="after")
    def _settings(self) -> Rule:
        if self.rule == "regex":
            if not self.pattern:
                raise ValueError("a regex rule needs a pattern")
            try:
                re.compile(self.pattern)
            except re.error as e:
                raise ValueError(f"pattern is not a valid regular expression: {e}") from None
        if self.rule in ("range", "length") and self.min is None and self.max is None:
            raise ValueError(f"a {self.rule} rule needs min or max")
        if self.rule == "length":
            for b in (self.min, self.max):
                if b is not None and not isinstance(b, int | float):
                    raise ValueError("length min and max are numbers of characters")
        if self.rule == "in_list" and not self.values:
            raise ValueError("an in_list rule needs values")
        return self


class ValidateRows(_Model):
    """Check columns against rules (e-mail, phone, UK postcode, VAT number, regex, range,
    length, required, allowed values).

    Outputs `<step>__valid` (rows passing every rule, input columns) and `<step>__invalid`
    (the others, with the errors column). The step's own table holds every row with the
    errors column (empty when valid)."""

    type: Literal["validate"] = Field(description="Validate.")
    input: Input
    rules: list[Rule] = Field(description="Rules, checked on every row.")
    errors_column: str = Field("_errors", description="Column listing the failed rules.")

    @field_validator("rules")
    @classmethod
    def _some(cls, v: list[Rule]) -> list[Rule]:
        if not v:
            raise ValueError("validate needs at least one rule")
        return v


class Dedupe(_Model):
    """Keep one row per key: the first or last by an order (e.g. latest modifiedon).

    The step's table holds the kept rows (in input order); `<step>__duplicates` the others."""

    type: Literal["dedupe"] = Field(description="Dedupe.")
    input: Input
    keys: list[str] = Field(description="Columns that identify a duplicate.")
    order_by: list[str] = Field(
        default_factory=list,
        description="Order within a key; add ' desc' for descending; empty: input order.",
    )
    keep: Literal["first", "last"] = Field("first", description="Row kept in that order.")
    ignore_case: bool = Field(False, description="Compare text keys without regard to case.")

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("dedupe needs at least one key column")
        return v

    @field_validator("order_by")
    @classmethod
    def _order(cls, v: list[str]) -> list[str]:
        for item in v:
            parse_sort_key(item)
        return v


WINDOW_FUNCTIONS = (
    "row_number",
    "rank",
    "dense_rank",
    "running_sum",
    "running_count",
    "running_avg",
    "lag",
    "lead",
)


class WindowColumn(_Model):
    name: str = Field(description="Output column.")
    function: Literal[
        "row_number",
        "rank",
        "dense_rank",
        "running_sum",
        "running_count",
        "running_avg",
        "lag",
        "lead",
    ] = Field(description="What the column holds.")
    column: str | None = Field(None, description="Input column (running_*, lag, lead).")
    offset: int = Field(1, ge=1, description="lag / lead: rows back or ahead.")
    default: float | str | None = Field(None, description="lag / lead: value past the edge.")

    @model_validator(mode="after")
    def _col(self) -> WindowColumn:
        if self.function not in ("row_number", "rank", "dense_rank") and not self.column:
            raise ValueError(f"{self.function} needs a column")
        return self


class RowNumber(_Model):
    """Number rows, rank them, or add running totals and previous / next values, per
    partition and in an order (SQL window functions)."""

    type: Literal["row_number"] = Field(description="Row number / window.")
    input: Input
    partition_by: list[str] = Field(
        default_factory=list, description="Columns that restart the numbering; empty: none."
    )
    order_by: list[str] = Field(
        default_factory=list,
        description="Order within a partition; add ' desc' for descending; empty: input order.",
    )
    columns: list[WindowColumn] = Field(
        default_factory=lambda: [{"name": "row_number", "function": "row_number"}],
        validate_default=True,
        description="Columns to add.",
    )

    @field_validator("order_by")
    @classmethod
    def _order(cls, v: list[str]) -> list[str]:
        for item in v:
            parse_sort_key(item)
        return v

    @model_validator(mode="after")
    def _check(self) -> RowNumber:
        if not self.columns:
            raise ValueError("row_number needs at least one column")
        _unique_names([c.name for c in self.columns], "row_number columns")
        for c in self.columns:
            if c.function in ("rank", "dense_rank") and not self.order_by:
                raise ValueError(f"{c.function} needs order_by")
        return self


class SplitRows(_Model):
    """Split a delimited value into rows ('a;b;c' gives three rows), with its position."""

    type: Literal["split_rows"] = Field(description="Split into rows.")
    input: Input
    column: str = Field(description="Column with the delimited text.")
    separator: str = Field(";", description="Text between the parts.")
    name: str | None = Field(
        None, description="Output column for a part; empty: replace the column in place."
    )
    position_column: str | None = Field(
        "_position", description="Column with the part's position (1, 2, ...); empty: none."
    )
    trim: bool = Field(True, description="Remove spaces around each part.")
    skip_empty: bool = Field(True, description="Leave out empty parts.")
    keep_empty_rows: bool = Field(
        False, description="Keep rows whose value has no parts, with an empty part."
    )


class JoinRows(_Model):
    """Join the values of a column per group into one text (string_agg)."""

    type: Literal["join_rows"] = Field(description="Join rows.")
    input: Input
    group_by: list[str] = Field(
        default_factory=list, description="Columns that make a group; empty: one group."
    )
    column: str = Field(description="Column whose values are joined.")
    name: str | None = Field(None, description="Output column; empty: the column's own name.")
    separator: str = Field(", ", description="Text between values.")
    order_by: list[str] = Field(
        default_factory=list,
        description="Order of the values; add ' desc' for descending; empty: input order.",
    )
    distinct: bool = Field(False, description="Leave out repeated values.")

    @field_validator("order_by")
    @classmethod
    def _order(cls, v: list[str]) -> list[str]:
        for item in v:
            parse_sort_key(item)
        return v


class JsonExtract(_Model):
    """Read fields of a JSON column into columns (JSON paths like $.address.city)."""

    type: Literal["json_extract"] = Field(description="JSON extract.")
    input: Input
    column: str = Field(description="Column holding JSON text.")
    fields: dict[str, str] = Field(
        description="Output column -> JSON path ($.a.b, $.items[0].sku); objects and arrays "
        "come out as JSON text, invalid JSON as empty."
    )
    keep_source: bool = Field(True, description="Keep the JSON column.")

    @field_validator("fields")
    @classmethod
    def _paths(cls, v: dict[str, str]) -> dict[str, str]:
        from d365tool.jobs.exprfuncs import json_path

        if not v:
            raise ValueError("json_extract needs at least one field")
        for k, p in v.items():
            if json_path(p) is None:
                raise ValueError(f"{k}: '{p}' is not a JSON path like $.a.b[0]")
        return v


class JsonBuild(_Model):
    """Build a JSON object (or array) column from columns."""

    type: Literal["json_build"] = Field(description="JSON build.")
    input: Input
    name: str = Field("json", description="Output column with the JSON text.")
    shape: Literal["object", "array"] = Field(
        "object", description="object: key -> value; array: the values in order."
    )
    fields: dict[str, str] = Field(
        description="JSON key -> input column (for an array, the keys are only labels)."
    )
    skip_nulls: bool = Field(False, description="Leave out empty values.")
    drop_columns: bool = Field(False, description="Drop the columns put into the JSON.")

    @field_validator("fields")
    @classmethod
    def _some(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("json_build needs at least one field")
        return v


class XmlExtract(_Model):
    """Read values from an XML column into columns with simple XPath (a/b, //b, a/@id).

    Documents with a DOCTYPE or entity declarations give empty values: nothing external is
    ever read."""

    type: Literal["xml_extract"] = Field(description="XML extract.")
    input: Input
    column: str = Field(description="Column holding XML text.")
    fields: dict[str, str] = Field(
        description="Output column -> path: a/b, .//b, /root/a, a/@attr, b[@type='work']."
    )
    ignore_namespaces: bool = Field(True, description="Match element names without namespaces.")
    keep_source: bool = Field(True, description="Keep the XML column.")

    @field_validator("fields")
    @classmethod
    def _paths(cls, v: dict[str, str]) -> dict[str, str]:
        from d365tool.jobs.datafuncs import xml_path

        if not v:
            raise ValueError("xml_extract needs at least one field")
        for k, p in v.items():
            if xml_path(p) is None:
                raise ValueError(f"{k}: '{p}' is not a supported path (a/b, //b, a/@id)")
        return v


AUDIT_ITEMS = (
    "run_id",
    "run_started",
    "job",
    "step",
    "profile",
    "user",
    "host",
    "source_file",
    "now",
)
AuditItem = Literal[
    "run_id", "run_started", "job", "step", "profile", "user", "host", "source_file", "now"
]


def _default_audit() -> dict[str, str]:
    return {
        "_run_id": "run_id",
        "_run_started": "run_started",
        "_job": "job",
        "_profile": "profile",
        "_user": "user",
    }


class AuditColumns(_Model):
    """Add run information to every row: run id, start time, job, step, environment
    profile, user, machine, source file (the `_file` column of a multi-file source)."""

    type: Literal["audit_columns"] = Field(description="Audit columns.")
    input: Input
    columns: dict[str, AuditItem] = Field(
        default_factory=_default_audit,  # type: ignore[arg-type]
        description="Output column -> what it holds.",
    )

    @field_validator("columns")
    @classmethod
    def _some(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("audit_columns needs at least one column")
        return v


FUZZY_METHODS = ("combined", "token_set", "token_sort", "jaro_winkler")
FuzzyMethod = Literal["combined", "token_set", "token_sort", "jaro_winkler"]


class FuzzyLookup(_Model):
    """Match each input row to the most similar reference rows on text columns (SSIS Fuzzy
    Lookup).

    Outputs: the step's table (every input row, with the best matches; no match: empty
    reference columns), `<step>__matched` and `<step>__unmatched` (input columns only)."""

    type: Literal["fuzzy_lookup"] = Field(description="Fuzzy lookup.")
    input: Input
    reference: str = Field(description="Reference table to match against.")
    match: dict[str, str] = Field(description="Input column -> reference column compared fuzzily.")
    block: dict[str, str] = Field(
        default_factory=dict,
        description="Input column -> reference column that must be equal (e.g. postcode).",
    )
    threshold: float = Field(0.8, ge=0, le=1, description="Lowest score that counts as a match.")
    top: int = Field(1, ge=1, le=100, description="Matches kept per input row.")
    columns: dict[str, str] = Field(
        default_factory=dict,
        description="Output column -> reference column; empty: every reference column, "
        "with the prefix.",
    )
    prefix: str = Field("ref_", description="Put before copied reference column names.")
    score_column: str = Field("_score", description="Column with the similarity (0 to 1).")
    rank_column: str = Field("_rank", description="Column with the match's rank, when top > 1.")
    confidence_column: str | None = Field(
        None,
        description="Column with the confidence (0 to 1) that the match is the right one: "
        "its similarity times its share of the scores of every reference row at or above "
        "the threshold (SSIS _Confidence); empty: not added.",
    )
    similarity_prefix: str | None = Field(
        None,
        description="Add each compared column's own similarity as <prefix><input column> "
        "(SSIS _Similarity_<column>); empty: not added.",
    )
    method: FuzzyMethod = Field(
        "combined",
        description="Similarity: combined (token set and token sort), token_set, token_sort or "
        "jaro_winkler.",
    )
    ignore_accents: bool = Field(True, description="Treat 'é' and 'e' as the same.")
    ignore_punctuation: bool = Field(True, description="Ignore punctuation.")
    remove_suffixes: bool = Field(
        True, description="Ignore business suffixes at the end (Ltd, Limited, Inc, GmbH, ...)."
    )
    stopwords: list[str] = Field(
        default_factory=list, description="More words to ignore, e.g. group, holdings."
    )
    weights: dict[str, float] = Field(
        default_factory=dict, description="Input column -> weight in the score; default 1."
    )

    @field_validator("match")
    @classmethod
    def _some(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("fuzzy_lookup needs at least one match column")
        return v


class FuzzyGroup(_Model):
    """Cluster near-duplicate rows of one table (SSIS Fuzzy Grouping), e.g. duplicate
    contacts.

    Each row joins the group of the most similar earlier canonical row (rows taken in
    order_by order) or starts a group; adds the group id (the canonical row's number),
    group size, a canonical flag and the similarity to the canonical row."""

    type: Literal["fuzzy_group"] = Field(description="Fuzzy group.")
    input: Input
    columns: list[str] = Field(description="Text columns compared.")
    block: list[str] = Field(
        default_factory=list, description="Columns that must be equal within a group."
    )
    threshold: float = Field(0.85, ge=0, le=1, description="Lowest score to join a group.")
    order_by: list[str] = Field(
        default_factory=list,
        description="Which row is canonical: first in this order (' desc' for descending); "
        "empty: input order.",
    )
    group_column: str = Field("_group_id", description="Column with the group id.")
    size_column: str = Field("_group_size", description="Column with the group's row count.")
    canonical_column: str = Field("_is_canonical", description="Column: 1 for the canonical row.")
    score_column: str = Field("_score", description="Column with the similarity to it.")
    row_column: str | None = Field(
        None, description="Add the row's own number (group ids refer to it); empty: not added."
    )
    clean_suffix: str | None = Field(
        None,
        description="Add each compared column's canonical value as <column><suffix>; "
        "empty: not added.",
    )
    similarity_prefix: str | None = Field(
        None,
        description="Add each compared column's similarity to the canonical row as "
        "<prefix><column> (SSIS _Similarity_<column>); empty: not added.",
    )
    method: FuzzyMethod = Field(
        "combined",
        description="Similarity: combined (token set and token sort), token_set, token_sort or "
        "jaro_winkler.",
    )
    ignore_accents: bool = Field(True, description="Treat 'é' and 'e' as the same.")
    ignore_punctuation: bool = Field(True, description="Ignore punctuation.")
    remove_suffixes: bool = Field(
        True, description="Ignore business suffixes at the end (Ltd, Limited, Inc, GmbH, ...)."
    )
    stopwords: list[str] = Field(
        default_factory=list, description="More words to ignore, e.g. group, holdings."
    )
    weights: dict[str, float] = Field(
        default_factory=dict, description="Input column -> weight in the score; default 1."
    )

    @field_validator("columns")
    @classmethod
    def _some(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("fuzzy_group needs at least one column")
        return v

    @field_validator("order_by")
    @classmethod
    def _order(cls, v: list[str]) -> list[str]:
        for item in v:
            parse_sort_key(item)
        return v


SCD_OUTPUTS = ("new", "type1", "expire", "type2", "inferred", "fixed", "unchanged")
SCD_CHANGE_TYPES = ("fixed", "changing", "historical")
ScdChange = Literal["fixed", "changing", "historical"]


class Scd(_Model):
    """Slowly changing dimension (SSIS Slowly Changing Dimension): compare incoming rows
    with a dimension table by business key and sort them into what to write.

    Per attribute column: `fixed` must not change, `changing` is overwritten in place
    (type 1), `historical` keeps history (type 2: the current dimension row is expired and
    a new version inserted). Outputs, all made every run:

    - `<step>__new`: rows whose key isn't in the dimension (insert, as a current version);
    - `<step>__type1`: rows with changed changing attributes (update in place);
    - `<step>__expire`: current dimension rows to close (current flag / end date set);
    - `<step>__type2`: new versions of rows with changed historical attributes (insert);
    - `<step>__inferred`: rows whose dimension row is an inferred member (update it fully);
    - `<step>__fixed`: rows that change a fixed attribute (fixed_change: error);
    - `<step>__unchanged`.

    The step's own table holds every input row with the action column and the changed
    columns."""

    type: Literal["scd"] = Field(description="Slowly changing dimension.")
    input: Input
    dimension: str = Field(
        description="The dimension's current contents (a source or step), e.g. the table "
        "read from the target."
    )
    keys: list[str] = Field(description="Business key columns; both tables have them.")
    columns: dict[str, ScdChange] = Field(
        description="Attribute column -> fixed, changing (type 1, overwrite) or historical "
        "(type 2, new version). Columns not listed are copied but never compared."
    )
    current_column: str | None = Field(
        None, description="Dimension column flagging the current version (type 2)."
    )
    current_value: str | int | bool = Field(1, description="Value of the current flag.")
    expired_value: str | int | bool = Field(0, description="Value of an expired version's flag.")
    start_column: str | None = Field(
        None, description="Dimension column with the date a version starts (type 2)."
    )
    end_column: str | None = Field(
        None,
        description="Dimension column with the date a version ends (type 2); empty in the "
        "current version.",
    )
    effective_date: str | None = Field(
        None,
        description="Expression giving the start / end date written (e.g. @load_date or "
        "[changed_on]); empty: the run's start time.",
    )
    surrogate_key: str | None = Field(
        None,
        description="Dimension column copied to the type1, expire and inferred outputs, so "
        "writes can address the dimension row (e.g. its id).",
    )
    fixed_change: Literal["fail", "error", "ignore"] = Field(
        "fail",
        description="A fixed attribute changed: fail the step, send the row to the fixed "
        "output (error rows), or ignore the change.",
    )
    update_all_history: bool = Field(
        False,
        description="Changing attributes also update expired versions (SSIS "
        "UpdateChangingAttributeHistory).",
    )
    inferred_member: bool = Field(
        False,
        description="Treat inferred members (placeholder dimension rows) specially: overwrite "
        "every attribute in place instead of making a new version.",
    )
    inferred_column: str | None = Field(
        None,
        description="Dimension column that is true for an inferred member; empty: a row "
        "whose changing and historical columns are all empty.",
    )
    action_column: str = Field("_scd_action", description="Column with each row's action.")
    changes_column: str | None = Field(
        "_changes", description="Column listing the changed columns; empty: not added."
    )
    ignore_case: bool = Field(False, description="Compare text, keys included, ignoring case.")
    ignore_whitespace: bool = Field(
        False, description="Ignore leading, trailing and repeated spaces in text."
    )
    empty_as_null: bool = Field(True, description="Treat empty text as empty (NULL).")

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("scd needs at least one business key column")
        return v

    @model_validator(mode="after")
    def _check(self) -> Scd:
        if not self.columns:
            raise ValueError("scd needs at least one attribute column")
        klow = {k.lower() for k in self.keys}
        both = [c for c in self.columns if c.lower() in klow]
        if both:
            raise ValueError(f"'{both[0]}' is both a key and an attribute")
        hist = any(v == "historical" for v in self.columns.values())
        if hist and not (self.current_column or self.end_column):
            raise ValueError(
                "historical (type 2) columns need current_column or end_column to tell the "
                "current version"
            )
        if self.inferred_column and not self.inferred_member:
            raise ValueError("inferred_column needs inferred_member: true")
        return self


PROFILE_OUTPUTS = ("columns", "keys", "dependencies")


class Profile(_Model):
    """Profile the rows passing through (SSIS Data Profiling Task): per column the row
    count, empty values, distinct values, minimum and maximum, lengths, the most common
    values, the inferred type, value shapes (e-mail, phone, date, GUID, ...) and patterns;
    candidate keys; and dependencies between columns (A decides B).

    The step's own table is the input, unchanged. `<step>__columns` holds a row per column,
    `<step>__keys` the candidate keys and `<step>__dependencies` the dependencies. A run puts
    the profile in its report (report.json and the run page) and, with `file`, in a JSON or
    CSV file."""

    type: Literal["profile"] = Field(description="Profile (data profiling).")
    input: Input
    columns: list[str] = Field(
        default_factory=list, description="Columns to profile; empty: every column."
    )
    top: int = Field(10, ge=0, le=1000, description="Most common values kept per column.")
    patterns: int = Field(
        5, ge=0, le=100, description="Most common patterns kept per column (A = letter, 9 = digit)."
    )
    keys: bool = Field(True, description="Look for candidate keys (single and pairs of columns).")
    key_threshold: float = Field(
        1.0, ge=0, le=1, description="Lowest key strength (distinct / rows) reported."
    )
    dependencies: bool = Field(True, description="Look for dependencies between column pairs.")
    dependency_threshold: float = Field(
        0.95, ge=0, le=1, description="Lowest dependency strength reported."
    )
    max_pair_columns: int = Field(
        12,
        ge=2,
        le=50,
        description="Columns considered for key pairs and dependencies (the pairs grow with "
        "the square).",
    )
    file: str | None = Field(
        None,
        description="Also write the profile to this file (.json, or .csv for the per-column "
        "rows), relative to the job file; not written by dry runs.",
    )


NET_CHANGE_OUTPUTS = ("inserted", "updated", "deleted", "unchanged", "snapshot")


class NetChanges(_Model):
    """Net changes since the last successful run, for sources without change tracking (a
    file, a database table): each row's key and a hash of its values are kept in the local
    store; the next run compares with them.

    Outputs `<step>__inserted`, `__updated` and `__unchanged` (input rows),
    `<step>__deleted` (the key columns of rows gone since the last run) and
    `<step>__snapshot` (the new snapshot, saved when the run succeeds). The step's own table
    holds the input rows and the deleted keys with a `_change` column. The first run
    finds every row inserted."""

    type: Literal["net_changes"] = Field(description="Net changes (since the last run).")
    input: Input
    keys: list[str] = Field(description="Columns that identify a row (unique in the input).")
    columns: list[str] = Field(
        default_factory=list,
        description="Columns whose change counts; empty: every non-key column.",
    )
    snapshot: str | None = Field(
        None,
        description="Name the snapshot is stored under; empty: the step name. Steps of "
        "different jobs never share one.",
    )
    detect_deletes: bool = Field(
        True,
        description="Rows missing from the input are deleted; turn off when the input holds "
        "only part of the data (then the snapshot keeps them).",
    )
    change_column: str = Field("_change", description="Column with the row's change.")
    trim: bool = Field(True, description="Ignore leading and trailing spaces in text.")
    ignore_case: bool = Field(False, description="Ignore case in text (keys included).")
    normalize_numbers: bool = Field(True, description="Numeric text compares like the number.")
    empty_as_null: bool = Field(True, description="Empty text is like an empty value.")

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("net_changes needs at least one key column")
        return v

    @field_validator("snapshot")
    @classmethod
    def _snap(cls, v: str | None) -> str | None:
        if v is not None and not NAME_RE.match(v):
            raise ValueError(f"'{v}' is not a valid snapshot name (letters, digits, underscore)")
        return v


ADJUST_KINDS = ("add", "percent", "set", "none")
# Kind aliases: name -> (kind, unit it implies or None).
ADJUST_KIND_ALIASES: dict[str, tuple[str, str | None]] = {
    "amount": ("add", None),
    "plus": ("add", None),
    "pct": ("percent", None),
    "%": ("percent", None),
    "fixed": ("set", None),
    "pence": ("add", "0.01"),
    "cents": ("add", "0.01"),
    "keep": ("none", None),
}


class Adjust(_Model):
    """Adjust a numeric column by rules from a rules table: add an amount, add a percent,
    set a value or leave it, then round and cap, per rule.

    Each rule row names values of the match columns; an empty cell (or `*`) matches any
    value. A row gets the rule with the most non-empty match cells (specific_first), so a
    rule for one SKU overrides the rule for its product group. Rules are read in Python
    and the new values computed in SQL with the decimal-safe rounding functions.

    Adds `<output>`, the rule that matched (`rule_column`), the change (`change_column`)
    and a note (`note_column`: no rule, no value, not a number, no change, raised to min,
    capped at max)."""

    type: Literal["adjust"] = Field(description="Adjust values.")
    input: Input
    rules: str = Field(description="Table of rules (a source or step), one rule per row.")
    match: list[str] | dict[str, str] = Field(
        description="Rule columns matched to input columns: names both tables have, or "
        "rule column -> input column."
    )
    value: str = Field(description="Input column to adjust.")
    output: str | None = Field(None, description="New column for the result; empty: <value>_new.")
    specific_first: bool = Field(
        True,
        description="The rule with the most non-empty match cells wins; off: the first "
        "matching rule in the rules table.",
    )
    on_tie: Literal["error", "first"] = Field(
        "error",
        description="A row matches two different rules equally specific: fail the step, or "
        "use the one listed first.",
    )
    ignore_case: bool = Field(True, description="Match text without regard to case.")
    kind_column: str = Field(
        "kind", description="Rules column with add, percent, set or none (pence: add in 0.01s)."
    )
    amount_column: str = Field("amount", description="Rules column with the amount or percent.")
    unit_column: str | None = Field(
        None, description="Rules column with the amount's unit, e.g. 0.01 for pence."
    )
    amount_unit: float = Field(
        1, gt=0, description="Unit of amounts without their own: 0.01 reads 6 as 0.06."
    )
    rounding_column: str | None = Field(
        None, description="Rules column with each rule's rounding; empty cells use rounding."
    )
    rounding: Literal[
        "half_up", "half_even", "half_down", "up", "down", "toward_zero", "away_from_zero", "none"
    ] = Field("half_up", description="Rounding of rules without their own.")
    step_column: str | None = Field(
        None, description="Rules column with each rule's rounding step; empty cells use step."
    )
    step: float = Field(0.01, gt=0, description="Round to a multiple of this: 0.01, 0.05, 1, ...")
    ending_column: str | None = Field(
        None, description="Rules column with a price ending, e.g. 0.09 or 0.99."
    )
    ending: float | None = Field(
        None, ge=0, description="Price ending of rules without their own; empty: none."
    )
    min_column: str | None = Field(None, description="Rules column with the lowest result allowed.")
    max_column: str | None = Field(
        None, description="Rules column with the highest result allowed."
    )
    keep_unmatched: bool = Field(
        True, description="Rows without a rule keep their value; off: the result is empty."
    )
    rule_column: str = Field("adjust_rule", description="Column naming the rule that matched.")
    change_column: str = Field(
        "adjust_change", description="Column with the result minus the value."
    )
    note_column: str = Field("adjust_note", description="Column with a note, e.g. no rule.")

    @field_validator("match")
    @classmethod
    def _match(cls, v: list[str] | dict[str, str]) -> list[str] | dict[str, str]:
        if not v:
            raise ValueError("adjust needs at least one match column")
        names = list(v) if isinstance(v, dict) else v
        if len({n.lower() for n in names}) != len(names):
            raise ValueError("a match column is listed twice")
        return v

    def match_pairs(self) -> list[tuple[str, str]]:
        """(rule column, input column) per match column."""
        if isinstance(self.match, dict):
            return list(self.match.items())
        return [(c, c) for c in self.match]

    @property
    def output_name(self) -> str:
        return self.output or f"{self.value}_new"


Transform = Annotated[
    DerivedColumn
    | ConditionalSplit
    | Lookup
    | Sort
    | Aggregate
    | MergeJoin
    | UnionAll
    | DataConversion
    | Pivot
    | Unpivot
    | RowCount
    | SelectColumns
    | Distinct
    | Sample
    | Compare
    | Fingerprint
    | Mask
    | ValidateRows
    | Dedupe
    | RowNumber
    | SplitRows
    | JoinRows
    | JsonExtract
    | JsonBuild
    | XmlExtract
    | AuditColumns
    | FuzzyLookup
    | FuzzyGroup
    | Scd
    | Profile
    | NetChanges
    | Adjust,
    Field(discriminator="type"),
]

TRANSFORM_MODELS: dict[str, type[BaseModel]] = {
    "derived_column": DerivedColumn,
    "conditional_split": ConditionalSplit,
    "lookup": Lookup,
    "sort": Sort,
    "aggregate": Aggregate,
    "merge_join": MergeJoin,
    "union_all": UnionAll,
    "data_conversion": DataConversion,
    "pivot": Pivot,
    "unpivot": Unpivot,
    "row_count": RowCount,
    "select_columns": SelectColumns,
    "distinct": Distinct,
    "sample": Sample,
    "compare": Compare,
    "fingerprint": Fingerprint,
    "mask": Mask,
    "validate": ValidateRows,
    "dedupe": Dedupe,
    "row_number": RowNumber,
    "split_rows": SplitRows,
    "join_rows": JoinRows,
    "json_extract": JsonExtract,
    "json_build": JsonBuild,
    "xml_extract": XmlExtract,
    "audit_columns": AuditColumns,
    "fuzzy_lookup": FuzzyLookup,
    "fuzzy_group": FuzzyGroup,
    "scd": Scd,
    "profile": Profile,
    "net_changes": NetChanges,
    "adjust": Adjust,
}

TRANSFORM_LABELS = {
    "derived_column": "Derived column",
    "conditional_split": "Conditional split",
    "lookup": "Lookup",
    "sort": "Sort",
    "aggregate": "Aggregate",
    "merge_join": "Merge join",
    "union_all": "Union all",
    "data_conversion": "Data conversion",
    "pivot": "Pivot",
    "unpivot": "Unpivot",
    "row_count": "Row count",
    "select_columns": "Select columns",
    "distinct": "Distinct",
    "sample": "Sample",
    "compare": "Compare",
    "fingerprint": "Fingerprint",
    "mask": "Mask",
    "validate": "Validate",
    "dedupe": "Dedupe",
    "row_number": "Row number",
    "split_rows": "Split into rows",
    "join_rows": "Join rows",
    "json_extract": "JSON extract",
    "json_build": "JSON build",
    "xml_extract": "XML extract",
    "audit_columns": "Audit columns",
    "fuzzy_lookup": "Fuzzy lookup",
    "fuzzy_group": "Fuzzy group",
    "scd": "Slowly changing dimension",
    "profile": "Profile",
    "net_changes": "Net changes",
    "adjust": "Adjust values",
}


def transform_inputs(t: BaseModel) -> list[str]:
    """Table names a transform reads (dotted outputs resolved), in order."""
    if isinstance(t, MergeJoin):
        refs = [t.left, t.right]
    elif isinstance(t, UnionAll):
        refs = list(t.inputs)
    elif isinstance(t, Lookup | FuzzyLookup):
        refs = [t.input, t.reference]
    elif isinstance(t, Compare):
        refs = [t.input, t.compare_to]
    elif isinstance(t, Scd):
        refs = [t.input, t.dimension]
    elif isinstance(t, Adjust):
        refs = [t.input, t.rules]
    else:
        refs = [t.input]  # type: ignore[attr-defined]
    return [table_ref(r) for r in refs]


def transform_outputs(name: str, t: BaseModel) -> list[str]:
    """Extra tables a transform step makes besides its own (`<step>__<output>`)."""
    if isinstance(t, ConditionalSplit):
        outs = [o.name for o in t.outputs] + [t.default_output]
    elif isinstance(t, Lookup):
        outs = ["matched"] + (["unmatched"] if t.no_match == "redirect" else [])
    elif isinstance(t, Compare):
        outs = list(COMPARE_OUTPUTS)
    elif isinstance(t, ValidateRows):
        outs = ["valid", "invalid"]
    elif isinstance(t, Dedupe):
        outs = ["duplicates"]
    elif isinstance(t, FuzzyLookup):
        outs = ["matched", "unmatched"]
    elif isinstance(t, Scd):
        outs = list(SCD_OUTPUTS)
    elif isinstance(t, Profile):
        outs = list(PROFILE_OUTPUTS)
    elif isinstance(t, NetChanges):
        outs = list(NET_CHANGE_OUTPUTS)
    else:
        outs = []
    return [name + OUTPUT_SEP + o for o in outs]


SCRIPT_LANGUAGES = ("python", "csharp", "vb")
SCRIPT_LANGUAGE_LABELS = {"python": "Python", "csharp": "C#", "vb": "VB.NET"}


class ScriptOriginal(_Model):
    """The code a script was converted from, kept for reference (and to switch back)."""

    language: Literal["python", "csharp", "vb"] = Field(
        "csharp", description="Language of the original code."
    )
    code: str | None = Field(None, description="The original code.")
    file: str | None = Field(None, description="File with the original code.")


class ScriptStep(_Model):
    """Code run per row or per table in a separate process (SSIS Script Component): Python,
    or C# / VB.NET through the SSIS script compatibility host (.NET 8 or later).

    Scripts are trusted local code: they run with the same permissions as the tool (file and
    network access included). Only run scripts you trust.
    """

    language: Literal["python", "csharp", "vb"] = Field(
        "python",
        description="python, csharp (C#) or vb (VB.NET); C# / VB.NET is SSIS script code.",
    )
    mode: Literal["rows", "table"] = Field(
        "rows",
        description="Python: rows: `def process(row, ctx)` per row returns a row, a list of rows "
        "or None; table: `def process(rows, ctx)` gets every row and returns the output rows.",
    )
    inputs: list[str] = Field(
        default_factory=list,
        description="Tables to read; the first is processed, the others are in ctx.tables.",
    )
    columns: list[str] = Field(
        default_factory=list,
        description="Output columns; empty: the first input's columns. Other keys of the "
        "returned rows are ignored.",
    )
    code: str | None = Field(None, description="The script code.")
    file: str | None = Field(
        None, description="A .py / .cs / .vb file with the code, relative to the job file."
    )
    timeout: float = Field(300.0, gt=0, description="Seconds before the script is stopped.")
    on_error: Literal["fail", "skip"] = Field(
        "fail", description="A row raises an error: stop the step, or skip the row and go on."
    )
    output: Literal["sync", "async", "none"] = Field(
        "sync",
        description="C# / VB.NET: sync passes rows on; async adds rows (AddRow); none: no rows.",
    )
    input_name: str = Field("Input 0", description="C# / VB.NET: SSIS input name (Input0Buffer).")
    output_name: str = Field(
        "Output 0", description="C# / VB.NET: SSIS output name (Output0Buffer)."
    )
    extra_outputs: dict[str, list[str]] = Field(
        default_factory=dict,
        description="C# / VB.NET: more asynchronous outputs, name -> columns.",
    )
    column_types: dict[str, str] = Field(
        default_factory=dict,
        description="C# / VB.NET: column -> type (string, int, decimal, bool, datetime, ...).",
    )
    var_types: dict[str, str] = Field(
        default_factory=dict,
        description="C# / VB.NET: job var -> type for Variables.X (default: from its value).",
    )
    path_map: dict[str, str] = Field(
        default_factory=dict,
        description="C# / VB.NET: Windows folder -> local folder, for hard-coded paths.",
    )
    connections: dict[str, str] = Field(
        default_factory=dict,
        description="C# / VB.NET: connection name -> file path or connection string.",
    )
    original: ScriptOriginal | None = Field(
        None, description="The code this script was converted from (kept for reference)."
    )

    @model_validator(mode="after")
    def _one(self) -> ScriptStep:
        if bool(self.code and self.code.strip()) == bool(self.file):
            raise ValueError("a script needs exactly one of code or file")
        if not self.inputs and self.language == "python":
            raise ValueError("a script needs at least one input")
        return self

    def output_tables(self, step: str) -> dict[str | None, str]:
        """Output name (None: the main one) -> table name."""
        out: dict[str | None, str] = {None: step}
        for o in self.extra_outputs:
            out[o] = f"{step}__{_slug(o)}"
        return out


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "output"
