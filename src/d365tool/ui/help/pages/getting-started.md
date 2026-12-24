# Getting started

## Install {#install}

**Desktop app.** Download the installer for your system from the project's latest release page: a `.dmg` for macOS (Apple Silicon or Intel) or a `Setup.exe` for Windows 10/11. The builds are not code-signed yet, so the first launch needs one extra step. On macOS, quit any running copy, drag the new app to Applications (replacing the old one) and open it; when macOS says it can't check the app, open **System Settings → Privacy & Security** and click **Open Anyway** next to "D365 Data Tools" (or run `xattr -dr com.apple.quarantine "/Applications/D365 Data Tools.app"` once in Terminal). On Windows, choose **More info** then **Run anyway** if SmartScreen asks.

**From source**, with Python 3.12 or later and [uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/albert-canfield/d365-data-tool.git
cd d365-data-tool
uv sync --all-extras
uv run d365 ui
```

`d365 ui` serves the app on `127.0.0.1:8765` and opens your browser (`--port` changes the port, `--no-browser` skips opening it). `d365 desktop` opens the same app in its own window.

`--all-extras` also installs the optional connector libraries; see [Connectors](/help/connectors#extras) for which connector needs which.

## Updates {#updates}

The desktop app checks the project's releases when it starts (at most once a day) and from **Check for Updates…** in the app menu (the **File** menu on Windows). When a newer version is out, a panel in the corner says so and offers **Update and restart**, **Later** or **Skip this version**; nothing is downloaded until you choose to update.

**Update and restart** downloads the file for your system, checks it against the checksums published with the release, installs it and opens the new version. On macOS the app replaces itself where it is (normally Applications); on Windows the installer runs silently and starts the app again. If a job is running, finish it first. If anything goes wrong (no connection, a checksum that doesn't match, a folder your account can't change), the panel says why, your current version stays as it was, and **Open release page** lets you download the new version by hand. On macOS, open the app from Applications rather than straight from the disk image, or it can't update itself.

To stop the check on start, set `"check_updates": false` in `desktop/settings.json` in the app's data folder (**Open Data Folder** in the app menu). A copy run from source (`uv run`, `d365 ui`, `d365 desktop`) never checks; update it with `git pull` and `uv sync`.

## Sign in {#sign-in}

The first time you open the app with no environments, the **Welcome** page walks through three steps: sign in, choose an environment, start.

1. **Sign in with Microsoft** opens a Microsoft sign-in page in your browser. If the browser cannot open on this computer, choose **Sign in with a code instead** and enter the code on another device.
2. The options let you pick the cloud, a tenant and your own app registration. Some organisations block the default sign-in app; an administrator can register one (a public client, redirect URI `http://localhost`, and the delegated `user_impersonation` permission for Dynamics CRM). The Welcome page lists the steps.
3. Choose the environments you want from the list the sign-in finds.

Calls then run as you, under your Dataverse security roles. The sign-in modes an environment can use are `azcli` (the Azure CLI, the default for command-line use), `browser`, `device-code`, `service-principal`, `service-principal-cert`, `managed-identity` and `workload-identity`. The last four are for unattended runs; see [Scheduling](/help/scheduling#unattended).

Secrets (client secrets, certificate passwords) are kept in the system keychain and referenced as `keychain:<service>/<name>`. They are never written to files.

### When a sign-in expires {#sign-in-again}

A saved browser or device-code sign-in renews itself quietly, but your organisation can end it (a password change, a sign-in policy, a long time unused). The **Environments** page checks each environment's sign-in from the saved sign-in alone, without opening a browser or calling the environment:

- **signed in**: requests can get a token; **Test** checks the connection itself.
- **sign-in needed**: the saved sign-in has expired or is missing. The row's **Test** button becomes **Sign in again**, which signs in with that environment's own account, tenant, app and cloud; there is nothing to choose. Your browser opens on the Microsoft sign-in page (or choose **Sign in with a code instead**). When it is done the row shows **signed in** and **Test** again. The sign-in must be the environment's own account in its own tenant: if the browser picks another (for example one it remembers from another organisation), nothing is saved and the page says which account to choose; use **Use another account** on the Microsoft page. Run as never takes part in signing in: you sign in as the environment's account, and requests then act as the Run as user.
- **az login needed**: an `azcli` environment whose Azure CLI sign-in has ended. Run `az login` (with `--tenant` if the environment names one) in a terminal.
- **no sign-in needed**: an app identity (client secret, certificate, managed or workload identity). Nothing to sign in again: if a test fails, fix the secret or certificate in **Edit**.

In the app a run never opens a browser by itself; when the saved sign-in stops working mid-run, the run stops instead. A run that stops because no access token could be had (`TokenError`, "no access token") shows **Sign in again** on its run page and on its task card. Sign in, then **Resume from checkpoint**: finished parts are skipped and committed write batches aren't sent again.

From a terminal, `d365 auth login --profile NAME` does the same: it signs in with the profile's own settings, or says so if the saved sign-in still works (`--force` signs in anyway, `--code` uses a code instead of the browser).

## Add an environment {#add-environment}

An **environment** (called a *profile* on the command line) is a saved connection: its URL, how to sign in, and whether writes are allowed. Open **Environments** in the navigation to add, test or remove them. Each one can be tagged with a type (Production, UAT, Sandbox, Developer or Trial), shown as a badge so you always know where you are.

From a terminal:

```sh
d365 profile add dev --url https://contoso-dev.crm.dynamics.com
d365 auth test --profile dev
```

`d365 auth test` calls WhoAmI and prints the user, business unit and organisation. `d365 doctor --online` also checks the local store.

Three kinds of environment exist:

| Kind | Used for | Notes |
|---|---|---|
| `dataverse` | Dynamics 365 CE and Dataverse | The default. |
| `fo` | Finance and Operations data entities | Optional `company` and `cross_company`. |
| `bc` | Business Central APIs | `environment`, `company` and an optional custom `api` route. |

Profiles are stored in `profiles.yaml` in the settings folder (`~/.d365tool/`, or the folder named by `D365TOOL_HOME`). The About tab under [Cheat sheets and shortcuts](/help/reference#about) shows the exact folders in use.

## Read-only and writes allowed {#writes}

Every new environment is **read-only**. While it is, nothing in the app can create, update or delete records there: queries read, and jobs and loads can plan and dry-run but not write. **Run** on a read-only environment does a dry run and says so (see [Read-only environments run dry](/help/running-safely#read-only-dry)).

To allow writes, turn on the **Writes** switch for that environment on the Environments page. The app asks you to type the environment's name to confirm. The switch is per environment, so allowing writes on `dev` does not allow them on `prod`. From a terminal:

```sh
d365 profile set dev --allow-writes
d365 profile set dev --read-only
```

The navigation shows a lock for a read-only environment and an unlocked pill when writes are allowed. Turn writes off again when you are done.

Read-only is enforced where requests leave the app, not only in each screen: for a read-only environment the connection sends nothing but reads (GET requests, batches made only of reads, and solution export and file download, which Dataverse offers only as POST). Any request that could change something, whichever feature or MCP client asks for it, is refused before it is sent, with an error saying the environment is read-only. That includes metadata changes, publishing, solution staging and import, and switching plug-ins or auditing off. The same applies to Finance & Operations and Business Central environments. Use read-only for production unless you are deliberately loading data into it.

Data connections (web APIs, databases, file stores and mail servers) have their own **Writes** switch and are read-only until you turn it on; see [Data connections](/help/connectors#data-connection-writes).

> Allowing writes is not the same as writing. Even with writes allowed, a job writes only when you run it for real; a dry run never writes. See [Running safely](/help/running-safely).

## Run as another user {#run-as}

Normally every request to a Dataverse environment is made as you, the signed-in user. A System Administrator can instead set the environment to **run as** another system user, typically an application user kept for integrations (for example one named *Integration - Data Tools*). Every request made through that environment, reads and writes, then acts on behalf of that user: records are created and modified by them, and what a request may do is limited to what both of you may do. You stay signed in as yourself.

To set it, open **Environments**, choose **Edit** on the environment and go to the **Run as** section:

- Everyone sees what is set. On the Environments page, in the environment switcher and on each run's page, a **Runs as** badge names the user.
- Only a user who holds the **System Administrator** role on that environment, directly or through a team, can change it. The app checks your roles when the section opens and again when you save, so for anyone else the controls stay locked with the reason shown.
- Search for a user by name, domain name or email. Only enabled users are listed (50 at a time), and application users carry an **application user** badge. **Run as** on a row saves it at once; **Run as myself** clears it.
- **Test connection** shows who you are signed in as and checks that requests on the other user's behalf work.

Requests carry the `CallerObjectId` header with the user's Microsoft Entra object id, or the older `MSCRMCallerID` header with the `systemuserid` when the user has no object id. Changing the environment's URL clears Run as, since a user belongs to one environment. A job destination's own `impersonate` option (see [Jobs](/help/jobs)) still wins for that destination.

Each run records who it acted as: the run log starts with "signed in as ...; acting as ...", and the job report and run history keep the user's name and id, so an incident can be traced to both identities.

From a terminal (the same System Administrator check applies):

```sh
d365 profile users dev --search integration
d365 profile set dev --impersonate email:integration@contoso.example.com
d365 profile set dev --impersonate 3f2c8a10-0000-0000-0000-000000000001
d365 profile set dev --no-impersonate
```

In `profiles.yaml` it looks like this (the name and object id are saved when it is set):

```yaml
profiles:
  dev:
    url: https://contoso-dev.crm.dynamics.com
    impersonate:
      id: 3f2c8a10-0000-0000-0000-000000000001
      name: Integration - Data Tools
      object_id: 9b1d4e20-0000-0000-0000-000000000002
      application_user: true
```

Editing the file by hand skips the app's check, but Dataverse still refuses: when the signed-in user lacks the Act on Behalf of Another User privilege, requests fail with "your user can't act on behalf of others: needs the System Administrator or Delegate role". A Run as user that has since been disabled or deleted fails with a message saying so; change or clear Run as to continue.

## Your first steps {#first-steps}

1. Open **SQL Query** and run `SELECT TOP 10 fullname, emailaddress1 FROM contact`. See [Queries](/help/queries).
2. Open **Explorer** to browse tables, columns, option sets and relationships.
3. Use **New Load** to build a first load from a file, or open **Jobs** to design one. See [Jobs](/help/jobs).
4. `d365 init my-project` creates a folder with starter jobs, an `environments` folder and examples.
