# 24hrs-of-bugs

Static dashboard tracking newly opened Ubuntu kernel bugs filed on Launchpad across the last **24 hours**, **7 days**, **30 days**, and **90 days**.

This project is a modern replacement for the legacy `kteam-tools/stable/24hrs-of-bugs` email reporter. It runs automatically via Forgejo Actions.

## Branches

This repository maintains a two-branch architecture:

- **`main`** (this branch) — Published static site and persistent state:
  - `index.html`: Rendered report page with client-side date-range presets.
  - `bugs/*.json`: Per-bug JSON cache storing metadata and target creation dates.
  - `last-run.json`: Scan checkpoint: the start of the latest run plus a per-target scan stamp.
  - `.forgejo/workflows/`: Automated daily fetch and render pipeline.
- **`tools`** — Tooling and Python source code:
  - `fetch-bugs.py`: Queries Launchpad for kernel bug updates and maintains the JSON store.
  - `render-html.py`: Generates the static HTML report from the JSON store.
  - `common.py`: Shared store definitions, window configurations, and date helpers.
  - `tests/`: Test suite for store and report rendering logic.

## How it works

1. **Scheduled Scan**: A daily Forgejo Action (23:00 UTC) checks out `main` and mounts the `tools` branch as a git worktree.
2. **Fetch**: `fetch-bugs.py` scans Launchpad across all Ubuntu kernel targets, each incrementally since its own last successful scan (with a 15-minute overlap to absorb clock skew), tagging newly opened bugs. The scan stops early after 60 minutes or when Launchpad keeps failing; unfinished targets are picked up first by the next run.
3. **Render**: `render-html.py` rebuilds `index.html` purely from the local JSON store (no network requests), flagging a partial scan when the run did not cover every target.
4. **Publish**: State changes and the generated HTML file are committed back to `main`.

## Developing & Testing

To work on the fetcher, renderer, or tests, switch to the `tools` branch:

```sh
git checkout tools
uv auth login https://kernel.ubuntu.com/forgejo/ --username <forgejo-user>
uv sync
uv run pytest
```

Refer to the `README.md` on the `tools` branch for CLI parameters and local execution instructions.
