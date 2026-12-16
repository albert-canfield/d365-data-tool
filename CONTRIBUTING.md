# Contributing

Thanks for helping. Issues and pull requests are welcome.

## Licence and sign-off

D365 Data Tools is licensed under the GNU Affero General Public License v3.0 or later
(AGPL-3.0-or-later). By contributing you agree that your contribution is licensed under the
same terms.

Every commit must be signed off to certify the
[Developer Certificate of Origin](https://developercertificate.org/) — that you wrote the
change, or otherwise have the right to submit it under the project's licence:

```sh
git commit -s -m "Describe the change"
```

This adds a line such as `Signed-off-by: Jane Doe <jane@example.invalid>` to the commit
message. Pull requests with unsigned commits can't be merged; `git commit --amend -s` or
`git rebase --signoff main` fixes them.

## Development

```sh
uv sync --all-extras
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

- Tests never call a real Dynamics 365 environment; mock HTTP instead.
- Keep it working on macOS, Windows and Linux.
- Never commit secrets or real customer data. Use placeholders such as Contoso and
  `example.invalid`.

## Name

The licence covers the code, not the name. Forks and modified versions should use a
different name and must not suggest they are the official D365 Data Tools.
