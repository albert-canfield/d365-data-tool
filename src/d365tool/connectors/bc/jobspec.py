"""Job-file pieces of Business Central sources and destinations (used by `jobs.models`)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class BcInvoke(_Spec):
    """A bound action called once per row, e.g. `post` on salesInvoices."""

    name: str = Field(description="Action name, e.g. post, shipAndInvoice, release, copy.")
    params: dict[str, Any] = Field(default_factory=dict, description="Constant parameters.")
    param_columns: dict[str, str] = Field(
        default_factory=dict, description="Parameter -> source column."
    )


class BcLines(_Spec):
    """Deep insert: each row is created with its lines in one request."""

    from_: str = Field(alias="from", description="Table holding the lines.")
    nav: str = Field(description="Navigation property of the lines, e.g. salesOrderLines.")
    link: dict[str, str] = Field(description="Parent table column -> lines table column.")
    columns: dict[str, str] = Field(
        default_factory=dict,
        description="Line field -> lines column. Empty: every column named like a field.",
    )


class BcParent(_Spec):
    """Write under a parent record, e.g. salesOrders(<id>)/dimensionSetLines."""

    entity: str = Field(description="Parent entity set, e.g. salesOrders.")
    key_column: str = Field(description="Source column holding the parent's id.")


class BcContent(_Spec):
    """Upload a file into a stream property after the record is written (attachments)."""

    column: str = Field(description="Source column with the file (bytes or base64 text).")
    field: str = "attachmentContent"
    content_type: str = "application/octet-stream"


def expand_spec(v: Any) -> Any:
    """`expand: [a, b]` or `expand: {a: [x, y], b: []}` -> {nav: [fields]}."""
    if isinstance(v, str):
        v = [p.strip() for p in v.split(",") if p.strip()]
    if isinstance(v, list):
        return {str(n): [] for n in v}
    if isinstance(v, dict):
        return {str(k): list(f or []) for k, f in v.items()}
    return v


ExpandSpec = Annotated[dict[str, list[str]], BeforeValidator(expand_spec)]
EXPAND_MODES = Literal["table", "rows"]
ISOLATION = Literal["none", "snapshot"]
IF_MATCH = Literal["etag", "any"]
BC_SOURCE_FIELDS = ("service", "expand", "read_scale_out")
BC_DESTINATION_FIELDS = ("service", "invoke", "lines", "parent", "content", "isolation")
