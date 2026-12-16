# Solutions

The **Solutions** page (under **Data** in the sidebar) shows the solutions installed in an environment, compares them across environments, and exports, checks, imports and publishes them. The same things are available on the command line as `d365 solution ...`.

Reading solutions, comparing and exporting never change anything. Importing, publishing and changing a version do, so they are guarded like every other write in the app (see [Changes are guarded](#guards)).

## The solution list {#list}

Pick the environment with the environment switcher at the top. The table lists each solution's display name, unique name, version, publisher (with its customization prefix), whether it is managed or unmanaged, when it was installed and last modified, and its description. Type in **Filter solutions** to narrow the list; click a column heading to sort.

System and Microsoft solutions (the Default, Active and Basic solutions, hidden ones, and those from Microsoft publishers) are hidden until you tick **Show system and Microsoft solutions**.

```sh
d365 solution list -p dev
d365 solution list -p dev --all --search contoso --json
```

## Comparing environments {#compare}

**Compare environments** puts two to four environments side by side: one row per solution, one column per environment, with the version in each. Pick the environments in the order you promote them, for example dev, test and production.

Each version is compared with the newest one found:

| Badge | Means |
|---|---|
| **same** | Every environment has this version. |
| **newest** | This environment has the newest version of several. |
| **older** | An older version than the newest one. |
| **missing** | Not installed in this environment. |

Tick **Only solutions that differ** to hide the ones that match everywhere.

**Compare one solution's components** lists what is only in one of two environments, grouped by type (tables, forms, web resources and so on). Components match by id, which imported components keep, or by type and name. The **Components** button on a row of the version table fills it in for the first two environments.

```sh
d365 solution compare -p dev -p test -p prod --differs
d365 solution compare -p dev -p test --solution ContosoCore
```

## Solution details {#detail}

Click a solution to open it. **Components** groups everything in the solution by type: tables, columns, relationships and keys, forms, views and charts, choices, web resources, plug-ins and their steps, processes and cloud flows, security roles, environment variables, connection references, and apps. Names come from the solution component summary; where that is not available the app reads the solution's component list and looks up names that are quick to find (columns then show their id only).

**Environment variables** shows each variable's type, its current value in this environment and its default value. **Secret values are never read or shown**: a secret-type variable only says that it is a secret. Credentials inside URLs (flow trigger signatures, SAS tokens, function keys such as `sig=` or `code=`) are shown as `***`. **Connection references** shows the connector of each and whether a connection is set.

**Dependencies for uninstall** lists what in the environment would stop you removing the solution. It is read-only; nothing is uninstalled.

```sh
d365 solution show ContosoCore -p test --dependencies
d365 solution components ContosoCore -p test --group forms
```

## Export {#export}

On a solution's page, **Export** saves it as a .zip:

- **Managed** or **Unmanaged**. Managed packages go to test and production; unmanaged ones to another development environment or source control.
- **Save to folder**: the file is named like `ContosoCore_1_0_0_4_managed.zip`. When the export finishes you can also **Download** it.
- **Export as a background job** uses the asynchronous export, for large solutions that would otherwise time out. Progress is shown while it runs.
- **Organization settings to include**: auto-numbering, calendar, customization, email tracking, general, marketing, Outlook synchronization, relationship roles, ISV config and sales.
- **Change the version first** sets a new version on the solution before exporting it. That changes the solution, so it needs writes allowed and the typed confirmation.

```sh
d365 solution export ContosoCore -p dev --managed -o ./releases
d365 solution export ContosoCore -p dev --async --setting autonumbering --setting general
d365 solution export ContosoCore -p dev --bump-version auto --yes
```

## Import and upgrade {#import}

**Import** works in two steps.

1. **Check (dry run).** Choose the .zip. The app stages it in the target environment and shows the solution's name, version and package type, a **version check** against what is installed (new install, upgrade, the same version, or an older version, which Dataverse refuses for managed solutions), the validation results, and any **missing dependencies** with the solution each one comes from. Nothing is imported.
2. **Import.** Choose how:
   - **Update** replaces the existing solution in place and keeps components no longer in it.
   - **Stage for upgrade** imports a holding solution. Tick **Apply the upgrade right after a holding import** to apply it at once; otherwise apply it later.
   - **Upgrade** stages and applies the upgrade in one step, removing components no longer in the solution.

   Then choose whether to **activate processes and flows**, **overwrite unmanaged customizations**, and **convert unmanaged components to managed**.

While the import runs the app shows its progress. When it ends you see the **import job log**: every failure and warning with its message, and the full formatted results to download. The import keeps running in the environment if you close the page.

On the command line `d365 solution import` stages only, unless you add `--execute`:

```sh
d365 solution stage ContosoCore_1_0_0_4_managed.zip -p test
d365 solution import ContosoCore_1_0_0_4_managed.zip -p test
d365 solution import ContosoCore_1_0_0_4_managed.zip -p test --execute --mode upgrade
d365 solution import ContosoCore_1_0_0_4_managed.zip -p test --execute --mode holding --apply-upgrade --yes
```

`--force` imports even when staging found missing dependencies or errors.

## Publish all customizations {#publish}

**Publish all customizations** on the Solutions page makes every unpublished change to forms, views, site maps and other components live for all users, like the publish button in the maker portal. It is guarded the same way as an import.

```sh
d365 solution publish -p dev            # says what it would do
d365 solution publish -p dev --execute
```

## Changes are guarded {#guards}

Importing, publishing and changing a solution's version:

- are refused while the environment is **read-only**. Allow writes on the **Environments** page first (or set `allow_writes: true` on the profile);
- ask you to **type the environment's name** to confirm. On the command line you are asked for it, or `--yes` confirms;
- on an environment whose type is **Production** (set on the Environments page, or guessed from its name) also need you to tick **I mean to change the Production environment**, or on the command line `--production`, even with `--yes`.

Checking a file (staging) uploads it to the environment's staging area, so it also needs writes allowed: a read-only environment refuses every request that could change anything, including this one.

## Run history {#history}

Every export, check, import and publish is recorded under **Runs** for the environment, with its outcome: kinds `solution_export`, `solution_import` (a check shows as a dry run) and `solution_publish`. A failed import records the error and the import job id.
