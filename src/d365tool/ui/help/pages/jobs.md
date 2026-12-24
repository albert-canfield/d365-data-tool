# Jobs

A **job** is a YAML file that reads data from **sources**, reshapes it in **steps**, and writes the result to **destinations**. Open **Jobs** to design one as a diagram, edit its YAML, validate it and run it. Everything in the designer is stored as plain YAML you can review and keep in version control.

```yaml
job: contoso-load
profile: dev

sources:
  raw:
    type: csv
    path: ./input/contacts.csv

steps:
  - name: clean
    sql: |
      SELECT trim(first) AS firstname, trim(last) AS lastname, lower(email) AS emailaddress1
      FROM raw

destinations:
  - entity: contact
    from: clean
    action: upsert
    match: {fields: [emailaddress1]}
    errors: {mode: redirect}
```

The top-level keys are `job` (the name), `description`, `review_notes` (business rules and edge cases for reviewers, see [Read me](/help/running-safely#read-me)), `profile` (the default environment), `enabled`, `after` (jobs that must finish first), `vars`, `sources`, `steps`, `destinations`, `post` (file actions after the run), `checks` and `todo`.

Every source, step and named destination makes a **table** in the run's local SQLite database. Later steps and destinations read a table by name. `vars` are values steps read as `:name` in SQL and `@name` in expressions; override one for a run with `--var name=value`.

## Sources {#sources}

A source reads data into a table. The `type` says which kind; the full list with what each needs is on [Connectors](/help/connectors#sources). In outline:

- **Dataverse**: `dataverse` (a `sql:` or `fetchxml:` query, optionally with a `key_filter`), `dataverse_changes` (only what changed since the last run), `dataverse_audit`, `dataverse_metadata` and `dataverse_files`.
- **Files**: `csv`, `xlsx`, `parquet`, `json` and `xml`. A `files:` glob reads many files into one table and adds a `_file` column naming each row's file.
- **Databases and APIs**: `sqlserver`, `postgres`, `mysql`, `oracle`, `http`, and the Finance and Operations and Business Central sources `fo` and `bc`.

```yaml
sources:
  accounts:
    type: dataverse
    sql: SELECT accountid, name, accountnumber FROM account WHERE statecode = 'Active'
  changes:
    type: dataverse_changes
    entity: contact
    columns: [firstname, lastname]
```

A `dataverse_changes` source stores a delta token after each successful run, so the next run reads only what changed. `d365 run --full` ignores the token for one run, and `d365 job reset-tracking` forgets it.

### Column order {#column-order}

A `dataverse` source's table has its columns in the order its `columns:` list gives them. Columns the query returns that the list leaves out (a FetchXML attribute not listed, or every column of `<all-attributes/>`) keep their place after the listed ones. Without `columns:` the order is the query's: for FetchXML, document order, so a `<link-entity>` attribute written before the root's own attributes comes before them.

```yaml
sources:
  frozen_lines:
    type: dataverse
    fetchxml: |
      <fetch>
        <entity name="x_orderline">
          <attribute name="x_orderlineid" />
          <link-entity name="x_freeze" from="x_freezeid" to="x_freezeid" alias="freeze">
            <attribute name="x_reason" />
          </link-entity>
          <attribute name="x_product" />
        </entity>
      </fetch>
    columns: [x_orderlineid, x_product, freeze.x_reason]   # the table's column order
```

The order matters wherever SQL takes columns by position: `SELECT *` into a `UNION`, `INSERT ... SELECT *`, and the like.

### Lookup sources and rows not used {#expect-unused}

After every run the tool counts, per source, how many of the rows it read reached a destination (see [Rows not used](/help/running-safely#rows-not-used)). A source that is only looked up, such as a full product list or a rules file, rarely has all its rows used. Mark it so it isn't flagged:

```yaml
sources:
  products:
    type: dataverse
    sql: SELECT productid, productnumber FROM product
    expect_unused: true   # a lookup: most products aren't in this load
  rules:
    type: csv
    path: ./rules.csv
    expect_unused: true   # rule tables are lookups
```

As a rule, give `expect_unused: true` to every source a step only joins to for a value (CSV rule tables, code lists, reference data), and leave it off the sources whose rows the job is meant to load.

## Steps {#steps}

A step makes one table from others. Exactly one of three forms:

| Form | Key | Use |
|---|---|---|
| SQL | `sql:` | A SQLite `SELECT` over earlier tables. |
| Transform | `transform:` | A form-shaped operation (derived column, lookup, split, ...) that compiles to SQL. The designer shows it as a form. |
| Script | `script:` | Python, C# or VB.NET code run in a separate process. |

Steps can also carry `checks:` (see [Running safely](/help/running-safely#checks)), a `description` and `todo` notes. `d365 run --explain-steps` prints the SQL every step runs, with transforms compiled.

Expressions in transforms use the job expression language: `[column]` for a column value, `@name` for a variable.

### UNION and `*` {#union-columns}

`UNION`, `UNION ALL`, `INTERSECT` and `EXCEPT` combine the `SELECT`s on each side **by position**, not by name. With `*`, each side takes its table's columns in the table's own order, so two tables whose columns differ (one has a column more, or the same columns in another order) shift every value after the difference into the wrong column, with no error. A later join on a shifted column then silently drops those rows.

```sql
-- Risky: frozen_lines has a column active_lines doesn't, in the middle
SELECT 'active' AS kind, *, NULL AS reason FROM active_lines
UNION ALL
SELECT 'frozen' AS kind, * FROM frozen_lines

-- Safe: the same columns, named, in the same order on each side
SELECT 'active' AS kind, x_orderlineid, x_product, x_quantity, NULL AS reason FROM active_lines
UNION ALL
SELECT 'frozen' AS kind, x_orderlineid, x_product, x_quantity, "freeze.x_reason" FROM frozen_lines
```

`d365 validate`, the editor's Problems and every run check this. A set operation with a `*` (or `t.*`) branch is a warning when the branches' columns don't line up by name, position by position, or when a table's columns aren't known: "UNION combines columns by position: list the columns in each SELECT (tables active_lines and frozen_lines have different columns)". A run checks again against the tables it actually staged, before the step runs, and the warning in `run.log` and the report lists both sides' columns. Plain `SELECT *` without a set operation is never flagged. The `union_all` transform matches columns by name and isn't affected.

### Rounding and prices {#rounding}

Floating-point numbers can't hold most decimals exactly: `1.10 * 1.1` is `1.2100000000000002`, so rounding it up to the cent gives 1.22, and SQLite's `ROUND(2.675, 2)` is 2.67. These functions read every number as a decimal instead (text exactly as written, a number from its shortest form with noise past 15 significant digits dropped), so 1.10 + 10% rounded up is 1.21 and 1.175 rounded half up is 1.18. They work the same in SQL steps (`ROUND_HALF_UP(price, 0.05)`) and in expressions (`ROUND_HALF_UP([price], 0.05)`).

| Function | What it does |
|---|---|
| `ROUND_HALF_UP(x, step)` | Nearest multiple of `step` (default 0.01); halves away from zero: 1.175 → 1.18, -1.175 → -1.18. |
| `ROUND_HALF_EVEN(x, step)` | Halves to the even multiple (banker's rounding): 1.165 → 1.16, 1.175 → 1.18. |
| `ROUND_HALF_DOWN(x, step)` | Halves toward zero: 1.175 → 1.17. |
| `ROUND_UP(x, step)` | Toward +infinity (a ceiling): 1.171 → 1.18, -1.179 → -1.17. |
| `ROUND_DOWN(x, step)` | Toward -infinity (a floor): 1.179 → 1.17, -1.171 → -1.18. |
| `ROUND_TOWARD_ZERO(x, step)` | Drops the rest: 1.179 → 1.17, -1.179 → -1.17. |
| `ROUND_AWAY_FROM_ZERO(x, step)` | 1.171 → 1.18, -1.171 → -1.18. |
| `ROUND_TO_STEP(x, step, mode)` | Any of the above by name: `'half_up'`, `'half_even'`, `'half_down'`, `'up'`, `'down'`, `'toward_zero'`, `'away_from_zero'` or `'none'`. |
| `ROUND_TO_ENDING(x, ending, mode, period)` | Price endings: with ending 0.09, 2.31 → 2.39 (`'up'`), 2.29 (`'down'`) or the nearest (`'nearest'`, the default; halfway goes up). With 0.99, 2.31 → 2.99 or 1.99. The prices are `period` apart, by default one place above the ending's first digit (0.09: 0.10, 0.99: 1, 9: 10). |
| `CLAMP(x, low, high)` | `x` kept between `low` and `high`; an empty bound is no bound. |
| `PCT_CHANGE(old, new)` | `(new - old) / old * 100`; empty when `old` is 0. |
| `ADD_PCT(x, pct, mode, step)` | `x * (1 + pct / 100)` rounded (mode default `'half_up'`, step 0.01): `ADD_PCT(2.00, 5, 'up')` is 2.1. |
| `ADD_AMOUNT(x, amount, mode, step)` | `x + amount` in decimal, rounded the same way. |

`step` is any positive number: 0.01, 0.05, 0.10, 1, 5, 0.005. A step of a whole number gives whole numbers. An empty (NULL) argument gives an empty result, and so does a value that isn't a number; a step that isn't a positive number or an unknown mode fails the step with a message naming the function ("ROUND_UP: step must be a positive number such as 0.01, 0.05 or 1; got '0'"). Written as literals in an expression, those are rejected as you type.

```sql
SELECT sku,
       ADD_PCT(price, 5, 'up') AS new_price,             -- 2.00 -> 2.10
       ROUND_TO_ENDING(ADD_PCT(price, 5, 'none'), 0.99, 'down') AS shelf_price,
       ROUND_HALF_EVEN(amount * rate, 0.01) AS vat
FROM lines
```

To apply different increases per product group, SKU or customer group from a rules table, use the [adjust](#t-adjust) transform.

### Transforms {#transforms}

Each transform has `type` and an `input` (a table name; `step.output` reads one output of a multi-output step). These are all the transform types. Examples show only the keys that matter.

| Type | What it does |
|---|---|
| `derived_column` | Add columns, or replace existing ones, with expressions. |
| `conditional_split` | Route rows to named outputs by ordered conditions. |
| `lookup` | Join each row to a reference table on key columns. |
| `sort` | Order rows; optionally drop exact duplicates. |
| `aggregate` | Group rows and compute counts, sums, averages, minimums and maximums. |
| `merge_join` | Join two tables on key columns. |
| `union_all` | Stack the rows of several tables. |
| `data_conversion` | Convert column types (`cast` is the same). |
| `pivot` | Turn the values of one column into columns. |
| `unpivot` | Turn columns into rows. |
| `row_count` | Pass rows through and store their number in a job variable. |
| `select_columns` | Keep, drop, rename and reorder columns. |
| `distinct` | Remove duplicate rows. |
| `sample` | Keep the first N rows, or a repeatable random sample. |
| `compare` | Diff two tables by key: new, changed, unchanged and missing rows. |
| `fingerprint` | Add a hash of chosen columns, for change detection. |
| `mask` | Mask or anonymise columns. |
| `validate` | Check columns against rules, splitting valid from invalid rows. |
| `dedupe` | Keep one row per key, the first or last by an order. |
| `row_number` | Row numbers, ranks, running totals, previous and next values. |
| `split_rows` | Split a delimited value into one row per part. |
| `join_rows` | Join the values of a column per group into one text. |
| `json_extract` | Read fields of a JSON column into columns. |
| `json_build` | Build a JSON object or array column from columns. |
| `xml_extract` | Read values from an XML column with simple XPath. |
| `audit_columns` | Add run id, start time, job, step, profile, user, host or source file to every row. |
| `fuzzy_lookup` | Match each row to the most similar reference rows on text columns. |
| `fuzzy_group` | Cluster near-duplicate rows of one table. |
| `scd` | Compare rows with a dimension table: new, overwrite (type 1), new version (type 2), fixed-column violations, unchanged. |
| `profile` | Pass rows through and record column statistics, candidate keys and dependencies. |
| `net_changes` | Inserted, updated and deleted rows since the last successful run, from a stored snapshot. |
| `adjust` | Adjust a number by rules from a rules table (add, percent, set), with rounding, price endings and caps per rule. |

#### derived_column {#t-derived-column}

Add or replace columns with expressions. A name the input already has is replaced in place; a new name is added at the end.

```yaml
- name: shaped
  transform:
    type: derived_column
    input: raw
    columns: {fullname: "[first] + ' ' + [last]", country: "'NL'"}
```

#### conditional_split {#t-conditional-split}

A row goes to the first output whose condition is true, else to `default_output`. The step's own table holds every row with an `_output` column; each output is the table `<step>__<name>`.

```yaml
- name: by_size
  transform:
    type: conditional_split
    input: orders
    outputs:
      - {name: big, condition: "[total] > 1000"}
    default_output: small
```

#### lookup {#t-lookup}

Join to a reference table. `keys` maps input column to reference column; `columns` maps output column to reference column (empty: all). `match` is `first`, `all` or `error`; `no_match` is `null`, `redirect` (rows go to `<step>__unmatched`) or `error`. Matched rows are also in `<step>__matched`.

```yaml
- name: with_owner
  transform:
    type: lookup
    input: raw
    reference: users
    keys: {owner_email: internalemailaddress}
    columns: {ownerid: systemuserid}
    no_match: redirect
```

#### sort {#t-sort}

Order rows by `by`, with `desc` after a column for descending.

```yaml
- name: ordered
  transform: {type: sort, input: raw, by: [country, amount desc]}
```

#### aggregate {#t-aggregate}

Functions: `count` (non-empty values), `count_all` (rows), `count_distinct`, `sum`, `avg`, `min` and `max`.

```yaml
- name: totals
  transform:
    type: aggregate
    input: orders
    group_by: [customer]
    aggregations:
      - {name: orders, function: count_all}
      - {name: spend, function: sum, column: total}
```

#### merge_join {#t-merge-join}

`join` is `inner`, `left` or `full`. `keys` maps left column to right column. No sorting is needed.

```yaml
- name: joined
  transform:
    type: merge_join
    left: accounts
    right: contacts
    join: left
    keys: {accountid: parentcustomerid}
```

#### union_all {#t-union-all}

Stack two or more tables. `mapping` renames per input where column names differ.

```yaml
- name: everyone
  transform:
    type: union_all
    inputs: [customers_nl, customers_be]
    columns: [name, email]
```

#### data_conversion {#t-data-conversion}

Target types: `text`, `integer`, `real`, `decimal`, `boolean`, `date`, `datetime` and `time`. Give `name` to keep the original column; `scale` sets decimal places.

```yaml
- name: typed
  transform:
    type: data_conversion
    input: raw
    conversions: [{column: amount, to: decimal, scale: 2}]
```

#### pivot {#t-pivot}

```yaml
- name: wide
  transform:
    type: pivot
    input: sales
    keys: [customer]
    pivot_column: quarter
    value_column: amount
    values: [Q1, Q2, Q3, Q4]
    aggregate: sum
```

#### unpivot {#t-unpivot}

```yaml
- name: long
  transform:
    type: unpivot
    input: wide
    columns: [Q1, Q2, Q3, Q4]
    name_column: quarter
    value_column: amount
```

#### row_count {#t-row-count}

Passes rows through unchanged and stores their number in a job variable that later steps can read.

```yaml
- name: counted
  transform: {type: row_count, input: raw, variable: loaded}
```

#### select_columns {#t-select-columns}

```yaml
- name: slim
  transform: {type: select_columns, input: raw, columns: [id, name], rename: {name: fullname}}
```

#### distinct {#t-distinct}

Remove duplicate rows, comparing all columns or just the listed ones.

```yaml
- name: unique_rows
  transform: {type: distinct, input: raw, columns: [email]}
```

#### sample {#t-sample}

Keep `rows` or a `percent`. With `random: true` the same `seed` always picks the same rows.

```yaml
- name: test_set
  transform: {type: sample, input: raw, rows: 100, random: true, seed: 7}
```

#### compare {#t-compare}

Compares `input` with `compare_to` by `keys`. Outputs: the new, changed, unchanged and missing rows as `<step>__<name>` tables, plus the step's own table.

```yaml
- name: diff
  transform: {type: compare, input: incoming, compare_to: existing, keys: [accountnumber]}
```

#### fingerprint {#t-fingerprint}

Adds a hash column (`sha256` or `md5`) of the chosen columns, for detecting change.

```yaml
- name: hashed
  transform: {type: fingerprint, input: raw, columns: [name, email], name: row_hash}
```

#### mask {#t-mask}

Replaces values with repeatable fake ones, for copying production data to a test environment. Strategies: `fake_name`, `fake_email`, `fake_phone`, `hash`, `redact`, `partial`, `shift_date`, `random_number_in_range` and `null`. The `seed` is a reference to a secret (`keychain:<service>/<name>`, `env:NAME` or `@var`), never the secret itself.

```yaml
- name: masked
  transform:
    type: mask
    input: contacts
    columns: [{column: emailaddress1, strategy: fake_email}]
    seed: env:D365TOOL_MASK_SEED
```

#### validate {#t-validate}

Rules: `required`, `email`, `phone`, `uk_postcode`, `vat`, `regex`, `range`, `length` and `in_list`. Outputs `<step>__valid` and `<step>__invalid`, the latter with an errors column.

```yaml
- name: checked
  transform:
    type: validate
    input: raw
    rules:
      - {column: email, rule: email}
      - {column: country, rule: in_list, values: [NL, BE]}
```

#### dedupe {#t-dedupe}

Keeps one row per key, the first or last in the order given; the others go to `<step>__duplicates`.

```yaml
- name: latest
  transform: {type: dedupe, input: raw, keys: [email], order_by: [modifiedon desc], keep: first}
```

#### row_number {#t-row-number}

Window columns: `row_number`, `rank`, `dense_rank`, `running_sum`, `running_count`, `running_avg`, `lag` and `lead`.

```yaml
- name: ranked
  transform:
    type: row_number
    input: orders
    partition_by: [customer]
    order_by: [total desc]
    columns: [{name: position, function: rank}]
```

#### split_rows {#t-split-rows}

`'a;b;c'` becomes three rows, with the part's position in `_position`.

```yaml
- name: tags
  transform: {type: split_rows, input: raw, column: tags, separator: ";", name: tag}
```

#### join_rows {#t-join-rows}

The opposite: join the values of a column per group into one text.

```yaml
- name: tag_list
  transform: {type: join_rows, input: tags, group_by: [id], column: tag, name: tags, separator: ", "}
```

#### json_extract {#t-json-extract}

Paths look like `$.address.city` or `$.items[0].sku`.

```yaml
- name: parsed
  transform:
    type: json_extract
    input: raw
    column: payload
    fields: {city: "$.address.city"}
```

#### json_build {#t-json-build}

`shape` is `object` or `array`.

```yaml
- name: packed
  transform:
    type: json_build
    input: raw
    name: payload
    fields: {id: accountid, name: name}
```

#### xml_extract {#t-xml-extract}

Simple XPath such as `a/b`, `.//b` or `a/@id`.

```yaml
- name: parsed
  transform: {type: xml_extract, input: raw, column: body, fields: {sku: "item/@sku"}}
```

#### audit_columns {#t-audit-columns}

Items: `run_id`, `run_started`, `job`, `step`, `profile`, `user`, `host`, `source_file` and `now`.

```yaml
- name: stamped
  transform:
    type: audit_columns
    input: raw
    columns: {_run: run_id, _loaded_by: user}
```

#### fuzzy_lookup {#t-fuzzy-lookup}

Matches text columns by similarity (`method`: `combined`, `token_set`, `token_sort` or `jaro_winkler`) above a `threshold`. `block` columns must be equal, which keeps large matches fast. Outputs `<step>__matched` and `<step>__unmatched`.

```yaml
- name: matched_accounts
  transform:
    type: fuzzy_lookup
    input: incoming
    reference: accounts
    match: {company: name}
    block: {postcode: address1_postalcode}
    threshold: 0.85
    score_column: _Similarity
    confidence_column: _Confidence
    similarity_prefix: _Similarity_
```

`score_column` holds the similarity (0 to 1). `confidence_column` adds how likely the match is the right one: the similarity times its share of the scores of every candidate above the threshold, so two equally close candidates get half each. `similarity_prefix` adds each compared column's own similarity.

#### fuzzy_group {#t-fuzzy-group}

Clusters near-duplicates in one table, for example duplicate contacts.

```yaml
- name: clusters
  transform: {type: fuzzy_group, input: contacts, columns: [fullname], threshold: 0.9}
```

Each row gets `_group_id`, `_group_size`, `_is_canonical` and `_score`; `row_column` adds the row's own number and `similarity_prefix` the per-column similarity.

#### scd {#t-scd}

Slowly changing dimension. Compares incoming rows with a dimension table on business `keys`, and sets for each column how a change is handled: `fixed` (must not change), `changing` (type 1, overwrite) or `historical` (type 2, expire the current version and insert a new one). Mark the current version with `current_column` or with `start_column` / `end_column` dates. Outputs: `<step>.new`, `.type1`, `.expire`, `.type2`, `.inferred`, `.fixed` and `.unchanged`; the step's own table holds every row with `_scd_action` and `_changes`. Business keys must be unique in the input.

```yaml
- name: customer_changes
  transform:
    type: scd
    input: customers
    dimension: dim_customer
    keys: [number]
    columns: {name: changing, city: historical, segment: fixed}
    current_column: current
    start_column: valid_from
    end_column: valid_to
    effective_date: '@load_date'
    fixed_change: fail        # fail, error (route to .fixed) or ignore
    inferred_member: true
    inferred_column: is_stub
```

#### profile {#t-profile}

Passes rows through unchanged and records, per column: rows, empty %, distinct values, minimum and maximum, lengths, top values, inferred type and value shapes (email, phone, date, GUID, postcode...). It also looks for candidate keys (single columns and pairs) and dependencies between columns. The profile appears in the run report and run page; `file` also writes it as JSON or CSV (not on dry runs). `d365 data-profile` profiles a file or a SQLite table from the command line.

```yaml
- name: check_input
  transform: {type: profile, input: incoming, file: out/incoming-profile.json}
```

#### adjust {#t-adjust}

Adjusts a numeric column by rules kept in a table (a source or step), for example a price list: "Cream +5%, but SKU 104 only +6p, cohort b fixed at 3.49, towels +20% capped at 11.50". Each rule row names values of the `match` columns; an empty cell (or `*`) matches any value. With `specific_first` (the default) a row gets the rule naming the most columns, so a SKU rule overrides its product group's rule; turned off, the first matching rule in the table wins.

Rules columns (names are settings, so the rules table can keep its own headings):

| Setting | Rules column holds | Default |
|---|---|---|
| `kind_column` | `add`, `percent`, `set` or `none`; `pence` / `cents` add in hundredths | `kind` |
| `amount_column` | The amount, percent or new value (negative to lower) | `amount` |
| `unit_column` | The amount's unit (`0.01`: 6 means 0.06); percent rules ignore it | `amount_unit:` (1) |
| `rounding_column` | `half_up`, `half_even`, `half_down`, `up`, `down`, `toward_zero`, `away_from_zero` or `none` | `rounding:` (`half_up`) |
| `step_column` | Round to a multiple of this: `0.01`, `0.05`, `0.10`, `1` | `step:` (0.01) |
| `ending_column` | A price ending such as `0.09` or `0.99` | `ending:` (none) |
| `min_column`, `max_column` | The lowest and highest result allowed | no caps |

An empty cell uses the default on the right. `match` lists names both tables have, or maps rules column to input column (`{item: sku}`). Text matches without regard to case (`ignore_case: false` to change that) and numbers match numeric text (`104` matches `104.0`; `0104` stays a code).

The step adds four columns: the result (`output`, default `<value>_new`), `adjust_rule` (the rule that matched, e.g. `cohort=a, product_group=Cream, sku=104`), `adjust_change` (result minus value) and `adjust_note` (`no rule`, `no change`, `no value`, `not a number`, `raised to min` or `capped at max`; empty otherwise). Rows without a rule keep their value (`keep_unmatched: false` leaves the result empty). Every row stays, in input order.

The arithmetic is decimal (see [Rounding and prices](#rounding)), so 1.10 + 10% rounded up is 1.21, never 1.22. Order of work per row: add the amount or percent (or set the value), round to the step in the rule's mode, or move to the price ending when the rule has one (rounding `up` moves up, `down` moves down, other modes to the nearest), then apply the caps.

The rules are checked before any row is adjusted, and the step fails naming the rule: an unknown kind or rounding (the message lists the allowed values), an amount, step or cap that isn't a number, a minimum above the maximum, two rules with the same match cells, or a rules column that doesn't exist. Two different rules equally specific for one row (`cohort=a` and `product_group=Cream` for a cohort a cream) fail the step too; add a rule naming both, or set `on_tie: first` to use the one listed first.

Worked example: a price list by product group with SKU overrides.

`rules.csv` (a source):

| cohort | product_group | sku | increase_type | increase_value | rounding | step | max |
|---|---|---|---|---|---|---|---|
| | Cream | | percent | 5 | up | | |
| a | Cream | 104 | pence | 6 | | | |
| | Soap | | percent | 2.5 | half_even | 0.05 | |
| b | | | set | 3.49 | none | | |
| | Towel | | percent | 20 | | | 11.50 |

```yaml
- name: priced
  transform:
    type: adjust
    input: lines
    rules: rules
    match: [cohort, product_group, sku]
    value: old_price
    output: new_price
    kind_column: increase_type
    amount_column: increase_value
    rounding_column: rounding
    step_column: step
    max_column: max
    rounding: half_up     # rules with an empty rounding cell
    step: 0.01            # rules with an empty step cell
```

| sku | product_group | cohort | old_price | new_price | adjust_rule | adjust_note |
|---|---|---|---|---|---|---|
| 101 | Cream | a | 2.00 | 2.10 | product_group=Cream | |
| 104 | Cream | a | 2.00 | 2.06 | cohort=a, product_group=Cream, sku=104 | |
| 201 | Soap | a | 3.90 | 4.00 | product_group=Soap | |
| 302 | Brush | b | 3.00 | 3.49 | cohort=b | |
| 401 | Towel | a | 10.00 | 11.50 | product_group=Towel | capped at max |
| 301 | Brush | a | 9.50 | 9.50 | | no rule |

SKU 104 matches both cream rules; its own names three columns, so it wins and adds 6 pence. Soap is 3.90 + 2.5% = 3.9975, rounded half even to 0.05. To check before writing, add a step check such as `adjust_note = 'no rule'` must be 0 rows, or preview the step in the designer.

#### net_changes {#t-net-changes}

Change detection for sources without change tracking. Hashes each row by its `keys`, compares with the snapshot saved by the last successful run of this job, and outputs `<step>.inserted`, `.updated`, `.deleted` (key columns only) and `.unchanged`. The snapshot is saved only when the run succeeds; dry runs and failed runs leave it as it was. `d365 job reset-tracking` forgets it. Turn `detect_deletes` off when the input holds only part of the data.

```yaml
- name: product_changes
  transform: {type: net_changes, input: products, keys: [sku], detect_deletes: true}
```

### Script steps {#scripts}

A `script:` step runs code over table rows in a separate process, with the same permissions as the tool, so run only code you trust. `language` is `python`, `csharp` or `vb`. In Python, `mode: rows` calls `def process(row, ctx)` per row and returns a row, a list of rows or `None`; `mode: table` calls `def process(rows, ctx)` once with every row. C# and VB.NET are SSIS script component code run by a .NET host (.NET 8 or later); see [SSIS import and export](/help/ssis#scripts).

Pause and stop reach a running script within a second or so:

- **Row by row** (Python `mode: rows`, C# and VB.NET with an input table): no more rows are sent, the script finishes the rows it has, its output so far is kept and the position saved. Resuming, or rerunning a stopped run with resume, continues after the rows already done: `setup` / `PreExecute` run again, row numbers carry on, and `create_rows` / `CreateNewOutputRows` are not run again. State a script keeps between rows (counters, dictionaries) starts empty again.
- **Whole table** (Python `mode: table`) and scripts without an input table: the script is ended at once, even in the middle of its work, and **starts over from the first row** when the run continues. The run log and the run view say so.
- A script busy on one row is ended after a few seconds (asked to stop, then killed after 5 s); the rows after its last saved position run again.

```yaml
- name: scored
  script:
    language: python
    inputs: [raw]
    columns: [id, score]
    code: |
      def process(row, ctx):
          return {"id": row["id"], "score": len(row["name"])}
```

## Scripts {#script-files}

A script's code can live in the job (`code:`) or in a file next to it (`file:`). Use a file when several jobs run the same code: they all name it, and a fix in one place reaches all of them.

```yaml
# jobs/contoso-accounts.yaml and jobs/contoso-contacts.yaml both have:
- name: build_rows
  script:
    inputs: [staged]
    columns: [id, name, email]
    file: scripts/build_rows.py
```

`file:` is relative to the job file, so a job in a subfolder writes `../scripts/build_rows.py` for the same file. A project keeps its script files in a `scripts/` folder; `.py`, `.cs` and `.vb` files are recognised.

### Editing a script file {#script-editing}

Select a script step whose code is in a file and the inspector shows the file above the code: its path, **used by N jobs** (open it for the list; each entry links to that job's step), and **Open in Scripts**. Edit the code and **Save**:

- The code is written back to the file, and the job keeps `file:`. Every job that uses the file runs the new code.
- The content it replaces is kept as a version in the [file history](/help/versions#versions), like a job file's.
- If the file changed on disk since you opened the step (another job's editor, the Scripts page or another program saved it), nothing is saved and your edit stays in the editor; **Save** again replaces the file with your version, and the other content stays in the history.
- Python code with errors (see Validate below) is not saved at first: the errors are marked in the editor, and **Save anyway** saves it.
- Clearing the **File** field and saving makes the code inline in this job only (the file and the other jobs are not changed).

A step with inline code has **Move to a file…**: the code goes to a new file (`scripts/<step name>.py` unless you pick another name) and the step gets `file:` instead of `code:`. Point other jobs at that file to share it.

### The Scripts page {#scripts-page}

**Scripts** in the job and flow designer toolbars, and on the Jobs page, lists the files in the project's `scripts/` folder (and other script files the project's jobs use), with the jobs and flows that use each one.

- **Edit** opens the file in a full code editor with Python, C# or VB.NET highlighting. **Save** (**Ctrl+S**; **Cmd+S** on a Mac) has the same conflict check, version history and error check as the step editor.
- **New script** creates a file from a starting template.
- **Rename…** renames a file and, after you confirm, updates every job and flow that names it (each keeps its previous content as a version). The file's history moves with it.

### Validate {#script-validate}

**Validate** checks the code in the editor without running it:

- Python syntax; an error is marked in the gutter at its line and column.
- A top-level `process` with the signature the step's mode calls: `process(row, ctx)` in `rows` mode, `process(rows, ctx)` in `table` mode. Naming the first argument `rows` in rows mode (or `row` in table mode) gets a warning.
- The optional hooks take `ctx` only: `setup(ctx)`, `create_rows(ctx)`, `finish(ctx)`; none of them can be `async`.
- When the step lists `columns:` and the rows the code returns are plain `{...}` literals (also through `yield` or `ctx.emit`), keys that are not columns (their values are dropped) and columns no returned row sets get a warning. Rows built another way are not checked.
- C# and VB.NET are compiled with the .NET host when .NET 8 or later is installed; otherwise the result says the code can't be compiled here.

On the Scripts page, the mode and columns come from the first job that uses the file.

### Test {#script-test}

**Test on sample rows** runs the Python code in the editor (saved or not) in the same separate process a run uses, with a timeout (60 s by default):

- **The step's input from the job's latest run**: the first rows (200 by default, up to 10,000) of the step's input table, read from that run's staging database. A dry run is enough, so do one first. The step's other inputs are in `ctx.tables`, and the job's vars in `ctx.vars`.
- **CSV rows**: paste them or choose a file; the first line holds the column names.

The result shows the rows in and out, up to 200 output rows, the lines the script logged (`ctx.log`, `print`), and an error with the script's own lines: click a line to jump to it in the editor. Nothing is written: no destinations run, and files the script writes with `ctx.write_file` or `ctx.open_file` go to a temporary folder that is removed afterwards (the result lists them). Code that writes files another way, with `open()` or a library, is not redirected.

On the Scripts page, pick which job's step to run the file as (its mode, columns, vars and latest run), or no job to test on CSV rows.

### On the command line {#script-cli}

```sh
d365 script check jobs/contoso-accounts.yaml               # every script step
d365 script check jobs/contoso-accounts.yaml build_rows    # one step
d365 script test jobs/contoso-accounts.yaml build_rows --sample 50
d365 script test jobs/contoso-accounts.yaml build_rows --input rows.csv
```

`script test` reads the latest run under `./logs` (or `--logs`); `script check` exits with 1 when a step has errors.

## Mapping columns to a destination {#mapping}

A Dataverse destination's `columns:` maps **attribute to source column**. Each entry is either a column name, or one of these (exactly one per attribute):

| Key | Meaning |
|---|---|
| `column` | A column of the `from` table. |
| `value` | A constant. |
| `expression` | A job expression such as `[first] + ' ' + [last]`. |
| `lookup` | Find a record by text: `entity`, `by` attributes, `value` column(s), plus `on_missing` and `on_multiple`. Writes its id. |
| `optionset` | Turn a choice label into its value: `from_label`, and `on_unknown` (`error`, `null`, `skip_row` or `create`). |

Other mapping settings are `target` / `target_from` for polymorphic lookups (customer, owner, regarding), `content` and `file_name_from` for file, image and note-attachment columns, `party_mode` for activity parties, and `changed_from` for change flags (below).

```yaml
destinations:
  - entity: contact
    from: clean
    action: create
    columns:
      firstname: firstname
      lastname: lastname
      parentcustomerid:
        lookup: {entity: account, by: name, value: company}
        target: account
      preferredcontactmethodcode:
        optionset: {from_label: contact_method}
      description: {value: Imported from the legacy system}
```

If `columns:` is empty, columns map by name.

### Change flags {#change-flags}

When a source sends a whole row but only some of its fields changed, give a field `changed_from:`, an input column holding true or false. Where the flag is false the field is left out of that row's write, so it keeps its current value in Dataverse; an empty flag sends the field. A row whose fields are all left out is skipped as `NO_CHANGES`. Match columns can't have a flag. The mapping editor sets it in the **Send when** column, and the plan reports how many values were left out.

```yaml
columns:
  accountnumber: account_no
  name: {column: name, changed_from: name_changed}
  telephone1: {column: phone, changed_from: phone_changed}
```

## Destinations {#destinations}

A destination writes a table out. `from:` names the table, `when:` is an optional condition that filters rows (for example a conditional-split output feeding it), and `name:` gives the destination's result its own table. Destination types:

- `dataverse` (the default): create, update, upsert, delete and the other actions below.
- `csv`, `xlsx`, `parquet` and `xml` files, with `mode: overwrite` or `append`.
- `sqlserver`, `postgres`, `mysql` and `oracle` tables, with `mode: insert`, `upsert` (needs `keys`) or `truncate_insert`.
- `http` (POST, PUT or PATCH rows as JSON; `url: dataverse-env:<schema name>` sends to the URL held in that environment variable, read only when sending; `{column}` in the URL takes each row's value; `body: form` sends form fields instead of JSON; a named destination's output table has each row's `_result`, `_status`, `_error` and `_response`, the first 4,000 characters of the service's reply), `email` and the Finance and Operations and Business Central entities `fo` and `bc` (`create`, `update`, `upsert`, `delete` or `invoke`).

After the run, `post:` can `rename`, `move`, `copy` or `delete` files, for example archiving the input.

```yaml
destinations:
  - {type: csv, from: report, path: out/report.csv}
  - type: sqlserver
    from: report
    connection: "Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso.example.invalid;Database=sales"
    auth: entra
    table: dbo.Report
    mode: upsert
    keys: [id]
post:
  - {action: move, from: ./input/contacts.csv, to: ./input/done/}
```

### Dataverse actions {#actions}

`action:` says what to do with each row:

| Action | Does |
|---|---|
| `create` | Create a record per row. |
| `update` | Update the record the row matches. |
| `upsert` | Update the match, or create it when none exists. |
| `delete` | Delete the matched record. |

The tool also supports `merge`, `assign`, `setstate`, `qualify_lead`, `convert`, `execute` (actions and workflows), `bulk_delete`, `calculate_rollup`, `associate` and `disassociate` (N:N), `grant_access`, `revoke_access`, `modify_access`, `send_email` and `revise_quote`. Their settings go under `params:`.

### Matching records {#match}

`update`, `upsert` and `delete` need to find existing records. `match:` takes **one** of:

| Key | Finds the record by |
|---|---|
| `primary_key` | The input column holding the record's GUID. |
| `alternate_key` | An alternate key defined on the table (see below). |
| `fields` | A lookup on ordinary columns, for example email address. |
| `duplicate_rule` | The conditions of a named duplicate detection rule. |

Three settings control the awkward cases: `on_multiple` (several records match: `error`, `update_all`, `update_one` or `ignore`), `on_duplicate_input` (several input rows address one record: `error`, `first` or `last`) and `on_none` (nothing matches: `error`, `skip` or `create`).

### Alternate keys {#alternate-keys}

An alternate key is a column or combination of columns, defined on the table in Dataverse, that uniquely identifies a record, for example an account number. It lets a job update or upsert without knowing GUIDs. List the key's columns (as the input's column names) under `alternate_key`; when the table has more than one key, `key_name` picks which. Explorer and `d365 meta <table>` show a table's keys.

```yaml
destinations:
  - entity: account
    from: clean
    action: upsert
    match:
      alternate_key: [accountnumber]
      key_name: contoso_accountnumber
    columns: {accountnumber: accountnumber, name: company}
```

### Destination options {#options}

Under `options:` for a Dataverse destination:

| Option | Does |
|---|---|
| `batch_size` | Records per request (up to 1000; default 100). |
| `concurrency` | `auto` (adapts to throttling) or a fixed number up to 52. |
| `ignore_unchanged` | Skip updates that change nothing. |
| `ignore_nulls` | Leave attributes unchanged where the input is empty. |
| `empty_as_null` | Write empty text as an empty value. |
| `duplicate_detection` | Let duplicate detection rules reject rows. |
| `impersonate` | Write as another user (`systemuser` id, or `email:`, `domainname:` or `fullname:` and a value). Wins over the environment's [Run as](/help/getting-started#run-as) for this destination. |
| `input_time_zone` | Zone of date/times that have no offset (an IANA name, `+01:00`, `utc` or `user`). |
| `max_records` | Stop after this many records. |
| `deterministic_ids` | On by default: new records get ids derived from the run and row, so a retried create cannot duplicate. |
| `strip_invalid_chars` | Remove characters Dataverse can't store from text values: control characters other than tab, CR and LF, and unpaired surrogates. Off by default; the run reports how many values were cleaned. |
| `truncate_text` | Cut text longer than the column's maximum length (from metadata) instead of failing the row. Off by default; the run reports how many values were cut. Match columns are never cut. |
| `precision` | What to do with a number that has more decimals than its column keeps in the environment (Dynamics accepts it and rounds it without saying so): `stop` (default) stops the destination before anything is written, `warn` writes the values as they are and reports them, `round` rounds them half up to the column's decimals before writing. See [Number precision](/help/running-safely#precision). |
| `verify_writes` | On by default: after a real run writes, the written columns of every record written are read back and compared with what was sent ("verified N, differ M"). `false` skips the reads. See [Read back after writing](/help/running-safely#read-back). |

### Guards {#guards}

`guards` on a Dataverse, `fo`, `bc`, file or database destination are numeric safety rules checked after its rows are planned and before anything is written: bounds on a field's new value, caps on its change from the current value, rounding, expressions over a row's fields, and totals over all the planned rows. A failing row can stop the run, be held back for review, be skipped, be clamped to the bound, or be written with a warning. See [Guards: numeric safety rules](/help/running-safely#guards).

```yaml
destinations:
  - entity: product
    from: new_prices
    action: update
    match: {primary_key: productid}
    columns: {productid: productid, price: price}
    guards:
      - {field: price, min: 0.05, max_change_pct: 10, no_decrease: true, on_fail: review}
```

### Review columns {#review-columns}

A record id alone says little in a review. `review_columns` (on a Dataverse, `fo` or `bc` destination) names input columns to show for context in the change file and the [review workbook](/help/running-safely#review), right after the key and before the `(was)` / `(will be)` pairs. They are not written. The run page's workbook preview shows them too.

```yaml
destinations:
  - entity: x_orderline
    from: to_write
    action: update
    match: {primary_key: x_orderlineid}
    review_columns: [product, customer_id, cohort]
    columns:
      x_orderlineid: x_orderlineid
      x_quantity: quantity
```

A review column with the same name as a written column is headed `<name> (input)`. One the input doesn't have is a warning (`d365 validate` and the run). Default: none.

### Bypass options {#bypass}

To load quickly without triggering business logic, a destination can skip some of it while it writes:

- `bypass: [custom_sync]`: skip synchronous custom plug-in logic. `custom_async` skips asynchronous custom logic, and `power_automate` suppresses Power Automate flow triggers.
- `disable_plugins`, `disable_workflows` and `disable_auditing`: switch the feature off on the destination's table while it writes, and back on afterwards, whether the writes succeed, fail or are stopped.

What each switch covers:

| Option | Switches off |
|---|---|
| `disable_plugins` | The table's enabled custom plug-in steps for the messages the action sends (create: Create and CreateMultiple; update: Update and UpdateMultiple; upsert: both and Upsert; delete: Delete; other actions: every message). System steps are left alone, and so are the steps of real-time workflows (Dataverse manages those with their workflow; use `disable_workflows`). A step that no longer exists when the run switches it back on is noted and closed. |
| `disable_workflows` | The table's activated classic workflows (processes) with a trigger the action fires. |
| `disable_auditing` | The table's auditing setting (organization auditing stays on). |

Switching off changes the environment for every user while the destination writes, and needs `allow_writes: true` on the profile. A dry run only lists what would be switched off. Each item is recorded before it is switched off, so if the run crashes the next job run on that profile switches it back on; `d365 runs restore-logic` does the same by hand (`--dry-run` lists what is left off). If something can't be switched off, the destination stops before writing.

```yaml
options:
  batch_size: 200
  bypass: [custom_sync, power_automate]
  ignore_unchanged: true
  disable_workflows: true
  strip_invalid_chars: true
```

> Bypassing changes what a load triggers in the environment, and Dataverse may require a privilege for it. Try it on a non-production environment first.

### Rejected rows {#errors}

`errors:` decides what a failed row does: `mode: fail` stops the destination, `redirect` keeps the failed rows (in the run's `rejected.csv`, and in a `<name>_errors` table when the destination has a `name`) and carries on, and `ignore` counts them and carries on. `max_errors` stops the destination once more than that many rows failed. See [Running safely](/help/running-safely).
