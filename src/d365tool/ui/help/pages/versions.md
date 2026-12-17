# Code view and versions

Every job and flow opens in the **Design** view (the diagram and the inspector). The **Code** tab next to it shows the same file as YAML in an editor, the way a project file opens as code in an IDE. Both views work on the one file, and every save keeps the content it replaces as a **version** you can compare and restore.

## The Code view {#code-view}

Open a job or flow and choose **Code** in the switch at the top. The editor has syntax highlighting, line numbers, folding (click the arrows in the gutter, or **Ctrl+Q**) and search (**Ctrl+F**; **Cmd+F** on a Mac).

**Suggestions.** Press **Ctrl+Space**, or start typing a key, for what fits where the cursor is. Keys and values come from the [job and flow schemas](/help/cli#cmd-d365-schema), and they follow the YAML around the cursor: inside a step's `transform:` with `type: lookup` you get the lookup's keys, after `type:` the transform, source or task types, after `action:` the destination actions, and under `options:` the write options. With an environment connected, `entity:` suggests Dataverse tables, the keys under a destination's `columns:` suggest that table's columns, and `from:` / `input:` suggest the sources and steps of the job.

**Checks as you type.** A moment after you stop typing, the file is checked with the same validators as the **Validate** button: YAML syntax, the job or flow model, then the structure checks (tables, columns, SQL, expressions). Problems show as markers in the gutter (hover for the message) and in the **Problems** panel; click one to jump to its line. For a job, **Validate** in the toolbar also checks entities, attributes and keys against the environment's metadata.

**Saving.** **Save** (**Ctrl+S**) writes the text exactly as you typed it, comments and layout included.

- A YAML syntax error blocks the save; fix it first.
- Validation errors or warnings ask for a confirmation: **Save anyway** keeps your text, so you can save work in progress.
- If the file changed since you opened it (in the Design view in another tab, or in another program), the save asks before replacing it. The other content is kept as a version either way.

> The Code view saves the file as text and never re-writes it through the model, so nothing you typed is reformatted or dropped.

## Design and Code stay in step {#sync}

Both views read the file each time you switch, so a save in one shows in the other. The Design view edits the file through a round trip that keeps comments, key order and the formatting of everything it doesn't touch. When the Code view is open and the file changes on disk, it reloads (or, with unsaved edits, asks first).

## Compiled {#compiled}

The **Compiled** panel shows what each step actually runs, read-only and following the editor: a SQL step's SQL, a transform's generated SQL (the same as `d365 run --explain-steps`), and a script step's C#, VB.NET or Python code, highlighted. For a flow it lists the SQL and script tasks and the jobs the flow runs, with a link to each job's code.

## Versions {#versions}

Every save of a job, flow or environment file keeps the previous content as a version, whatever made the change: the designer, the mapping editor, the Code view, an MCP client, an SSIS import or [re-import](/help/ssis#reimport) that overwrites a job, a bundle import, `d365 init --force`, or a restore. Script files (`.py`, `.cs`, `.vb`) saved from the [script editor](/help/jobs#script-editing) or the Scripts page, renamed there, or replaced by an import are kept the same way. Versions live in a `.d365-history` folder next to the files, so they work the same in every [project folder](/help/ssis#projects). Each version records when it was saved, its size and hash, where the change came from, and an optional tag and note. A file changed outside the app is noticed at the next save, and that content is kept too.

Open **History** in the toolbar of the Design view, or the **History** panel of the Code view, to:

- **Diff** a version against the file now, or **Compare** any two versions side by side.
- **Restore** a version. The restore is itself saved as a new version, so it can be undone the same way.
- **Tag** a version (for example `release-1.2`) and add a note. Tagged versions are never pruned.
- **Download** a version as a file.

Untagged versions beyond the retention setting are pruned, oldest first; the default keeps the last 100 per file. Change it in the History panel or with `d365 job history-keep 50`.

### Where versions are stored {#storage}

Versions live in a `.d365-history/` folder next to the files: one compressed copy per distinct content (shared by the files in the folder) and a small JSON index per file. Nothing is stored in a database, and the folder moves with the project. Writes are atomic, so an interrupted save never leaves a half-written version. If you keep the jobs folder in git, you may add `.d365-history/` to your `.gitignore`; it is not added for you.

### On the command line {#cli}

The same commands work in the `job` and `flow` groups:

```sh
d365 job history jobs/contacts.yaml
d365 job diff jobs/contacts.yaml            # the previous version against the file now
d365 job diff jobs/contacts.yaml v3 v5
d365 job restore jobs/contacts.yaml v3
d365 job tag jobs/contacts.yaml v5 release-1.2 --note "Signed off"
d365 flow history flows/nightly.flow.yaml
```

A version is named by its number (`3` or `v3`), its tag, `latest` or `previous`. MCP clients can read the history and diffs too, with the `file_history` and `file_diff` tools of the **Jobs authoring** group.

## Bundles {#bundles}

A **bundle** is a versioned zip of a jobs folder: its jobs, flows, environment files and script and SQL files, and any data files and docs you add, with a manifest of the version, the creation time and every file's role (job, flow, env, script, data or doc) and hash. Use one to hand a set of jobs, with the input files and a README they need, to another machine or environment, or to keep a release.

```sh
d365 bundle export --version 1.4.0 --folder jobs
d365 bundle export --version 1.4.0 --folder jobs --data "*.csv" --data README.md
d365 bundle show contoso-jobs-1.4.0.zip
d365 bundle import contoso-jobs-1.4.0.zip --folder jobs --dry-run
d365 bundle import contoso-jobs-1.4.0.zip --folder jobs
```

On the **Jobs** page, **Bundle** exports the folder (enter a version such as `1.0.0`) or imports a bundle, with a preview option.

### Data files and docs {#bundle-data}

By default a bundle takes only the job, flow, environment and script files. To add data files and docs:

- `--data PATTERN` (repeatable) adds the files a path or glob matches, relative to the folder: `--data "*.csv"`, `--data "input/**/*.xlsx"`, `--data README.md`.
- `--file PATH` (repeatable) takes only the files you name, of any type, instead of the whole folder.
- In the app, the export dialog's **Also include data files** list shows the CSV, Excel, JSON, XML, Parquet, text and Markdown files in the folder with their sizes; tick the ones to add.

Some files never go into a bundle, whatever you ask for: hidden files and folders (including `.d365-history/` and `.drafts/`), `logs/`, databases, keys and certificates, programs and temporary files, and files larger than the size limit (100 MB; change it with `--max-file-size`, for example `--max-file-size 250MB`). Files a pattern matched but that can't go in are skipped with a warning that lists each one and why. A file you named exactly is an error that says why: outside the folder, an excluded type, too large, or secret-like content.

On import, data files and docs are written next to the jobs like the other files. One that is already there with different content is **kept** unless you pass `--overwrite-data` (in the app, tick **Replace data files that differ**); the preview lists data files separately, including the ones it would keep. Replaced data files have no versions, so keep a copy if you need the old content.

### Secrets and safety {#bundle-safety}

Secrets never go into a bundle. Profiles, data connections and MCP settings live in your settings folder, not in the jobs folder, and are never included. A YAML, JSON or settings file whose secret-like keys (`password`, `client_secret`, `token`...) hold a literal value instead of a `keychain:` or `env:` reference is left out with a warning, as is any file holding a private key; such files are refused on import too. An import checks every hash, path and size before it writes anything, and a job, flow, environment or script file it replaces keeps its previous content as a version.
