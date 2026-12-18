# Flows

A **flow** orchestrates jobs and other tasks: run this job, then that one; loop over files; branch on a result; run things in parallel; clean up when something fails. A flow is a YAML file with a `flow:` name instead of a `job:` name. Design one under **Jobs** (flows open in the flow designer) and run it from the app or with `d365 flow run`.

```yaml
flow: contoso-nightly
params:
  region: {type: str, default: north, required: true}
vars:
  loaded: 0
tasks:
  - name: import
    type: job
    job: jobs/load-contacts.yaml
    vars: {region: "{region}"}
    set: {loaded: rows_written}
  - name: report
    type: if
    condition: "@loaded > 0"
    then:
      - {name: tell, type: mail, connection: smtp, to: ops@contoso.example.invalid, subject: "Loaded {loaded}"}
on_error:
  - {name: alert, type: fail, message: "Nightly load failed at {error_task}"}
```

The top-level keys are `flow`, `description`, `profile` (the default environment for job tasks), `enabled`, `params`, `vars`, `tasks`, the three handler lists `on_error`, `on_success` and `on_finish`, and `todo`.

## Containers {#containers}

Containers hold other tasks in a `tasks:` list.

| Type | Does |
|---|---|
| `sequence` | A group of tasks. Useful to give a set of tasks one precedence rule, retry or handler. |
| `foreach` | Runs its tasks once per file, row, list item or number. |
| `for` | `init`, then while `condition` holds: run the tasks, then `increment`. |
| `if` | Runs `then` when `condition` holds, else `else`. |
| `parallel` | Runs its tasks at the same time; fails if any of them failed. `max_concurrency` limits how many at once. |

```yaml
- name: each_file
  type: foreach
  over: {files: "input/*.csv"}
  as: file
  tasks:
    - {name: load, type: job, job: jobs/load-file.yaml, vars: {path: "{file}"}}
```

`foreach` walks exactly one of these under `over:`: `files` (a glob, local or on a file-store `connection`), `items` (a fixed list), `range` (`[from, to]` or `[from, to, step]`, with `to` included), `query` (a SELECT on a database `connection`, rows walked) or `source` (a file source definition whose rows are walked). `as` names the loop variable (default `item`; a row is an object, `{row.col}`), `columns` copies row columns into flow variables, and `max_iterations` (default 100000) fails a runaway loop. `for` has the same `max_iterations`.

```yaml
- name: countdown
  type: for
  init: {n: 3}
  condition: "@n > 0"
  increment: {n: "@n - 1"}
  tasks:
    - {name: tick, type: wait, seconds: 1}
```

## Task types {#task-types}

Every task has a `name` (unique among its siblings; letters, digits, `_`, `.` and `-`) and a `type`.

| Type | Does | Key settings |
|---|---|---|
| `job` | Runs a job file. | `job`, `vars`, `profile`, `dry_run`, `set` (flow variables from `status`, `run_id`, `rows_read`, `rows_written` or `rows_failed`) |
| `file` | File system action. | `action`: `copy`, `move`, `rename`, `delete`, `mkdir`, `zip` or `unzip`; `path`, `to`, `connection`, `if_exists`, `if_missing`, `result_var` |
| `mail` | Sends mail through an SMTP data connection. | `connection`, `to`, `cc`, `bcc`, `subject`, `body`, `html`, `attach` |
| `process` | Runs a program. | `command`, `args`, `cwd`, `env`, `success_codes`, `stdout_var`, `exit_code_var` |
| `sql` | Runs SQL on a database data connection. | `connection`, `query`, `params`, `result` (`none`, `scalar`, `row`, `rows` or `row_count`), `result_var` |
| `http` | Makes a web request. | `method`, `url`, `connection`, `headers`, `body` or `json`, `success_codes`, `result_var`, `status_var` |
| `set` | Sets a variable. | `var`, and one of `expression` or `value` |
| `wait` | Waits. | One of `seconds` or `until_file` (with `poll`) |
| `script` | Runs code in a separate process. | `language` (`python`, `csharp`, `vb`), `code` or `file` |
| `fail` | Fails the flow with a message. | `message` |
| `succeed` | Ends the whole flow here, successfully. | `message` |

Plus the five containers above. Text settings take `{name}` placeholders filled from flow variables. In a Python script task, `def process(rows, ctx)` receives one row holding the flow's variables and returns a dict of variables to change. C# and VB.NET script tasks are SSIS Script Task code (`ScriptMain.Main`).

Settings that apply to any task:

| Setting | Does |
|---|---|
| `enabled: false` | The task is skipped and counts as success. |
| `retry` | `attempts` (tries in total), `delay` (seconds before the first retry) and `backoff` (multiplier for each further delay). |
| `timeout` | Seconds before an attempt is stopped. |
| `continue_on_error` | A failure does not fail the container; later tasks still run. |
| `after`, `after_mode` | Precedence; see below. |
| `on_error`, `on_success`, `on_finish` | Event handlers; see below. |

## Precedence constraints {#precedence}

By default each task in a list runs after the previous one **succeeded**. `after:` changes that. It names sibling tasks to wait for and how each must have ended:

- `on: success` (the default), `failure` or `completion` (either).
- `when:` an extra expression that must be true, for example `@loaded > 0`.

A constraint can be written short as `"task:failure"`. `after_mode` is `all` (every constraint must hold, the default) or `any` (one is enough). An empty `after: []` starts the task when its container starts, which is how tasks run side by side without a `parallel` container.

```yaml
tasks:
  - {name: extract, type: job, job: jobs/extract.yaml}
  - {name: load, type: job, job: jobs/load.yaml, after: ["extract:success"]}
  - name: cleanup
    type: file
    action: delete
    path: work/*.tmp
    after:
      - {task: load, on: completion}
```

## Event handlers {#handlers}

A task or the whole flow can run extra tasks when something ends:

- `on_error`: when it failed.
- `on_success`: when it succeeded.
- `on_finish`: either way.

Handlers can read the built-in variables `error_task` and `error_message`. A flow-level `on_error` is the place to send an alert.

## Variables and expressions {#variables}

`vars` are the flow's working variables; `params` are its inputs. Both take a `type` (`str`, `int`, `float`, `bool`, `date`, `datetime`, `list` or `any`), a `default` and a `description`. `name: value` is short for a default. Expressions read a variable as `@name`. Built-in variables: `flow_name`, `run_id`, `env`, `dry_run`, `error_task` and `error_message`.

## Parameters per environment {#parameters}

A parameter with `required: true` makes the run fail without a value. Values come, in this order of strength, from `--var name=value` on the command line, from the environment file, and from the parameter's `default`.

An environment file is `environments/<env>.yaml` in the flow's folder (or up to three folders above):

```yaml
profile: prod
params:
  region: north
flows:
  contoso-nightly:
    region: south
```

`params` apply to every flow, and `flows.<flow name>` overrides them for one flow. `profile` is the Dataverse environment job tasks use. Choose the file with `d365 flow run FLOW --env prod`, with the environment picker when running from the app, or `--env` on a schedule (see [Scheduling](/help/scheduling)).

## Running and checking {#running}

```sh
d365 flow validate flows/nightly.yaml --env uat
d365 flow run flows/nightly.yaml --env uat --dry-run
d365 flow run flows/nightly.yaml --env prod
d365 flow run flows/nightly.yaml --env prod --resume 42
```

`flow validate` checks task names, precedence (unknown tasks and cycles), expressions, variables, data connections and job files; `--offline` skips connections and job files. `--dry-run` makes every job task a dry run. In a flow dry run, a job task that reads a file an earlier job task writes reads that task's dry-run copy instead of the real file, so the whole flow is a true dry run with fresh data: set `dry_run_copy: true` on the file destinations a later task reads (see [Dry runs](/help/running-safely#dry-run)). A failed or stopped flow continues from its first unfinished task with `--resume RUN_ID`. `--breakpoint task:load/import` holds before a node, as the designer's breakpoints do; see [Running safely](/help/running-safely#debugging).

One real run of a flow runs at a time: a second run of the same flow file on the same profile, with the same environment and `--var` values, is refused while the first is running, whether it starts from the command line, the app or a schedule. The message names the run that is going (its run id, process id and computer); wait for it to finish or stop it first. Dry runs are not held back, and the hold ends with the run however it ends, including when the process is stopped or crashes. Each job in the flow is also held to one real run at a time, as it is when it runs on its own.
