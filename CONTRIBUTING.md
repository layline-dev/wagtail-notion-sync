# Contributing

Bug reports and pull requests are welcome.

## Setup

The project uses [uv](https://docs.astral.sh/uv/).

```console
uv sync                          # create .venv with the package and dev tools
uv run pre-commit install        # optional: run ruff and mypy on every commit
```

## Checks

CI runs these, and a pull request needs all of them to pass:

```console
uv run ruff check .              # lint
uv run ruff format --check .     # formatting
uv run mypy                      # types, strict on all of src
uv run pytest -m "not live"      # the suite, without the real Notion API
uv run pytest -m "not live" --cov --cov-report=term   # coverage, 95% minimum
```

Ruff does both lint and formatting. Don't add black or isort.

To run against PostgreSQL, set `WAGTAIL_NOTION_SYNC_TEST_DB=postgres` and the
standard `PG*` variables. To test another supported Django or Wagtail version:

```console
uv pip install "django~=5.2.0" "wagtail~=7.4.0"
uv run --no-sync pytest -m "not live"
```

Tests marked `live` call the real Notion API and are skipped unless
`NOTION_LIVE_TOKEN` is set. Everything else talks to a fake Notion at the HTTP
boundary.

## Conventions

- Internal modules start with `_`. The public modules are listed under
  "Public API" in the README; anything else may change without notice.
- Absolute imports at module top. An inline import needs `# noqa: PLC0415`
  and a reason.
- Modules are layered, and each imports only from the layers below it.
- Views, commands and admin actions stay thin: parse input, call the
  package, report.
- Tests prefer real code paths (real Wagtail revisions, the real edit view)
  over mocks.
- Nothing in code, tests, docs or commit messages names a real site, host or
  customer. Made-up credentials in tests are assembled from parts so secret
  scanners do not flag them.
- A user-visible change gets a line in `CHANGELOG.md`. A change to a public
  name, setting key or check ID follows the deprecation policy in the README.
