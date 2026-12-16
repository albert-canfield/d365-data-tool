# Scheduling

A **schedule** runs a set of jobs or flows on a cron timetable using the operating system's own scheduler, so it runs even when the app is closed. Create schedules on the **Schedules** page or with `d365 schedule`.

## Create a schedule {#create}

```sh
d365 schedule add nightly --jobs jobs/ --cron "0 2 * * *" --profile prod
d365 schedule list
d365 schedule show nightly
d365 schedule run nightly --dry-run
d365 schedule remove nightly
```

A schedule has a name (letters, digits, `.`, `_`, `-`), one or more `--jobs` (folders or files, repeatable), a five-field `--cron` expression, and optionally a `--profile` (the environment) and `--notify-file` (a YAML file with `notify:` webhook or email settings). A schedule that includes flows can name an environment with `env`, which supplies the flow parameters from `environments/<env>.yaml`.

`schedule show` prints the next run times and the exact command the scheduler will run. `--dry-install` prints what would be installed and changes nothing. `schedule run` runs the schedule now with the same command, lock and log as the scheduler would, which is the best way to test one. The page shows the same details, a readiness checklist and the log of past runs.

What the scheduler runs is `d365 run-all`: the jobs execute in dependency order (the `after:` list of each job), flows are included, and a failed job holds back only the jobs that depend on it when `--continue-on-error` is set.

## Per operating system {#per-os}

| System | Installed as | Notes |
|---|---|---|
| macOS | A launchd **LaunchAgent** in `~/Library/LaunchAgents`, labelled `io.d365tool.<name>`. | Runs while you are signed in and the login keychain is unlocked. |
| Linux | An entry in your **user crontab**. | cron runs whether or not you are signed in, but the desktop keyring is locked then. cron cannot wake a sleeping computer. |
| Windows | A **Task Scheduler** task in a `d365tool` folder, created with `schtasks`. | `--unattended` and `--wake` are available; see below. |

The same command is used on every system, and the files the scheduler writes contain no secrets: only the settings folder, environment and file names. Secrets stay in the keychain or a certificate file and are resolved when the job runs. A schedule that would put something that looks like a secret into those files is refused.

## Locks and overlap {#locks}

Each schedule takes a lock file while it runs, so a run that is still going when the next one is due does not overlap it: the second exits with status 3. A lock left behind by a crashed run (the process is gone, or the lock is more than 12 hours old) is taken over.

## Unattended runs {#unattended}

An unattended run happens while nobody is signed in. Interactive sign-in (browser or device code) and the keyring are not available then, so the environment must use a sign-in that needs neither:

- `service-principal-cert`: a service principal with a certificate file that has no keyring-stored password (keep the file readable only by its owner).
- `managed-identity`, on a machine in Azure.
- `workload-identity`, with a federated token file.

The service principal needs an application user in the environment with a security role.

**Windows.** `--unattended` registers the task as "run whether the user is signed in or not" (logon type S4U). It needs no stored password, and it needs the "Log on as a batch job" right, which administrators have and IT can grant. `--wake` wakes the computer for each run.

**macOS.** A LaunchAgent only runs while you are signed in. Running signed out needs an administrator to install the job as a LaunchDaemon, which the tool describes but does not do. Waking the Mac needs `pmset repeat`, also run by an administrator.

**Linux.** cron runs signed out, subject to the sign-in rule above.

For servers and pipelines, profiles can be supplied from environment variables (`D365TOOL_PROFILE_<NAME>_URL`, `_AUTH`, `_TENANT`, `_CLIENT_ID`, `_CLIENT_SECRET` and so on) so no secret touches disk, and the repository's `deploy/` folder has a Dockerfile and templates for Azure Container Apps jobs, Azure Pipelines and GitHub Actions.

## Notifications and housekeeping {#notify}

`--notify-file` points to a YAML file with a `notify:` section; the run sends a webhook or an email when it finishes. Run history is kept per environment for a number of days (`retention_days`, 90 by default); `d365 runs prune --older-than DAYS` removes older runs and their log folders.
