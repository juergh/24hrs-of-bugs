#!/usr/bin/env python3
#
# Scan Launchpad for newly opened bugs filed against Ubuntu kernel targets and
# maintain a persistent per-bug JSON store.
#
# This is the "fetcher" half of 24hrs-of-bugs; rendering the store into HTML is
# done separately by render-html.py. It is designed to run as a time-triggered
# Forgejo action: the JSON store lives in git and is updated incrementally on
# every run.

import logging
import os
import random
import socket
import time
from argparse import ArgumentParser, RawDescriptionHelpFormatter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.error import HTTPError as UrllibHTTPError
from urllib.error import URLError
from urllib.parse import urlparse

from launchpadlib.launchpad import Launchpad

try:
    from lazr.restfulclient.errors import HTTPError as LazrHTTPError
    from lazr.restfulclient.errors import ServerError as LazrServerError
except ImportError:  # pragma: no cover - lazr always ships with launchpadlib
    LazrHTTPError = ()
    LazrServerError = ()

from cktools_data import KernelTargets

from common import FUDGE_MINUTES, RETENTION_DAYS, Store, iso, parse_iso, target_key

log = logging.getLogger("fetch-bugs")

# Bug task statuses we care about.
SEARCH_STATUS = [
    "New",
    "Incomplete (with response)",
    "Incomplete (without response)",
    "Confirmed",
    "Triaged",
    "In Progress",
    "Fix Committed",
    "Invalid",
    "Won't Fix",
    "Expired",
    "Opinion",
    "Deferred",
    "Fix Released",
]

# Socket timeout for every Launchpad request. Without one a stalled
# connection blocks forever and never reaches the retry logic.
LP_TIMEOUT_SECONDS = 60

# Early-stop defaults: the wall-clock budget of a run, and the number of
# targets failing back to back after which Launchpad is considered down.
MAX_RUNTIME_MINUTES = 60
MAX_TARGET_FAILURES = 10

# Retry policy for flaky Launchpad calls.
RETRY_ATTEMPTS = 5
RETRY_BASE_SECONDS = 2
RETRY_CAP_SECONDS = 60

# Errors that are worth retrying.
RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    URLError,
    socket.timeout,
    socket.error,
    ConnectionError,
)
if LazrServerError:
    RETRYABLE_EXCEPTIONS = RETRYABLE_EXCEPTIONS + (LazrServerError,)


class RetryExhausted(Exception):
    """Raised when a Launchpad operation keeps failing after all retries."""


class DeadlineReached(Exception):
    """Raised mid-target when the run's time budget is used up."""


def _http_status(exc: BaseException) -> int | None:
    """The HTTP status code of a lazr or urllib HTTP error, or None."""
    code = getattr(getattr(exc, "response", None), "status", None)
    if code is None:
        code = getattr(exc, "code", None)
    return int(code) if code is not None else None


def _is_permanent(exc: BaseException) -> bool:
    """Return True for HTTP client errors that no amount of re-scanning fixes."""
    code = _http_status(exc)
    return code is not None and 400 <= code <= 499 and code != 429


def _http_summary(exc: BaseException) -> str:
    """A one-line description of an HTTP error: status code and body."""
    body = getattr(exc, "content", None)
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    if not body:
        body = getattr(exc, "reason", "")
    return " ".join(f"HTTP {_http_status(exc)} {body}".split())


def _is_retryable(exc: BaseException) -> bool:
    """Return True if the exception should be retried."""
    # lazr and urllib HTTP errors: retry on 429 and 5xx, give up on other 4xx.
    code = _http_status(exc)
    if code is not None:
        return code == 429 or 500 <= code <= 599
    return isinstance(exc, RETRYABLE_EXCEPTIONS)


def _retry_after(exc: BaseException) -> float | None:
    """Return a server-requested delay in seconds, if any."""
    headers = getattr(exc, "response", None)
    if headers is None:
        headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("retry-after") or headers.get("Retry-After")
    except AttributeError:
        return None
    if not value:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def retry[T](description: str, func: Callable[[], T]) -> T:
    """Call func() with exponential backoff + jitter, honouring Retry-After.

    Raises RetryExhausted when all attempts fail with a retryable error, and
    re-raises immediately for non-retryable errors.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - we classify below
            if not _is_retryable(exc):
                raise
            if attempt == RETRY_ATTEMPTS:
                raise RetryExhausted(f"{description}: giving up after {attempt} attempts: {exc}") from exc

            delay = _retry_after(exc)
            if delay is None:
                delay = min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * (2 ** (attempt - 1)))
                delay *= 1 + random.uniform(-0.2, 0.2)
            log.warning(
                "WW: %s failed (attempt %d/%d): %s; retrying in %.1fs",
                description,
                attempt,
                RETRY_ATTEMPTS,
                exc,
                delay,
            )
            time.sleep(delay)
    raise RetryExhausted(f"{description}: failed after {RETRY_ATTEMPTS} attempts")


def link_id(link: str | None) -> int | None:
    """Extract a trailing numeric ID from a Launchpad resource link URL."""
    if not link:
        return None
    try:
        return int(link.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        return None


def person_name(link: str) -> str:
    """Extract the Launchpad name from a person or team link (.../~<name>)."""
    return link.rstrip("/").rsplit("/", 1)[-1].lstrip("~")


def task_target(target_link: str) -> tuple[str, str, str] | None:
    """Extract (name, type, series) from a bug task's target_link URL.

    Distribution task: .../ubuntu/+source/<pkg>          -> (<pkg>, "package", "")
    Series task:       .../ubuntu/<series>/+source/<pkg> -> (<pkg>, "package", <series>)
    Project task:      .../<project>                     -> (<project>, "project", "")

    Returns None for source package tasks on non-Ubuntu distributions and
    for tasks on archives (.../~<owner>/+archive/<distro>/<name>/+source/...),
    which are not Ubuntu distribution tasks even though their path contains
    "ubuntu" two segments before "+source".
    """
    parts = urlparse(target_link).path.strip("/").split("/")
    if "+archive" in parts:
        return None
    if "+source" in parts:
        i = parts.index("+source")
        if parts[i - 1] == "ubuntu":
            return parts[i + 1], "package", ""
        if i >= 2 and parts[i - 2] == "ubuntu":
            return parts[i + 1], "package", parts[i - 1]
        return None
    return parts[-1], "project", ""


def merge_targets(old_targets: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge freshly scanned tasks with previously stored targets.

    Previously stored targets whose task no longer exists on Launchpad (the
    bug was retargeted or the task deleted) are preserved with the synthetic
    status "Removed" as an audit trail; a task that reappears on Launchpad is
    revived with its live data.
    """
    current_keys = {(t["name"], t["type"], t["series"]) for t in current}
    merged = list(current)
    for old in old_targets:
        key = (old["name"], old["type"], old.get("series", ""))
        if key in current_keys:
            continue
        merged.append(
            {
                "name": old["name"],
                "type": old["type"],
                "series": old.get("series", ""),
                "status": "Removed",
                "importance": old.get("importance", "Undecided"),
                "assignee": old.get("assignee", "unassigned"),
                "date_created": old["date_created"],
            }
        )
    merged.sort(key=lambda t: (t["name"], t["type"], t["series"]))
    return merged


def merge_visible_targets(old_targets: list[dict[str, Any]], visible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge the tasks that could be read into previously stored targets.

    Used when the bug's full task list is not readable: only the visible
    tasks are refreshed, and every other stored target is kept as it was,
    since its absence from the visible tasks says nothing about Launchpad.
    """
    visible_keys = {(t["name"], t["type"], t["series"]) for t in visible}
    merged = list(visible)
    merged.extend(t for t in old_targets if (t["name"], t["type"], t.get("series", "")) not in visible_keys)
    merged.sort(key=lambda t: (t["name"], t["type"], t.get("series", "")))
    return merged


class Scanner:
    """Drives the Launchpad scan and store upsert."""

    def __init__(self, args: Any, store: Store) -> None:
        self.args = args
        self.store = store
        self.now = args.now
        # A limit of 0 disables the corresponding early stop.
        self.max_runtime = args.max_runtime
        self.max_target_failures = args.max_target_failures
        self._deadline = time.monotonic() + args.max_runtime * 60 if args.max_runtime else None

        self.can_tag = False
        if args.credentials_file and os.path.exists(args.credentials_file):
            log.info("II: Launchpad login with credentials")
            self.lp = Launchpad.login_with(
                "24hrs-of-bugs",
                "production",
                version="devel",
                credentials_file=args.credentials_file,
                timeout=LP_TIMEOUT_SECONDS,
            )
            self.can_tag = not args.no_tag
        else:
            log.info("II: Launchpad login anonymously")
            self.lp = Launchpad.login_anonymously(
                "24hrs-of-bugs", "production", ".shadow-cache", timeout=LP_TIMEOUT_SECONDS, version="devel"
            )
        self.distro = self.lp.distributions["ubuntu"]

        self._targets = KernelTargets().all
        self._monitored_names = {
            "package": {t.name for t in self._targets if t.type == "package"},
            "project": {t.name for t in self._targets if t.type == "project"},
        }

        # Per-run cache of bug.tags keyed by bug id, and the set of bugs
        # already reconciled this run, so a bug hit via several targets is
        # only dereferenced and processed once.
        self._tags_cache: dict[int, list[str]] = {}
        self._assignee_cache: dict[str, str] = {}
        # Bugs whose task list is not readable by this session, keyed by
        # bug id. Each target that finds such a bug contributes the task its
        # search returned, so they are not marked processed after one target.
        self._partial_bugs: dict[int, Any] = {}
        self._processed_bugs: set[int] = set()
        self.failures = 0
        self.skipped = 0

    def _entry_for(self, name: str, type_: str) -> Any:
        if type_ == "project":
            try:
                return self.lp.projects[name]
            except KeyError:
                log.warning("WW: Project not found: %s", name)
                return None
        entry = self.distro.getSourcePackage(name=name)
        if entry is None:
            log.warning("WW: Source package not found: %s", name)
        return entry

    def _bug_tags(self, bug: Any) -> list[str]:
        bug_id = bug.id
        if bug_id not in self._tags_cache:
            self._tags_cache[bug_id] = retry(f"bug {bug_id} tags", lambda: list(bug.tags))
        return self._tags_cache[bug_id]

    def _assignee(self, task: Any) -> str:
        """The display name of the task's assignee, cached per person link.

        Private persons and teams cannot be dereferenced by every session
        (Launchpad answers 401/403); fall back to the name in the link.
        """
        link = task.assignee_link
        if not link:
            return "unassigned"
        if link not in self._assignee_cache:
            try:
                name = retry(f"assignee {link}", lambda: task.assignee.display_name)
            except (LazrHTTPError, UrllibHTTPError, ValueError) as exc:
                name = person_name(link)
                log.info("II: Assignee %s not readable (%s); using its name", name, _http_status(exc) or exc)
            self._assignee_cache[link] = name
        return self._assignee_cache[link]

    @staticmethod
    def _duplicate_of(bug: Any) -> int | None:
        """The id of the bug this one duplicates, or None."""
        return link_id(bug.duplicate_of_link)

    def _task_record(self, task: Any) -> dict[str, Any] | None:
        """A bug task as a store target entry, or None if not monitored."""
        target = task_target(task.target_link)
        if target is None:
            return None
        name, type_, series = target
        if name not in self._monitored_names[type_]:
            return None
        return {
            "name": name,
            "type": type_,
            "series": series,
            "status": task.status,
            "importance": task.importance,
            "assignee": self._assignee(task),
            "date_created": iso(task.date_created.astimezone(UTC)),
        }

    def _monitored_tasks(self, bug: Any) -> list[dict[str, Any]]:
        """The bug's current tasks on monitored targets, from bug.bug_tasks."""
        tasks = retry(f"bug {bug.id} tasks", lambda: list(bug.bug_tasks))
        return [t for t in (self._task_record(task) for task in tasks) if t is not None]

    def scan_target(self, name: str, type_: str, since: datetime) -> None:
        """Query one target and reconcile every in-window bug into the store."""
        entry = retry(f"lookup {type_} {name}", lambda: self._entry_for(name, type_))
        if entry is None:
            return

        tasks = retry(
            f"searchTasks {type_} {name}",
            lambda: entry.searchTasks(status=SEARCH_STATUS, modified_since=since, omit_duplicates=False),
        )

        # Iterate defensively: each page is a separate HTTP fetch.
        iterator = iter(tasks)
        while True:
            if self._out_of_time():
                raise DeadlineReached(f"{type_} {name}")
            task = retry(f"page of {type_} {name}", lambda: next(iterator, None))
            if task is None:
                break

            bug_id = link_id(task.bug_link)
            if bug_id is None:
                self.failures += 1
                log.warning("WW: Task on %s (%s) missing bug link", name, type_)
                continue

            partial_bug = self._partial_bugs.get(bug_id)
            if partial_bug is None:
                if bug_id in self._processed_bugs:
                    continue
                self._processed_bugs.add(bug_id)

            # Isolate per-bug failures: one poisonous bug must not abort the
            # rest of the target's scan. Transient failures still count, so
            # the target's stamp is not advanced and the next run re-covers
            # the window. Permanent client errors (e.g. 401 on a private
            # bug) would fail identically on every run and stall the stamp
            # forever, so they are skipped instead.
            try:
                bug = partial_bug or retry(f"bug {bug_id}", lambda: task.bug)
                tags = self._bug_tags(bug)
                if "kernel-release-tracking-bug" in tags:
                    # Ignored entirely: never stored, never tagged.
                    if self.store.load_bug(bug_id) is not None:
                        self.store.remove_bug(bug_id)
                        log.info("II: Removed LP: #%s (release tracking bug)", bug_id)
                    continue
                self._upsert(bug, tags, task)
            except RetryExhausted as exc:
                self.failures += 1
                self._processed_bugs.discard(bug_id)
                log.warning("WW: Bug %s (%s) failed: %s", bug_id, name, exc)
            except (LazrHTTPError, UrllibHTTPError) as exc:
                if _is_permanent(exc):
                    self.skipped += 1
                    log.warning("WW: Bug %s (%s) skipped: %s", bug_id, name, _http_summary(exc))
                else:
                    self.failures += 1
                    self._processed_bugs.discard(bug_id)
                    log.warning("WW: Bug %s (%s) failed: %s", bug_id, name, _http_summary(exc))

    def _out_of_time(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def _upsert(self, bug: Any, tags: list[str], found: Any) -> None:
        """Reconcile one bug record with its current Launchpad tasks.

        The full task list (bug.bug_tasks) is re-examined on every sighting
        so the record always reflects Launchpad reality: retargeted or
        deleted tasks are preserved with the synthetic status "Removed".

        Launchpad refuses the whole task list when any task references
        something this session may not see (e.g. a private team). The bug
        is then reconciled from the task the search returned (found) alone,
        without marking anything removed.
        """
        bug_id = bug.id
        record = self.store.load_bug(bug_id) or {"id": bug_id, "targets": []}

        partial = bug_id in self._partial_bugs
        if not partial:
            try:
                current = self._monitored_tasks(bug)
            except (LazrHTTPError, UrllibHTTPError) as exc:
                if not _is_permanent(exc):
                    raise
                partial = True
                self._partial_bugs[bug_id] = bug
                log.info("II: Task list of LP: #%s not readable (%s)", bug_id, _http_summary(exc))
        if partial:
            visible = self._task_record(found)
            targets = merge_visible_targets(record["targets"], [visible] if visible else [])
        else:
            targets = merge_targets(record["targets"], current)
        if not targets:
            # No monitored tasks and nothing worth preserving.
            self.store.remove_bug(bug_id)
            log.info("II: Removed LP: #%s (no monitored tasks) -- %s", bug_id, bug.title)
            return

        # Ignore (and drop) bugs whose newest task predates the retention
        # window; the pruner would remove them again immediately.
        newest = max(parse_iso(t["date_created"]) for t in targets)
        if newest < self.now - timedelta(days=RETENTION_DAYS):
            self.store.remove_bug(bug_id)
            return

        record["title"] = bug.title
        record["duplicate_of"] = self._duplicate_of(bug)
        record["last_seen"] = iso(self.now)
        record["targets"] = targets
        # Drop legacy top-level fields superseded by the per-target data.
        for key in ("series", "importance", "status", "assignee"):
            record.pop(key, None)

        self.store.save_bug(record)
        log.info("II: Upserted LP: #%s%s -- %s", bug_id, " (partial)" if partial else "", bug.title)

        if self.can_tag:
            self._tag(bug, tags, record)

    def _tag(self, bug: Any, tags: list[str], record: dict[str, Any]) -> None:
        """Apply the daily-bug tags: kernel-daily-bug, plus
        linux-firmware-daily-bug for firmware targets.

        Every reconciled bug is tagged, whatever its status, age or duplicate
        state; tags already present are not written again. Best-effort:
        failures are logged, not fatal, and retried on the next sighting.
        """
        new_tags = []
        if "kernel-daily-bug" not in tags:
            new_tags.append("kernel-daily-bug")
        has_firmware = any(t["name"].startswith("linux-firmware") for t in record["targets"])
        if has_firmware and "linux-firmware-daily-bug" not in tags:
            new_tags.append("linux-firmware-daily-bug")
        if not new_tags:
            return
        log.info("II: Tagging LP: #%s with %s", bug.id, new_tags)

        def _save() -> None:
            bug.tags = tags + new_tags
            bug.lp_save()

        try:
            retry(f"tag bug {bug.id}", _save)
            self._tags_cache[bug.id] = tags + new_tags
        except Exception as exc:  # noqa: BLE001 - tagging is best-effort
            log.warning("WW: Failed to tag LP: #%s: %s", bug.id, exc)

    def run(self) -> None:
        """Scan all kernel targets and update the store.

        Self-healing: each target has its own scan stamp, advanced only when
        that target scanned without failures, so a failed or unreached target
        is re-covered on the next run (the fudge factor absorbs the overlap).
        Targets are scanned oldest stamp first, so every run makes progress
        on the backlog.

        The scan stops early when the time budget is used up or too many
        targets fail back to back (Launchpad is likely down). Everything
        reconciled so far is kept and the checkpoint is still written, so
        the next run resumes with the targets that were not reached.
        """
        targets = sorted({(t.name, t.type) for t in self._targets})
        if not targets:
            log.error("EE: No kernel targets to scan; leaving the checkpoint untouched")
            return

        stamps = self._initial_stamps(targets)
        seed = self.now - timedelta(days=self.args.seed_days)
        fudge = timedelta(minutes=self.args.fudge_minutes)

        def since_for(name: str, type_: str) -> datetime:
            stamp = stamps.get(target_key(name, type_))
            return seed if stamp is None else stamp - fudge

        targets.sort(key=lambda t: (since_for(*t), t))
        log.info(
            "II: Scanning %d targets (%d unseen, oldest since %s)",
            len(targets),
            sum(1 for t in targets if target_key(*t) not in stamps),
            iso(since_for(*targets[0])),
        )

        done = failed = consecutive = 0
        stopped = None
        for name, type_ in targets:
            if self._out_of_time():
                stopped = f"time budget of {self.max_runtime} minutes used up"
                break
            failures = self.failures
            try:
                self.scan_target(name, type_, since_for(name, type_))
            except DeadlineReached:
                stopped = f"time budget of {self.max_runtime} minutes used up while scanning {type_} {name}"
                break
            except RetryExhausted as exc:
                self.failures += 1
                log.warning("WW: Target %s (%s) failed: %s", name, type_, exc)
            except (LazrHTTPError, UrllibHTTPError) as exc:
                self.failures += 1
                log.warning("WW: Target %s (%s) failed: %s", name, type_, _http_summary(exc))
            done += 1
            if self.failures == failures:
                stamps[target_key(name, type_)] = self.now
                consecutive = 0
            else:
                failed += 1
                consecutive += 1
                if self.max_target_failures and consecutive >= self.max_target_failures:
                    stopped = f"{consecutive} targets failed in a row"
                    break

        self.prune()

        if self.skipped:
            log.warning("WW: %d bug(s) skipped due to permanent errors", self.skipped)
        if stopped:
            log.warning("WW: Stopping early: %s", stopped)
        unreached = len(targets) - done
        if failed or unreached:
            log.warning(
                "WW: %d target(s) keep their previous stamp (%d failed, %d not scanned)",
                failed + unreached,
                failed,
                unreached,
            )

        # Stamps of targets no longer monitored are dropped.
        current = {target_key(*t) for t in targets}
        self.store.write_last_run(self.now, {k: v for k, v in stamps.items() if k in current})
        log.info("II: Wrote checkpoint at %s", iso(self.now))

    def _initial_stamps(self, targets: list[tuple[str, str]]) -> dict[str, datetime]:
        """The per-target scan stamps to resume from.

        A legacy checkpoint (a global last-run stamp only) means every target
        was scanned up to that stamp. Targets without a stamp are new and are
        seeded with the full history.
        """
        stamps = self.store.read_target_stamps()
        if stamps is not None:
            return stamps
        last_run = self.store.read_last_run()
        if last_run is None:
            log.info("II: No checkpoint; seeding every target")
            return {}
        log.info("II: Migrating legacy checkpoint %s to per-target stamps", iso(last_run))
        return {target_key(*t): last_run for t in targets}

    def prune(self) -> None:
        cutoff = self.now - timedelta(days=RETENTION_DAYS)
        removed = 0
        for record in self.store.all_bugs():
            newest = max(parse_iso(t["date_created"]) for t in record["targets"])
            if newest < cutoff:
                self.store.remove_bug(record["id"])
                removed += 1
        if removed:
            log.info("II: Pruned %d bug(s) older than %d days", removed, RETENTION_DAYS)


def main() -> None:
    parser = ArgumentParser(
        description="Scan Launchpad for newly opened Ubuntu kernel bugs into the JSON store.",
        formatter_class=RawDescriptionHelpFormatter,
    )
    parser.add_argument("--state-dir", default=".", help="Directory for the store (bugs/, last-run.json).")
    parser.add_argument(
        "--credentials-file",
        default=os.path.expanduser(os.path.join("~/.config", "24hrs-of-bugs", "credentials-production")),
        help="Launchpad credentials file. Required for tagging bugs.",
    )
    parser.add_argument("--no-tag", action="store_true", help="Do not tag bugs on Launchpad.")
    parser.add_argument(
        "--seed-days",
        type=int,
        default=RETENTION_DAYS,
        help="History to ingest for a target without a scan stamp.",
    )
    parser.add_argument(
        "--fudge-minutes",
        type=int,
        default=FUDGE_MINUTES,
        help="Overlap subtracted from each target's scan stamp on incremental runs.",
    )
    parser.add_argument(
        "--max-runtime",
        type=int,
        default=MAX_RUNTIME_MINUTES,
        metavar="MINUTES",
        help="Stop scanning after this many minutes; the next run resumes (0: no limit).",
    )
    parser.add_argument(
        "--max-target-failures",
        type=int,
        default=MAX_TARGET_FAILURES,
        metavar="N",
        help="Stop scanning after N targets fail in a row (0: no limit).",
    )
    parser.add_argument("--datetime", help="Treat this UTC 'YYYY-MM-DD HH:MM' as 'now' (for testing).")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.datetime:
        args.now = datetime.strptime(args.datetime + ":00+0000", "%Y-%m-%d %H:%M:%S%z")
    else:
        args.now = datetime.now(UTC)
    log.info("II: Now: %s", iso(args.now))

    store = Store(os.path.abspath(args.state_dir))
    Scanner(args, store).run()
    log.info("II: Finished: %s", iso(datetime.now(UTC)))


if __name__ == "__main__":
    main()
