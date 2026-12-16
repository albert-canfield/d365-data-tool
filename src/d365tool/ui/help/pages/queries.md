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

The tool turns your SQL into a plan. The parts Dataverse can do itself (filters, joins, aggregates, sorting and paging) run on the server as FetchXML. Whatever FetchXML cannot express (`HAVING`, functions, `CASE`, window functions, `UNION`, CTEs and most other subqueries) is finished locally in SQLite on the rows the server returned.

- **EXISTS and IN subqueries** run on the server when they correlate on one column: `EXISTS (SELECT 1 FROM incident i WHERE i.customerid = a.accountid AND ...)` and `a.accountid IN (SELECT i.customerid FROM incident i WHERE ...)` become a FetchXML `any` link, `NOT EXISTS` a `not any` link, nested to any depth and inside `OR`. `NOT IN (subquery)` runs on the server only when neither side can be NULL (a primary key, or `IS NOT NULL` in the subquery); otherwise it runs locally, because SQL and FetchXML treat NULL differently there.
- **Joins inside those subqueries** run on the server too when each join follows a relationship (a lookup or its child rows): in `EXISTS (SELECT 1 FROM contoso_subscriptionline l JOIN product p ON l.contoso_product = p.productid WHERE l.contoso_subscription = s.contoso_subscriptionid AND p.name LIKE '%surcharge%')` the joined table becomes an `any` link nested inside the subquery's link, carrying its own conditions: the same FetchXML as writing the product test as a nested `EXISTS`. Chains and several joins work, also under `NOT EXISTS` and `IN`, and `LEFT JOIN product p ON ... WHERE p.productid IS NULL` inside a subquery becomes a nested `not any` link. A join on columns with no relationship, any other `LEFT JOIN`, and a condition that uses two of the subquery's tables at once (`l.statecode = 1 OR p.statecode = 1`) run locally; Explain says which part and why.
- **Rows without a related row**: `LEFT JOIN account a ON ... WHERE a.accountid IS NULL` becomes an outer link with an `entityname` null condition.
- **Grouping by date parts**: `GROUP BY YEAR(createdon), MONTH(createdon)` (and `DAY`) runs on the server as FetchXML date grouping in UTC.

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

The tree on the left mirrors the XML: the table, its columns, its filter (with nested **and** / **or** groups to any depth) and its sort, then each related table with the same parts. Arrow keys move through the tree, Enter edits, Delete removes, and **Alt+↑ / Alt+↓** (or the ↑ ↓ buttons) reorder conditions, groups and related tables. Edits in **Edit XML** update the tree as soon as the XML is valid, and anything the builder doesn't model is kept as written.

- **Related tables**: **Add related table** lists the table's relationships (lookups N:1, child rows 1:N, and N:N through the intersect table) and fills in `from` and `to`; change either column to join on anything else. The **link type** is `inner`, `outer` (keep rows without a match), `exists` / `in` (like inner, each row once, no columns) or `matchfirstrowusingcrossapply` (each row once, with the first match's columns). Give a related table an **alias** to use its columns in conditions and sorts on the main table.
- **Filters on related rows**: **+ Related rows** in a filter adds a link-entity inside the filter. Its link type is `any` (rows with at least one related row matching its conditions), `not any` (rows with none), `not all` (the same as `any`) or `all` (rows that have related rows, none of which match its conditions; invert the conditions to ask "every related row ..."). These return no columns, so the builder hides their columns and sort. They can be nested and can sit inside an **or** group.
- **Conditions**: the operator list follows the column's type, and the value editor follows the operator: none for `null`, `today` or `eq-userid`; a number for `last-x-days`; two values for `between`; one per line (or ticked choices) for `in`; a record picker for lookups and the hierarchy operators (`under`, `eq-or-above`, ...). **column** compares with another column of the same row (`valueof`). On the main table's filter you can also pick `alias.column` of a related table (`entityname`).
- **Aggregates**: tick **Aggregate**, then choose group by, count, count values (with distinct), sum, average, min or max per column; date columns can group by day, week, month, quarter, year or fiscal period (tick **UTC** to group in UTC rather than the user's time zone).
- **More options** on the query: sort choices by value (`useraworderby`), late materialize, query hints (`options`), the data source for retained or deleted rows, and an aggregate row limit.
- **Checks** run against the environment's metadata as you edit: unknown tables or columns, operators that don't suit the column, values of the wrong type, a missing alias for `entityname`, link types that can't go inside a filter. A problem is marked on its node in the tree and listed at the top of that node's panel; **Show** in the Checks tab jumps to it.

The menu offers **Copy FetchXML**, **Copy SQL**, **Download .xml** and **New query**. **Run** executes the query and pages through the results, and **Convert to SQL** opens the SQL equivalent in **SQL Query**.

### Worked example: subscriptions with a surcharge line {#fetchxml-example}

Active subscriptions that have an active line for a surcharge product priced at 0.12, and no active line that breaks that rule (priced differently, with no price, or for another product):

```xml
<fetch>
  <entity name="contoso_subscription">
    <all-attributes />
    <filter type="and"><condition attribute="statecode" operator="eq" value="0" /></filter>
    <link-entity name="contoso_subscriptionline" from="contoso_subscription" to="contoso_subscriptionid" link-type="any">
      <filter type="and">
        <condition attribute="statecode" operator="eq" value="0" />
        <condition attribute="contoso_unitprice" operator="eq" value="0.12" />
        <link-entity name="product" from="productid" to="contoso_product" link-type="any">
          <filter><condition attribute="name" operator="like" value="%surcharge%" /></filter>
        </link-entity>
      </filter>
    </link-entity>
    <link-entity name="contoso_subscriptionline" from="contoso_subscription" to="contoso_subscriptionid" link-type="not any">
      <filter type="and">
        <condition attribute="statecode" operator="eq" value="0" />
        <filter type="or">
          <condition attribute="contoso_unitprice" operator="ne" value="0.12" />
          <condition attribute="contoso_unitprice" operator="null" />
          <link-entity name="product" from="productid" to="contoso_product" link-type="not any">
            <filter><condition attribute="name" operator="like" value="%surcharge%" /></filter>
          </link-entity>
        </filter>
      </filter>
    </link-entity>
  </entity>
</fetch>
```

To build it: choose **contoso_subscription**, tick **All columns**, and add the `statecode` condition to its filter. In the filter, **+ Related rows** → the subscription lines relationship adds the first `any` link; add its two conditions, then **+ Related rows** inside it → the product relationship, with the `name like %surcharge%` condition. Add a second subscription-lines link and set its link type to **not any**; inside its filter add an **or** group holding the two price conditions and a `not any` product link. (The top-level links may also sit directly under the table, as here, or inside its filter: both mean "and".)

**Convert to SQL** shows the same query as SQL, which runs on the server unchanged:

```sql
SELECT s.* FROM contoso_subscription s
WHERE s.statecode = 0
  AND EXISTS (SELECT 1 FROM contoso_subscriptionline l
              WHERE l.contoso_subscription = s.contoso_subscriptionid
                AND l.statecode = 0 AND l.contoso_unitprice = 0.12
                AND EXISTS (SELECT 1 FROM product p
                            WHERE p.productid = l.contoso_product AND p.name LIKE '%surcharge%'))
  AND NOT EXISTS (SELECT 1 FROM contoso_subscriptionline l
                  WHERE l.contoso_subscription = s.contoso_subscriptionid AND l.statecode = 0
                    AND (l.contoso_unitprice <> 0.12 OR l.contoso_unitprice IS NULL
                         OR NOT EXISTS (SELECT 1 FROM product p
                                        WHERE p.productid = l.contoso_product
                                          AND p.name LIKE '%surcharge%')))
```

The cheat sheets for both languages are under [Cheat sheets and shortcuts](/help/reference), and the **Syntax help** button beside the editors opens them in a drawer. The FetchXML sheet lists every condition operator.

## FetchXML and SQL {#fetchxml-sql}

The two languages convert both ways:

- In **SQL Query**, the button that opens the SELECT in the FetchXML builder sends the current statement to the builder.
- In the builder, **Convert to SQL** sends the SQL view to the SQL editor.
- Every FetchXML link type converts: `inner` → `JOIN`, `outer` → `LEFT JOIN`, `any` / `not all` / `exists` → `EXISTS (...)`, `not any` → `NOT EXISTS (...)`, `in` → `IN (SELECT ...)`, `all` → `EXISTS (related rows) AND NOT EXISTS (related rows matching the filter)`, and `matchfirstrowusingcrossapply` → `CROSS APPLY (SELECT TOP 1 ...)` (shown for reference; run that one as FetchXML). Date grouping becomes `YEAR()`, `MONTH()`, `DAY()` or `DATEPART()`, with a note when the FetchXML groups in the user's time zone. Operators with no SQL form (`last-x-days`, `eq-userid`, `under`, fiscal periods and the like) are reported instead.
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
