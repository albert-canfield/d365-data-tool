# SSIS import and export

The tool can read existing SSIS projects and turn them into YAML jobs and flows, and write jobs back out as an SSIS project. On the **Jobs** page, **Import SSIS** picks a project and previews the result; or use the command line.

## What imports {#import}

```sh
d365 import ssis path/to/Project.dtproj --out jobs/imported
d365 import ssis path/to/Project.dtproj --out jobs/imported --report-only
```

`d365 ssis import` is the same command. The path can be a `.slnx`, `.dtproj`, `.dtsx` or `.ispac` file, or a folder.

For each package the import produces:

- **One job per data flow**, with its sources, transforms (derived column, conditional split, lookup, sort, merge join, aggregate, union all, data conversion, pivot, unpivot, row count and fuzzy lookup are recognised) and destinations. Dataverse source and destination components, including the KingswaySoft ones, become `dataverse` sources and destinations; flat file and Excel components become file sources and destinations.
- **A flow per control flow**: containers become sequence, for and foreach tasks, Data Flow tasks become `job` tasks that run the imported jobs, and the common tasks (Execute SQL, Execute Process, Send Mail, File System, Execute Package and Expression) become their flow equivalents. Precedence constraints become `after:` lists and event handlers become `on_error` and `on_finish`.
- **Parameters and variables** carried over as flow `params` and `vars`.
- **`report.md` and `inventory.xlsx`** in the output folder: an inventory of everything found, and what became of each part (converted, partial, to do or skipped).

Anything that cannot be converted automatically is kept in the job or flow as a `todo:` with the original logic, and a placeholder keeps its place so the file still validates. Nothing is silently dropped. Connection passwords are never copied. Open the report first; it tells you what still needs hand work.

Validate an imported job before running it: `d365 validate jobs/imported/job.yaml`.

## Where the project is saved {#destination}

In the app, the import preview has a **Save to** field. Leave it empty for a new `imported/<name>` folder inside the jobs folder, or use **Choose folder** to pick any folder: the desktop app opens the system folder dialog, and in a browser a folder browser lists the folders in your home folder (with **New folder** to make one). On the command line, `--out` is the folder.

The folder becomes a **project**: it is added to the project list on the Jobs page (see [Project folders](/help/ssis#projects)) and gets a `d365-project.yaml` settings file that records the project's name, its files folder and the SSIS project it came from.

## The files folder {#files-folder}

Packages are full of paths on the machine they were built on, such as `C:\Contoso\Exports\orders.csv` or `\\fileserver\share\in.csv`. The import points them all into the project's **files folder** (`files` by default), relative to each job:

- flat file and Excel sources and destinations, File System tasks and foreach loops get paths such as `files/orders.csv` (`../files/orders.csv` for a job in a package's own folder);
- script components and Script Tasks get a `path_map` that sends each hard-coded folder to the files folder (see [Path mapping](/help/ssis#path-map)).

The folder is created by the import; copy the files the jobs read into it. Choose another folder inside the project with **Files folder** on the import preview, `--files-folder` on the command line, or `files_folder:` in `d365-project.yaml`. `files_folder: .` keeps the files next to the job files, as imports did before. The files folder is always inside the project: nothing is written outside it unless you map a folder elsewhere yourself.

```sh
d365 ssis import path/to/Project.dtproj --out ~/Projects/Contoso --files-folder files
```

## Path mapping {#path-map}

A script step's code keeps its hard-coded Windows paths; at run time each one is looked up in the step's `path_map` (Windows folder to local folder, relative to the job file) and read or written there. A path whose folder is not mapped fails with a message naming it.

Open a script step (C#, VB.NET or Python) and look at **Files & folders** in the inspector:

- every Windows path found in the code (drive letters and `\\server\share` paths), with the local file it is read from or written to after mapping, and an **unmapped** badge for the ones that are not covered (**Map** adds a row that sends its folder to the files folder);
- the path map rows, each with a folder picker. The picker stays inside the project; tick **Allow folders outside the project** to map a folder elsewhere on purpose.

**Save** writes the path map to the job, and the previous content is kept as a version. Flat file sources and destinations show their folder in the same section, with **Change folder** to move the path to another folder (the file name stays).

```yaml
script:
  language: csharp
  path_map:
    'C:\Contoso\Exports\': files
    '\\fileserver\share\': files/shared
```

In Python script code, `ctx.path(p)` applies the same mapping to a path, and `ctx.open_file(p)` opens the mapped file.

## Project folders {#projects}

The Jobs page works in one folder at a time: the jobs folder, or a **project folder** picked in the switcher at the top. **Projects** lists every project with its folder, job and flow counts and when it was last opened. From there you can:

- **Add an existing folder** (a folder of jobs and flows anywhere on disk: in a browser, folders in your home folder; in the desktop app, any folder picked in the system dialog);
- **Remove** a project from the list (its folder and files are never deleted);
- **Reveal** the folder in Finder or Explorer (desktop app);
- change its **Settings**: the name, the files folder and the default environment for new jobs, kept in `d365-project.yaml`.

New jobs and flows are created in the project shown. The designer, the Code view, runs and schedules work the same for jobs in any project folder. Only folders on the list can be opened.

```sh
d365 project list
d365 project add ~/Projects/Contoso --name "Contoso"
d365 project show contoso-1a2b3c
d365 project remove contoso-1a2b3c
```

## Re-import from SSIS {#reimport}

When the SSIS project changes, import it again into the same folder: **Re-import from SSIS** on the Jobs page (shown for a project that was imported), or `d365 project reimport <project>`. The source recorded in `d365-project.yaml` is read again and the jobs, flows, scripts and report are rewritten in place. Afterwards a summary lists what was added, what changed and what stayed the same.

- Job, flow and script files that change keep their previous content as a version (see [Versions](/help/versions#versions)), so your edits can be compared and copied back.
- Files the import does not write, such as data files in the files folder or jobs you added, are left alone.
- If the SSIS project has moved, import it again from its new place into the same folder.

## Script components and tasks {#scripts}

SSIS Script Components and Script Tasks come across as `script:` steps (or script tasks in a flow) with the code recovered from the package. Three things can happen to the code:

- **C# and VB.NET run as they are.** The code is compiled and run by a compatibility host that needs a .NET runtime, version 8 or later. `d365 script check` tells you whether .NET is installed and the host is built, and `d365 script compile` compiles a step and lists the diagnostics.
- **C# and VB.NET can be converted to Python** (below), which needs no .NET.
- **Python scripts** run in a separate process, per row or over the whole table.

Scripts are trusted local code and run with the same permissions as the tool, including file and network access. Run only scripts you trust.

## The C# and VB.NET to Python converter {#converter}

```sh
d365 script convert jobs/imported/load.yaml --step transform_rows --dry-run
d365 script convert jobs/imported/load.yaml --step transform_rows
d365 script compare jobs/imported/load.yaml --step transform_rows --sample 1000
d365 script revert  jobs/imported/load.yaml --step transform_rows
d365 script convert-file Script.cs --out script.py
d365 script convert-file ScriptMain.vb --out script.py
```

The converter translates the common subset of Script Component and Script Task code: `PreExecute` becomes `setup(ctx)`, `Input0_ProcessInputRow` becomes `process(row, ctx)`, `CreateNewOutputRows` becomes `create_rows(ctx)`, `PostExecute` becomes `finish(ctx)`, and a Script Task's `Main` becomes `process(rows, ctx)`. `Row.X` becomes `row["X"]`, `Variables.X` and `Dts.Variables` become `ctx.vars`, and file access goes through `ctx.open_file` and `ctx.write_file`.

What it cannot convert stays in the Python as a `# TODO(C#): <original line>` comment and is counted in the report, which also suggests built-in transforms for patterns it recognises. The converted step keeps the C# under `original:`.

VB.NET converts the same way and gives the same kind of Python, with `# TODO(VB): <original line>` for what it cannot convert (the line numbers are those of the VB.NET code). It covers what SSIS VB.NET scripts usually contain: `Dim` / `Const` and fields, `Sub` / `Function`, `If` / `ElseIf` (also on one line), `For ... To ... Step`, `For Each`, `While`, `Do ... Loop While / Until`, `Select Case` (values, `To` ranges, `Is >`), `Try` / `Catch` / `Finally`, `Using`, `Exit` / `Continue`, `&` concatenation, line continuations, the string, conversion and date functions (`Left`, `Right`, `Mid`, `Len`, `InStr`, `Replace`, `Trim`, `UCase`, `LCase`, `CInt`, `CDbl`, `CStr`, `CDate`, `IsNothing`, `IsDBNull`, `IsNumeric`, `Format`, `DateAdd`, ...), `Row.Column` / `Row.Column_IsNull`, `Me.Variables` / `Dts.Variables(...)` and `ComponentMetaData.FireInformation` / `FireError`. `With` blocks, `ReDim`, `On Error` / `GoTo`, `Like` and properties with bodies are left as TODOs.

- `d365 script compare` runs the C# (or VB.NET) and the Python version on the same rows (sample rows from the job's source, or a CSV with `--input`) and shows the differences, so you can check the conversion before relying on it.
- `d365 script revert` switches a step back to its original C# or VB.NET.

## Export {#export}

```sh
d365 ssis export jobs/imported --out export/ --project-name "Data Loads"
```

Export writes jobs as an SSIS solution and project, with its packages, parameters and a shared connection manager, using KingswaySoft and standard components. Flow files export as control flows. Options: `--single-package` (one package with a data flow per job), `--profile` (whose URL goes in the connection manager), `--file-root` (the Windows folder for relative file paths) and `--connection-name`. Connection passwords are never copied.
