# Connectors

Connectors read data into a job (**sources**) or write it out (**destinations**). Some also work as file locations for flows and for the `files:` and `path:` settings. This page lists what exists.

## Sources {#sources}

| `type` | Reads | Needs |
|---|---|---|
| `dataverse` | A SQL or FetchXML query on Dataverse, streamed page by page. | Nothing extra. |
| `dataverse_changes` | Only the records that changed since the last run (Dataverse change tracking, which must be on for the table). | Nothing extra. |
| `dataverse_audit` | Audit history for a table: `attributes`, `since`, `until`, `operations`. | Nothing extra. |
| `dataverse_metadata` | Metadata as rows: `kind` is `entities`, `attributes`, `optionsets`, `relationships` or `keys`. | Nothing extra. |
| `dataverse_files` | Downloads file columns, image columns and note attachments. | Nothing extra. |
| `fo` | Finance and Operations data entities (OData). | An environment of kind `fo`. |
| `bc` | Business Central APIs and published web services. | An environment of kind `bc`. |
| `csv` | CSV files; `files:` globs several into one table. | Nothing extra. |
| `xlsx` | Excel workbooks (`sheet`, `header_row`). | Nothing extra. |
| `json` | JSON or JSON-lines files, flattened (`records` path, `separator`, `max_depth`). | Nothing extra. |
| `xml` | XML files (`records`, `namespaces`). | Nothing extra. |
| `parquet` | Parquet files. | The `parquet` extra. |
| `http` | JSON from an API, with pagination (`next_link`, `page`, `offset`) and sign-in. | Nothing extra. |
| `sqlserver` | SQL Server and Azure SQL by ODBC, with SQL login or Microsoft Entra. | The `tds` extra and the Microsoft ODBC driver. |
| `postgres` | PostgreSQL. | The `postgres` extra. |
| `mysql` | MySQL. | The `mysql` extra. |
| `oracle` | Oracle. | The `oracle` extra. |

File sources can also be zip or gzip archives (`compression`, `member`) and can read from remote locations: a `path` may be a URL such as `sftp://host/in/a.csv`, or relative to a named `connection`.

## Destinations {#destinations}

| `type` | Writes | Needs |
|---|---|---|
| `dataverse` (default) | Records: create, update, upsert, delete and message actions. | The environment must allow writes. |
| `csv`, `xlsx`, `parquet`, `xml` | Files, overwriting or appending. | `parquet` needs the `parquet` extra. |
| `sqlserver` | A SQL Server or Azure SQL table: insert, upsert or truncate and insert. | The `tds` extra and ODBC driver. |
| `postgres`, `mysql`, `oracle` | A table: insert, upsert or truncate and insert. | The matching extra. |
| `http` | POST, PUT or PATCH rows as JSON, per row or per batch. | Nothing extra. |
| `email` | A summary or one message per row, optionally with a CSV or Excel attachment. | An `smtp` data connection. |
| `fo`, `bc` | Finance and Operations or Business Central records: create, update, upsert, delete or invoke. | An environment of that kind. |

## Data connections {#data-connections}

A **data connection** is a named, reusable connection to something that is not Dataverse, kept in `connections.yaml` in the settings folder. Create and test them under **Environments** (the data connections section), or list and test them with `d365 connection list` and `d365 connection test NAME`. Each one is read-only until you allow writes (see [Read-only and writes allowed](#data-connection-writes)). Jobs and flows refer to them by `connection:`.

| Kind | For |
|---|---|
| `sqlserver` | SQL Server and Azure SQL. |
| `postgres`, `mysql`, `oracle` | Those databases. |
| `http` | A REST API: base URL and sign-in. |
| `oauth` | OAuth sign-in for APIs. |
| `sftp`, `ftp` | File transfer, including explicit FTPS. |
| `azure_blob`, `adls` | Azure Blob Storage and Data Lake Storage Gen2. |
| `s3` | Amazon S3. |
| `sharepoint` | SharePoint Online document libraries, through Microsoft Graph. |
| `smtp` | Sending mail (STARTTLS by default, or implicit TLS or none). |

The file-store kinds (`sftp`, `ftp`, `azure_blob`, `adls`, `s3`, `sharepoint`) can also be addressed by URL: `sftp://`, `ftp://`, `ftps://`, `azure://`, `abfss://`, `s3://` and `sharepoint://`.

Passwords are references to the keychain (`keychain:<service>/<name>`) or an environment variable (`env:NAME`), never plain text. HTTP and OAuth sign-in can be `oauth_client_credentials`, `oauth_refresh`, `api_key`, `basic` or `bearer`.

### Read-only and writes allowed {#data-connection-writes}

Like an environment, every data connection is **read-only** until you allow writes. While it is, a real run of a job or flow reads through it (sources, file downloads, HTTP GET requests, plain `SELECT` statements, connection tests) but sends nothing that could change data: HTTP destinations and HTTP tasks other than GET, database destinations and SQL tasks other than a single `SELECT`, email, and uploads, moves, renames and deletes on a file store are refused before anything is sent. The destination or task fails with an error that names the connection. Dry runs are not affected: they never send anything, and they say when a real run would be refused. **Validate**, the job and flow designers and the run confirmation warn about it too.

To allow writes, turn on the **Writes** switch of the connection under **Environments** (data connections section, or on its edit page) and type its name to confirm. Turning it off needs no confirmation. From a terminal:

```
d365 connection set contoso-api --allow-writes
d365 connection set contoso-api --read-only
```

In `connections.yaml` the switch is `allow_writes: true`; a read-only connection leaves the key out.

## Optional extras {#extras}

The core install covers Dataverse, Finance and Operations, Business Central, CSV, Excel, JSON, XML, HTTP, FTP, SMTP, SharePoint, zip and gzip. These libraries are optional extras. Install one with `uv sync --extra NAME` (or `pip install 'd365-data-tool[NAME]'`); `--all-extras` installs them all. A connector whose extra is missing says which one to install.

| Extra | Adds | Library |
|---|---|---|
| `parquet` | Parquet sources and destinations | pyarrow |
| `tds` | SQL Server and Azure SQL | pyodbc, plus the Microsoft ODBC driver on the computer |
| `sftp` | SFTP | paramiko |
| `azure` | Azure Blob Storage and ADLS Gen2 | azure-storage-blob, azure-storage-file-datalake |
| `s3` | Amazon S3 | boto3 |
| `postgres` | PostgreSQL | psycopg |
| `mysql` | MySQL | pymysql |
| `oracle` | Oracle | oracledb |
| `desktop` | The desktop window (`d365 desktop`) | pywebview |
