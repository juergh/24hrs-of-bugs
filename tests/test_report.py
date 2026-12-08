import importlib.util
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

_HERE = os.path.dirname(__file__)
_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import common  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, "..", filename))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load("render_html", "render-html.py")
fetch = _load("fetch_bugs", "fetch-bugs.py")

NOW = datetime(2026, 11, 19, 1, 0, tzinfo=UTC)


def _target(name, days_ago, series="", status="New", importance="Medium", assignee="unassigned"):
    return {
        "name": name,
        "type": "package",
        "series": series,
        "status": status,
        "importance": importance,
        "assignee": assignee,
        "date_created": common.iso(NOW - timedelta(days=days_ago)),
    }


def _bug(bug_id, *targets, duplicate_of=None):
    return {
        "id": bug_id,
        "title": f"bug {bug_id}",
        "duplicate_of": duplicate_of,
        "targets": list(targets),
    }


def test_iso_roundtrip():
    assert common.parse_iso(common.iso(NOW)) == NOW


def test_window_membership_uses_newest_target():
    # Bug opened long ago but a target task was added 2 hours ago.
    record = _bug(1, _target("linux", 40), _target("linux-aws", 0))
    assert render._bug_in_window(record, NOW, 1) is not None  # 24h
    assert render._bug_in_window(record, NOW, 90) is not None


def test_window_membership_excludes_old():
    record = _bug(2, _target("linux", 40))
    assert render._bug_in_window(record, NOW, 1) is None
    assert render._bug_in_window(record, NOW, 7) is None
    assert render._bug_in_window(record, NOW, 30) is None
    assert render._bug_in_window(record, NOW, 90) is not None


def test_rows_sorted_newest_first():
    bugs = [
        _bug(1, _target("linux", 5)),
        _bug(2, _target("linux", 1)),
        _bug(3, _target("linux", 3)),
    ]
    rows = render._rows(bugs, NOW)
    assert [r["id"] for r in rows] == [2, 3, 1]


def test_rows_exclude_beyond_retention():
    bugs = [
        _bug(1, _target("linux", 60)),
        _bug(2, _target("linux", 100)),
    ]
    rows = render._rows(bugs, NOW)
    assert [r["id"] for r in rows] == [1]


def test_counts_cumulative_windows():
    bugs = [
        _bug(1, _target("linux", 0)),
        _bug(2, _target("linux", 5)),
        _bug(3, _target("linux", 20)),
        _bug(4, _target("linux", 60)),
    ]
    rows = render._rows(bugs, NOW)
    counts = render._counts(rows, NOW)
    assert counts["24-hours"] == 1
    assert counts["7-days"] == 2
    assert counts["30-days"] == 3
    assert counts["90-days"] == 4


def test_store_upsert_and_prune(tmp_path):
    store = common.Store(str(tmp_path))
    assert store.read_last_run() is None

    store.save_bug(_bug(10, _target("linux", 0)))
    store.save_bug(_bug(11, _target("linux", 100)))

    loaded = store.load_bug(10)
    assert loaded is not None
    assert loaded["title"] == "bug 10"

    # Emulate the pruner.
    cutoff = NOW - timedelta(days=common.RETENTION_DAYS)
    for record in list(store.all_bugs()):
        newest = max(common.parse_iso(t["date_created"]) for t in record["targets"])
        if newest < cutoff:
            store.remove_bug(record["id"])

    assert store.load_bug(10) is not None
    assert store.load_bug(11) is None


def test_last_run_roundtrip(tmp_path):
    store = common.Store(str(tmp_path))
    store.write_last_run(NOW)
    assert store.read_last_run() == NOW


def test_render_anchors_to_last_run(tmp_path):
    store = common.Store(str(tmp_path))
    # Bug opened 60 hours ago; the store was last scanned 48 hours ago, so
    # relative to the stamp the bug is 12 hours old (inside the 24h window),
    # while relative to the render wall-clock it is 60 hours old (outside).
    bug30 = _bug(
        30,
        {
            "name": "linux",
            "type": "package",
            "series": "",
            "status": "New",
            "importance": "Medium",
            "assignee": "unassigned",
            "date_created": common.iso(NOW - timedelta(hours=60)),
        },
    )
    store.save_bug(bug30)
    stamp = NOW - timedelta(hours=48)
    store.write_last_run(stamp)
    render.render(store, NOW, str(tmp_path))

    page = open(os.path.join(tmp_path, "index.html")).read()
    # The data anchor is the last-run stamp, not the render time...
    assert f'data-as-of="{common.iso(stamp)}"' in page
    assert f"data as of {stamp.strftime('%Y-%m-%d %H:%M UTC')}" in page
    # ...so window selection and preset counts are relative to the stamp.
    assert 'data-slug="24-hours" data-days="1">24 hours <span class="k-range-count">1</span>' in page
    # The footer still records the actual render time.
    assert f"Generated {NOW.strftime('%Y-%m-%d %H:%M UTC')}" in page


def _render_page(tmp_path, targets):
    store = common.Store(str(tmp_path))
    store.save_bug(_bug(40, _target("linux", 0)))
    store.write_last_run(NOW, targets)
    render.render(store, NOW, str(tmp_path))
    return open(os.path.join(tmp_path, "index.html")).read()


def test_render_complete_scan_has_no_partial_note(tmp_path):
    page = _render_page(tmp_path, {"package/linux": NOW, "package/linux-aws": NOW})
    assert "partial scan" not in page
    assert f"data as of {NOW.strftime('%Y-%m-%d %H:%M UTC')}.</p>" in page


def test_render_legacy_checkpoint_has_no_partial_note(tmp_path):
    assert "partial scan" not in _render_page(tmp_path, None)


def test_render_flags_partial_scan(tmp_path):
    old = NOW - timedelta(days=2)
    page = _render_page(
        tmp_path,
        {"package/linux": NOW, "package/linux-aws": old, "package/linux-gcp": NOW - timedelta(days=1)},
    )
    assert "partial scan, 2 of 3 targets pending</span>.</p>" in page
    assert f"current as of {old.strftime('%Y-%m-%d %H:%M UTC')} at the oldest" in page


def test_retry_gives_up(monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise ConnectionError("flaky")

    with pytest.raises(fetch.RetryExhausted):
        fetch.retry("boom", boom)
    assert calls["n"] == fetch.RETRY_ATTEMPTS


def test_retry_succeeds_after_failures(monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("flaky")
        return "ok"

    assert fetch.retry("flaky", flaky) == "ok"
    assert calls["n"] == 3


def test_retry_retries_socket_timeouts(monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def slow():
        calls["n"] += 1
        if calls["n"] < 2:
            raise TimeoutError("timed out")
        return "ok"

    assert fetch.retry("slow", slow) == "ok"
    assert calls["n"] == 2


def test_scanner_logs_in_with_timeout(monkeypatch, tmp_path):
    from types import SimpleNamespace

    seen = {}

    class FakeLaunchpad:
        @staticmethod
        def login_anonymously(*args, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(distributions={"ubuntu": None})

    monkeypatch.setattr(fetch, "Launchpad", FakeLaunchpad)
    monkeypatch.setattr(fetch, "KernelTargets", lambda: SimpleNamespace(all=[]))
    args = SimpleNamespace(now=NOW, credentials_file=None, no_tag=True, max_runtime=60, max_target_failures=10)
    fetch.Scanner(args, common.Store(str(tmp_path)))
    assert seen["timeout"] == fetch.LP_TIMEOUT_SECONDS


def test_retry_raises_non_retryable_immediately():
    calls = {"n": 0}

    def bad():
        calls["n"] += 1
        raise ValueError("invalid")

    with pytest.raises(ValueError, match="invalid"):
        fetch.retry("bad", bad)
    assert calls["n"] == 1

    http_calls = {"n": 0}

    def bad_http():
        http_calls["n"] += 1
        raise fetch.UrllibHTTPError("http://example.com", 404, "Not Found", {}, None)

    with pytest.raises(fetch.UrllibHTTPError):
        fetch.retry("bad_http", bad_http)
    assert http_calls["n"] == 1


def test_retry_retries_retryable_http_error(monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def flaky_http():
        calls["n"] += 1
        if calls["n"] < 2:
            raise fetch.UrllibHTTPError("http://example.com", 503, "Unavailable", {}, None)
        return "recovered"

    assert fetch.retry("flaky_http", flaky_http) == "recovered"
    assert calls["n"] == 2


def test_task_target_parsing():
    # Unversioned distribution task.
    assert fetch.task_target("https://api.launchpad.net/devel/ubuntu/+source/linux") == ("linux", "package", "")
    # Series (nomination) task.
    assert fetch.task_target("https://api.launchpad.net/devel/ubuntu/noble/+source/linux") == (
        "linux",
        "package",
        "noble",
    )
    # Project task.
    assert fetch.task_target("https://api.launchpad.net/devel/canonical-kernel-snaps") == (
        "canonical-kernel-snaps",
        "project",
        "",
    )
    # Source package task on a non-Ubuntu distribution is not monitored.
    assert fetch.task_target("https://api.launchpad.net/devel/debian/+source/linux") is None
    # Archive tasks, as found on CVE tracker bugs, are not distribution tasks
    # and must not be mistaken for series tasks.
    esm = "https://api.launchpad.net/devel/~ubuntu-esm/+archive/ubuntu"
    assert fetch.task_target(f"{esm}/esm/+source/linux") is None
    assert fetch.task_target(f"{esm}/esm-infra-security/+source/linux") is None
    assert fetch.task_target(f"{esm}/esm-infra-security/+source/linux/focal") is None


def test_merge_targets_marks_missing_as_removed():
    old = [_target("linux", 5)]
    current = [_target("linux-aws", 1, status="Confirmed")]
    merged = fetch.merge_targets(old, current)
    by_name = {t["name"]: t for t in merged}
    assert by_name["linux"]["status"] == "Removed"
    # The original creation date is preserved for the audit trail.
    assert by_name["linux"]["date_created"] == old[0]["date_created"]
    assert by_name["linux-aws"]["status"] == "Confirmed"


def test_merge_targets_revives_reappearing_task():
    old = [_target("linux", 5, status="Removed"), _target("linux-aws", 3)]
    current = [_target("linux", 5, status="Confirmed")]
    merged = fetch.merge_targets(old, current)
    by_name = {t["name"]: t for t in merged}
    assert by_name["linux"]["status"] == "Confirmed"
    assert by_name["linux-aws"]["status"] == "Removed"


def test_merge_targets_distinguishes_series():
    old = [_target("linux", 5, series="jammy")]
    current = [_target("linux", 5, series="noble")]
    merged = fetch.merge_targets(old, current)
    assert len(merged) == 2
    by_series = {t["series"]: t for t in merged}
    assert by_series["jammy"]["status"] == "Removed"
    assert by_series["noble"]["status"] == "New"


def test_duplicate_of_parsing():
    class Dup:
        duplicate_of_link = "https://api.launchpad.net/devel/bugs/2173618"

    class NoDup:
        duplicate_of_link = None

    assert fetch.Scanner._duplicate_of(Dup()) == 2173618
    assert fetch.Scanner._duplicate_of(NoDup()) is None


def test_link_id():
    assert fetch.link_id("https://api.launchpad.net/devel/bugs/2173618") == 2173618
    assert fetch.link_id("https://api.launchpad.net/devel/bugs/2173618/") == 2173618
    assert fetch.link_id(None) is None
    assert fetch.link_id("") is None
    assert fetch.link_id("not-a-number") is None


def _scanner(store):
    """A Scanner wired to a store without logging in to Launchpad."""
    scanner = object.__new__(fetch.Scanner)
    scanner.store = store
    scanner.now = NOW
    scanner.can_tag = False
    scanner.failures = 0
    scanner.skipped = 0
    scanner.max_runtime = 0
    scanner.max_target_failures = 0
    scanner._deadline = None
    scanner._processed_bugs = set()
    scanner._tags_cache = {}
    scanner._assignee_cache = {}
    scanner._partial_bugs = {}
    scanner._monitored_names = {"package": {"linux"}, "project": set()}
    return scanner


def test_person_name():
    assert fetch.person_name("https://api.launchpad.net/devel/~ubuntu-advantage") == "ubuntu-advantage"
    assert fetch.person_name("https://api.launchpad.net/devel/~juergh/") == "juergh"


def test_assignee_unassigned_without_request(tmp_path):
    scanner = _scanner(common.Store(str(tmp_path)))

    class Task:
        assignee_link = None

        @property
        def assignee(self):
            raise AssertionError("must not dereference an empty assignee")

    assert scanner._assignee(Task()) == "unassigned"


def test_assignee_display_name_is_cached(tmp_path):
    scanner = _scanner(common.Store(str(tmp_path)))
    calls = {"n": 0}

    class Person:
        @property
        def display_name(self):
            calls["n"] += 1
            return "Juerg Haefliger"

    class Task:
        assignee_link = "https://api.launchpad.net/devel/~juergh"
        assignee = Person()

    assert scanner._assignee(Task()) == "Juerg Haefliger"
    assert scanner._assignee(Task()) == "Juerg Haefliger"
    assert calls["n"] == 1


def test_assignee_private_team_falls_back_to_link_name(tmp_path):
    from httplib2 import Response
    from lazr.restfulclient.errors import Unauthorized

    scanner = _scanner(common.Store(str(tmp_path)))
    calls = {"n": 0}

    class PrivateTeam:
        @property
        def display_name(self):
            calls["n"] += 1
            raise Unauthorized(Response({"status": 401}), b"launchpad.LimitedView")

    class Task:
        assignee_link = "https://api.launchpad.net/devel/~ubuntu-advantage"
        assignee = PrivateTeam()

    assert scanner._assignee(Task()) == "ubuntu-advantage"
    assert scanner._assignee(Task()) == "ubuntu-advantage"
    assert calls["n"] == 1


def test_scan_target_isolates_bug_dereference_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch.time, "sleep", lambda *_: None)
    store = common.Store(str(tmp_path))
    scanner = _scanner(store)

    class BrokenTask:
        bug_link = "https://api.launchpad.net/devel/bugs/1"

        @property
        def bug(self):
            raise ConnectionError("LP timeout")

    class GoodTaskItem:
        target_link = "https://api.launchpad.net/devel/ubuntu/+source/linux"
        status = "New"
        importance = "Medium"
        assignee_link = None
        date_created = NOW - timedelta(hours=1)

    class GoodBug:
        id = 2
        title = "Good bug"
        duplicate_of_link = None
        tags: list[str] = []
        bug_tasks = [GoodTaskItem()]

    class GoodTask:
        bug_link = "https://api.launchpad.net/devel/bugs/2"

        @property
        def bug(self):
            return GoodBug()

    class FakeEntry:
        def searchTasks(self, **kwargs):
            return [BrokenTask(), GoodTask()]

    scanner._entry_for = lambda name, type_: FakeEntry()

    scanner.scan_target("linux", "package", NOW - timedelta(days=1))
    assert scanner.failures == 1
    assert 1 not in scanner._processed_bugs
    assert 2 in scanner._processed_bugs
    assert store.load_bug(1) is None
    saved = store.load_bug(2)
    assert saved is not None
    assert saved["title"] == "Good bug"
    assert saved["targets"][0]["name"] == "linux"


def _unauthorized():
    from httplib2 import Response
    from lazr.restfulclient.errors import Unauthorized

    return Unauthorized(Response({"status": 401}), b"(<Person ubuntu-advantage>, 'name', 'launchpad.LimitedView')")


def test_is_permanent():
    assert fetch._is_permanent(_unauthorized())
    assert fetch._is_permanent(fetch.UrllibHTTPError("http://example.com", 404, "Not Found", {}, None))
    assert not fetch._is_permanent(fetch.UrllibHTTPError("http://example.com", 429, "Too Many", {}, None))
    assert not fetch._is_permanent(fetch.UrllibHTTPError("http://example.com", 503, "Unavailable", {}, None))
    assert not fetch._is_permanent(ConnectionError("reset"))


def test_http_summary_is_one_line():
    summary = fetch._http_summary(_unauthorized())
    assert summary == "HTTP 401 (<Person ubuntu-advantage>, 'name', 'launchpad.LimitedView')"
    assert fetch._http_summary(fetch.UrllibHTTPError("http://x", 404, "Not Found", {}, None)) == "HTTP 404 Not Found"


def test_permanent_bug_error_does_not_block_last_run(tmp_path):
    from types import SimpleNamespace

    store = common.Store(str(tmp_path))
    store.write_last_run(NOW - timedelta(days=1))
    scanner = _scanner(store)
    scanner.args = SimpleNamespace(seed_days=90, fudge_minutes=15)
    scanner._targets = [SimpleNamespace(name="linux", type="package")]

    class PrivateTask:
        bug_link = "https://api.launchpad.net/devel/bugs/1"

        @property
        def bug(self):
            raise _unauthorized()

    class FakeEntry:
        def searchTasks(self, **kwargs):
            return [PrivateTask()]

    scanner._entry_for = lambda name, type_: FakeEntry()

    scanner.run()
    assert scanner.failures == 0
    assert scanner.skipped == 1
    assert store.read_target_stamps() == {"package/linux": NOW}


def test_permanent_target_error_still_blocks_last_run(tmp_path):
    from types import SimpleNamespace

    store = common.Store(str(tmp_path))
    store.write_last_run(NOW - timedelta(days=1))
    scanner = _scanner(store)
    scanner.args = SimpleNamespace(seed_days=90, fudge_minutes=15)
    scanner._targets = [SimpleNamespace(name="linux", type="package")]

    class FakeEntry:
        def searchTasks(self, **kwargs):
            raise fetch.UrllibHTTPError("http://example.com", 404, "Not Found", {}, None)

    scanner._entry_for = lambda name, type_: FakeEntry()

    scanner.run()
    assert scanner.failures == 1
    assert store.read_target_stamps() == {"package/linux": NOW - timedelta(days=1)}


def _checkpoint_scanner(store, *names, fail=()):
    """A scanner over package targets whose scan_target only records calls."""
    from types import SimpleNamespace

    scanner = _scanner(store)
    scanner.args = SimpleNamespace(seed_days=90, fudge_minutes=15)
    scanner._targets = [SimpleNamespace(name=n, type="package") for n in names]
    scanner.calls = []

    def scan_target(name, type_, since):
        scanner.calls.append((name, since))
        if name in fail:
            raise fetch.RetryExhausted(f"{name}: down")

    scanner.scan_target = scan_target
    return scanner


def test_checkpoint_roundtrip(tmp_path):
    store = common.Store(str(tmp_path))
    assert store.read_target_stamps() is None
    store.write_last_run(NOW, {"package/linux": NOW - timedelta(hours=1)})
    assert store.read_last_run() == NOW
    assert store.read_target_stamps() == {"package/linux": NOW - timedelta(hours=1)}


def test_checkpoint_seeds_every_target_without_one(tmp_path):
    store = common.Store(str(tmp_path))
    scanner = _checkpoint_scanner(store, "linux", "linux-aws")
    scanner.run()
    assert scanner.calls == [("linux", NOW - timedelta(days=90)), ("linux-aws", NOW - timedelta(days=90))]
    assert store.read_last_run() == NOW
    assert store.read_target_stamps() == {"package/linux": NOW, "package/linux-aws": NOW}


def test_checkpoint_migrates_legacy_stamp(tmp_path):
    store = common.Store(str(tmp_path))
    legacy = NOW - timedelta(days=5)
    store.write_last_run(legacy)
    scanner = _checkpoint_scanner(store, "linux", "linux-aws", fail={"linux-aws"})
    scanner.run()
    since = legacy - timedelta(minutes=15)
    assert scanner.calls == [("linux", since), ("linux-aws", since)]
    # The failed target keeps the legacy stamp rather than being forgotten,
    # which would re-seed it with 90 days of history.
    assert store.read_target_stamps() == {"package/linux": NOW, "package/linux-aws": legacy}
    assert store.read_last_run() == NOW


def test_checkpoint_failed_target_keeps_stamp_others_advance(tmp_path):
    store = common.Store(str(tmp_path))
    old = NOW - timedelta(days=2)
    store.write_last_run(old, {"package/linux": old, "package/linux-aws": old})
    scanner = _checkpoint_scanner(store, "linux", "linux-aws", fail={"linux"})
    scanner.run()
    assert scanner.failures == 1
    assert store.read_target_stamps() == {"package/linux": old, "package/linux-aws": NOW}
    # last_run always records the latest run, complete or not.
    assert store.read_last_run() == NOW


def test_checkpoint_scans_oldest_first_with_own_window(tmp_path):
    store = common.Store(str(tmp_path))
    recent, stale = NOW - timedelta(hours=1), NOW - timedelta(days=3)
    store.write_last_run(recent, {"package/linux": recent, "package/linux-aws": stale})
    scanner = _checkpoint_scanner(store, "linux", "linux-aws", "linux-gcp")
    scanner.run()
    fudge = timedelta(minutes=15)
    # The unseen target needs the full history, so it is the oldest of all.
    assert scanner.calls == [
        ("linux-gcp", NOW - timedelta(days=90)),
        ("linux-aws", stale - fudge),
        ("linux", recent - fudge),
    ]


def test_checkpoint_drops_retired_targets(tmp_path):
    store = common.Store(str(tmp_path))
    old = NOW - timedelta(days=1)
    store.write_last_run(old, {"package/linux": old, "package/linux-retired": old})
    _checkpoint_scanner(store, "linux").run()
    assert store.read_target_stamps() == {"package/linux": NOW}


def test_deadline_stops_before_next_target(tmp_path):
    store = common.Store(str(tmp_path))
    old = NOW - timedelta(days=1)
    store.write_last_run(old, {"package/linux": old, "package/linux-aws": old})
    scanner = _checkpoint_scanner(store, "linux", "linux-aws")
    scanner.max_runtime = 60
    scanner._deadline = fetch.time.monotonic() + 3600
    scan = scanner.scan_target

    def scan_then_expire(name, type_, since):
        scan(name, type_, since)
        scanner._deadline = fetch.time.monotonic() - 1

    scanner.scan_target = scan_then_expire
    scanner.run()
    assert [name for name, _ in scanner.calls] == ["linux"]
    # The finished target advances, the unreached one keeps its stamp, and
    # the checkpoint is written so the next run resumes from there.
    assert store.read_target_stamps() == {"package/linux": NOW, "package/linux-aws": old}
    assert store.read_last_run() == NOW


def test_deadline_interrupts_target_between_pages(tmp_path):
    from types import SimpleNamespace

    store = common.Store(str(tmp_path))
    old = NOW - timedelta(days=1)
    store.write_last_run(old, {"package/linux": old})
    scanner = _scanner(store)
    scanner.args = SimpleNamespace(seed_days=90, fudge_minutes=15)
    scanner._targets = [SimpleNamespace(name="linux", type="package")]
    scanner.max_runtime = 60
    scanner._deadline = fetch.time.monotonic() + 3600

    class ExpiringTask:
        bug_link = "https://api.launchpad.net/devel/bugs/1"

        @property
        def bug(self):
            scanner._deadline = fetch.time.monotonic() - 1
            raise _unauthorized()

    class NeverReached:
        bug_link = "https://api.launchpad.net/devel/bugs/2"

        @property
        def bug(self):
            raise AssertionError("scanned past the deadline")

    class FakeEntry:
        def searchTasks(self, **kwargs):
            return [ExpiringTask(), NeverReached()]

    scanner._entry_for = lambda name, type_: FakeEntry()
    scanner.run()
    # An interrupted target is incomplete, so its stamp must not advance.
    assert store.read_target_stamps() == {"package/linux": old}
    assert scanner.failures == 0


def test_consecutive_target_failures_stop_the_scan(tmp_path):
    store = common.Store(str(tmp_path))
    old = NOW - timedelta(days=1)
    names = ["linux", "linux-aws", "linux-gcp", "linux-oem"]
    store.write_last_run(old, {f"package/{n}": old for n in names})
    scanner = _checkpoint_scanner(store, *names, fail={"linux-aws", "linux-gcp", "linux-oem"})
    scanner.max_target_failures = 2
    scanner.run()
    assert [name for name, _ in scanner.calls] == ["linux", "linux-aws", "linux-gcp"]
    assert store.read_target_stamps() == {
        "package/linux": NOW,
        "package/linux-aws": old,
        "package/linux-gcp": old,
        "package/linux-oem": old,
    }


def test_successful_target_resets_failure_streak(tmp_path):
    store = common.Store(str(tmp_path))
    names = ["a", "b", "c", "d", "e"]
    scanner = _checkpoint_scanner(store, *names, fail={"a", "c", "e"})
    scanner.max_target_failures = 2
    scanner.run()
    assert [name for name, _ in scanner.calls] == names


def test_checkpoint_untouched_without_targets(tmp_path):
    store = common.Store(str(tmp_path))
    old = NOW - timedelta(days=1)
    store.write_last_run(old, {"package/linux": old})
    _checkpoint_scanner(store).run()
    assert store.read_last_run() == old
    assert store.read_target_stamps() == {"package/linux": old}


class _FakeTask:
    def __init__(self, name, status="New", days_ago=0):
        self.target_link = f"https://api.launchpad.net/devel/ubuntu/+source/{name}"
        self.status = status
        self.importance = "Medium"
        self.assignee_link = None
        self.date_created = NOW - timedelta(days=days_ago)


class _FakeBug:
    def __init__(self, bug_id, *tasks, tags=(), duplicate_of=None):
        self.id = bug_id
        self.title = f"bug {bug_id}"
        self.duplicate_of_link = f"https://api.launchpad.net/devel/bugs/{duplicate_of}" if duplicate_of else None
        self.bug_tasks = list(tasks)
        self.tags = list(tags)
        self.saved = 0

    def lp_save(self):
        self.saved += 1


def _tagging_scanner(store):
    scanner = _scanner(store)
    scanner.can_tag = True
    scanner._monitored_names = {"package": {"linux", "linux-firmware"}, "project": set()}
    return scanner


def test_tag_old_closed_firmware_bug(tmp_path):
    scanner = _tagging_scanner(common.Store(str(tmp_path)))
    bug = _FakeBug(1, _FakeTask("linux-firmware", status="Fix Released", days_ago=30))
    scanner._upsert(bug, list(bug.tags), bug.bug_tasks[0])
    assert bug.tags == ["kernel-daily-bug", "linux-firmware-daily-bug"]
    assert bug.saved == 1


def test_tag_duplicate_bug(tmp_path):
    scanner = _tagging_scanner(common.Store(str(tmp_path)))
    bug = _FakeBug(1, _FakeTask("linux", days_ago=10), duplicate_of=2)
    scanner._upsert(bug, list(bug.tags), bug.bug_tasks[0])
    assert bug.tags == ["kernel-daily-bug"]


def test_tag_skips_write_when_already_tagged(tmp_path):
    scanner = _tagging_scanner(common.Store(str(tmp_path)))
    bug = _FakeBug(1, _FakeTask("linux-firmware"), tags=["kernel-daily-bug", "linux-firmware-daily-bug"])
    scanner._upsert(bug, list(bug.tags), bug.bug_tasks[0])
    assert bug.saved == 0


def test_no_tagging_without_permission(tmp_path):
    store = common.Store(str(tmp_path))
    scanner = _tagging_scanner(store)
    scanner.can_tag = False
    bug = _FakeBug(1, _FakeTask("linux"))
    scanner._upsert(bug, list(bug.tags), bug.bug_tasks[0])
    assert bug.saved == 0
    assert bug.tags == []
    assert store.load_bug(1) is not None


def test_release_tracking_bug_is_ignored_entirely(tmp_path):
    store = common.Store(str(tmp_path))
    store.save_bug(_bug(1, _target("linux", 1)))
    scanner = _tagging_scanner(store)
    tracker = _FakeBug(1, _FakeTask("linux"), tags=["kernel-release-tracking-bug"])

    class TrackerTask:
        bug_link = "https://api.launchpad.net/devel/bugs/1"
        bug = tracker

    class FakeEntry:
        def searchTasks(self, **kwargs):
            return [TrackerTask()]

    scanner._entry_for = lambda name, type_: FakeEntry()
    scanner.scan_target("linux", "package", NOW - timedelta(days=1))
    assert store.load_bug(1) is None
    assert tracker.saved == 0
    assert tracker.tags == ["kernel-release-tracking-bug"]


class _RestrictedBug(_FakeBug):
    """A public bug whose task list Launchpad refuses (private team on a task)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.task_list_reads = 0

    @property
    def bug_tasks(self):
        self.task_list_reads += 1
        raise _unauthorized()

    @bug_tasks.setter
    def bug_tasks(self, value):
        pass


class _SearchHit:
    """A searchTasks result: one readable task plus a lazily fetched bug."""

    def __init__(self, bug, task):
        self.bug_link = f"https://api.launchpad.net/devel/bugs/{bug.id}"
        self.target_link = task.target_link
        self.status = task.status
        self.importance = task.importance
        self.assignee_link = task.assignee_link
        self.date_created = task.date_created
        self._bug = bug
        self.bug_fetches = 0

    @property
    def bug(self):
        self.bug_fetches += 1
        return self._bug


def _search_scanner(store, results):
    scanner = _tagging_scanner(store)

    class FakeEntry:
        def __init__(self, hits):
            self.hits = hits

        def searchTasks(self, **kwargs):
            return self.hits

    scanner._entry_for = lambda name, type_: FakeEntry(results[name])
    return scanner


def test_merge_visible_targets_keeps_unseen_entries():
    old = [_target("linux", 5, series="noble", status="Confirmed"), _target("linux", 5, status="New")]
    visible = [_target("linux", 5, status="Triaged")]
    merged = fetch.merge_visible_targets(old, visible)
    assert [(t["series"], t["status"]) for t in merged] == [("", "Triaged"), ("noble", "Confirmed")]


def test_unreadable_task_list_falls_back_to_search_hit(tmp_path):
    store = common.Store(str(tmp_path))
    bug = _RestrictedBug(2183727, tags=["kernel-daily-bug"])
    hit = _SearchHit(bug, _FakeTask("linux", status="Confirmed", days_ago=5))
    scanner = _search_scanner(store, {"linux": [hit]})

    scanner.scan_target("linux", "package", NOW - timedelta(days=1))
    assert scanner.failures == 0
    assert scanner.skipped == 0
    saved = store.load_bug(2183727)
    assert saved is not None
    assert saved["title"] == "bug 2183727"
    assert [(t["name"], t["status"]) for t in saved["targets"]] == [("linux", "Confirmed")]
    # The bug already carries its only applicable tag, so nothing is written.
    assert bug.saved == 0


def test_unreadable_task_list_does_not_mark_stored_tasks_removed(tmp_path):
    store = common.Store(str(tmp_path))
    store.save_bug(_bug(1, _target("linux", 5, series="noble", status="Confirmed"), _target("linux", 5)))
    bug = _RestrictedBug(1)
    hit = _SearchHit(bug, _FakeTask("linux", status="Triaged", days_ago=5))
    _search_scanner(store, {"linux": [hit]}).scan_target("linux", "package", NOW - timedelta(days=1))
    saved = store.load_bug(1)
    assert saved is not None
    assert [(t["series"], t["status"]) for t in saved["targets"]] == [("", "Triaged"), ("noble", "Confirmed")]


def test_unreadable_task_list_collects_tasks_across_targets(tmp_path):
    store = common.Store(str(tmp_path))
    bug = _RestrictedBug(1)
    linux_hit = _SearchHit(bug, _FakeTask("linux", days_ago=5))
    firmware_hit = _SearchHit(bug, _FakeTask("linux-firmware", status="Confirmed", days_ago=5))
    scanner = _search_scanner(store, {"linux": [linux_hit], "linux-firmware": [firmware_hit]})

    scanner.scan_target("linux", "package", NOW - timedelta(days=1))
    scanner.scan_target("linux-firmware", "package", NOW - timedelta(days=1))
    saved = store.load_bug(1)
    assert saved is not None
    assert [(t["name"], t["status"]) for t in saved["targets"]] == [("linux", "New"), ("linux-firmware", "Confirmed")]
    # The bug and its refused task list are each requested only once.
    assert linux_hit.bug_fetches == 1
    assert firmware_hit.bug_fetches == 0
    assert bug.task_list_reads == 1
    # Tagging catches up as the firmware task becomes visible.
    assert bug.tags == ["kernel-daily-bug", "linux-firmware-daily-bug"]


def test_unreadable_bug_is_still_skipped(tmp_path):
    store = common.Store(str(tmp_path))

    class PrivateHit:
        bug_link = "https://api.launchpad.net/devel/bugs/1"

        @property
        def bug(self):
            raise _unauthorized()

    scanner = _search_scanner(store, {"linux": [PrivateHit()]})
    scanner.scan_target("linux", "package", NOW - timedelta(days=1))
    assert scanner.skipped == 1
    assert store.load_bug(1) is None


def test_brief_shared_values():
    record = _bug(1, _target("linux", 1, status="New"), _target("linux-aws", 2, status="New"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "New"
    assert brief["importance"]["value"] == "Medium"


def test_brief_status_open_when_active_tasks_differ():
    record = _bug(1, _target("linux", 1, status="New"), _target("linux-aws", 2, status="Confirmed"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "Open"
    assert "New" in brief["status"]["tooltip"]
    assert "Confirmed" in brief["status"]["tooltip"]


def test_brief_status_closed_when_done_tasks_differ():
    record = _bug(1, _target("linux", 1, status="Fix Released"), _target("linux-aws", 2, status="Invalid"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "Closed"
    assert "Fix Released" in brief["status"]["tooltip"]
    assert "Invalid" in brief["status"]["tooltip"]


def test_brief_other_fields_still_multiple():
    record = _bug(
        1,
        _target("linux", 1, status="New", importance="High"),
        _target("linux-aws", 2, status="New", importance="Low"),
    )
    brief = render._brief(record)
    assert brief["importance"]["value"] == "multiple"
    assert "High" in brief["importance"]["tooltip"]
    assert "Low" in brief["importance"]["tooltip"]


def test_brief_ignores_inactive_targets():
    # A removed/invalid task must not drag the brief status into "multiple".
    record = _bug(1, _target("linux", 1, status="Removed"), _target("linux-aws", 2, status="In Progress"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "In Progress"

    record = _bug(1, _target("linux", 1, status="Invalid"), _target("linux-aws", 2, status="New"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "New"


def test_brief_ignores_fix_released_targets():
    # "Fix Released" is done work: it must not drag the brief status into
    # "multiple" either.
    record = _bug(1, _target("linux", 1, status="Fix Released"), _target("linux-aws", 2, status="In Progress"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "In Progress"

    # ...but a fully fixed bug still reports Fix Released (fallback pool).
    record = _bug(1, _target("linux", 1, status="Fix Released"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "Fix Released"


def test_brief_all_closed_falls_back_to_all_targets():
    record = _bug(1, _target("linux", 1, status="Invalid"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "Invalid"


def test_brief_opinion_target_is_treated_as_closed():
    record = _bug(1, _target("linux", 1, status="Opinion"), _target("linux-aws", 2, status="In Progress"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "In Progress"
    assert render._active_targets(record) == [record["targets"][1]]

    record = _bug(1, _target("linux", 1, status="Opinion"))
    brief = render._brief(record)
    assert brief["status"]["value"] == "Opinion"
    assert render._active_targets(record) == []


def test_search_status_covers_closed_statuses():
    for status in common.CLOSED_STATUSES:
        if status != "Removed":
            assert status in fetch.SEARCH_STATUS


def test_brief_duplicate_is_status():
    record = _bug(1, _target("linux", 1, status="New"), duplicate_of=42)
    brief = render._brief(record)
    assert brief["status"]["value"] == "Duplicate"


def test_brief_series():
    record = _bug(1, _target("linux", 1, series="noble"), _target("linux", 1, series="jammy"))
    brief = render._brief(record)
    assert brief["series"]["value"] == "multiple"
    assert "noble" in brief["series"]["tooltip"]
    assert "jammy" in brief["series"]["tooltip"]

    record = _bug(1, _target("linux", 1))
    brief = render._brief(record)
    assert brief["series"]["value"] == ""


def test_display_targets_flags_inactive():
    record = _bug(1, _target("linux", 1, status="Removed"), _target("linux-aws", 0, status="New"))
    targets = render._display_targets(record)
    by_name = {t["name"]: t for t in targets}
    assert by_name["linux"]["inactive"] is True
    assert by_name["linux-aws"]["inactive"] is False


def test_render_from_store(tmp_path):
    store = common.Store(str(tmp_path))
    store.save_bug(_bug(10, _target("linux", 0)))
    store.save_bug(_bug(11, _target("linux", 20)))
    render.render(store, NOW, str(tmp_path))

    # Only the single page is rendered; no per-window pages.
    assert os.path.exists(os.path.join(tmp_path, "index.html"))
    for slug, _, _ in common.WINDOWS:
        assert not os.path.exists(os.path.join(tmp_path, f"{slug}.html"))

    page = open(os.path.join(tmp_path, "index.html")).read()
    assert "Bugs opened against Ubuntu kernel targets" in page
    # Both bugs are on the single page (the date filter scopes the view).
    assert "/bugs/10" in page
    assert "/bugs/11" in page
    assert "<td>&mdash;</td>" in page
    assert "&amp;mdash;" not in page
    assert 'data-series=""' in page
    assert 'data-targets="linux"' in page
    assert "data-opened=" in page
    assert 'data-state="open"' in page
    assert "data-as-of=" in page
    assert 'id="k-ranges"' in page
    assert 'data-slug="24-hours"' in page
    assert 'data-days="7"' in page
    assert "k-range-count" in page
    assert 'id="k-date-from"' in page
    assert 'id="k-date-to"' in page
    assert 'id="k-state-pills"' in page
    assert '<button type="button" class="k-pill" data-state="open">Open</button>' in page
    # No duplicates in this store: the Duplicate pill is omitted.
    assert '<button type="button" class="k-pill" data-state="duplicate">Duplicate</button>' not in page
    assert 'id="k-pkg-search"' in page
    assert 'id="k-filter-clear"' in page
    assert 'data-series="none"' in page
    assert 'id="k-verbose-toggle"' in page
    assert 'id="k-bugs-table"' in page
    assert "applyFilters" in page


def test_render_multi_target_details(tmp_path):
    store = common.Store(str(tmp_path))
    record = _bug(20, _target("linux", 1, status="Removed"), _target("linux-aws", 0, status="In Progress"))
    store.save_bug(record)
    render.render(store, NOW, str(tmp_path))

    page = open(os.path.join(tmp_path, "index.html")).read()
    # Only one active task: the brief status must not be "multiple".
    assert 'class="k-multiple"' not in page
    # The removed target is shown struck through.
    assert 'class="k-target-inactive"' in page
    # Verbose details: toggle in its own column, per-task detail rows that
    # align with the outer table columns (no nested table, no colspan).
    assert 'class="k-toggle-cell"' in page
    assert "k-toggle" in page
    assert 'class="k-details' in page
    assert "table class=" not in page
    assert 'colspan="9"' not in page
    assert '<td class="k-opened" title="Opened (UTC)">' in page
    assert '<td class="k-targets">linux</td>' in page
    assert '<td class="k-targets">linux-aws</td>' in page
    assert "In Progress" in page
    assert "Removed" in page
    # The removed task's detail row is muted and filterable by Active only.
    assert 'class="k-details k-inactive" data-state="closed"' in page
    assert 'class="k-details" data-state="open"' in page


def test_render_open_indicator(tmp_path):
    store = common.Store(str(tmp_path))
    record = _bug(21, _target("linux", 0, status="New"), _target("linux-aws", 0, status="Confirmed"))
    store.save_bug(record)
    render.render(store, NOW, str(tmp_path))

    page = open(os.path.join(tmp_path, "index.html")).read()
    assert '<span class="k-multiple" title="New, Confirmed">Open</span>' in page


def test_render_multiple_indicator(tmp_path):
    store = common.Store(str(tmp_path))
    record = _bug(
        24,
        _target("linux", 0, status="New", importance="High"),
        _target("linux-aws", 0, status="New", importance="Low"),
    )
    store.save_bug(record)
    render.render(store, NOW, str(tmp_path))

    page = open(os.path.join(tmp_path, "index.html")).read()
    assert '<span class="k-multiple" title="High, Low">multiple</span>' in page


def test_render_duplicate(tmp_path):
    store = common.Store(str(tmp_path))
    store.save_bug(_bug(22, _target("linux", 0), duplicate_of=99))
    render.render(store, NOW, str(tmp_path))

    page = open(os.path.join(tmp_path, "index.html")).read()
    assert 'class="k-duplicate"' in page
    assert "/bugs/99" in page
    # A duplicate has no active work: the row is muted and filterable.
    assert "k-inactive-row" in page
    assert 'data-state="duplicate"' in page
    # ...and the Duplicate state pill is offered.
    assert '<button type="button" class="k-pill" data-state="duplicate">Duplicate</button>' in page


def test_render_title_is_plain_truncating_text(tmp_path):
    store = common.Store(str(tmp_path))
    store.save_bug(_bug(23, _target("linux", 0)))
    render.render(store, NOW, str(tmp_path))

    page = open(os.path.join(tmp_path, "index.html")).read()
    # The title is plain text in a truncating cell with a hover tooltip,
    # not a link (row clicks expand the task details).
    assert '<td class="k-title" title="bug 23">bug 23</td>' in page
