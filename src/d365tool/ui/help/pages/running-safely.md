# Running safely

Loads can touch a lot of records. These are the tools for knowing what a run will do before it does it, stopping bad data from getting through, proving the result afterwards, and recovering when a run is interrupted.

## Dry runs {#dry-run}

A **dry run** reads every source, runs every step and plans every destination, but writes nothing. For each destination it reports how many rows would be created, updated, skipped or rejected, with samples and any validation problems.

```sh
d365 run job.yaml --dry-run
d365 flow run flow.yaml --env uat --dry-run
d365 load contacts.csv --entity contact --action upsert --match-fields emailaddress1 --dry-run
```

In the app, the job designer's **Dry run** does the same, and the result is saved as a run you can open. **Run...** does a dry run first and then asks before writing; on a read-only environment only **Dry run** is offered. The run folder holds `dryrun.md`, a readable report. A dry run works on a read-only environment, and quality checks run in it (they report and carry on, rather than stopping).

A dry run can't write, whatever the environment allows: for as long as it runs, every connection it uses (the job's own, any destination's `profile:`, Finance & Operations and Business Central) refuses anything that changes data, and plug-in steps, workflows and auditing are never switched off. Reads still work, including `$batch` requests made only of reads.

Other guards on a real run:

- `--max-records N` refuses to write more than N records per destination.
- `--strict` turns safety warnings (for example an upsert whose key column has empty values) into errors.
- A job marked `enabled: false` will not run unless you pass `--force`.
- Without `--yes`, a real run asks for confirmation. In the app a confirmation dialog appears first.
- The confirmation names what will be written and where: one line per Dataverse, Finance & Operations or Business Central destination, with the planned counts by action (for a flow, which has no plan yet, each job task's destinations and their action), grouped by the environment written to:

  ```text
  This run will write to Dataverse:
   • account: 1,234 updates, 5 creates — environment contoso-uat.crm.dynamics.com, profile uat
   • contact: 12 creates — environment contoso-test.crm.dynamics.com, profile test
  ```

  A flow's job task whose job writes only local files is listed as **local files only**. When a profile written to is read-only, the confirmation says which one needs writes switched on and doesn't offer to run.
- `d365 validate job.yaml` checks a job against live metadata (read-only); `--offline` checks structure only.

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

The run report says **local only**, the run log lists every change file written, reconciliation works as usual, and the run folder holds `localonly.md`, a readable summary like a dry run's `dryrun.md`. In the app the job shows a **Local files only** badge, **Run (local files only)** runs straight away (there is nothing to confirm), and the run lists its change files to download. A flow shows the badge on the job tasks whose job is local only.

## Change files on every run {#change-files}

`change_files: true` keeps a change file for every run of a job, not only local-only ones. Each Dataverse, Finance & Operations and Business Central destination writes one to `changes_folder`:

```yaml
job: contoso-price-fix
change_files: true
changes_folder: ./output/changes   # the default; relative to the job file
```

- **A dry run** writes the proposed changes to `<job> - <destination> (dry run).csv`, in the same layout as a local-only run's change file (rows that would not be sent go to `<job> - <destination> (dry run) - rejected.csv`). Nothing is written to the environment.
- **A real run** writes what was sent to `<job> - <destination>.csv`: the same columns plus `result` (`ok`, `failed`, `not_sent`, `skipped`, `unchanged`) and `error` for each row. A create's primary key is the id of the record made.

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

Every write run keeps a folder of files: `operations.csv` (one row per record: what was done and the outcome), `rejected.csv` (rows that failed, in a shape you can fix and run again), `summary.csv` and a readable `run.log`.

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

Resuming and retrying are safe because each batch's outcome and its checkpoint are stored together, and because new records get ids derived from the run and the row (`deterministic_ids`, on by default when the primary key is not mapped). If a create is sent again after a lost response, Dataverse sees an id that already exists, and the tool recognises the row as already done instead of making a second record. Updates, upserts and deletes are naturally repeatable. Where throttling or a transient error occurs, the tool backs off and retries, and `concurrency: auto` adapts to the limits the service reports.

## Debugging {#debugging}

The job and flow designers can run with a debugger.

1. Turn on the **Debug** toggle in the designer. Breakpoint dots appear on the nodes (sources, steps and destinations; for flows, tasks).
2. Click a dot to set a breakpoint, then run. The run holds **before** the node.
3. The run controls bar shows where it is held and offers **Continue** (to the next breakpoint, F8), **Step** (go past this node once, F10), **Pause** (hold at the next node) and **Stop** (the run can be resumed later).
4. While it is held, open any table in the **data viewer** to see the rows a step produced so far, with filter and paging. Live row counts show on each node as the run progresses.

On the command line, a flow takes `--breakpoint` (repeatable) such as `--breakpoint task:load/import` to hold before a task. `d365 run --explain-steps` prints the SQL each step will run and stops, without reading anything from Dataverse.

After a run, the run detail page shows the timeline, the events, the checks and the reconciliation, and the working tables can be opened in the data viewer. `d365 runs show` lists history; `d365 runs prune` deletes old runs and their folders (`--older-than` days, `--dry-run` to preview).
