# MCP server

The tool includes a server for the Model Context Protocol (MCP), so that MCP clients you run can read schema, run queries, inspect jobs and runs, and, if you allow it, change data under controls you set. **It is off by default.** Nothing is exposed until you switch it on in the app, and the switches are checked on every call, so turning one off takes effect at once, even for a server that is already running.

## Turn it on {#switches}

Open **Integrations > MCP**. Access has three layers, and every one must be on for a tool to work:

1. **MCP access** (the master switch): Active or inactive. While it is inactive every call is refused with a message saying so.
2. **Per environment**: each environment is closed to MCP clients until you open it.
3. **Per tool group**, on each open environment.

The groups:

| Group | Gives MCP clients |
|---|---|
| **Read** | Schema, SQL and FetchXML queries and their translation, jobs, flows and runs, run events, rows of a run's working data, and job dry-run reports. Never changes data. |
| **Run control** | Pause, resume and stop runs that are in progress. |
| **Writes** | Plan a create, update, upsert or delete (a dry run with counts and samples), then run the plan. Only on environments that allow writes. |
| **Jobs authoring** | List the examples, read job and flow files, and create or change them in the jobs folder. Content is checked before it is saved, and the previous version is kept as `.bak` and in the file's [versions](/help/versions#versions), which `file_history` and `file_diff` read. Changes files only, never data. |

`list_profiles`, which lists the environments open to MCP clients (without secrets), is always available while access is active.

Tools that run queries accept only `SELECT`, cap the rows returned inline (`d365 mcp --max-rows`, default 500) and write large results to a file.

The page also generates **configuration snippets** for MCP clients, lists the resources and prompts the server offers, and lets you set the name the server goes by in client configuration (`server_name`, default `d365`).

## Starting the server {#start}

An MCP client starts the server as a program, normally over standard input and output:

```sh
d365 mcp --profile dev
```

Or serve it over HTTP on the local machine:

```sh
d365 mcp --profile dev --transport http --port 8766
```

`--host` defaults to `127.0.0.1`. The HTTP transport refuses to start while **HTTP access** is off on the MCP page. `--jobs` names the jobs folder for the job and flow tools.

## Writes and approvals {#approvals}

Writes are the most guarded part:

- The **Writes** group can only be turned on for an environment that already allows writes, and turning it on asks you to **type the environment's name** to confirm.
- A client changes data in two steps. `plan_write` is a dry run: it returns counts and samples and a plan id, and changes nothing. `execute_plan` then runs that plan. Only plans made through MCP can be run this way.
- Each plan is capped in rows (`plan_row_cap`, 1000 by default, up to 100,000) and **expires** (`plan_ttl_minutes`, 15 by default, up to 240 minutes).
- With **Require approval in the app** switched on, `execute_plan` does not write. The plan waits on the MCP page under **Waiting for approval**, showing what it would do, and runs only when you choose **Approve and run** (and confirm). **Reject** discards it. The client can follow progress with `plan_status`.

A plan's status moves through planned, pending approval, approved or rejected, running, then executed or failed; a plan that passes its expiry becomes expired.

## The log {#log}

**MCP log** records every call: when, which client, which tool, which environment, the arguments (with secrets hidden), how much came back and how it ended. Filter it, turn on live tailing, and **Export CSV**. Entries older than the retention setting (30 days by default, adjustable on the log page) are removed.

> By default the MCP page and the server listen only on your own computer (`127.0.0.1`). Treat the tools you switch on as access that anything able to start the server, or reach the HTTP port, can use.
