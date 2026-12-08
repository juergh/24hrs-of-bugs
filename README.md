# 24hrs-of-bugs

Scan Launchpad for newly opened bugs filed against Ubuntu kernel targets and
render static HTML reports for the last **24 hours**, **7 days**, **30 days**
and **90 days**.

This is a rewrite of the original `kteam-tools/stable/24hrs-of-bugs` email
reporter. It runs as a time-triggered [Forgejo](https://forgejo.org/) action.

## Components

The tooling is split into two scripts plus a shared module:

- **`fetch-bugs.py`** — the fetcher: scans Launchpad and updates the JSON store.
- **`render-html.py`** — the renderer: turns the JSON store into HTML. It does
  no network access.
- **`common.py`** — the shared store, timestamp helpers and window definitions.

## Branches

- **`tools`** (this branch) — the tooling: `fetch-bugs.py`, `render-html.py`,
  `common.py`, and the uv project files (`pyproject.toml`, `uv.lock`).
- **`main`** — the generated output and persistent state: `index.html`,
  `last-run.json`, `bugs/<id>.json`, and the Forgejo workflow.

The workflow (on `main`) checks the `tools` branch out as a git worktree, runs
the fetcher then the renderer against the `main` working tree, commits the
refreshed report and state, and pushes `main` back to the Forgejo repository.

## How it works

### Fetcher (`fetch-bugs.py`)

1. Read the per-target scan stamps from `last-run.json`. Each target is
   scanned incrementally from its own `stamp - 15 minutes` (the fudge factor
   absorbs clock skew and Launchpad's eventual consistency); a target without
   a stamp (first run, or newly monitored) is seeded from `now - 90 days`.
   A legacy file with only a global `last_run` applies that stamp to every
   target.
2. For every unique kernel target (`KernelTargets.all`), oldest stamp first,
   run `searchTasks(status=..., modified_since=since, omit_duplicates=False)`
   with retries. Each bug found is reconciled once per run, no matter how
   many targets it was found through.
3. Reconcile one JSON file per bug, keyed by bug id: the bug's full
   `bug_tasks` list is re-examined and every task on a monitored target is
   recorded with its own `series` (empty for unversioned distribution tasks
   and projects), `status`, `importance`, `assignee` and `date_created`.
   Tasks that no longer exist on Launchpad (bug retargeted, task deleted) are
   preserved with the synthetic status `Removed` as an audit trail.
   Launchpad refuses the whole task list when any task references something
   the session may not see (e.g. a private team). Such a bug is reconciled
   from the task each target's search returned instead: those tasks are
   refreshed, all other stored targets are kept unchanged, and nothing is
   marked `Removed`.
4. Duplicates: a bug with `duplicate_of` set is recorded with the master bug
   id; the renderer displays it with the artificial status `Duplicate`.
5. When run with Launchpad credentials, every reconciled bug, including
   closed and duplicate ones, is tagged `kernel-daily-bug` (and
   `linux-firmware-daily-bug` for firmware packages); tags already present
   are not written again. Release tracking bugs (`kernel-release-tracking-bug`)
   are ignored entirely: never stored and never tagged.
6. Prune bug files whose newest target task is older than 90 days.
7. Skip bugs that cannot be read at all due to a permanent HTTP client error
   (4xx other than 429, e.g. a private bug an anonymous session cannot see);
   re-scanning would fail identically, so they are logged but do not count
   as failures.
8. Advance a target's stamp **only if that target scanned without failures**,
   so a partial failure is recovered on the next run without holding back the
   other targets. `last_run` always records the start of the latest run and is
   the "data as of" time of the report.
9. Stop early when the time budget (`--max-runtime`, default 60 minutes) is
   used up or `--max-target-failures` (default 10) targets fail in a row,
   which usually means Launchpad is down. Bugs reconciled so far are kept and
   the checkpoint is written as usual; unreached targets keep their stamps
   and, being the oldest, are scanned first by the next run.

### Renderer (`render-html.py`)

Renders a single `index.html` purely from the JSON store, containing every
bug in the store (i.e. opened within the 90-day retention window; windows
are cumulative: 24h ⊆ 7d ⊆ 30d ⊆ 90d). The 24-hour/7-day/30-day/90-day
windows are client-side date-range presets anchored to `last_run` (the
"data as of" time); a custom From/To range is also available. When the
latest run did not cover every target (it stopped early or some targets
failed), the subtitle flags a partial scan with the number of targets still
pending.

The store holds raw per-task facts only; the renderer derives the display:

- **Brief mode** (default): one row per bug. Status, importance, series and
  assignee show the shared value of the active tasks, or `multiple` (with a
  tooltip) when they differ. Inactive targets (closed, invalidated or
  `Removed`) are shown struck through; rows with no active work (including
  duplicates) are muted and can be hidden with the state filter.
- **Verbose mode**: each multi-task bug expands into a per-task detail table
  (target, series, status, importance, assignee, creation date). Rows expand
  on click.

## Usage

```sh
uv auth login https://kernel.ubuntu.com/forgejo/ --username <forgejo-user>
uv sync

# Fetch new bugs into the store, then render the HTML alongside it
uv run ./fetch-bugs.py  --state-dir /path/to/main-checkout
uv run ./render-html.py --output    /path/to/main-checkout

# Re-render only, no Launchpad access
uv run ./render-html.py --output /path/to/main-checkout

# Tests and static checks
uv run pytest
uv run mypy
uv run ruff check
uv run ruff format --check
```

`fetch-bugs.py` options:

- `--state-dir DIR` — directory for the store (`bugs/`, `last-run.json`).
- `--credentials-file FILE` — Launchpad credentials; required for tagging.
- `--no-tag` — never tag bugs even with credentials.
- `--seed-days N` / `--fudge-minutes N` — tune the seed (targets without a stamp) and overlap windows.
- `--max-runtime MINUTES` — stop scanning after this long; the next run resumes (0: no limit).
- `--max-target-failures N` — stop scanning after N targets fail in a row (0: no limit).
- `--datetime 'YYYY-MM-DD HH:MM'` — treat a fixed UTC time as "now" (testing).

`render-html.py` options:

- `--output DIR` — directory to write the HTML into.
- `--state-dir DIR` — store location if separate from `--output` (testing).
- `--datetime 'YYYY-MM-DD HH:MM'` — treat a fixed UTC time as "now" (testing).

## Notes

- Status fields are a snapshot from when a bug was last seen by a scan.
  Incremental runs refresh recently-modified bugs, but a bug untouched since
  ingest keeps its last-seen status.
- `cktools-data` is hosted on the kernel Forgejo package registry; log in
  with a Forgejo access token as shown in Usage above.
