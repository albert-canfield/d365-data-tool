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
- **Name columns**: add `name` to a choice or lookup column to get its label or the related record's name, as on the SQL endpoint: `SELECT fullname, statecodename, owneridname FROM contact WHERE statecodename = 'Active'`. They work in `SELECT`, `WHERE`, `ORDER BY` and `GROUP BY`.
- **Sorting**: choice columns sort by their value and lookups by the related record's name; sort on the name column (`ORDER BY industrycodename`) to sort by label.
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

## Sorting on joined tables past 50,000 rows {#linked-sort}

When a query sorts on a joined table (`ORDER BY u.fullname` with `JOIN systemuser u`), Dataverse pages by page number and stops at 50,000 records without saying so. The tool rewrites such queries to read every row in record-id order and sorts them locally, so the result is complete; `DISTINCT` and `TOP` are applied after the local sort. Reading everything takes longer than a server-side sort, and a warning says so when `TOP` is larger than 50,000.

## Checking results against the SQL endpoint {#compare-tds}

`d365 query --compare-tds -p <profile>` runs a built-in set of read-only queries both through FetchXML and through the environment's SQL (TDS) endpoint and reports row counts and row-by-row differences; `d365 query "SELECT ..." --compare-tds` compares one query. It never writes, needs the `tds` extra and Microsoft's ODBC Driver 18, and exits with an error when anything differs.

## Exporting results {#export}

- In the SQL editor, the **Download** menu saves the result as **CSV** or **Excel** (`.xlsx`).
- On the command line, `d365 query "SELECT ..." --out result.csv` writes `.csv`, `.xlsx` or `.parquet` (Parquet needs the `parquet` extra).
- `d365 export account --out accounts.csv --select accountid,name --labels` reads one table to CSV. `--filter` takes an OData `$filter`, `--top` limits rows and `--labels` adds `<column>@label` columns with the formatted values.
- For repeatable exports, make the query a job source and write it with a CSV, Excel or Parquet destination; see [Jobs](/help/jobs#destinations).

## Exploring tables {#explorer}

**Explorer** lists tables with their columns, types, option sets, keys (including alternate keys) and relationships. `d365 meta contact` prints the same on the command line and `d365 meta --list` lists every table. Keys matter for loads: an [alternate key](/help/jobs#alternate-keys) is one way a job finds existing records.
