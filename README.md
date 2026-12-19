<div align="center">

# D365 Data Tools

**Open-source data loads, queries and jobs for Microsoft Dynamics 365 & Dataverse — on Mac, Windows and Linux.**

[![macOS](https://img.shields.io/badge/macOS-supported-000000?logo=apple&logoColor=white)](#works-everywhere)
[![Windows](https://img.shields.io/badge/Windows-supported-2b6cb0)](#works-everywhere)
[![Linux](https://img.shields.io/badge/Linux-supported-FCC624?logo=linux&logoColor=black)](#works-everywhere)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Licence: AGPL-3.0-or-later](https://img.shields.io/badge/licence-AGPL--3.0--or--later-blue)](LICENSE)

<img src="assets/readme/d365-data-tools-tour.gif" alt="A tour of D365 Data Tools: home, SQL editor with completion, FetchXML builder, job debugger, flow designer, run reconciliation, environments, SSIS import and the table explorer" width="900">

</div>

Query Dataverse with SQL, build FetchXML visually, and design repeatable data loads that
you can watch, pause, debug and prove correct — in a desktop app, a local web UI or a
single command line. It talks to Dynamics 365 through its public APIs, so it runs the same
on macOS, Windows and Linux with nothing to install on the server.

> **Status:** v0.5.13, early release. [Download the desktop app](https://github.com/albert-canfield/d365-data-tool/releases/latest)
> for macOS (Apple Silicon or Intel) or Windows, or install from source in a minute with [uv](https://docs.astral.sh/uv/).

## Highlights

<table>
<tr>
<td width="50%" valign="top">

### SQL and FetchXML, together
Write T-SQL with table- and column-aware autocomplete. The parts FetchXML can do run on
the server — joins, `EXISTS` / `NOT EXISTS`, `IN (SELECT …)` and `LEFT JOIN … IS NULL`
included; `CASE`, window functions, CTEs and the rest finish locally. The visual FetchXML
builder covers every link type (inner, outer, any, not any, all, …), related-row filters at
any depth and aggregates, and converts to and from SQL.

</td>
<td width="50%" valign="top">

### Visual jobs and flows, with a debugger
Design data jobs as a diagram (sources, SQL and visual transforms, script steps,
destinations) and orchestrate them with flows: sequence, parallel, for-each, if, retries
and failure handlers. Set breakpoints, watch live row counts, step through and open any
table in the data viewer.

</td>
</tr>
<tr>
<td valign="top">

### Bulk loads you can trust
Create, update, upsert and delete with the bulk messages and adaptive concurrency.
Repeatable runs never create duplicates, long runs pause and resume where they stopped,
quality checks stop bad data before it is written, and every destination is reconciled
row by row.

</td>
<td valign="top">

### 25+ connectors
CSV, Excel, JSON, XML and Parquet; SQL Server, Azure SQL, PostgreSQL, MySQL and Oracle;
SFTP/FTP, Azure Blob and Data Lake, Amazon S3 and SharePoint; HTTP APIs with OAuth; email
and zip. Dataverse change tracking for incremental loads, audit history, files and images.

</td>
</tr>
<tr>
<td valign="top">

### SSIS projects in and out
Import SSIS solutions, projects and packages — data flows, control flows, parameters and
Dataverse components — into readable YAML jobs with a migration report. C# and VB.NET
script components and tasks run as they are, and can be translated to Python. Export jobs
back to an SSIS project.

</td>
<td valign="top">

### Schedule and deploy anywhere
Run job sets in dependency order with locking and resume. Install schedules with launchd,
cron or Windows Task Scheduler, or ship the container to Azure Container Apps, Azure
DevOps or GitHub Actions.

</td>
</tr>
<tr>
<td valign="top">

### MCP server with access switches
Expose schema, SQL, jobs, runs and guarded writes to any client that speaks the Model
Context Protocol. Everything is off until you switch it on per environment and per tool
group, writes need a typed confirmation, and every call is logged.

</td>
<td valign="top">

### All of Dynamics 365
Customer Engagement and Dataverse first, plus Finance & Operations data entities and
Business Central APIs: query, export, and use them as job sources and destinations. Copy
data between environments in one job.

</td>
</tr>
<tr>
<td valign="top">

### Code view and versions
Every job and flow has a Code tab next to the designer: a YAML editor with completion for
job keys, tables and columns, live validation, and the SQL each step really runs. Every
save keeps a version you can compare, tag and restore, and project bundles package jobs
and flows with a version number.

</td>
<td valign="top">

### Solutions and data quality
See the solutions in each environment, compare versions across dev, UAT and production,
inspect components and environment variables, and export or import solutions behind the
same write guards. Profile data, match fuzzily with confidence scores, maintain slowly
changing dimensions and detect net changes from any source.

</td>
</tr>
</table>

## Built for big data and reliability

Long runs over large tables are designed to survive interruptions without losing or
doubling data.

- **Streams, not snapshots.** Dataverse sources stream page by page into the run's local
  database and destinations write in chunks, so memory stays flat however many rows move.
  Aggregates beyond Dataverse's 50,000-record limit fall back to local evaluation on
  their own.
- **Pause, stop, resume.** Act on a run at the next page, step or batch. A stopped, failed
  or interrupted run continues where it left off: finished work is skipped and committed
  batches are never sent twice.
- **No duplicates on retry.** Every batch's outcome and checkpoint are stored together. New
  records get ids derived from the run and the row, so a create that is sent again is
  recognised as already done.
- **Quality gates.** Row counts, not-null, unique, accepted values, references, freshness
  and custom SQL checks run as soon as their table exists; a failing check stops the run
  before anything is written from it.
- **Reconciliation.** Each destination proves that every input row is accounted for —
  written, unchanged, skipped, rejected or filtered — and can read back what it wrote to
  verify it.
- **Throttling-aware.** Adaptive concurrency backs off when the service throttles; a failing
  batch is split to isolate the bad rows while the rest are still written.

## Works everywhere

| | |
|---|---|
| **Desktop app** | A native window for macOS and Windows 10/11, with menus, runs that keep going in the background and a one-click install of the `d365` command. |
| **Local web UI** | `d365 ui` serves the same app on `127.0.0.1` for any browser, on any OS. |
| **Command line** | Every feature is scriptable with `d365` — queries, loads, jobs, flows, schedules and runs. |
| **Servers and pipelines** | A Docker image and templates for Azure Container Apps jobs, Azure Pipelines and GitHub Actions; profiles come from environment variables so no secret touches disk. |

Sign in with your own Microsoft account (Azure CLI, browser or device code) so every call
runs under your Dataverse security roles, or use a service principal, certificate,
managed identity or workload identity for unattended runs.

## Quick start

**Desktop app:** download from the [latest release](https://github.com/albert-canfield/d365-data-tool/releases/latest):

| Platform | File |
|---|---|
| macOS (Apple Silicon) | `D365DataTools-<version>-macos-arm64.dmg` — open it and drag **D365 Data Tools** to Applications |
| macOS (Intel) | `D365DataTools-<version>-macos-x86_64.dmg` |
| Windows 10/11 (x64) | `D365DataTools-<version>-windows-x64-Setup.exe` — per-user install, no admin rights |

The builds aren't code-signed yet, so the first launch needs one extra step:

- **macOS:** quit any running copy, drag the new app to Applications (replace the old one),
  and open it. When macOS says it can't check the app, open **System Settings → Privacy &
  Security**, scroll down and click **Open Anyway** next to "D365 Data Tools", then confirm.
  Or run once in Terminal: `xattr -dr com.apple.quarantine "/Applications/D365 Data Tools.app"`.
- **Windows:** if SmartScreen says "Windows protected your PC", choose **More info → Run
  anyway**.

**Updates:** the desktop app checks for a newer release when it starts (at most daily) and
from **Check for Updates…**. Choose **Update and restart** and it downloads the file for
your system, verifies it against the release's `SHA256SUMS.txt`, installs it and reopens;
**Later** or **Skip this version** leave it alone. If the update can't finish, the current
version stays as it was and the release page link lets you update by hand.

**From source** (Python 3.12+ and [uv](https://docs.astral.sh/uv/)):

```sh
git clone https://github.com/albert-canfield/d365-data-tool.git
cd d365-data-tool
uv sync --all-extras

az login                                   # or use browser / device-code sign-in
uv run d365 profile add dev --url https://yourorg-dev.crm.dynamics.com
uv run d365 auth test --profile dev        # shows who you are signed in as

uv run d365 ui --profile dev               # open the app in your browser
```

```sh
uv run d365 query "SELECT TOP 10 fullname, emailaddress1 FROM contact
                   WHERE statecode = 'Active' ORDER BY fullname"
```

## Features at a glance

| Area | What you get |
|---|---|
| Explore | Tables, columns, types, choices, keys and relationships, cached locally |
| Query | T-SQL with autocomplete, explain plans, option-set labels in filters, FetchXML ↔ SQL, Excel/CSV download, SQL `INSERT`/`UPDATE`/`DELETE` with a dry run first |
| Load | Create, update, upsert, delete, merge, assign, set state, N:N associate, file and image columns, notes, activity parties, Custom APIs |
| Match | Primary key, alternate key, any columns or duplicate-detection rules; lookups by name; option-set labels to values |
| Transform | SQL steps, 31 visual transforms (derived column, lookup, split, aggregate, pivot, fuzzy lookup and grouping, slowly changing dimension, profiling, net changes and more) and Python, C# or VB.NET script steps |
| Orchestrate | Flows with containers, precedence, variables, per-environment parameters, event handlers, retries and timeouts |
| Debug | Breakpoints, Continue / Step / Pause / Stop, live row counts, timeline and data viewer |
| Operate | Run history with operation, rejected-row and summary logs; schedules; email and webhook notifications |
| Revert | Undo a real run: values written back, created records deleted, deleted ones recreated with the same id, files restored; a dry run of the revert first, records changed since left alone |
| Edit | Visual designer or Code tab with completion and validation; version history with compare, tags and restore; project bundles |
| Projects | Keep projects in any folder; each has a files folder for its inputs and outputs, and hard-coded `C:\` paths from SSIS map into it; re-import from the original package |
| Solutions | List, compare across environments, components, dependencies, environment variables; export, and guarded import, upgrade and publish |
| Interchange | SSIS import (with script compatibility) and export; JSON schemas for jobs and flows for editor completion |

## Screenshots

<p align="center">
  <img src="assets/readme/03-query.png" alt="SQL editor with column completion and results" width="49%">
  <img src="assets/readme/05-job-debugger-dark.png" alt="Job designer paused at a breakpoint with live row counts and the data viewer, dark theme" width="49%">
</p>
<p align="center">
  <img src="assets/readme/08-run-reconciliation.png" alt="Run detail with passed quality checks and every destination reconciled" width="49%">
  <img src="assets/readme/06-flow.png" alt="Flow designer with a parallel container" width="49%">
</p>

More in [`assets/readme/`](assets/readme/). Screenshots use made-up Contoso data.

## Security and privacy

- **Read-only by default, enforced at the connection.** An environment cannot be written to
  until you allow writes on it. For a read-only environment the Dataverse, Finance &
  Operations and Business Central connections send only reads; any request that could change
  data is refused before it leaves your machine, whichever feature or MCP client asks. Every
  load can be dry-run first.
- **Your identity, your permissions.** Calls run as the signed-in user under their
  Dataverse security roles; no app registration is needed to get started.
- **Secrets stay in the keychain.** Client secrets and certificate passwords live in macOS
  Keychain, Windows Credential Manager or the Linux Secret Service — never in files.
- **Local only.** The UI and MCP server listen on `127.0.0.1` and protect every form with a
  per-session token. Nothing is sent anywhere except to your own environments.
- **Built not to lose work.** Outputs are written whole or not at all, two runs of the same
  job can't collide, a pause, stop, crash or service outage leaves a run you can resume,
  and plug-ins or auditing switched off for a load are always switched back on. Files kept
  only in iCloud are downloaded on demand instead of freezing the app.
- **Audit trail.** Every write run keeps `operations.csv` (one row per record),
  `rejected.csv` (ready to fix and re-run), `summary.csv` and a readable `run.log`; every
  MCP call is logged.

## Documentation

- **In the app:** the Help page has the SQL and FetchXML cheat sheets, keyboard shortcuts
  and field help on every form.
- **Schemas:** `d365 schema job|flow|checks|connections` writes JSON schemas for completion
  and checking in editors that use the YAML language server.
- **Deployment:** [`deploy/README.md`](deploy/README.md) covers the container, Azure
  Container Apps, Azure Pipelines and GitHub Actions.
- **Everything else:** `d365 --help` and `d365 <command> --help`.

<details>
<summary><strong>Explore and query</strong></summary>

```sh
uv run d365 meta contact                      # fields, keys, relationships
uv run d365 meta --list                       # all tables

uv run d365 query "SELECT c.fullname, u.fullname AS owner
                   FROM contact c JOIN systemuser u ON c.owninguser = u.systemuserid" \
              --out contacts.xlsx

uv run d365 query "SELECT ..." --explain      # show FetchXML / OData / local SQL only
uv run d365 export account --out accounts.csv --select accountid,name --labels
```

The parts FetchXML can do run on the server (filters, joins, aggregates, paging); the rest
is finished locally in SQLite (`HAVING`, functions, `CASE`, window functions, `UNION`,
subqueries, CTEs). Option-set labels work in filters (`WHERE statuscode = 'Active'`), and
`INSERT` / `UPDATE` / `DELETE` statements go through the write engine with a dry run by
default.

</details>

<details>
<summary><strong>Load data from a file</strong></summary>

```sh
# Plan first: validates every row and shows what would change
uv run d365 load contacts.csv --entity contact --action upsert \
              --match-fields emailaddress1 --dry-run

# Allow writes on the profile, then run
uv run d365 profile set dev --allow-writes
uv run d365 load contacts.csv --entity contact --action upsert \
              --match-fields emailaddress1 --errors redirect

uv run d365 runs                              # run history
uv run d365 profile set dev --read-only
```

Columns map to attributes by name, or explicitly with `--map source=attribute`. Lookups
take a GUID or resolve from names; option sets take either the value or the label.
Plug-ins and Power Automate flows can be bypassed for a load.

</details>

<details>
<summary><strong>Jobs in YAML</strong></summary>

```yaml
job: load-contacts
profile: dev

sources:
  raw_contacts:
    type: csv
    path: ./input/contacts.csv
    checks:
      - {type: not_null, columns: [email]}
      - {type: unique, columns: [email]}

steps:
  - name: clean
    sql: |
      SELECT trim(first) AS firstname, trim(last) AS lastname, lower(email) AS emailaddress1
      FROM raw_contacts

destinations:
  - entity: contact
    from: clean
    action: upsert
    match:
      fields: [emailaddress1]
    errors:
      mode: redirect
```

```sh
uv run d365 validate job.yaml                 # check against live metadata (read-only)
uv run d365 run job.yaml --dry-run            # plan every destination, write nothing
uv run d365 run job.yaml                      # run it
uv run d365 runs pause|resume|stop RUN_ID     # act on a running job
uv run d365 run job.yaml --resume RUN_ID      # continue a stopped or interrupted run
```

Other source and destination types:

```yaml
sources:
  changed:   {type: dataverse_changes, entity: contact, columns: [firstname, lastname]}
  history:   {type: dataverse_audit, entity: contact, since: "2024-01-01", operations: [update]}
  erp:       {type: sqlserver, connection: "Driver=...;Server=...;Database=...", auth: entra,
              query: "SELECT Id, Name FROM dbo.Customers"}
  api:       {type: http, url: "https://api.example.com/items", records: data.items,
              pagination: {kind: next_link, path: next}}
  files:     {type: csv, files: "in/*.csv"}            # adds a _file column
destinations:
  - {type: sqlserver, from: changed, table: dbo.Contacts, mode: upsert, keys: [contactid]}
  - {type: xlsx, from: history, path: out/history.xlsx}
```

`dataverse_changes` stores a delta token after each successful run, so the next run reads
only what changed. `d365 job new copy` generates a job that copies a table from one
profile to another, and `d365 init my-project` creates a project folder with examples.

</details>

<details>
<summary><strong>Schedules and deployment</strong></summary>

```sh
uv run d365 run-all jobs/ --profile prod --yes          # dependency order (after: in each job)
uv run d365 run-all jobs/ --resume <id>                 # skip the jobs that already finished

uv run d365 schedule add nightly --jobs jobs/ --cron "0 2 * * *" --profile prod
uv run d365 schedule list
uv run d365 runs prune --older-than 90
```

Schedules install with launchd on macOS, the user crontab on Linux and Task Scheduler on
Windows, with a lock so runs never overlap. For servers, `deploy/` has a Dockerfile and
templates for an Azure Container Apps job, Azure Pipelines and GitHub Actions; profiles can
come from environment variables (`D365TOOL_PROFILE_<NAME>_URL`, `_AUTH`, `_TENANT`,
`_CLIENT_ID`, `_CLIENT_SECRET`, ...).

</details>

<details>
<summary><strong>SSIS projects</strong></summary>

```sh
uv run d365 import ssis path/to/Project.dtproj --out jobs/imported
uv run d365 ssis export jobs/imported --out export/ --project-name "Data Loads"
```

Import accepts a `.slnx`, `.dtproj`, `.dtsx`, `.ispac` or a folder and produces one YAML
job per data flow, a flow per control flow, `report.md` and `inventory.xlsx`. Anything that
cannot be converted automatically is kept in the job as a `todo:` with the original logic,
never silently dropped. Export writes a solution, project, packages, parameters and a
shared connection manager. Connection passwords are never copied in either direction.

</details>

<details>
<summary><strong>MCP server</strong></summary>

```sh
uv run d365 mcp --profile dev                 # stdio
uv run d365 mcp --profile dev --transport http --port 8765
```

Tools cover profiles, schema, SQL and FetchXML, jobs, flows and runs, run control and
guarded writes (`plan_write` then `execute_plan`). Only `SELECT` is accepted for queries,
results are capped, and large results are written to a file. The Integrations → MCP page
switches access on per environment and per tool group, generates client configuration
snippets and shows the call log.

</details>

<details>
<summary><strong>Connection profiles</strong></summary>

Profiles live in `~/.d365tool/profiles.yaml` (override the folder with `D365TOOL_HOME`):

```yaml
profiles:
  dev:
    url: https://yourorg-dev.crm.dynamics.com
    auth: azcli
  nightly:
    url: https://yourorg.crm.dynamics.com
    auth: service-principal
    tenant: <tenant-id>
    client_id: <app-id>
    secret_ref: keychain:d365tool/nightly
  erp:
    kind: fo
    url: https://yourorg.operations.dynamics.com
    company: usmf
  finance:
    kind: bc
    tenant: yourtenant.onmicrosoft.com
    environment: production
    company: CRONUS
```

Sign-in modes: `azcli` (default), `browser`, `device-code`, `service-principal`,
`service-principal-cert`, `managed-identity` and `workload-identity`. Service principals
need an application user with a security role. `multiplex: [other-profile, ...]` spreads
requests across several application users to raise throughput within the per-user service
limits. `d365 doctor` checks the profile file, the local store and your sign-in.

</details>

<details>
<summary><strong>Windows notes</strong></summary>

- Windows 10 or 11 (64-bit). The desktop window needs the
  [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)
  (included in Windows 11); the command line and `d365 ui` work without it.
- [Microsoft ODBC Driver 18 for SQL Server](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server)
  only if jobs read from or write to SQL Server (the `tds` extra).
- Job files may use `\` or `/` in relative paths. Keep the logs folder near the top of a
  drive unless long paths are enabled; folders that sync (OneDrive) are retried briefly
  when a file is locked.
- Secrets stay in Windows Credential Manager; values over its size limit are split
  automatically.

</details>

## Contributing

Issues and pull requests are welcome. Contributions are accepted under the project's licence
(AGPL-3.0-or-later), and each commit needs a sign-off certifying the
[Developer Certificate of Origin](https://developercertificate.org/): commit with
`git commit -s`, which adds a `Signed-off-by: Your Name <email>` line. See
[CONTRIBUTING.md](CONTRIBUTING.md).

```sh
uv sync --all-extras
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

Tests never call a real environment: HTTP is mocked. CI runs the suite on macOS, Windows
and Linux with Python 3.12 and 3.13.

## Licence

Copyright © Albert Canfield and contributors.

D365 Data Tools is free software under the [GNU Affero General Public License v3.0 or
later](LICENSE) (AGPL-3.0-or-later). In plain words:

- **Use it freely**, at work or at home, for any purpose. Using it unchanged puts no
  obligations on you.
- **Change it freely.** If you share a changed version — as a download, or as a service
  people use over a network — you must share its source code under the same licence.
- **No closed versions.** It can't be turned into proprietary software.

The licence text is the authority; this summary isn't legal advice. Versions up to and
including 0.1.0 were released under the Apache License 2.0 and remain available under it.

**Name:** the licence covers the code, not the name. Forks and modified versions should use
a different name and must not suggest they are the official D365 Data Tools.

---

<sub>D365 Data Tools is an independent open-source project. It is not affiliated with,
sponsored or endorsed by Microsoft. Microsoft, Dynamics 365, Dataverse and Power Platform
are trademarks of the Microsoft group of companies.</sub>
