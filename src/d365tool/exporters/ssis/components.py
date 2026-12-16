"""Factories for the SSIS and KingswaySoft components the exporter writes.

Property names, enum values and port names match what SSIS 2022 and the KingswaySoft
toolkit store in .dtsx files (and what `d365tool.importers.ssis` reads back).
"""

from __future__ import annotations

from d365tool.exporters.ssis.dtsx import MS, Component, Prop, prop

KWS_CONTACT = (
    "KingswaySoft Inc.; http://www.kingswaysoft.com; support@kingswaysoft.com; "
    "Copyright (c) 2011-2025 KingswaySoft Inc."
)
KWS = "KingswaySoft.IntegrationToolkit"
T_DV_SOURCE = f"{KWS}.DynamicsCrm.DataverseSourceComponent"
T_DV_DEST = f"{KWS}.DynamicsCrm.DataverseDestinationComponent"
T_FF_SOURCE = f"{KWS}.PremiumFilePack.Shared.PremiumFlatFileSourceComponent"
T_FF_DEST = f"{KWS}.PremiumFilePack.Shared.PremiumFlatFileDestinationComponent"
T_XL_SOURCE = f"{KWS}.ProductivityPack.ExcelSourceComponent"
T_XL_DEST = f"{KWS}.ProductivityPack.ExcelDestinationComponent"
T_LOOKUP = f"{KWS}.PremiumServiceLookup.Shared.PremiumServiceLookupComponent"
T_SCRIPT = "Microsoft.ScriptComponentHost"
MANAGED = "Microsoft.ManagedComponentHost"

_ENUM = "KingswaySoft.IntegrationToolkit.Common.DescriptiveEnumTypeConverter`1[["
_DISPOSITION = (
    "Microsoft.SqlServer.Dts.Pipeline.Wrapper.DTSRowDisposition, "
    "Microsoft.SqlServer.DTSPipelineWrap, Version=17.100.0.0, Culture=neutral, "
    "PublicKeyToken=89845dcd8080cc91"
)
_FILE_PACK = "KingswaySoft.IntegrationToolkit.PremiumFilePack.Shared."
_EXCEL = "KingswaySoft.IntegrationToolkit.ProductivityPack.Excel."
NOTIFY = "Notify"


def _ms_contact(label: str, version: int) -> str:
    return f"{label};{MS};{version}"


def _kws(name: str, user_type: str, description: str, version: str | None) -> Component:
    return Component(
        name,
        MANAGED,
        user_type=user_type,
        description=description,
        contact=KWS_CONTACT,
        version=version,
    )


def dataverse_source(name: str, fetchxml: str, cm: tuple[str, str]) -> Component:
    c = _kws(
        name, T_DV_SOURCE, "Extract data from Dataverse, PowerApps, Microsoft Dynamics 365 CE.", "3"
    )
    c.props = [
        prop(
            "SourceType",
            1,
            description="Specifies the type of source data from Microsoft Dynamics CRM.",
            expressionType=NOTIFY,
            typeConverter="KingswaySoft.IntegrationToolkit.DynamicsCrm.SourceType",
        ),
        prop(
            "SourceEntity",
            "",
            description="Dynamics CRM entity to retrieve data from.",
            expressionType=NOTIFY,
        ),
        prop("FetchXML", fetchxml, description="FetchXML statement.", expressionType=NOTIFY),
        prop(
            "BatchSize",
            2000,
            description="Specifies the batch size of the query.",
            expressionType=NOTIFY,
        ),
        prop(
            "MaxRowsReturned",
            0,
            expressionType=NOTIFY,
            description="Specify the maximum number of rows to be returned from the "
            "Dynamics 365/CRM server (Specify 0 to read all satisfying records).",
        ),
        prop(
            "ImpersonateAs",
            None,
            "System.Null",
            expressionType=NOTIFY,
            description="The caller to be used for CRM impersonation when reading from CRM server.",
        ),
        prop(
            "OutputTimezone",
            0,
            expressionType=NOTIFY,
            description="Specifies the output timezone for CRM datetime fields.",
            typeConverter=_ENUM
            + "KingswaySoft.IntegrationToolkit.DynamicsCrm.SourceOutputTimezone",
        ),
    ]
    c.connections = [("DynamicsCRM", cm[0], cm[1])]
    return c


ACTION_CODES = {"create": 1, "update": 2, "upsert": 3, "delete": 4}
MATCH_CODES = {"none": 0, "primary_key": 1, "fields": 2, "alternate_key": 3}


def dataverse_destination(name: str, entity: str, cm: tuple[str, str], p: dict) -> Component:
    c = _kws(
        name, T_DV_DEST, "Populate data into Dataverse, PowerApps, Microsoft Dynamics 365 CE.", "4"
    )

    def b(key: str, desc: str) -> Prop:
        return prop(key, bool(p.get(key, False)), description=desc, expressionType=NOTIFY)

    c.props = [
        prop(
            "DestinationEntity",
            entity,
            description="Destination entity to write data.",
            expressionType=NOTIFY,
        ),
        prop(
            "ActionType",
            p["ActionType"],
            description="Specifies how data is written to CDS/Dynamics CRM server.",
            typeConverter="KingswaySoft.IntegrationToolkit.DynamicsCrm.DestinationActionType",
        ),
        b(
            "RemoveUnresolvableReferences",
            "Specifies whether the values of CDS/CRM lookup "
            "fields should be removed if the reference records cannot be found. ",
        ),
        b(
            "EnableSystemDuplicateDetection",
            "Specifies whether duplicate detection should be "
            "enabled when creating or updating CDS/CRM records.",
        ),
        prop(
            "RecordMatchingCriteria",
            p.get("RecordMatchingCriteria", 0),
            expressionType=NOTIFY,
            description="Specify the matching criteria to be used when performing an update "
            "or upsert. ",
            typeConverter=_ENUM
            + "KingswaySoft.IntegrationToolkit.DynamicsCrm.RecordMatchingCriteria",
        ),
        prop(
            "RecordMatchingKeyFields",
            p.get("RecordMatchingKeyFields", ""),
            expressionType=NOTIFY,
            description="Specify the key fields to be used to determine the matching records "
            "that exist in CDS/CRM for either Upsert/Update action or source duplicate "
            "optimization.",
        ),
        b("IgnoreNullValuedFields", "Specifies whether to ignore those NULL-valued fields."),
        b(
            "IgnoreUnchangedFields",
            "Specifies whether to ignore those fields that have no "
            "value changes in the target system. ",
        ),
        b(
            "RemoveInvalidCharacters",
            "Specify whether to remove those invalid characters before writing to CDS/CRM.",
        ),
        prop(
            "ChangeFlagFields",
            "",
            expressionType=NOTIFY,
            description="Specify the flag field(s) that are used to track the source of changes.",
        ),
        prop(
            "HandlingOfMultipleMatches",
            p.get("HandlingOfMultipleMatches", 0),
            expressionType=NOTIFY,
            description="Specifies what action will be taken when multiple matches are found "
            "with Upsert action.",
            typeConverter=_ENUM
            + "KingswaySoft.IntegrationToolkit.DynamicsCrm.HandlingOfMultipleMatches",
        ),
        prop(
            "OptimizationOnSourceDuplicates",
            0,
            expressionType=NOTIFY,
            description="Specify whether to use optimizations when there are duplicate "
            "records form the source system.",
            typeConverter=_ENUM
            + "KingswaySoft.IntegrationToolkit.DynamicsCrm.OptimizationOnSourceDuplicates",
        ),
        prop(
            "WorkflowAction",
            "",
            description="Workflow or action to be executed.",
            expressionType=NOTIFY,
        ),
        prop(
            "BatchSize",
            p["BatchSize"],
            expressionType=NOTIFY,
            description="Specifies the number of records to be sent to CDS/Dynamics CRM "
            "server in each service call.",
        ),
        prop(
            "ConcurrentWritingThreadsInTotal",
            p["ConcurrentWritingThreadsInTotal"],
            expressionType=NOTIFY,
            description="Specify the total number or concurrent threads to write to CDS/CRM "
            "server simultaneously. ",
        ),
        b(
            "SendDateTimeInUtcFormat",
            "Specifies whether datetime values should be sent to CDS/CRM server in UTC format.",
        ),
        prop(
            "BypassBusinessLogicExecution",
            p.get("BypassBusinessLogicExecution", ""),
            expressionType=NOTIFY,
            description="Specify whether to bypass synchronous logic, asynchronous logic or, "
            "both during writing. ",
        ),
        prop(
            "BypassBusinessLogicExecutionStepIds",
            "",
            expressionType=NOTIFY,
            description="Specify the registered plug-in steps that should be bypassed during "
            "runtime instead of all synchronous and asynchronous custom logic. ",
        ),
        b(
            "SuppressCallbackRegistrationExpanderJob",
            "Specify whether to leverage the platform "
            "feature to suppress callback registration expander jobs during the data load.",
        ),
        b(
            "TentativelyDisableRelevantPlugins",
            "Specify whether to tentatively disable relevant plugins",
        ),
        b(
            "TentativelyDisableRelevantWorkflows",
            "Specify whether to tentatively disable relevant workflows",
        ),
        b(
            "TentativelyDisableEntityAuditing",
            "Specify whethere to tentatively disable entity change tracking (auditing)",
        ),
        prop(
            "UseHomogeneousBatchOperationMessages",
            True,
            expressionType=NOTIFY,
            description="Specify whether to use those homogeneous batch operation messages "
            "(such as CreateMultiple, UpdateMultiple, DeleteMultiple, etc.) for more efficient "
            "batch writing (if supported). ",
        ),
    ]
    if p.get("AlternateKey"):
        c.props.insert(
            6,
            prop(
                "AlternateKey",
                p["AlternateKey"],
                expressionType=NOTIFY,
                description="The alternate key used for matching.",
            ),
        )
    c.connections = [("DynamicsCRM", cm[0], cm[1])]
    return c


CODEPAGE = {"utf-8": 65001, "utf-8-sig": 65001, "cp1252": 1252, "utf-16": 1200, "latin-1": 28591}
DELIMITERS = {"\t": "Tab {t}", ";": "Semicolon {;}", "|": "Vertical Bar {|}", ",": ","}
QUALIFIERS = {'"': 'Double-Quote ( " )', "'": "Single-Quote ( ' )", None: "<none>"}


def _file_common(codepage: int, header: bool, delimiter: str, qualifier: str | None) -> list[Prop]:
    return [
        prop("Locale", "en-US", expressionType=NOTIFY),
        prop("CodePage", codepage, expressionType=NOTIFY),
    ] + [
        prop("FirstRowHasHeader", header, expressionType=NOTIFY),
        prop("FileFormat", 0, expressionType=NOTIFY, typeConverter=_FILE_PACK + "FileFormat"),
        prop("RowDelimiter", "Newline DOS or Unix", expressionType=NOTIFY),
        prop("ColumnDelimiter", DELIMITERS.get(delimiter, delimiter), expressionType=NOTIFY),
        prop(
            "TextQualifier", QUALIFIERS.get(qualifier, qualifier or "<none>"), expressionType=NOTIFY
        ),
        prop("PaddingCharacter", "Space (   )", expressionType=NOTIFY),
        prop("ErrorHandling", 4, expressionType=NOTIFY, typeConverter=_DISPOSITION),
    ]


def flat_file_source(name: str, path: str, o: dict) -> Component:
    c = _kws(
        name,
        T_FF_SOURCE,
        "Read data from a flat file managed by a supported Premium File Pack connection.",
        "5",
    )
    common = _file_common(o["codepage"], o["header"], o["delimiter"], o["quote"])
    c.props = (
        common[:2]
        + [
            prop("FileIsCompressed", False, expressionType=NOTIFY),
            prop(
                "CompressionType",
                0,
                expressionType=NOTIFY,
                typeConverter=_FILE_PACK + "CompressionType",
            ),
        ]
        + common[2:]
        + [
            prop("SourceFilePath", path, expressionType=NOTIFY),
            prop("Variable", None, "System.Null", expressionType=NOTIFY),
            prop("SuppressFileNotFoundErrors", False, expressionType=NOTIFY),
            prop("NullifyEmptyStrings", o["empty_as_null"], expressionType=NOTIFY),
            prop("TrimPadding", o["trim"], expressionType=NOTIFY),
            prop("SkipFirstNRows", o["skip_rows"], expressionType=NOTIFY),
            prop("OnlyReadNRows", 0, expressionType=NOTIFY),
            prop("SkipLastNRows", 0, expressionType=NOTIFY),
            prop("SkipEmptyRows", o["skip_empty_rows"], expressionType=NOTIFY),
        ]
    )
    return c


def flat_file_destination(name: str, path: str, o: dict) -> Component:
    c = _kws(
        name,
        T_FF_DEST,
        "Write data to a flat file managed by a supported Premium File Pack connection.",
        "3",
    )
    common = _file_common(o["codepage"], o["header"], o["delimiter"], '"')
    c.props = (
        common[:2]
        + [
            prop("CompressFile", False, expressionType=NOTIFY),
            prop(
                "CompressionType",
                0,
                expressionType=NOTIFY,
                typeConverter=_FILE_PACK + "CompressionType",
            ),
        ]
        + common[2:]
        + [
            prop("DestinationFilePath", path, expressionType=NOTIFY),
            prop("AppendToFile", o["append"], expressionType=NOTIFY),
            prop("SkipWriteOnNoRows", o["skip_if_empty"], expressionType=NOTIFY),
            prop(
                "TextAlignment",
                0,
                expressionType=NOTIFY,
                typeConverter=_FILE_PACK + "TextAlignment",
            ),
            prop(
                "ValueOverflowHandling",
                0,
                expressionType=NOTIFY,
                typeConverter=_FILE_PACK + "ValueOverflowHandling",
            ),
            prop("Dividers", 0, expressionType=NOTIFY, typeConverter=_FILE_PACK + "Dividers"),
            prop("VerticalDivider", "Vertical Bar ( | )", expressionType=NOTIFY),
            prop("HorizontalDivider", "Hyphen ( - )", expressionType=NOTIFY),
        ]
    )
    if o.get("bom"):
        c.props.append(prop("UseBomEncoding", True, expressionType=NOTIFY))
    return c


def excel_source(name: str, path: str, sheet: str | None, header_row: int) -> Component:
    c = _kws(name, T_XL_SOURCE, "Extract data from Excel.", None)
    c.props = [
        prop(
            "WorkSheetName",
            sheet or "Sheet1",
            expressionType=NOTIFY,
            description="The name of Worksheet selected in Excel file.",
        ),
        prop(
            "SourceFilePath",
            path,
            expressionType=NOTIFY,
            description="Full path to the source file.",
        ),
        prop(
            "ColumnNamesLocation",
            1,
            expressionType=NOTIFY,
            description="Column Name Option",
            typeConverter=_EXCEL + "ColumnNames",
        ),
        prop(
            "ColumnNameRow", header_row, expressionType=NOTIFY, description="Column Name Row Number"
        ),
    ]
    return c


def excel_destination(name: str, path: str, sheet: str | None, o: dict) -> Component:
    c = _kws(name, T_XL_DEST, "Populate data into Excel.", None)
    c.props = [
        prop(
            "WorkSheetName",
            sheet or "Sheet1",
            expressionType=NOTIFY,
            description="The name of Worksheet selected in Excel file.",
        ),
        prop(
            "DestinationFilePath",
            path,
            expressionType=NOTIFY,
            description="Full path to the destination file.",
        ),
        prop(
            "WriteMode",
            1 if o["append"] else 0,
            expressionType=NOTIFY,
            description="Specify the write mode.",
            typeConverter=_EXCEL + "DestinationWriteMode",
        ),
        prop(
            "StartRow",
            1,
            expressionType=NOTIFY,
            description="The starting row from which to write to the Excel file.",
        ),
        prop(
            "SkipWritingOnNoRows",
            o["skip_if_empty"],
            expressionType=NOTIFY,
            description="SkipWritingOnNoRows",
        ),
        prop(
            "ColumnNamesLocation",
            1 if o["header"] else 0,
            expressionType=NOTIFY,
            description="Column Name Option",
            typeConverter=_EXCEL + "ColumnNames",
        ),
        prop("ColumnNameRow", 1, expressionType=NOTIFY, description="Column Name Row Number"),
    ]
    return c


def service_lookup(name: str, entity: str, conditions: str, cm: tuple[str, str]) -> Component:
    c = _kws(name, T_LOOKUP, "Premium Service Lookup", None)
    c.props = [
        prop("TargetObject", entity, expressionType=NOTIFY),
        prop(
            "CacheMode",
            2,
            expressionType=NOTIFY,
            typeConverter="KingswaySoft.IntegrationToolkit.PremiumServiceLookup.Shared.CacheMode",
        ),
        prop("EnableDefaultValues", False, expressionType=NOTIFY),
        prop("RaiseErrorOnDuplicates", False, expressionType=NOTIFY),
        prop("Conditions", conditions, containsID="true", expressionType=NOTIFY),
        prop("Query", "", containsID="true", expressionType=NOTIFY),
        prop(
            "DynamicsCrmBatchSize",
            2000,
            expressionType=NOTIFY,
            description="Specifies the number of rows requested in each service call when "
            "performing the lookup or populating the cache.",
        ),
        prop(
            "DynamicsCrmOutputTimezone",
            0,
            expressionType=NOTIFY,
            description="Specifies the timezone setting for date time values.",
            typeConverter="KingswaySoft.IntegrationToolkit.DynamicsCrm.SourceOutputTimezone",
        ),
        prop("MaxReturnedMatches", 0),
    ]
    c.connections = [("Premium Service Lookup Connection Manager", cm[0], cm[1])]
    return c


def script_placeholder(name: str, description: str) -> Component:
    c = Component(
        name,
        MANAGED,
        user_type=T_SCRIPT,
        description=description,
        contact=_ms_contact(
            "Includes and runs custom script code. For example, apply a business rule that "
            'limits the range of valid values in an "income" column or add values in two '
            "columns and calculate the average of the sum.",
            13,
        ),
        version="14",
        uses_dispositions=False,
    )
    empty = Prop(
        "SourceCode",
        None,
        {
            "dataType": "System.String",
            "state": "cdata",
            "description": "Stores the source code of the component",
        },
        array=[],
    )
    binary = Prop(
        "BinaryCode",
        None,
        {
            "dataType": "System.String",
            "state": "cdata",
            "description": "Stores the binary representation of the component",
        },
        array=[],
    )
    c.props = [
        empty,
        binary,
        prop(
            "VSTAProjectName",
            "SC_" + _hex(name),
            typeConverter="NOTBROWSABLE",
            description="Specifies the name of the Microsoft Visual Studio Tools for "
            "Applications project. Project names must be unique within a package.",
        ),
        prop(
            "ScriptLanguage",
            "CSharp",
            typeConverter="Microsoft.SqlServer.VSTAHosting.ScriptingLanguages",
            description="Specifies the programming language used by the script.",
        ),
        prop(
            "ReadOnlyVariables",
            "",
            description="Specifies a comma-separated list of read-only variables.",
        ),
        prop(
            "ReadWriteVariables",
            "",
            description="Specifies a comma-separated list of read/write variables.",
        ),
        Prop(
            "BreakpointCollection",
            None,
            {
                "dataType": "System.String",
                "typeConverter": "NOTBROWSABLE",
                "description": "List of breakpoints present on the script.",
            },
            array=[],
        ),
        prop(
            "MetadataChecksum140",
            "",
            typeConverter="NOTBROWSABLE",
            description="Checksum to match component metedata against compiled codes.",
        ),
    ]
    return c


def _hex(name: str) -> str:
    import hashlib

    return hashlib.md5(name.encode("utf-8")).hexdigest()  # noqa: S324


def conditional_split(name: str) -> Component:
    return Component(
        name,
        "Microsoft.ConditionalSplit",
        description="Routes data rows to different outputs depending on the content of the data.",
        contact=_ms_contact("Conditional Split", 0),
    )


def multicast(name: str) -> Component:
    return Component(
        name,
        "Microsoft.Multicast",
        description="Distributes every input row to every row in one or more outputs.",
        contact=_ms_contact("Multicast", 0),
        uses_dispositions=False,
    )


def derived_column(name: str) -> Component:
    return Component(
        name,
        "Microsoft.DerivedColumn",
        description="Creates new column values by applying expressions to transformation "
        "input columns.",
        contact=_ms_contact("Derived Column", 0),
    )


def sort(name: str, distinct: bool) -> Component:
    c = Component(
        name,
        "Microsoft.Sort",
        description="Sorts input data in ascending or descending order when it cannot be "
        "sorted at its source.",
        contact=_ms_contact("Sort", 1),
        version="1",
        uses_dispositions=False,
    )
    c.props = [
        prop(
            "EliminateDuplicates",
            distinct,
            description="Indicates whether the Sort "
            "transformation removes rows with duplicate sort values.",
        ),
        prop(
            "MaximumThreads",
            -1,
            expressionType=NOTIFY,
            description="Specifies the maximum number of threads to use for sorting.",
        ),
    ]
    return c


def merge_join(name: str, join_type: int, keys: int, nulls_equal: bool) -> Component:
    c = Component(
        name,
        "Microsoft.MergeJoin",
        description="Combine two sorted data flows into one using the FULL, LEFT, or INNER join.",
        contact=_ms_contact("Merge Join", 1),
        version="1",
        uses_dispositions=False,
    )
    c.props = [
        prop(
            "JoinType",
            join_type,
            description="Specifies the type of join to perform.",
            typeConverter="JoinType",
        ),
        prop(
            "NumKeyColumns",
            keys,
            description="Specifies the number of columns in the ordering key.",
        ),
        prop(
            "TreatNullsAsEqual",
            nulls_equal,
            description="Indicates whether the null values are treated as equal values.",
        ),
        prop(
            "MaxBuffersPerInput",
            5,
            description="Indicates the requested maximum buffers per input before blocking.",
        ),
    ]
    return c


def aggregate(name: str) -> Component:
    c = Component(
        name,
        "Microsoft.Aggregate",
        description="Aggregates data with functions such as Average, Sum, Count, Max, and Min.",
        contact=_ms_contact("Aggregate", 3),
        version="3",
        uses_dispositions=False,
    )
    c.props = [
        prop(
            "KeyScale",
            0,
            typeConverter="KeyScaleType",
            description="Specifies the approximate number of group by keys that the "
            "aggregation produces.",
        ),
        prop(
            "Keys",
            None,
            "System.Null",
            description="Specifies the exact number of group by "
            "keys that the aggregation produces.",
        ),
        prop(
            "CountDistinctScale",
            0,
            typeConverter="KeyScaleType",
            description="Specifies the approximate number of distinct values in a column "
            "that the aggregation counts distinctly.",
        ),
        prop(
            "CountDistinctKeys",
            None,
            "System.Null",
            description="Specifies the exact number "
            "of distinct values in a column that the aggregation counts distinctly.",
        ),
        prop(
            "AutoExtendFactor",
            25,
            description="Specifies the percentage by which memory "
            "can be extended during the aggregation.",
        ),
    ]
    return c


def union_all(name: str) -> Component:
    return Component(
        name,
        "Microsoft.UnionAll",
        description="Merges multiple data flows.",
        contact=_ms_contact("Union All", 1),
        version="1",
        uses_dispositions=False,
    )


def row_count(name: str, variable: str) -> Component:
    c = Component(
        name,
        "Microsoft.RowCount",
        description="Counts rows as they pass through a data flow, and stores the final "
        "count in a variable.",
        contact=_ms_contact("Row Count", 0),
        uses_dispositions=False,
    )
    c.props = [
        prop(
            "VariableName",
            f"User::{variable}",
            description="Specifies the variable to hold the row count.",
        )
    ]
    return c


def data_conversion(name: str) -> Component:
    return Component(
        name,
        "Microsoft.DataConvert",
        description="Converts the data type of a column to a different data type.",
        contact=_ms_contact("Data Conversion", 0),
    )


def audit(name: str) -> Component:
    return Component(
        name,
        "Microsoft.Lineage",
        description="Adds columns with information about the package run (Audit).",
        contact=_ms_contact("Audit", 0),
        uses_dispositions=False,
    )
