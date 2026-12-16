"""A synthetic package exercising the control-flow tasks the importer converts."""

from __future__ import annotations

from pathlib import Path

import dtsx_builder as b

SQL_NS = "www.microsoft.com/sqlserver/dts/tasks/sqltask"
MAIL_NS = "www.microsoft.com/sqlserver/dts/tasks/sendmailtask"
STAGING = "{00000000-0000-0000-0000-0000000000E1}"
SMTP = "{00000000-0000-0000-0000-0000000000E2}"
ARCHIVE = "{00000000-0000-0000-0000-0000000000E3}"
OLD = "{00000000-0000-0000-0000-0000000000E4}"


def sql_task(
    name: str,
    query: str,
    parent: str,
    result: str = "ResultSetType_None",
    results: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> b.Exec:
    items = "".join(
        b.el(
            "SQLTask:ResultBinding",
            {"SQLTask:ResultName": k, "SQLTask:DtsVariableName": v},
        )
        for k, v in (results or {}).items()
    )
    items += "".join(
        b.el(
            "SQLTask:ParameterBinding",
            {
                "SQLTask:ParameterName": k,
                "SQLTask:DtsVariableName": v,
                "SQLTask:ParameterDirection": "Input",
                "SQLTask:DataType": "3",
                "SQLTask:ParameterSize": "-1",
            },
        )
        for k, v in (params or {}).items()
    )
    data = b.el(
        "SQLTask:SqlTaskData",
        {
            "SQLTask:Connection": STAGING,
            "SQLTask:SqlStatementSource": query,
            "SQLTask:ResultType": result,
            "xmlns:SQLTask": SQL_NS,
        },
        items,
    )
    return b.Exec(name, "Microsoft.ExecuteSQLTask", data, parent=parent)


def mail_task(name: str, parent: str, **attrs: str) -> b.Exec:
    data = b.el(
        "SendMailTask:SendMailTaskData",
        {
            "SendMailTask:SMTPServer": SMTP,
            "SendMailTask:From": "etl@contoso.com",
            "xmlns:SendMailTask": MAIL_NS,
            **{f"SendMailTask:{k}": v for k, v in attrs.items()},
        },
    )
    return b.Exec(name, "Microsoft.SendMailTask", data, parent=parent)


def data_flow(name: str, parent: str = "Package") -> b.Flow:
    f = b.Flow(name, parent=parent)
    src = f.comp(
        "Contacts",
        b.T_DV_SOURCE,
        SourceType="1",
        FetchXML="<fetch><entity name='contact'><attribute name='fullname' /></entity></fetch>",
    )
    src.output("Primary Output").col("fullname", external="fullname")
    return f


def main_package() -> str:
    pkg = b.Package("Main")
    pkg.cm("Contoso Staging", "OLEDB", STAGING, "Data Source=sql01;Initial Catalog=staging;")
    pkg.cm(
        "Contoso SMTP", "SMTP", SMTP, "SmtpServer=smtp.contoso.com;UseWindowsAuthentication=False;"
    )
    pkg.cm("Archive Folder", "FILE", ARCHIVE, "C:\\Archive", **{"DTS:FileUsageType": "2"})
    pkg.cm("Old Export", "FILE", OLD, "C:\\Out\\old.csv", **{"DTS:FileUsageType": "0"})
    pkg.var("vCount", "0", "3")
    pkg.var("vI", "0", "3")
    pkg.var("vFile", "")
    pkg.var("vStatus", "")
    pkg.param("pThreshold", "10")

    prepare = b.Exec("Prepare", "STOCK:SEQUENCE")
    trunc = prepare.add(sql_task("Truncate Staging", "TRUNCATE TABLE dbo.pending", prepare.ref_id))
    count = prepare.add(
        sql_task(
            "Count Pending",
            "SELECT COUNT(*) AS n FROM dbo.pending WHERE priority > ?",
            prepare.ref_id,
            result="ResultSetType_SingleRow",
            results={"0": "User::vCount"},
            params={"0": "$Package::pThreshold"},
        )
    )
    prepare.prec.append(b.constraint(prepare.ref_id, "C1", trunc.ref_id, count.ref_id))

    loop = b.Exec(
        "Retry Loop",
        "STOCK:FORLOOP",
        InitExpression="@[User::vI] = 0",
        EvalExpression="@[User::vI] < 3",
        AssignExpression="@[User::vI] = @[User::vI] + 1",
    )
    loop.add(
        b.Exec(
            "Ping",
            "Microsoft.ExecuteProcess",
            b.el(
                "ExecuteProcessData",
                {
                    "Executable": "ping",
                    "Arguments": '-n 1 "contoso.com"',
                    "SuccessValue": "0",
                    "StandardOutputVariable": "User::vStatus",
                },
            ),
            parent=loop.ref_id,
        )
    )

    each = b.Exec("Each File", "STOCK:FOREACHLOOP")
    each.extra = b.el(
        "DTS:ForEachEnumerator",
        {"DTS:CreationName": "Microsoft.ForEachFileEnumerator"},
        b.el(
            "DTS:ObjectData",
            {},
            b.el(
                "ForEachFileEnumeratorProperties",
                {},
                b.el("FEFEProperty", {"Folder": "C:\\Inbox"})
                + b.el("FEFEProperty", {"FileSpec": "*.csv"})
                + b.el("FEFEProperty", {"FileNameRetrievalType": "0"}),
            ),
        ),
    ) + b.el(
        "DTS:ForEachVariableMappings",
        {},
        b.el(
            "DTS:ForEachVariableMapping",
            {"DTS:ValueIndex": "0", "DTS:VariableName": "User::vFile"},
        ),
    )
    load = each.add(data_flow("Load Contacts", each.ref_id))
    archive = each.add(
        b.Exec(
            "Archive File",
            "Microsoft.FileSystemTask",
            b.el(
                "FileSystemData",
                {
                    "TaskOperationType": "MoveFile",
                    "TaskSourcePath": "User::vFile",
                    "TaskIsSourceVariable": "True",
                    "TaskDestinationPath": ARCHIVE,
                    "TaskOverwriteDestFile": "True",
                },
            ),
            parent=each.ref_id,
        )
    )
    each.prec.append(b.constraint(each.ref_id, "C1", load.ref_id, archive.ref_id))
    each.handlers.append(
        b.event_handler(
            each.ref_id,
            "OnPostExecute",
            b.Exec(
                "Count File",
                "Microsoft.ExpressionTask",
                b.el("ExpressionTask", {"Expression": "@[User::vCount] = @[User::vCount] + 1"}),
                parent=b.handler_ref(each.ref_id, "OnPostExecute"),
            ),
        )
    )

    notify = mail_task(
        "Notify",
        "Package",
        To="ops@contoso.com",
        Subject="Load done",
        MessageSourceType="DirectInput",
        MessageSource="Contacts loaded.",
    )
    notify.props["Subject"] = '"Loaded " + (DT_WSTR, 10)@[User::vCount] + " rows"'

    child = b.Exec(
        "Run Child",
        "Microsoft.ExecutePackageTask",
        b.el(
            "ExecutePackageTask",
            {},
            "<UseProjectReference>True</UseProjectReference><PackageName>Child.dtsx</PackageName>",
        ),
    )
    script = b.Exec(
        "Log Failure",
        "Microsoft.ScriptTask",
        b.el(
            "ScriptProject",
            {"Language": "CSharp", "ReadOnlyVariables": "User::vCount"},
            b.el("ProjectItem", {"Name": "ScriptMain.cs"}, "public void Main() { }"),
        ),
    )
    cleanup = b.Exec(
        "Cleanup",
        "Microsoft.ExpressionTask",
        b.el("ExpressionTask", {"Expression": '@[User::vStatus] = "done"'}),
    )
    old = b.Exec(
        "Delete Old Export",
        "Microsoft.FileSystemTask",
        b.el("FileSystemData", {"TaskOperationType": "DeleteFile", "TaskSourcePath": OLD}),
        disabled=True,
    )
    for ex in (prepare, loop, each, notify, child, script, cleanup, old):
        pkg.add_exec(ex)

    c = b.constraint
    pkg.raw_prec += [
        c("Package", "P1", prepare.ref_id, loop.ref_id, expression="@[User::vCount] > 0"),
        c("Package", "P2", prepare.ref_id, script.ref_id, value="1"),
        c("Package", "P3", loop.ref_id, each.ref_id),
        c("Package", "P4", each.ref_id, notify.ref_id, value="2"),
        c("Package", "P5", notify.ref_id, child.ref_id),
        c("Package", "P6", child.ref_id, cleanup.ref_id, logical_and=False),
        c("Package", "P7", script.ref_id, cleanup.ref_id, logical_and=False),
    ]
    on_error = b.handler_ref("Package", "OnError")
    pkg.handlers.append(
        b.event_handler(
            "Package",
            "OnError",
            mail_task(
                "Mail Error",
                on_error,
                To="ops@contoso.com",
                Subject="Contoso load failed",
                MessageSourceType="Variable",
                MessageSource="System::ErrorDescription",
            ),
        )
    )
    pkg.handlers.append(
        b.event_handler(
            "Package",
            "OnWarning",
            b.Exec(
                "Ignore", "Microsoft.ExpressionTask", parent=b.handler_ref("Package", "OnWarning")
            ),
        )
    )
    return pkg.xml()


def child_package() -> str:
    pkg = b.Package("Child")
    pkg.add(data_flow("Child Flow"))
    return pkg.xml()


def write_project(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Main.dtsx").write_text(main_package(), encoding="utf-8")
    (folder / "Child.dtsx").write_text(child_package(), encoding="utf-8")
    return folder
