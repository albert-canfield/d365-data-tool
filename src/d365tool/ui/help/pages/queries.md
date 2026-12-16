# Queries

## SQL for Dataverse {#sql}

Open **SQL Query**, write a T-SQL `SELECT` against Dataverse tables and press **Run** (Ctrl+Enter). The editor completes table and column names from the environment's metadata, which is cached locally (`d365 doctor --rebuild-cache` clears the cache; it is fetched again on demand).

```sql
SELECT TOP 10 c.fullname, a.name AS company
FROM contact c
JOIN account a ON c.parentcustomerid = a.accountid
WHERE c.statecode = 'Active'
ORDER BY c.fullname
```

The tool turns your SQL into a plan. The parts Dataverse can do itself (filters, joins, aggregates, sorting and paging) run on the server as FetchXML. Whatever FetchXML cannot express (`HAVING`, functions, `CASE`, window functions, `UNION`, subqueries, CTEs) is finished locally in SQLite on the rows the server returned.

- **Option-set and state labels** work in filters: `WHERE statuscode = 'Active'`.
- **Explain** (Shift+Ctrl+Enter) shows the FetchXML or OData sent, the local SQL step and which back end ran it, without running the query. On the command line: `d365 query "SELECT ..." --explain`.
- **Long queries** run in the background and can be cancelled from the progress panel.
- `--tds` on the command line sends read-only SQL as-is to the environment's SQL (TDS) endpoint instead.
- `--max-local-rows` (default 1,000,000) limits how many rows are read from the server for local evaluation; `0` removes the limit.

> `INSERT`, `UPDATE` and `DELETE` statements are accepted too, and go through the write engine. From the command line they are a dry run unless you pass `--execute`, and they need writes allowed on the environment.

## The FetchXML builder {#fetchxml-builder}

**FetchXML Builder** is a visual editor for Dataverse's native query language. Pick a table, add columns, filter conditions, sorting and linked tables (joins), and the FetchXML and the equivalent SQL update as you click. The tabs show the **FetchXML**, the **SQL**, an **Edit XML** view for typing, and **Checks** that flag problems before you run.

The menu offers **Copy FetchXML**, **Copy SQL**, **Download .xml** and **New query**. **Run** executes the query and pages through the results.

The cheat sheets for both languages are under [Cheat sheets and shortcuts](/help/reference), and the **Syntax help** button beside the editors opens them in a drawer. The FetchXML sheet lists every condition operator.

## FetchXML and SQL {#fetchxml-sql}

The two languages convert both ways:

- In **SQL Query**, the button that opens the SELECT in the FetchXML builder sends the current statement to the builder.
- In the builder, **Open in Query** sends the SQL view to the SQL editor.
- From the command line, `d365 query --from-fetchxml query.xml` reads a FetchXML file, converts it to SQL and runs it.
- MCP clients have `fetchxml_to_sql` and `sql_to_fetchxml` tools; see [MCP server](/help/mcp).

Not every SQL query has a FetchXML equivalent. Where it does not, Explain shows which part runs locally.

## Aggregates past 50,000 rows {#aggregates}

Dataverse refuses to aggregate more than 50,000 records in one FetchXML request. When a query hits that limit the tool does not give up: it reads the underlying rows page by page and computes the aggregate locally, so `SELECT COUNT(*) FROM account` over a large table still answers. This is slower than a server-side aggregate and is bounded by `--max-local-rows`.

## Exporting results {#export}

- In the SQL editor, the **Download** menu saves the result as **CSV** or **Excel** (`.xlsx`).
- On the command line, `d365 query "SELECT ..." --out result.csv` writes `.csv`, `.xlsx` or `.parquet` (Parquet needs the `parquet` extra).
- `d365 export account --out accounts.csv --select accountid,name --labels` reads one table to CSV. `--filter` takes an OData `$filter`, `--top` limits rows and `--labels` adds `<column>@label` columns with the formatted values.
- For repeatable exports, make the query a job source and write it with a CSV, Excel or Parquet destination; see [Jobs](/help/jobs#destinations).

## Exploring tables {#explorer}

**Explorer** lists tables with their columns, types, option sets, keys (including alternate keys) and relationships. `d365 meta contact` prints the same on the command line and `d365 meta --list` lists every table. Keys matter for loads: an [alternate key](/help/jobs#alternate-keys) is one way a job finds existing records.
