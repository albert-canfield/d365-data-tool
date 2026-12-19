# Running safely

Loads can touch a lot of records. These are the tools for knowing what a run will do before it does it, stopping bad data from getting through, proving the result afterwards, and recovering when a run is interrupted.

## Four steps: validate, dry run, run, revert {#steps}

Every job and flow page has **Validate**, **Dry run** and **Run** in its toolbar, one after the other. Each shows a check when its last result succeeded and a cross when it failed; its tooltip says what it does and what happened last. The arrow next to them opens all four steps in detail, **Revert** included: each with a one-line explanation, a state badge (*not run*, *OK*, *warnings*, *failed*, *running*, *out of date*), its last result and notes such as a read-only environment. Nothing tells you which step to take: validate and dry run as often as you like. A run's page shows the same steps for its job or flow, with the step it belongs to marked *this run*.

1. **Validate** checks the job against the environment's metadata (a flow: its tasks and job files); it never writes. **Check environments** compares the environments every job and flow of the folder names (see [Check environments](#check-environments)).
2. **Dry run** reads the sources and simulates everything: the review workbook, the proposed changes and the `(dry run)` files. Nothing is written anywhere, and you can repeat it as often as you like. The step links to the last dry run's review workbook.
3. **Run** writes. It says whether it is available here (a read-only environment runs a dry run instead; an environment mismatch refuses it), shows the last real run, and always asks for confirmation. When a recent dry run succeeded, it offers **Run this reviewed plan for real** first (see [Apply exactly what you reviewed](#apply-reviewed)).
4. **Revert** (in the details) undoes a real run that wrote records, after asking. It says whether the latest such run can be reverted, and why not when it can't.

Every confirmation of a writing step opens with one plain sentence of what will happen, for example *This writes to environment uat: account (1,234 updates, 5 creates).*, and every dry-run result says **Dry run — nothing was written** at the top.

`GET /jobs/steps?job=<file>&profile=<name>&format=json` (or `/flows/steps?flow=...`) returns the four steps' states.

## Dry runs {#dry-run}

A **dry run** reads every source, runs every step and plans every destination, but writes nothing. For each destination it reports how many rows would be created, updated, skipped or rejected, with samples and any validation problems.

```sh
d365 run job.yaml --dry-run
d365 flow run flow.yaml --env uat --dry-run
d365 load contacts.csv --entity contact --action upsert --match-fields emailaddress1 --dry-run
```

In the app, the job designer's **Dry run** does the same, and the result is saved as a run you can open. **Run...** does a dry run first and then asks before writing; on a read-only environment it does the dry run only (see [Read-only environments run dry](#read-only-dry)). The run folder holds `dryrun.md`, a readable report, and `review.xlsx`, the review workbook (see [Dry run and review](#review)). A dry run works on a read-only environment, and quality checks run in it (they report and carry on, rather than stopping).

A file destination's rows are only previewed in a dry run, in the run folder's `files/`. With `dry_run_copy: true` the dry run also writes that preview next to the real file, named `<name> (dry run)<extension>` (for example `out/Import (dry run).csv`), so the proposed file is where people look for it. Only a real run writes the real file, so a dry-run file can't be mistaken for one to import. A dry run with no rows removes a stale copy. This works for local, uncompressed files only.

In a **flow dry run**, dry-run files are passed from earlier tasks to later ones. When a job task's source reads a file that an earlier job task of the same flow dry run wrote a dry-run copy of, the source reads that copy instead of the real file, so the whole flow is a true dry run with fresh data and no real file is written. For example, a task that writes `out/list.csv` with `dry_run_copy: true` feeds a later task that reads `out/list.csv`: the later task reads `out/list (dry run).csv`. Paths are compared after resolving each against its own job's folder, so jobs in different folders match. Freshness and the other source checks apply to the copy as they would to the real file. In a flow dry run an export with no rows leaves an empty copy (what a real run would write), so a later task doesn't read yesterday's file. The job's log, `report.json`, `dryrun.md`, run page and review workbook Summary say so, for example: "source cohort: read the dry-run copy 'out/list (dry run).csv' made by task export earlier in this flow dry run". Only copies made by earlier tasks of the same flow run count: never a copy left by another run, never in a dry run of the job on its own, and never in a real run. A resumed flow dry run still uses the copies of the tasks done before it stopped. A destination that appends (`mode: append`) isn't passed on, because its copy holds only the new rows. Set `dry_run_copy: true` on every file a later task of the flow reads.

A dry run can't write, whatever the environment allows: for as long as it runs, every connection it uses (the job's own, any destination's `profile:`, Finance & Operations and Business Central) refuses anything that changes data, and plug-in steps, workflows and auditing are never switched off. Reads still work, including `$batch` requests made only of reads.

Other guards on a real run:

- `--max-records N` refuses to write more than N records per destination.
- `--strict` turns safety warnings (for example an upsert whose key column has empty values) into errors.
- [Guards](#guards) on a destination check its numbers (bounds, change caps, rounding, totals) before anything is written, and hold back, clamp or stop on the rows that fail.
- A job marked `enabled: false` will not run unless you pass `--force`.
- Without `--yes`, a real run asks for confirmation. In the app a confirmation dialog appears first, every time: nothing is written until you press **Yes, run it** in it.
- The confirmation names what will be written and where: one line per Dataverse, Finance & Operations or Business Central destination, with the planned counts by action and, for updates, upserts and deletes, how many of those rows change something and how many change nothing (from the dry run's [before and after](#review)), the environment's URL and profile (for a flow, which has no plan yet, each job task's destinations and their action), grouped by the environment written to:

  ```text
  This run will write to Dataverse:
   • account: 1,234 updates, 5 creates (1,180 changed, 54 unchanged) — environment contoso-uat.crm.dynamics.com, profile uat
   • contact: 12 creates — environment contoso-test.crm.dynamics.com, profile test
  ```

  The dialog links to the review workbook of the dry run it is based on (**Download review workbook**), so what you confirm is what you reviewed; the command line prints its path. A flow's dialog links to the flow's latest dry run, when there is one. A flow's job task whose job writes only local files is listed as **local files only**. When a profile written to is read-only, there is nothing to confirm: the run is a dry run (see below).
- `d365 validate job.yaml` checks a job against live metadata (read-only); `--offline` checks structure only.

## Dry run and review {#review}

Every dry run keeps a trail of what it would do, whatever the job says:

- **A change file per destination.** Each Dataverse, Finance & Operations and Business Central destination writes `<job> - <destination> (dry run).csv` to the job's `changes_folder` (default `./output/changes`, next to the job file), and rows that would not be sent go to `<job> - <destination> (dry run) - rejected.csv`. The run folder keeps a copy of each in `changes/`.
- **Before and after.** For every row a Dataverse destination would update, upsert, delete or change the state of, the dry run reads the record's current values of the mapped columns, a batch of up to 500 records per request (fewer when the request would get too long), a few requests at a time within the connection's pacing. Only reads are sent, so this works on a read-only environment. The change file then has `<column> (was)` before each mapped column, and `changed`: the columns whose value differs. Values are compared the way the write would send them: numbers as numbers (money and decimals rounded to the precision the current value has, at least two places), choices by their value, lookups by the record id, dates in UTC, empty text the same as no value. A row where nothing differs is kept and noted `unchanged`; it is counted apart. A create has no `was`; a delete has no new value and lists the columns that held a value. An upsert whose record doesn't exist yet is noted `new record`. Lookups show the record's name next to its id when the service returns it.
- **One review workbook.** `review.xlsx` in the run folder, and a copy `<job> - review (dry run).xlsx` next to the change files:

  | Sheet | What it holds |
  |---|---|
  | **Read me** | What kind of run it was and where, what the job does, every exception and edge case, and how to read the sheets (see [Read me](#read-me)). |
  | **Summary** | The run, job, environment URL and profile, dry or real, when it started; then one line per destination: table, sheet, planned counts by action, changed, unchanged and rejected rows, and the change file names; then **Rows not used**: per source, the rows read and how many reached an output, flagged sources first (see [Rows not used](#rows-not-used)). |
  | **One per destination**, named after its table | `action`, the key column(s), the destination's [review columns](/help/jobs#review-columns) when it has any, then each column's `(was)` and `(will be)` side by side, then `changed` and `note`. A value that changes is shaded. The header row is frozen and filtered. Past Excel's 1,048,575 rows a destination continues on `<table> (2)`. |
  | **Rejected** | The rows that would not be sent, with the code and reason, when there are any. |

  A flow's dry run makes one workbook in the flow's run folder for all its job tasks (the Summary lists job, destination and table); each job run still has its own.

### Read me {#read-me}

The workbook opens on a **Read me** sheet, written for a reviewer who has never seen the job:

- **This run**: a dry run (nothing written), a real run, a local-files-only run or a real run since reverted, with the environment, job and run.
- **What the job does**: the job's `description` and its `review_notes`, the business rules and edge cases its owner wants reviewers to see. A flow lists its own description and each job task's.
- **Exceptions and edge cases**: one line per check (passed or failed, severity, failing rows, what it means and what to do), per guard rule (on fail, failed, held back and clamped rows), per column with more decimals than it keeps ([Field precision](#precision)), and for rejected rows, rows held by guards, records stored differently than sent ([read back](#read-back)), rows not used, environment mismatches, records changed since the review, dry-run inputs and every file output that lists exceptions, with its rows and path. Lines that need a look are in red, and the first line says how many there are.
- **How to read the sheets**: what `(was)` and `(will be)` mean, shaded cells, the Guards and Rejected sheets.

```yaml
job: contoso-price-update
description: Raises list prices by the supplier's rate.
review_notes:
  - Prices are rounded half up to 2 decimals.
  - Discontinued items are left out.
  - An item without a cost keeps its current price.
destinations:
  - type: csv
    from: decreases
    path: ./out/decreases.csv
    exception_list: true   # listed on the Read me with its rows and path
```

A file output counts as an exception list when it says `exception_list: true`, or when its `description` mentions problems, follow-up, decreases, exceptions, errors, failures, rejections or missing data. The run page's review preview shows the Read me too.

The run's page in the app and the job and flow designers show a **Review workbook** download, the summary, and the first rows of each sheet (was → will be, changed values in bold). `d365 run --dry-run` prints the workbook's path.

Reading the current values adds one read request per 500 records or so; `run.log` says how many requests it made and how long they took. Large inputs are compared a chunk at a time and written to the files as they go, so memory stays bounded. To skip the reads, set `compare: false` on the job; the files then show the new values only.

```yaml
job: contoso-price-fix
compare: false   # dry runs don't read the current values
```

A real run of a job with `change_files: true` writes what was sent and a `<job> - review.xlsx` with each row's `result` and `error` (see [Change files on every run](#change-files)). It doesn't read the current values before writing: review the dry run's workbook before you confirm. After writing it reads the records back (see [Read back after writing](#read-back)).

## Apply exactly what you reviewed {#apply-reviewed}

A normal real run reads its sources and runs its steps again, so what it writes can differ from the dry run you reviewed: the data moved on in between. Worse, a job that computes new values from current ones (a new price is the current price plus an increase) applies the change twice when it runs again after a partial or finished run. **Applying a reviewed dry run** avoids both: it writes exactly the rows that dry run planned, once, and only to records that haven't changed since.

```sh
d365 run price-raise.yaml --dry-run                 # review the workbook it prints
d365 run price-raise.yaml --apply-dry-run 123       # write exactly what dry run 123 planned
d365 run price-raise.yaml --apply-dry-run 123 --max-age 48
d365 run price-raise.yaml --retry-failed 124        # the rows run 124 failed or didn't send
d365 flow run nightly.yaml --env uat --apply-dry-run 130
```

In the app, a finished dry run shows **Run this reviewed plan for real**, under the dry run in the job designer and on its page in **Runs**; a flow's dry run shows it in the flow designer. It opens the usual confirmation (what will be written where, the environments read and written, the dry run's review workbook) and writes nothing until you answer **Yes, write the reviewed plan**. On a read-only environment, or when the dry run planned nothing, it says why it isn't available instead. The **Dry run before writing** confirmation of **Run...** offers it next to **Yes, run it**, which reads the sources again.

**What is applied.** Every dry run keeps its reviewed plan in its run folder (`reviewed-plan.sqlite`): each Dataverse destination's planned records as they were reviewed, each update, upsert and delete with the version (its ETag) its record had when the dry run read its current values, plus the job's hash, the profile and environment, and when it finished. The run that applies it starts from a copy of the dry run's staging database (`job.sqlite`): the sources and the steps before the destinations are not read or run again (the run log and the Runs page say *as reviewed in dry run N*), and each Dataverse destination writes exactly its planned records. Steps that read a destination's output run again on what was written. File, database, HTTP and email destinations and file actions are produced from the dry run's staged tables, the same rows the dry run previewed, and sent for real; they have no change check.

**The change check.** Each update, upsert of an existing record and delete is sent in a `$batch` request with `If-Match: <version>`; an upsert whose record didn't exist at the review is sent with `If-None-Match: *`, so it doesn't overwrite a record made since. Dataverse refuses a record that changed since the dry run read it (412 Precondition Failed). Such a row is not written and is never sent again on its own: it is counted as **changed since review** (the run ends *completed with errors*), and listed in `changes/<job> - <destination> - changed since review.csv` in the run folder, with each column's reviewed, current and new value, the columns that changed and the reason. Download it from the run in the app. A refused record that already holds exactly the planned values was written by an earlier attempt of the same batch (a lost reply, or a run stopped mid-batch), and counts as written.

**When it is refused.** Before anything is read or written:

- the job (its definition or vars) changed since the dry run: do a new dry run;
- it runs on another profile, or the profile now points at another environment, or an environment it writes to is read-only;
- the dry run is older than `apply_max_age` hours (default 24; `--max-age` on the command line);
- the dry run didn't finish successfully, found environment mismatches, planned no writes, or couldn't read every record's version (a job with `compare: false`, or reads that failed): do a new dry run;
- a destination's rows use ids of records an earlier destination creates (the dry run only had placeholders for those): run the job instead;
- the dry run was already applied: *already applied in run N*.

**Once only, and retries.** A dry run is applied once. Run history links the two (*applied from dry run N* on the run, *applied in run M* on the dry run). When the run that applied it ended with failed rows, **Write the failed rows again** (`--retry-failed M`) writes only the rows that failed or were never sent, with the versions reviewed and the same ids for creates, so rows already written are never written again; rows changed since the review are not retried. Only the latest run of the chain can be retried or resumed. A retry doesn't repeat the file, database, HTTP or email destinations and file actions the retried run completed.

**Resume.** A run that applies a dry run is resumed like any run (`--resume`, **Resume** on the Runs page): it keeps applying the same reviewed plan, committed batches aren't sent again, and a batch that was in flight is sent again with its versions (see above for records it already wrote).

**For normal runs.** `write_if_unchanged: true` on a job gives every real run the same change check: while planning, it reads the version of each record it will update, upsert or delete, and writes it only if it is unchanged by then. It is off by default for normal runs; applying a reviewed dry run always checks.

```yaml
job: contoso-price-raise
write_if_unchanged: true   # normal runs check each record's version too
apply_max_age: 8           # a dry run can be applied up to 8 hours after it finished
```

## Revert a run {#revert}

A real run that wrote the wrong thing can be undone. Reverting follows the same steps as a run: a **dry run of the revert** first (nothing is written; it shows what the revert would change and writes a review workbook), then the revert for real, only after you confirm it.

```sh
d365 runs revert 42 --dry-run      # what undoing run 42 would write; nothing changes
d365 runs revert 42                # the dry run of the revert, then asks before writing
d365 runs revert 57                # 57 is the revert of 42: writes run 42's values again
```

In the app, the page of a real run that wrote something shows **Revert this run…** in its **Revert** card (or why it isn't available). It opens the dry run of the revert: per table and environment what it would write back, the records it leaves alone and why, the files, what was sent, and **Download revert workbook**. **Revert run N for real…** opens the confirmation; nothing is written until you answer **Yes, revert run N**.

**What every real run keeps.** So that it can be undone, every real run keeps `revert-data.sqlite` in its run folder (run history links it):

- for each Dataverse, Finance & Operations and Business Central record it writes, the values the record had **right before** the run wrote it, in the columns the run wrote (for a delete, every column that can be read), read just before each chunk is sent. A run that applies a reviewed dry run, or one with `write_if_unchanged: true`, keeps the values that were read for the review instead of reading them again;
- the values it wrote, the outcome of each record, and for a create the id the record got;
- for local file destinations, the earlier version of a file it replaces (in `files-before/`), and which files it made;
- what it sent outside: emails, HTTP calls, uploads to remote storage, database tables and file actions, with where, what and when.

Keeping this never stops a run. When the values before writing can't be read, the run says so in a warning and that destination can't be reverted.

**What a revert does.**

| The run | The revert |
|---|---|
| updated a record (or an upsert updated one) | writes back the values it had before, only in the columns the run wrote |
| created a record (or an upsert created one) | deletes it |
| deleted a record | creates it again with the **same id** and its values before the run (an inactive record is set inactive again) |
| replaced a local file | puts its earlier version back |
| made a local file | removes it |
| sent an email, an HTTP call or an upload, wrote a database table, moved files | lists it: *sent, can't be recalled; tell the recipient* |

The revert of each Dataverse table is written like a run: in batches, with the destination's bypass options, and with its plug-in steps, workflows or auditing switched off when the destination switched them off.

**Changed since the run.** A record changed again after the run is left alone, never overwritten: it is listed as *changed since the run* with the columns that changed. A record is reverted only while it still holds the values the run wrote in those columns (a record the run created must still hold them too, and a record it deleted must still be gone). The dry run of the revert reads each record's version, and the revert writes each one with `If-Match`: a record changed between the dry run and the revert is refused by Dataverse and listed the same way. Files are handled the same: a file changed since the run is left alone.

**The revert workbook** (`revert-review.xlsx`, in the revert's own run folder) has a **Summary** (the run, the mode, and per table its environment and the counts: restore N updated, delete N created, recreate N deleted, left alone), one sheet per table with every column the run wrote as `<column> (is now)` and `<column> (goes back to)` (shaded where it changes; a real revert adds `result` and `error`), **Skipped** (the records left alone and why), **Files** and **Sent**. Its change files are in `changes/<job> - <destination> - revert.csv`.

**Once only.** A run is reverted once: run history says *reverted by run N* on it and *reverts run M* on the revert. The revert is a run too, with its own revert data, so reverting the revert writes the run's values again, through the same dry run and confirmation. Reverting a flow run reverts its job runs in reverse order (the last job first, and in each job its destinations in reverse order) as one plan with one confirmation.

**When it is refused.**

- the run was a dry run, hasn't finished, kept no revert data, or wrote nothing that can be undone;
- it was already reverted (*already reverted by run N*), or for a flow, one of its job runs was;
- an environment it would write to is read-only: the dry run of the revert still works and shows what it would do;
- a profile now points at another environment than the one the run wrote to;
- the dry run of the revert is older than 24 hours, or was already written.

**What can't be reverted.** Messages and actions (merge, assign, qualify, send email, execute, bulk delete...), rows that wrote several records (`on_multiple: update_all`), file and image columns, party lists, Business Central documents with lines, upserts whose earlier state wasn't known, and anything sent outside. They are listed in the dry run of the revert, never silently skipped. Records created by plug-ins or workflows as a side effect of the run are not the run's records, so they aren't deleted.

## Guards: numeric safety rules {#guards}

A price list with a misplaced decimal point, a currency column read as the wrong one, or a formula that applies an increase twice can change thousands of records in one run. **Guards** catch that before anything is written: rules on a destination's numbers, checked after its rows are planned, against the new value and against the record's current ("was") value.

```yaml
destinations:
- name: product_prices
  entity: product
  from: new_prices
  action: update
  match: {primary_key: productid}
  columns: {productid: productid, price: price, cost: cost}
  guards:
  - field: price
    min: 0.05            # no price below 5 cents...
    max: 10000           # ...or above 10,000
    on_fail: review
  - field: price
    max_change_pct: 10   # rises at most 10% over the current price
    no_decrease: true    # and never falls
    on_fail: review
  - field: price
    decimals: 2          # rounded to cents (half up)
    on_fail: clamp
  - expression: "new_price >= new_cost"
    on_fail: warn
  - total:
      sum_change: {field: price, times: quantity, max: 5000}   # total uplift
      share_changed_pct: {max: 90}
    on_fail: stop
```

There are three kinds of guard; each has one of `field`, `expression` or `total`.

**A field guard** checks one destination field (an attribute in `columns`) on every row:

| Rule | The row fails when | Clamped to |
|---|---|---|
| `min: 0.05` | the new value is below 0.05 | 0.05 |
| `max: 100` | the new value is above 100 | 100 |
| `max_change_pct: 10` | it rises more than 10% over the current value (a negative number: it must fall at least that much) | current + 10% |
| `min_change_pct: -5` | it falls more than 5% | current − 5% |
| `max_change_abs: 2` | it rises more than 2 | current + 2 |
| `min_change_abs: -2` | it falls more than 2 | current − 2 |
| `no_decrease: true` | it is below the current value | the current value |
| `no_increase: true` | it is above the current value | the current value |
| `unchanged: true` | it differs from the current value | the current value |
| `decimals: 2` | it has more than 2 decimals | rounded half up |
| `multiple_of: 0.05` | it isn't a multiple of 0.05 | the nearest multiple (half up) |

The change rules are signed: `max_change_pct` caps a rise, `min_change_pct` caps a fall; give both for "at most 10% either way". A change in % is measured against the current value (against its size, for a negative one); from a current value of 0, any rise fails a `max_change_pct`. A new value that is empty isn't checked; one that isn't a number fails.

**An expression guard** is a [job expression](/help/jobs#steps) that must be true on every row. It sees each destination field as `new_<field>` (the value that would be written), `was_<field>` (the current value), `change_<field>` and `change_pct_<field>`, plus the destination's input columns and the job's `@vars`. A row where the expression is neither true nor false (it uses an empty value) isn't checked.

```yaml
  - expression: "new_total <= new_subtotal"   # fields of the same row
    on_fail: review
```

**A total guard** checks the destination's planned rows together, after the row guards (rows held back don't count, clamped values do):

| Total | What it measures |
|---|---|
| `sum_change: {field: price, times: quantity, min: 0, max: 5000}` | The sum of each row's change of `field` from its current value, multiplied by `times` (a field or input column) when given: the uplift in money. |
| `avg_change: {field, times, min, max}` | The average change of the rows that have a current value. |
| `max_change: {field, times, min, max}` | The largest change of one row, up or down. |
| `changed_rows: {min, max}` | How many rows change something. |
| `share_changed_pct: {min, max}` | Which share (0–100) of the destination's rows change something; rows planned as unchanged count. |
| `outliers: {field, change_vs_median: 5}` | Rows whose change is more than 5 times the median change of the rows that change. |

**`when`** limits a field or expression guard to the rows where a job expression is true. In it, `was`, `new` (or `will_be`), `change` and `change_pct` are the guard's own field; `was_<field>`, `new_<field>` and input columns work too.

```yaml
  - field: price
    max_change_pct: 50   # nominal prices (below 25 cents) may move more...
    when: "was < 0.25"
    on_fail: review      # ...but are held for review past 50%
```

**What a failing row does (`on_fail`):**

- `stop`: the destination fails before anything is written (a real run sends nothing). A dry run reports it, *a real run would stop*, on the run, in `dryrun.md` and in the review workbook, and **Run...** doesn't offer the real run. The default for a total.
- `review`: the row is **held back**: not written, and listed in the change file (with the note `held by guard`) and the review workbook, with its current and new values. The default for field and expression guards.
- `skip`: the row is held back silently: not listed, only counted.
- `clamp`: the violated bound is written instead (see the table), and the change file's `guard` column says what was clamped from what. When even the clamped value breaks another rule of the guard (10% over 0.30 is 0.33, which rounds to 0.35 for `multiple_of: 0.05`) the row is held for review. Field guards only.
- `warn`: the row is written and the failure reported.

Guards run in the order given, and a later guard sees an earlier one's clamped value. Rows held back are their own outcome in the [reconciliation](#reconciliation), **held by guards**, and in the destination's output table (`_result` is `held_by_guard`).

**Where the current values come from.** Dataverse dry runs read them anyway for the [review](#review); the guards use the same reads. A real run reads them while planning, before it writes anything. [Applying a reviewed dry run](#apply-reviewed) uses the values the dry run read and checks the guards again on the reviewed rows: they must give the same result. A row that would now be held back, clamped or stop the run refuses the destination (a change to the guards changes the job, so such an apply is refused before it starts). Finance & Operations and Business Central destinations read the current values of their updates and upserts by key, a few rows per request. A row without a current value (a create, an upsert of a new record, a record not found) isn't checked by the change rules, and its `guard` note says so; `min`, `max`, `decimals`, `multiple_of` and expressions over new values still apply.

**File and database destinations** (CSV, Excel, Parquet, XML, SQL Server, PostgreSQL, MySQL, Oracle) take guards on the new values only (`min`, `max`, `decimals`, `multiple_of`, expressions over `new_<field>` and input columns); their fields are the destination's output columns. Held rows aren't written; a dry run's preview file shows what a real run would write.

**Seeing the results.**

- The change file has a `guard` column: what the guards found on each row.
- The review workbook has a **Guards** sheet (one line per rule: guard, field, rule, rows checked, passed, failed, clamped, held, and examples), a `guards` column on each destination sheet, and the Summary counts guard failures, rows held by guards and rows clamped.
- The run page, the task view, `d365 run` and `dryrun.md` list each rule's result; the write confirmation says *held by guards: N* for each destination with guards.

**Checks before running.** `d365 validate` and the editor's Problems list mistakes in guards: a field that isn't one of the destination's, impossible bounds (`min` above `max`, `no_decrease` with a negative `max_change_pct`, no multiple of `multiple_of` between `min` and `max`), `clamp` on an expression or total, `review` or `skip` on a total other than outliers, change rules on a destination without current values, and expressions that don't compile. A real run with such a guard fails the destination before anything is written.

**In the app**, a destination's panel has a **Guards** section: one row per guard (kind, field, the rules, direction, decimals, multiple of, expression, when, a total as YAML, and on fail), **+ Guard** to add one and **×** to remove one.

### Examples for prices {#guards-examples}

```yaml
guards:
# A price is never below 1 cent, never falls, and rises at most 10%.
- {field: price, min: 0.01, on_fail: review}
- {field: price, no_decrease: true, max_change_pct: 10, on_fail: review}
# Nominal lines (current price below 25 cents) are always held for a look.
- {field: price, unchanged: true, when: "was < 0.25", on_fail: review}
# A negative line total is written as 0.
- {field: linetotal, min: 0, on_fail: clamp}
# The total uplift over the planned rows stays under 5,000.
- total: {sum_change: {field: price, times: quantity, max: 5000}}
  on_fail: stop
# A price that moves 5 times more than the typical move waits for review.
- total: {outliers: {field: price, change_vs_median: 5}}
  on_fail: review
```

## Read-only environments run dry {#read-only-dry}

When a job writes to an environment that is read-only (its own profile, a destination's `profile:`, or a Finance & Operations or Business Central profile), **Run** does a dry run instead and says so:

> Environment uat (https://contoso-uat.crm.dynamics.com) is read-only, so this ran as a dry run. Nothing was written. Review: …/review.xlsx

This applies everywhere a run starts: **Run** in the job and flow designers, `d365 run`, `d365 flow run`, `d365 run-all` and scheduled runs. Nothing asks for confirmation, because nothing is written. The run history marks the run as a dry run with the reason **read-only** (the Runs page shows *planned · read-only, dry run*), so a scheduled run on a read-only environment is never mistaken for a real one, and `run-all` lists it as *planned* with the note *read-only: ran as a dry run*. A flow runs as a dry run as a whole when any of its job tasks would write to a read-only environment.

To write for real, allow writes on the environment first (**Environments**, or `d365 profile set NAME --allow-writes`). Real runs on an environment that allows writes keep the dry run and confirmation described above.

## Keeping UAT and PROD copies in step {#uat-prod}

Keep **one folder per environment**, for example `Contoso UAT/` and `Contoso PROD/`, holding the same jobs and flows. The only line that differs between the two copies is the job's own `profile:`:

```yaml
job: contoso-accounts
profile: prod        # uat in the UAT folder; nothing else differs
sources:
  accounts:
    type: dataverse  # no profile: here, so it reads the job's environment
    sql: SELECT name, accountnumber FROM account
```

Sources and destinations read and write the job's environment unless they name their own `profile:`. A pinned `profile:` is easy to miss: copy the UAT folder to make PROD, change the job's `profile:` line, and a source still pinned to `uat` keeps reading UAT. So:

- **A mismatch refuses a real run.** When an enabled source or destination names another environment than the job's, or a flow task, `--profile` or the environment picked in the app runs the job on another one, a real run stops before anything is read or written and says which part reads or writes where:

  > environment mismatch, nothing was read or written:
  > - source subs reads from environment uat (contoso-uat.crm.dynamics.com), the job runs on prod (contoso.crm.dynamics.com)

  This holds for **Run** in the app, `d365 run`, `d365 flow run` (checked for every job task before the first one starts), `d365 run-all` (checked for every job before the first one starts) and scheduled runs. **Dry runs still run** (they never write): the result starts with an *Environment mismatch* banner, and so do the dry-run report and the review workbook's Summary sheet.
- **Copies between environments are declared.** A job that reads or writes another environment on purpose (an environment-to-environment copy) says `cross_environment: true`. Its runs go ahead, and the write confirmation lists every environment the run **reads from** as well as writes to, with an *another environment* badge, so "read UAT, write PROD" is visible before you confirm.
- **A folder can name its environment.** Set **Expected environment** in the project's **Settings** (or `environment: prod` in `d365-project.yaml`). A real run of a job in that folder on any other environment is refused, whatever the job says.
- **Leave out redundant pins.** A `profile:` equal to the job's own is shown as a hint: remove it, so a copy for another environment doesn't keep it. In a source or destination panel, **Use the job's environment** removes the line; the diagram marks a node that names an environment with a small *env* badge, and the panel shows *other environment: …* when it differs.

**Validate** (and `d365 validate`) reports each override: an error when a real run would be refused, a warning when the job allows it, a hint when it is redundant. Flow validation flags a task whose `profile:` differs from its job's, and a flow `profile:` that a job's own profile overrides.

### Check environments {#check-environments}

**Check environments** in a folder's or project's menu on the Jobs page checks every job and flow in it, and lists the findings by file with links to the job or flow at the node:

- the job profiles used: one environment per folder (the project's expected environment, else its default environment, else the one most jobs use). A job on another one is an error;
- sources, destinations and flow tasks that name another environment (redundant ones as hints), flow tasks whose job file or `after:` names are missing;
- local paths that leave the folder (`..` or absolute paths, a warning: both copies would share them) and inputs or script files that don't exist (an error). Outputs a run creates are fine;
- with **Compare with** another folder, the job and flow files that differ beyond the job's `profile:` line (and a flow's `flow:` name, which each copy may set for its environment), and those only one side has, so drift between UAT and PROD is visible.

After a check the folder's header shows a small status badge; click it to check again. The same check on the command line exits 1 on errors, so it can gate a release:

```
d365 project check "Contoso PROD" --compare "Contoso UAT"
d365 project check "Contoso PROD" --expect prod --json
```

## Local files only {#local-only}

A **local-only** job never writes to Dataverse, Finance & Operations or Business Central. It reads its sources for real, runs every step, and writes its local outputs for real, but each Dataverse, F&O or Business Central destination is only planned and its planned rows go to a **change file** instead. Use it to hand a set of changes to someone else, to review them in a spreadsheet, or to work against an environment you must not change.

Turn it on in the job, or for one run:

```yaml
job: contoso-price-fix
local_only: true
changes_folder: ./output/changes   # the default; relative to the job file
```

```sh
d365 run job.yaml --local-only
d365 flow run flow.yaml --local-only   # every job task of the flow
```

What a local-only run does:

- **Nothing that changes data is sent.** The run's connections refuse every write, even when the environment allows writes, and plug-in steps, workflows and auditing are never switched off (`disable_plugins` and the like are ignored). The environment can be read-only.
- **Dataverse, F&O and Business Central destinations** are planned exactly like a dry run: the same row selection, matching, value conversion and invalid or skipped rows. Records a create would make get placeholder ids starting `00000000-0000-0000-dddd-`, so steps and destinations that read a destination's results (`SavedRecordId`, `IsNew`) still work. A "create the new line, then update the old line with its id" chain plans both.
- **File outputs** (CSV, Excel, Parquet, JSON, XML) and **file actions** after the job are written and done for real. Script steps run as usual.
- **HTTP, email and database destinations**, and file outputs to a remote store, send data out, so they are skipped with a note.
- A change-tracking source saves its delta token only when the job itself says `local_only: true`; `--local-only` on a job that normally writes leaves the token alone, so its next real run still sees those changes.

Each planned destination writes `<changes_folder>/<job> - <destination>.csv`. Its columns are `action` (create, update, upsert, delete and so on; `none` for a row left out because nothing changed), `table`, the match key (the primary key, which is a placeholder id for a create, then any alternate key or match fields), every mapped column with the value that would be sent (lookups as `entityset(id)`; a choice mapped from its label also gets a `<column>_label` column), and `note`:

```csv
action,table,x_lineid,x_product,x_unitprice,statuscode,statuscode_label,note
create,x_line,00000000-0000-0000-dddd-000000000001,products(bbbbbbbb-0000-0000-0000-000000000001),1.5,900,Historic,placeholder id
upsert,x_line,aaaaaaaa-0000-0000-0000-000000000001,,1.6,,,
```

Rows that would not be sent go to `<job> - <destination> - rejected.csv` with the input values, a `code` and the `reason`; invalid rows count as failed rows, so the run ends **completed with errors** (unless the destination has `errors: ignore`). A destination with nothing to do still writes a change file with just the header, so you can see it ran.

A local-only run also reads the current values and writes the review workbook (`<job> - review.xlsx`), as a dry run does (see [Dry run and review](#review)).

The run report says **local only**, the run log lists every change file written, reconciliation works as usual, and the run folder holds `localonly.md`, a readable summary like a dry run's `dryrun.md`. In the app the job shows a **Local files only** badge, **Run (local files only)** runs straight away (there is nothing to confirm), and the run lists its change files to download. A flow shows the badge on the job tasks whose job is local only.

## Change files on every run {#change-files}

Dry runs always write change files (see [Dry run and review](#review)). `change_files: true` also keeps one for every real run of a job. Each Dataverse, Finance & Operations and Business Central destination writes one to `changes_folder`:

```yaml
job: contoso-price-fix
change_files: true
changes_folder: ./output/changes   # the default; relative to the job file
```

- **A dry run** writes the proposed changes to `<job> - <destination> (dry run).csv`, in the same layout as a local-only run's change file plus the current values (rows that would not be sent go to `<job> - <destination> (dry run) - rejected.csv`), with or without `change_files`. Nothing is written to the environment.
- **A real run** writes what was sent to `<job> - <destination>.csv`: the same columns plus `result` (`ok`, `failed`, `not_sent`, `skipped`, `unchanged`) and `error` for each row, and `<job> - review.xlsx`, the review workbook with those columns. A create's primary key is the id of the record made.

The next run overwrites the files in `changes_folder`, so the run folder keeps a copy of each in `changes/`: the run detail page and the job designer list a run's change files to download (**Proposed changes** for a dry run, **Changes sent** for a real one), from that copy. A resumed run keeps the files of the destinations finished before it stopped. A local-only run always writes change files, with or without `change_files`.

## Quality checks {#checks}

`checks:` are data-quality assertions on a table. They run as soon as the table is made, and an `error` check that fails stops the run before any later node, so the checks on the tables a destination reads always run before it writes. A `warn` check only reports. They can be put on a source, on a step or on the job (where `table:` names the table).

| Type | Passes when |
|---|---|
| `row_count` | The row count is within `min` and/or `max`. |
| `not_null` | The listed `columns` have no empty values. |
| `unique` | The listed `columns`, together, have no duplicates. |
| `accepted_values` | Every value of `column` is in `values`. |
| `references` | Every value of `column` exists in `to` (`table.column`). |
| `expression` | A job-language boolean holds on every row. |
| `sql` | A query returns no rows. |
| `freshness` | The newest value of date `column` is no older than `max_age` (`30m`, `12h`, `2d`, `1w`). |

```yaml
sources:
  raw:
    type: csv
    path: ./input/contacts.csv
    checks:
      - {type: not_null, columns: [email]}
      - {type: unique, columns: [email], severity: warn}
steps:
  - name: clean
    sql: SELECT * FROM raw
    checks:
      - {type: row_count, min: 1}
      - {type: expression, expression: "[revenue] >= 0", sample: 20}
```

Each check can have a `name`, a `severity` (`error` or `warn`) and a `sample`: up to that many failing rows are saved to `checks/<table>.<check>.csv` in the run folder. Checks are computed as SQL over the working database, so a check costs no memory however big the table is. The run detail page lists every check with its outcome.

## Reconciliation {#reconciliation}

Every destination accounts for every input row. When a run ends, each row is counted as **written, unchanged, skipped, rejected or filtered**, and the run shows **Reconciled** when those counts add up to the input. If they do not, the destination is named so you can see where rows went missing.

A Dataverse destination can also read back what it wrote with `verify:`:

```yaml
destinations:
  - entity: contact
    from: clean
    action: upsert
    match: {fields: [emailaddress1]}
    verify: {count: true, sample: 50}
```

`count` checks that every written record id exists (using FetchXML aggregate requests); `sample` reads that many written records by id and compares the written values. `severity` (`error` by default, or `warn`) says whether a mismatch fails the run.

### Number precision {#precision}

Every number column keeps a fixed number of decimals in the environment, and Dynamics accepts a value with more and rounds it without saying so: 2.226 sent to a currency column with 2 decimals is stored as 2.23. So before anything is sent (in a dry run and in a real run), each number a Dataverse destination writes is checked against its column:

- Decimal and floating point columns keep their own precision. Currency columns keep their own precision, the organization's pricing decimal precision or the record currency's precision, as the column says (the organization's currency decimal precision stands for the currency's). The organization's settings are read once per environment.
- A column whose precision isn't known (its metadata couldn't be read) isn't checked: nothing is guessed.
- A number outside the column's range (its minimum and maximum) is a rejected row, like text longer than the column's maximum length.

`options.precision` says what happens to values with more decimals:

| Value | What happens |
|---|---|
| `stop` (default) | The destination stops before anything is written: `x_price keeps 2 decimals in this environment; 119 rows have more (2.226 would be stored as 2.23). Round the values in the job, or change the field's precision in Dynamics`. A dry run says a real run would stop, and can't be applied. |
| `warn` | The values are written as they are and Dynamics stores them rounded; the run and the review say so. |
| `round` | The values are rounded half up to the column's decimals before writing, and the run says so. |

The review's `(will be)` column shows the value as Dynamics stores it, the row's `note` the value given, and the Read me lists each column as **Field precision**.

```yaml
destinations:
  - entity: x_orderline
    from: priced
    action: update
    match: {primary_key: x_orderlineid}
    columns: {x_orderlineid: id, x_unitprice: unit_price}
    options: {precision: round}
```

### Read back after writing {#read-back}

After a real run's Dataverse destination writes (create, update, upsert), the run reads back the written columns of every record written, in batches and only with reads, and compares each value with the one sent. Numbers are compared exactly, except a value `precision: warn` let Dynamics round; choices by value, lookups by id, dates in UTC; files and images are not compared.

The run log and the terminal show `read back: verified 760, differ 3` per destination. When records differ, the run says `3 records stored differently than sent` (in the terminal, on the run's page and in `report.json`), lists each value in `verify/<destination>.csv` in the run folder and writes a review workbook with a **Stored differently** sheet (row, record, column, sent and stored), also when the job keeps no change files; the Read me lists it as needing a look. A plug-in, workflow or business rule that changes the record shows up the same way. A read-back that fails is a warning: the run's outcome doesn't depend on it. `options: {verify_writes: false}` skips it.

Every write run keeps a folder of files: `operations.csv` (one row per record: what was done and the outcome), `rejected.csv` (rows that failed, in a shape you can fix and run again), `summary.csv` and a readable `run.log`.

## Rows not used {#rows-not-used}

Reconciliation counts the rows a destination was given. It can't see rows that never got there: a source whose rows a step dropped (a join on a column that shifted, a filter that was too strict) looks like a smaller load, not an error. So after every run, dry or real, each source's rows are traced to the destinations:

- A source's rows are traced by an id: the Dataverse primary id when the source has it, else the first column whose values are all distinct GUIDs, else the first distinct, never-empty column named like a key (`...id`, `..._key`, `...code`).
- A row **reached an output** when its id is in the input table of a destination that reads the source (through the steps), after that destination's `when:`. A GUID is found under any column name, so renaming the id in a step is fine; other ids only under their own name.
- A source whose id doesn't reach any destination's input at all (no matching value and no column of that name) is "not measured", as is one with no id column; nothing is said about it. Disabled destinations don't count.

A source whose rows were read but none reached an output is flagged: `source frozen_lines: 26 rows read, 0 reached an output`. The run report (`report.json`, the terminal, `dryrun.md`), the run's page and the review workbook's Summary show every source's counts, flagged ones first.

| Job setting | Does |
|---|---|
| `unused_rows: warn` | The default: a flagged source is a warning. |
| `unused_rows: error` | A flagged source fails the run, so a dry run doesn't go on to a real one. |
| `unused_rows: ignore` | Not checked. |
| `unused_rows_share: 0.5` | Flag a source when at least this share of its rows reached no output (default `1`: only when none did). |

A lookup or reference source (a full product list, a CSV of rules, a code list) is not meant to have every row used: give it `expect_unused: true` and it is shown but never flagged (see [Jobs](/help/jobs#expect-unused)).

```yaml
job: order-line-status
unused_rows: error        # a dry run that loses a source's rows stops here
unused_rows_share: 0.5
sources:
  lines: {type: dataverse, fetchxml: ...}
  rules: {type: csv, path: ./rules.csv, expect_unused: true}
```

The usual cause is SQL that combines tables by position; see [UNION and `*`](/help/jobs#union-columns).

## Rejected rows {#rejected}

With `errors: {mode: redirect}` a failing row does not stop the load: it goes to `rejected.csv` with the reason, and the rest carries on. A failing batch is split to isolate the bad rows while the rest are still written. `mode: ignore` counts failures and carries on, `mode: fail` (the default) stops the destination, and `max_errors` stops it once more than that many rows failed. See [Jobs](/help/jobs#errors).

## Pause, stop and resume {#pause-resume}

A running job can be acted on from the Runs page or the command line:

| Action | What happens |
|---|---|
| **Pause** | The run holds at its next unit of work (a page, step or batch) until you resume it. |
| **Resume** | Continues a paused run. |
| **Stop** | Finishes the work in flight, then stops. The run keeps its checkpoints and can be resumed later. |

```sh
d365 runs pause 42
d365 runs resume 42
d365 runs stop 42
d365 runs status 42 --follow
```

Desktop runs keep going in the background when you leave the page.

## Watching a long run {#watching}

While a job or flow runs, its panel in the designer and its page on the Runs page (`/runs/<id>`) show **Running stats**, refreshed every second:

- **The overall line**: running, paused or stopping, and the current stage, for example *Reading source accounts*, *Running step clean*, *Planning destination Upsert accounts* or *Writing file export.csv*.
- **Counters**: elapsed time, rows read, rows the running step has processed, and rows planned, written, failed and skipped across the destinations.
- **Throughput**: rows per second over the last 10 seconds, across whichever node is working.
- **ETA**: the time left for the current stage, shown only when its total is known. A dash means the total is not known; the panel never guesses one.
- **One row per node** (sources, steps, destinations, in pipeline order): waiting, running, done or failed, rows so far, a progress bar when the total is known, the node's rate, and how long it has taken.

Where totals come from:

| Node | Total |
|---|---|
| Dataverse source | The aggregate record count when the run asks for one (`d365 run --count-rows`), or the total Dataverse reports with the first page. Otherwise none. |
| Parquet file | The row count in the file. |
| CSV or JSON Lines file | An estimate from the file's size and the size of the rows read so far, marked **≈**. |
| Script step (Python, C#) | The rows of its input table. SQL steps report their rows when they finish. |
| Destination | The rows selected for it, while it plans and while it writes. |

Progress is recorded a few times a second per node at most, so a run of half a million rows does not fill the run history with events. The text log stays below the panel, collapsed, with its last 50 lines. When the run ends, the panel becomes a summary: totals, the duration and the average rows per second from start to end.

## Checkpoints and resuming {#checkpoints}

Progress is checkpointed as a run goes: each finished source, step and destination batch is recorded in the run's local store. A stopped, failed or interrupted run (power cut, closed laptop, crash) continues where it left off:

```sh
d365 run job.yaml --resume 42
d365 flow run flow.yaml --resume 42
d365 run-all jobs/ --resume <orchestration id>
```

Finished work is skipped and committed batches are not sent again. If the job file changed since the work was done, resume refuses; `--force` accepts the change and redoes the work that depended on it. In the app, a stopped run offers **Resume from checkpoint**.

## No duplicates on retry {#no-duplicates}

Resuming and retrying are safe because each batch's outcome and its checkpoint are stored together, and because new records get ids derived from the run and the row (`deterministic_ids`, on by default when the primary key is not mapped). If a create is sent again after a lost response, Dataverse sees an id that already exists, and the tool recognises the row as already done instead of making a second record. Updates, upserts and deletes are naturally repeatable. Where throttling or a transient error occurs, the tool backs off and retries (see [When the service is unreliable](#resilience)), and `concurrency: auto` adapts to the limits the service reports.

## When the service is unreliable {#resilience}

Long runs meet throttling, timeouts and short outages. None of these ends a run on its own:

| What happens | What the run does |
|---|---|
| **429** (service protection limits) | Waits what the reply's `Retry-After` says (at most 5 minutes), then sends the same request again; up to 10 times per request. |
| **500, 502, 503, 504, 408**, a timeout, a dropped connection or a DNS failure | Waits 1, 2, 4, 8, 16 seconds (up to 30, each varied a little so parallel batches don't retry together), then sends the same request again; up to 5 times. |
| **401** (the access token expired mid-run) | Signs in again and sends the request again. A sign-in that fails for the network is retried like a request. If the saved sign-in itself has expired the run stops: use **Sign in again** on the run page, then resume it (see [When a sign-in expires](/help/getting-started#sign-in-again)). |
| Still failing after those retries | A Dataverse source page (FetchXML or SQL) or a write batch is tried again after 15 s, 30 s, 1 min, 2 min, ... for up to 10 minutes in all; a page with the same paging cookie, so none is skipped or read twice. Only then does the run end (failed), and it can be resumed. |
| One `$batch` request refused, or one bad row in a batch | The batch is split until the bad row is alone; the others are written. What happens to the bad row follows the destination's `errors` mode. |

Every retry is a line in `run.log` and in the run's journal (see [Tracing an incident](#trace)). The limits can be set once for a connection (see [Throttling and retries per connection](#pacing)) or per job:

```yaml
resilience:
  max_retries: 5           # 5xx, 408, timeouts, dropped connections (per request)
  max_throttle_retries: 10 # 429 (per request)
  max_backoff: 30          # longest wait between two retries, in seconds
  outage_wait: 600         # seconds a page or batch is retried while the service is down (0: stop at once)
  stall_warning: 600       # warn when nothing progressed for this long (0: off)
```

Rows that fail for a reason of their own (a validation error, a record that doesn't exist) are not retried: they follow the destination's `errors` mode and never stop the other rows unless the mode is `fail` or `max_errors` is reached.

## Throttling and retries per connection {#pacing}

Out of the box every run paces itself: it waits as long as the service asks, backs off after errors, sends fewer requests at once when it is throttled, waits out short outages and then stops in a way that can be resumed. Nothing needs setting for that.

Dataverse applies service protection limits per user, over a sliding 5-minute window:

| Limit | Per user, per 5 minutes |
|---|---|
| Requests | 6,000 |
| Combined execution time | 20 minutes |
| Concurrent requests | 52 |

Past a limit, requests are answered **429** with a `Retry-After`. Dataverse also sends an `x-ms-dop-hint` header with the number of parallel requests it recommends; in automatic mode a write never goes above it, and the write log says when it lowered the ceiling.

To pace one environment or data connection differently, open it (**Environments**, then **Edit**), expand **Advanced** and fill in **Throttling and retries**. Empty fields keep the defaults; the form shows only the fields that kind of connection uses.

| Field | Default | Used by |
|---|---|---|
| Most requests at once (`max_parallel`) | automatic: starts at 4, up to 52 | Dataverse (writes; also caps audit detail and file download requests) |
| Parallel requests (`adaptive`) | automatic | Dataverse |
| Rows per write batch (`batch_size`) | 100 (Dataverse), 50 (F&O, Business Central), 1,000 (databases) | Dataverse, F&O, Business Central, SQL Server, PostgreSQL, MySQL, Oracle |
| Requests per minute (`requests_per_minute`) | no cap | Dataverse, F&O, Business Central, HTTP, OAuth |
| Retries after an error (`max_retries`) | 5 (HTTP: the step's `retries`, 3) | Dataverse, F&O, Business Central, HTTP, OAuth |
| Retries when throttled (`max_throttle_retries`) | 10 (HTTP: counted with the other retries) | Dataverse, F&O, Business Central, HTTP, OAuth |
| Longest wait between retries (`max_backoff`) | 30 seconds | Dataverse, F&O, Business Central, HTTP, OAuth |
| Wait out an outage for (`outage_wait`) | 600 seconds (HTTP: 0) | Dataverse, F&O, Business Central, HTTP, OAuth |

The same settings in `profiles.yaml` (or `connections.yaml`), or with `d365 profile set NAME --max-parallel 6 --fixed --batch-size 100 --requests-per-minute 600`:

```yaml
profiles:
  contoso-prod:
    url: https://contoso.crm.dynamics.com
    pacing:
      max_parallel: 6
      adaptive: false        # always 6 at a time
      batch_size: 100
      requests_per_minute: 600
      outage_wait: 900
```

**Which setting wins**, field by field:

1. what the job itself sets: a destination's `batch_size` or `concurrency`, a source's `concurrency`, an HTTP step's `retries`, the job's `resilience:` block;
2. then the connection's throttling and retries;
3. then the defaults above.

A job that leaves out a batch size or concurrency uses the connection's. Pacing never changes what may be written: a read-only environment stays read-only.

Each Dataverse destination writes the pace it used to `run.log` and its write log, e.g. `pace: auto from 4 up to 8 parallel, batches of 200, at most 600 requests a minute`.

**For a busy production environment**, prefer a fixed, modest pace over automatic: 4 to 8 requests at once and batches of 100 to 200, so other users and integrations keep their share of the limits. Schedule large loads for quiet hours, and give long runs a generous outage wait.

## If a run is interrupted {#interrupted}

A run ends with one of these statuses: **ok**, **completed_with_errors** (some rows failed; see the rejected rows), **failed** (an error stopped it), **stopped** (you or a signal stopped it) or **interrupted** (the process ended mid-run). Failed, stopped and interrupted runs keep their checkpoints and can be resumed:

```sh
d365 runs show 42 --trace    # where it was
d365 run job.yaml --resume 42
```

- **Closed, killed or crashed**: the next command or app start that looks at the runs finds the process gone and marks the run *interrupted*, in the run history and in the run folder (`report.json`, `progress.json`, and an `interrupted` line in `events.jsonl`). A run is never left "running" for ever.
- **Stopped by the system** (`kill`, a service manager, a container shutting down): `d365 run`, `d365 flow run`, `d365 run-all` and scheduled runs (which are `run-all`) treat SIGTERM as a stop request. The run stops at its next page, batch, step or task, closes its logs and switches business logic back on; if it is still going 60 seconds later it is cancelled (status *interrupted*). A second SIGTERM cancels it at once.
- **Flows**: a flow run stops before its next task (a job task stops at its next page or batch), and ends *stopped*, or *interrupted* when it was cancelled or killed. Resume it with `d365 flow run flow.yaml --resume 42`: tasks that finished are skipped (the journal says *done earlier* for each) and the flow continues at the first task that did not, a job task continuing its own job run where it stopped.
- **run-all**: the first SIGTERM stops the entry that is running at its next gate and starts no other; after 60 seconds, or on a second SIGTERM, it is cancelled. The orchestration ends *interrupted*; `d365 run-all --resume 42` skips the jobs and flows that finished and continues the interrupted one. The same holds for a scheduled run, since the scheduler runs `d365 run-all`.
- **Resuming** skips finished sources, steps and destination batches, continues a Dataverse source from the page after the last one staged, and sends again only the batches whose outcome wasn't recorded. Creates keep the ids of the first attempt, so a batch the service had stored before the crash is recognised and nothing is created twice.
- **Business logic** (plug-in steps, workflows, auditing) a destination switched off is switched back on however the run ends. If the process was killed before it could, the next run on that environment switches it back on first, or run `d365 runs restore-logic`.

## Tracing an incident {#trace}

Every job run and every flow run keeps an incident trace in its run folder, next to `run.log` (`flow.log` for a flow) and `report.json`:

- **`events.jsonl`**: the run's journal, one JSON object per line, written as things happen and flushed line by line, so it survives a crash. Each line has `ts` (UTC), `run_id`, `seq`, `kind` and `node` (for example `source:accounts/page:37` or `dest:load/chunk:2/batch:14`), plus details: rows, the checkpoint key and page, the retry attempt and wait, the HTTP status, the Dataverse error code, and for errors the exception type, message and traceback. Requests that failed carry the service's request id (`x-ms-service-request-id`), which Microsoft support asks for.
- **`progress.json`**: where the run is, rewritten at every page, batch and step: status, the current node and stage, the last checkpoint, rows read / written / failed so far, retries, the last error, and what the run is waiting on.
- **`report.json`**: written when the run starts (status *running*), after each source, step and destination, and at the end.
- **For a flow run** the same files describe the flow: `events.jsonl` has a line for each task that started, finished, failed, was skipped (with the reason, such as *done earlier* on a resume) or was tried again, a `job_run` line naming the job run a job task started (open that run for its own trace), and an `error` line with the exception type, message and traceback for each failed attempt; `progress.json` has `tasks` (how many top-level tasks are done, failed, skipped and not started, and which are running now) and the last error; `report.json` is written when the flow starts and after every task, so a flow that was killed shows which tasks had finished.
- **`run.log`**: the text log; each line names the node it was written at.

The run's page in the app has a **Trace** card: where the run is, its latest journal lines (or only errors, retries and warnings), tracebacks, and buttons to download `events.jsonl` and `progress.json`. On the command line:

```sh
d365 runs show 42 --trace            # where it is and the last 30 journal lines
d365 runs show 42 --trace --errors   # only errors, retries and warnings
d365 runs show 42 --trace --last 200
```

`runs show --trace` works for flow runs too, and a flow run's page has the same Trace card. A `run-all` orchestration has no folder of its own: its run page lists its jobs and flows, and each of those has its own run and trace.

If nothing progresses for 10 minutes (`stall_warning`), the run writes a warning naming what it is waiting on, for example *no progress for 10 min 02 s; waiting on GET accounts for 9 min 58 s*.

## Debugging {#debugging}

The job and flow designers can run with a debugger.

1. Turn on the **Debug** toggle in the designer. Breakpoint dots appear on the nodes (sources, steps and destinations; for flows, tasks).
2. Click a dot to set a breakpoint, then run. The run holds **before** the node.
3. The run controls bar shows where it is held and offers **Continue** (to the next breakpoint, F8), **Step** (go past this node once, F10), **Pause** (hold at the next node) and **Stop** (the run can be resumed later).
4. While it is held, open any table in the **data viewer** to see the rows a step produced so far, with filter and paging. Live row counts show on each node as the run progresses.

On the command line, a flow takes `--breakpoint` (repeatable) such as `--breakpoint task:load/import` to hold before a task. `d365 run --explain-steps` prints the SQL each step will run and stops, without reading anything from Dataverse.

After a run, the run detail page shows the timeline, the events, the checks and the reconciliation, and the working tables can be opened in the data viewer. `d365 runs show` lists history; `d365 runs prune` deletes old runs and their folders (`--older-than` days, `--dry-run` to preview).
