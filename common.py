#
# Shared helpers for the 24hrs-of-bugs fetcher and renderer: the on-disk store,
# timestamp helpers and the reporting window definitions.
#

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

# Reporting windows (slug, human label, number of days).
WINDOWS: list[tuple[str, str, int]] = [
    ("24-hours", "last 24 hours", 1),
    ("7-days", "last 7 days", 7),
    ("30-days", "last 30 days", 30),
    ("90-days", "last 90 days", 90),
]

# How long bugs are retained in the store (matches the widest window).
RETENTION_DAYS: int = 90

# Overlap subtracted from the last-run timestamp to absorb clock skew and
# Launchpad's eventual consistency.
FUDGE_MINUTES: int = 15

# Task statuses after which no further work happens on a task. "Removed" is a
# synthetic status recorded by the fetcher when a previously seen task no
# longer exists on Launchpad (e.g. the bug was retargeted to another package).
CLOSED_STATUSES: tuple[str, ...] = ("Invalid", "Won't Fix", "Expired", "Opinion", "Fix Released", "Removed")


def target_key(name: str, type_: str) -> str:
    """The key of a scan target in the last-run.json checkpoint."""
    return f"{type_}/{name}"


def iso(dt: datetime) -> str:
    """Serialise a datetime as a UTC ISO-8601 string."""
    return dt.astimezone(UTC).isoformat()


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 string into an aware UTC datetime."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


# On-disk bug record schema — the contract between fetch-bugs.py and
# render-html.py. One JSON file per bug, keyed by Launchpad bug id:
#
#     {
#       "id": 1234567,
#       "title": "...",
#       "duplicate_of": null | <bug id>,
#       "last_seen": "<utc iso>",
#       "targets": [
#         {
#           "name": "linux", "type": "package", "series": "noble",
#           "status": "In Progress", "importance": "High", "assignee": "...",
#           "date_created": "<utc iso>"
#         },
#         ...
#       ]
#     }
#
# "targets" records the bug's current tasks on monitored targets plus tasks
# that were removed or retargeted on Launchpad (kept with the synthetic
# status "Removed" as an audit trail). One entry per (name, type, series);
# series is "" for unversioned distribution tasks and projects. The record
# holds raw Launchpad facts only; aggregated display fields (shared value vs
# "multiple") are derived by the renderer.
class Store:
    """Filesystem-backed store of per-bug JSON files plus a last-run stamp."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.bugs_dir = os.path.join(root, "bugs")
        self.last_run_path = os.path.join(root, "last-run.json")
        os.makedirs(self.bugs_dir, exist_ok=True)

    # last-run.json holds the scan checkpoint:
    #
    #     {
    #       "last_run": "<utc iso>",
    #       "targets": {"<type>/<name>": "<utc iso>", ...}
    #     }
    #
    # "last_run" is when the latest run started, complete or partial; it is
    # the "data as of" anchor for the renderer. Each "targets" entry is when
    # the last run that scanned that target without failures started, and is
    # where the next scan of that target resumes. Legacy files have no
    # "targets" map; their "last_run" then applies to every target.
    def _read_state(self) -> dict[str, Any]:
        try:
            with open(self.last_run_path) as fh:
                state = json.load(fh)
        except (FileNotFoundError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def read_last_run(self) -> datetime | None:
        try:
            return parse_iso(self._read_state()["last_run"])
        except (KeyError, TypeError, ValueError):
            return None

    def read_target_stamps(self) -> dict[str, datetime] | None:
        """Per-target scan stamps, or None for a legacy or missing checkpoint."""
        targets = self._read_state().get("targets")
        if not isinstance(targets, dict):
            return None
        stamps = {}
        for key, value in targets.items():
            try:
                stamps[key] = parse_iso(value)
            except (TypeError, ValueError):
                continue
        return stamps

    def write_last_run(self, when: datetime, targets: dict[str, datetime] | None = None) -> None:
        """Write the scan checkpoint, atomically (tmp file + rename)."""
        state: dict[str, Any] = {"last_run": iso(when)}
        if targets is not None:
            state["targets"] = {key: iso(targets[key]) for key in sorted(targets)}
        tmp = self.last_run_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, self.last_run_path)

    def _bug_path(self, bug_id: int) -> str:
        return os.path.join(self.bugs_dir, f"{bug_id}.json")

    def load_bug(self, bug_id: int) -> dict[str, Any] | None:
        try:
            with open(self._bug_path(bug_id)) as fh:
                return json.load(fh)
        except (FileNotFoundError, ValueError):
            return None

    def save_bug(self, record: dict[str, Any]) -> None:
        """Persist a bug record, atomically (tmp file + rename)."""
        path = self._bug_path(record["id"])
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(record, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)

    def all_bugs(self) -> Iterator[dict[str, Any]]:
        for name in sorted(os.listdir(self.bugs_dir)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.bugs_dir, name)) as fh:
                    yield json.load(fh)
            except ValueError:
                continue

    def remove_bug(self, bug_id: int) -> None:
        try:
            os.remove(self._bug_path(bug_id))
        except FileNotFoundError:
            pass
