# Overview

D365 Data Tools queries Dynamics 365 and Dataverse with SQL or FetchXML, and runs repeatable data loads called **jobs**, orchestrated by **flows**. It runs as a desktop app, a local web UI (`d365 ui`) or a command line (`d365`).

This guide describes what the tool does today. Use the search box on the left to find a topic, or start with the page that matches your task.

## Where to start {#where-to-start}

| I want to | Read |
|---|---|
| Install the app and connect to an environment | [Getting started](/help/getting-started) |
| Look at data, or export a result | [Queries](/help/queries) |
| Load, update or delete records from files or other systems | [Jobs](/help/jobs) |
| Run jobs in order, in loops, with branches and retries | [Flows](/help/flows) |
| Be sure a load will not do harm, and recover when it stops | [Running safely](/help/running-safely) |
| Read from or write to files, databases, storage and APIs | [Connectors](/help/connectors) |
| Run jobs every night | [Scheduling](/help/scheduling) |
| Bring existing SSIS packages across | [SSIS import and export](/help/ssis) |
| Let an MCP client read or change data under your control | [MCP server](/help/mcp) |
| Script it from a terminal | [CLI reference](/help/cli) |

## The parts of the app {#parts}

The left-hand navigation groups the app like this:

- **Data**: Explorer (tables, columns, keys, relationships), SQL Query and the FetchXML Builder.
- **Automate**: Jobs (the designer), New Load (a wizard for a first load), Runs (history, live progress, the debugger) and Schedules.
- **Integrations**: MCP and the MCP log.
- **Environments** and **Help** at the bottom.

Every page that talks to Dataverse works against the environment chosen in the environment switcher.

## Conventions used in this guide {#conventions}

- Examples use made-up names such as `contoso-load` and `https://contoso.example.invalid`.
- YAML examples are fragments of a job or flow file. Indentation matters.
- A **table** in a job means a table in the run's local working database (SQLite). Sources, steps and named destinations each make one, and later steps read them by name.

> Nothing changes in an environment until you allow writes on it. Reading, querying, dry runs and validation never write.

## Help on a form {#field-help}

Form fields have a short line of help under the label. Fields that take a format also have a **?** button that shows the accepted format with examples you can insert, and a link back to the matching part of this guide. In the SQL and FetchXML editors, **Syntax help** opens a searchable cheat sheet beside the editor; the same sheets are under [Cheat sheets and shortcuts](/help/reference).

## About {#about}

D365 Data Tools is free software under the AGPL-3.0-or-later licence (see [Licence](#licence) below); its source code is at https://github.com/albert-canfield/d365-data-tool. It is an independent open-source project. It is not affiliated with, sponsored or endorsed by Microsoft. Microsoft, Dynamics 365, Dataverse and Power Platform are trademarks of the Microsoft group of companies. The settings and data folders in use are listed under [Cheat sheets and shortcuts](/help/reference#about).

## Licence {#licence}

D365 Data Tools is free software under the GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later).

- **Use it freely**, at work or at home, for any purpose. Using it unchanged puts no obligations on you.
- **Change it freely.** If you share a changed version, as a download or as a service people use over a network, you must share its source code under the same licence.
- **No closed versions.** It can't be turned into proprietary software.

The licence text (the LICENSE file in the source code) is the authority; this summary isn't legal advice. Versions up to and including 0.1.0 were released under the Apache License 2.0. Forks should use a different name.
