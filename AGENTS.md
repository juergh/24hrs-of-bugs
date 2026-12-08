# Agent Instructions & Repository Guidelines

This document provides conventions, architecture rules, and development guidelines for automated agents working in this repository.

## Dual-Branch Architecture

This repository maintains two disconnected branch histories:

- **`tools`**: Contains all Python code, tests, templates, static assets, and vendored libraries. All tooling development, refactoring, and test execution must happen on this branch.
- **`main`**: The deployed production branch and persistent state. Contains:
  - The static HTML report (`index.html`; time windows are client-side date-range presets).
  - Bug store cache (`bugs/<id>.json`) and scan checkpoint (`last-run.json`).
  - Forgejo CI workflow (`.forgejo/workflows/24hrs-of-bugs.yaml`).

Never commit Python tool sources directly to `main`. When testing HTML generation from `main`, mount `tools` as a temporary git worktree (`git worktree add tools tools`), render, and remove the worktree.

## Commit Message Guidelines

Every commit must follow these rules:

1. **Subject Line**:
   - Prefix with the subsystem or component: `render-html:`, `fetch-bugs:`, `tests:`, `workflow:`, `reports:`, or `common:`.
   - Use the imperative mood, concise and lowercase after the colon.
2. **Body**:
   - Focus strictly on the **why** (problem or motivation) and the **how** (architectural approach or solution).
   - Use natural language paragraphs. **Do not use bulleted lists**.
   - **Limit line length to 72 characters**.
   - Do not repeat details that can be learned directly from reading the diff.
   - Keep it concise without unnecessary filler.
3. **No Signed-off-by**:
   - **Never add a `Signed-off-by:` trailer**. Signing off commits is strictly reserved for human contributors.

## Templates & Front-End Invariants

- **Self-Contained Output**: The rendered HTML report must remain a 100% self-contained single file. `templates/base.html` must inline CSS from `static/style.css` and JavaScript from `static/filter.js`. Do not generate external asset links (`<link rel="stylesheet">` or `<script src="...">`) that require separate file deployment.
- **HTML Escaping**: Be vigilant about raw HTML entities. Do not pass string literals containing entities (e.g. `&mdash;` or `&middot;`) into escaping functions or auto-escaped template variables to prevent double-escaping (`&amp;mdash;`).
- **Jinja2 Settings**: Always configure Jinja2 with `trim_blocks=True` and `lstrip_blocks=True` to maintain clean whitespace in generated output.

## Bug Store & Fetcher Invariants

- **Atomic Writes**: Any writes to `bugs/<id>.json` or `last-run.json` must be atomic (write to a `.tmp` file and rename via `os.replace`).
- **Scan Failure Recovery**: `last-run.json` keeps one scan stamp per target. Never advance a target's stamp if anything failed while scanning that target; it must keep its previous stamp so the next scheduled run re-scans the missing window. Never drop the stamp of a monitored target either, since a target without a stamp is re-seeded with the full retention window. The one exception is a single bug failing with a permanent HTTP client error (4xx other than 429): re-scanning cannot fix it, so it is logged and skipped rather than counted as a failure. Target-level errors and exhausted retries always count.
- **Cumulative Windows**: A bug qualifies for a reporting window if *any* of its target tasks were created within that window (24h ⊆ 7d ⊆ 30d ⊆ 90d).
- **Raw Facts Only**: `bugs/<id>.json` stores raw per-task Launchpad facts (`status`, `importance`, `assignee`, `series`, `date_created` per target, plus bug-level `duplicate_of`). Display aggregation (shared value vs `multiple`, active vs inactive) is derived by `render-html.py` at render time — never store derived values.
- **Task Reconciliation**: On every sighting, a bug's full `bug_tasks` list is re-examined. Tasks that no longer exist on Launchpad are preserved with the synthetic status `Removed` (an audit trail), never silently dropped. When the task list itself is refused (a permanent 4xx, e.g. a task referencing a private team), reconcile only the tasks returned by the target searches and leave every other stored target untouched; never mark tasks `Removed` from such a partial view.
- **Duplicates**: `searchTasks` must be called with `omit_duplicates=False`; a bug with `duplicate_of` set is displayed with the artificial status `Duplicate`.

## Testing & Quality Assurance

- Always run `pytest` directly from the repository root when working on the `tools` branch.
- Run `mypy` directly from the repository root to verify static typing across all tooling and test files.
- Run `ruff check` and `ruff format --check` directly from the repository root to verify code style and formatting (maximum line length 118).
- Keep `pyproject.toml` and `sys.path` defenses intact so test collection never fails regardless of runner invocation.
