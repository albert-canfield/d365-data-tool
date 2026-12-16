# Deployment templates

Run job sets unattended in a container, a cloud scheduler or a CI pipeline. Every template
runs `d365 run-all <folder> --yes`, which runs the jobs in `after:` order and exits non-zero
when a job fails.

## Profiles from environment variables

Containers need no `profiles.yaml`. Define a profile with variables named
`D365TOOL_PROFILE_<NAME>_<FIELD>` (the name is lower-cased; `_` becomes `-`):

| Variable suffix | Meaning |
| --- | --- |
| `URL` | Environment URL (required) |
| `AUTH` | `service-principal`, `service-principal-cert`, `workload-identity`, `managed-identity`, `azcli` |
| `TENANT`, `CLIENT_ID` | Directory and app registration ids |
| `CLIENT_SECRET` | Client secret; kept in memory, never written to disk |
| `CERT_PATH`, `CERT_PASSWORD_REF` | Certificate file and keyring reference |
| `FEDERATED_TOKEN_FILE` / `FEDERATED_TOKEN_ENV` | Federated token source (workload identity) |
| `ALLOW_WRITES` | `true` to allow real runs |
| `RETENTION_DAYS`, `MULTIPLEX` | Log retention; comma-separated profile names to share traffic |

Example: `D365TOOL_PROFILE_PROD_URL=https://contoso.crm.dynamics.com`, then `--profile prod`.

## Files

- `Dockerfile`: python:3.12-slim, installs the package from source with uv, runs as a
  non-root user, entrypoint `d365`. Build from the repository root:
  `docker build -f deploy/Dockerfile -t d365tool .`, then mount jobs at `/jobs`.
- `azure-container-apps-job.bicep`: a scheduled Container Apps job with a user-assigned managed
  identity. Add that identity as an application user in the environment, then deploy with
  `az deployment group create`. The cron expression is UTC.
- `azure-pipelines.yml`: a scheduled Azure DevOps pipeline using a variable group with a
  service principal; the secret is passed through the environment.
- `github-actions-scheduled.yml`: a scheduled workflow using GitHub OIDC (federated
  credential, no stored secret).

## Operations

- Overlap: scheduled runs use a lock file; a second run exits with code 3.
- Exit codes: 0 ok, 1 a job failed or was skipped, 2 finished with row errors, 3 locked.
- Resume a failed run: `d365 run-all --resume <id>`; the id is printed on failure.
- Retention: `d365 runs prune --older-than 90` (default is the profile's `retention_days`).
- Several application users: list profile names under `multiplex:` to spread requests
  across identities so service-protection limits apply per user.
