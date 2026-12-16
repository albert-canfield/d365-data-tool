"""Component classification and KingswaySoft / SSIS enum values."""

from __future__ import annotations

from d365tool.importers.ssis.inventory import Component

_BY_SUFFIX = {
    "DataverseSourceComponent": "dataverse_source",
    "CrmSourceComponent": "dataverse_source",
    "DataverseDestinationComponent": "dataverse_destination",
    "CrmDestinationComponent": "dataverse_destination",
    "PremiumDerivedColumnComponent": "derived_column",
    "DerivedColumn": "derived_column",
    "ConditionalSplit": "conditional_split",
    "PremiumConditionalSplitComponent": "conditional_split",
    "Multicast": "multicast",
    "Sort": "sort",
    "MergeJoin": "merge_join",
    "Aggregate": "aggregate",
    "UnionAll": "union_all",
    "PremiumFlatFileSourceComponent": "flat_file_source",
    "FlatFileSource": "flat_file_source",
    "PremiumFlatFileDestinationComponent": "flat_file_destination",
    "FlatFileDestination": "flat_file_destination",
    "ExcelDestinationComponent": "excel_destination",
    "ExcelDestination": "excel_destination",
    "ExcelSourceComponent": "excel_source",
    "ExcelSource": "excel_source",
    "PremiumServiceLookupComponent": "service_lookup",
    "Lookup": "lookup",
    "ScriptComponentHost": "script",
    "ScriptComponent": "script",
    "RowCount": "row_count",
    "DataConvert": "data_conversion",
    "Pivot": "pivot",
    "UnPivot": "unpivot",
    "CopyMap": "copy_column",
    "CharacterMap": "character_map",
    "Lineage": "audit",
    "FuzzyLookup": "fuzzy_lookup",
    "FuzzyGrouping": "fuzzy_grouping",
    "BestMatch": "fuzzy_lookup",
    "Grouping": "fuzzy_grouping",
    "SCD": "scd",
    "RowSampling": "row_sampling",
    "PctSampling": "percentage_sampling",
    "OLEDBSource": "oledb_source",
    "OLEDBDestination": "oledb_destination",
    "DataReaderSourceAdapter": "ado_source",
    "DataReaderSource": "ado_source",
    "ADONETDestination": "ado_destination",
    "ADONETSource": "ado_source",
}

LABELS = {
    "dataverse_source": "Dataverse Source",
    "dataverse_destination": "Dataverse Destination",
    "derived_column": "Derived Column",
    "conditional_split": "Conditional Split",
    "multicast": "Multicast",
    "sort": "Sort",
    "merge_join": "Merge Join",
    "aggregate": "Aggregate",
    "union_all": "Union All",
    "flat_file_source": "Flat File Source",
    "flat_file_destination": "Flat File Destination",
    "excel_destination": "Excel Destination",
    "excel_source": "Excel Source",
    "service_lookup": "Premium Service Lookup",
    "lookup": "Lookup",
    "script": "Script Component",
    "row_count": "Row Count",
    "data_conversion": "Data Conversion",
    "pivot": "Pivot",
    "unpivot": "Unpivot",
    "copy_column": "Copy Column",
    "character_map": "Character Map",
    "audit": "Audit",
    "fuzzy_lookup": "Fuzzy Lookup",
    "fuzzy_grouping": "Fuzzy Grouping",
    "scd": "Slowly Changing Dimension",
    "row_sampling": "Row Sampling",
    "percentage_sampling": "Percentage Sampling",
    "oledb_source": "OLE DB Source",
    "oledb_destination": "OLE DB Destination",
    "ado_source": "ADO.NET Source",
    "ado_destination": "ADO.NET Destination",
    "kingswaysoft_json": "KingswaySoft JSON component",
    "kingswaysoft_http": "KingswaySoft HTTP component",
    "kingswaysoft_other": "KingswaySoft component",
    "unknown": "Unknown component",
}


def kind(c: Component) -> str:
    for name in (c.type_name, c.class_id):
        tail = name.rsplit(".", 1)[-1]
        if tail in _BY_SUFFIX:
            return _BY_SUFFIX[tail]
    if c.type_name.startswith("KingswaySoft."):
        tail = c.type_name.rsplit(".", 1)[-1].lower()
        if "json" in tail:
            return "kingswaysoft_json"
        if "http" in tail or "rest" in tail or "webservice" in tail:
            return "kingswaysoft_http"
        return "kingswaysoft_other"
    return "unknown"


# KingswaySoft DestinationActionType. Create (1) and Upsert (3) are confirmed by how this
# package uses them; the others follow the order of the destination editor's list.
ACTION = {"1": "create", "2": "update", "3": "upsert", "4": "delete"}
ACTION_OTHER = {
    "5": "merge",
    "6": "convert",
    "7": "execute_workflow_action",
    "8": "bulk_delete",
}

# KingswaySoft RecordMatchingCriteria: 1 primary key and 3 alternate key are confirmed by
# the properties set alongside them (AlternateKey); 2 = manually specified fields.
MATCH = {"0": "none", "1": "primary_key", "2": "fields", "3": "alternate_key", "4": "duplicates"}

# SSIS Aggregate AggregationType.
AGGREGATE = {
    "0": "group_by",
    "1": "count",
    "2": "count_all",
    "3": "count_distinct",
    "4": "sum",
    "5": "avg",
    "6": "min",
    "7": "max",
}

# SSIS Merge Join JoinType.
JOIN = {"0": "FULL OUTER", "1": "LEFT", "2": "INNER"}

CODEPAGES = {"1252": "cp1252", "65001": "utf-8", "1200": "utf-16", "28591": "latin-1"}

LOOKUP_OPERATORS = {
    "equal to": "=",
    "not equal to": "<>",
    "greater than": ">",
    "greater than or equal to": ">=",
    "less than": "<",
    "less than or equal to": "<=",
}

# SSIS Audit LineageItem -> audit_columns item (None: no equivalent).
AUDIT_ITEMS = {
    "1": "run_id",  # ExecutionInstanceGUID
    "2": None,  # PackageID
    "3": "job",  # PackageName
    "4": None,  # VersionID
    "5": "run_started",  # ExecutionStartTime
    "6": "host",  # MachineName
    "7": "user",  # UserName
    "8": "step",  # TaskName
    "9": None,  # TaskId
}
AUDIT_LABELS = {
    "1": "ExecutionInstanceGUID",
    "2": "PackageID",
    "3": "PackageName",
    "4": "VersionID",
    "5": "ExecutionStartTime",
    "6": "MachineName",
    "7": "UserName",
    "8": "TaskName",
    "9": "TaskId",
}

# Fuzzy Lookup JoinType / Fuzzy Grouping ExactFuzzy: 1 exact, 2 fuzzy (the default).
EXACT = "1"

# Slowly Changing Dimension input column ColumnType.
SCD_COLUMN_TYPES = {"0": "other", "1": "key", "2": "changing", "3": "historical", "4": "fixed"}
SCD_COLUMN_CODES = {v: k for k, v in SCD_COLUMN_TYPES.items()}
# Slowly Changing Dimension outputs -> scd step outputs.
SCD_OUTPUTS = {
    "new output": "new",
    "changing attribute updates output": "type1",
    "historical attribute inserts output": "type2",
    "inferred member updates output": "inferred",
    "fixed attribute output": "fixed",
    "unchanged output": "unchanged",
}
