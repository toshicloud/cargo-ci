"""The cache-pruning rules of the cache_prune module, each case with the defect it catches.

The defects: an R3 that kept the newest 2 across all target prefixes instead of per prefix; an R3
that read created_at for the accessed-since exception (keeping an entry last used before the newest
was written); an R3 that ignored last_accessed_at entirely; an R1 that deleted an open pull request's
merge cache or a closed one's head cache; an R2 that compared a queue ref against the live listing by
the wrong spelling, or deleted a queue ref that still exists; an R3 whose prefix test lived anywhere
but on refs/heads/main; an R4 that kept legacy `sccache/*` entries on main; an R3 cargo-registry
retention that crowded buckets together instead of keeping the newest 2 per `<os>-<arch>`; a main()
that applied its plan without --apply; and a list_caches that read page one and stopped.
"""

import io
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from cargo_ci_kit import cache_prune  # noqa: E402

TARGET_PREFIX = "cargo-ci-target-"
assert cache_prune.TARGET_PREFIXES == ()
assert cache_prune.LEGACY_PREFIXES == ("sccache/", "cargo-target-", "v0-rust-")
# Most tests exercise the retention rule without repeating the CLI flag; CLI/default
# handling is covered explicitly below.
cache_prune.TARGET_PREFIXES = (TARGET_PREFIX,)

MAIN = "refs/heads/main"
UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)


def cache(cache_id, key, ref, *, minutes=0, accessed=None, size=1024):
    created_at = BASE + timedelta(minutes=minutes)
    return cache_prune.Cache(
        id=cache_id,
        key=key,
        ref=ref,
        created_at=created_at,
        last_accessed_at=created_at if accessed is None else accessed,
        size_in_bytes=size,
    )


def entry(cache_id):
    """One API-shaped cache object, as page payloads hold it."""
    return {
        "id": cache_id,
        "key": f"cargo-ci-target-Linux-X64-{cache_id}",
        "ref": MAIN,
        "created_at": "2026-01-01T00:00:00Z",
        "last_accessed_at": "2026-01-01T00:00:00Z",
        "size_in_bytes": 1024,
    }


class FakeClient:
    """A CacheApi stand-in: records deletes, never touches the network."""

    def __init__(self, caches, *, live_refs=(), prs=None):
        self.caches = list(caches)
        self.live_refs = set(live_refs)
        self.prs = dict(prs or {})
        self.deleted = []
        self.prefixes = []

    def list_caches(self):
        return list(self.caches)

    def matching_refs(self, prefix):
        # The API matches `refs/` plus the prefix it is given, so `heads/x/` lists `refs/heads/x/...`.
        self.prefixes.append(prefix)
        return sorted(ref for ref in self.live_refs if ref.startswith("refs/" + prefix))

    def pr(self, number):
        return self.prs.get(number, {"state": "open"})

    def delete(self, cache_id):
        self.deleted.append(cache_id)
        return True


def test_eight_cargo_targets_on_main_over_ten_hours_keep_the_newest_two():
    caches = [
        cache(cache_id, f"cargo-ci-target-Linux-X64-{cache_id}", MAIN, minutes=80 * cache_id)
        for cache_id in range(1, 9)
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [1, 2, 3, 4, 5, 6]
    assert {c.id for c in caches} - {c.id for c in selected} == {7, 8}


def test_an_older_entry_accessed_after_the_newest_was_created_is_kept():
    caches = [
        cache(1, "cargo-ci-target-old-used-late", MAIN, minutes=0, accessed=BASE + timedelta(minutes=6)),
        cache(2, "cargo-ci-target-old-used-early", MAIN, minutes=1, accessed=BASE + timedelta(minutes=2)),
        cache(3, "cargo-ci-target-second-newest", MAIN, minutes=4),
        cache(4, "cargo-ci-target-newest", MAIN, minutes=5),
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [2]


def test_configured_target_prefix_keeps_only_its_newest_two():
    caches = [
        cache(1, "cargo-ci-target-Linux-X64-1", MAIN, minutes=1),
        cache(2, "cargo-ci-target-Linux-X64-2", MAIN, minutes=2),
    ]
    caches += [
        cache(10 + i, f"cargo-ci-target-{i}", MAIN, minutes=10 + i) for i in range(9)
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [1, 2, 10, 11, 12, 13, 14, 15, 16]
    assert {c.id for c in caches} - {c.id for c in selected} == {17, 18}


def test_a_closed_pull_requests_merge_caches_are_selected_and_an_opens_are_not():
    caches = [
        cache(1, "any-key", "refs/pull/7/merge"),
        cache(2, "any-key", "refs/pull/8/merge"),
        cache(3, "any-key", "refs/pull/9/head"),
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs={7, 9})
    assert [c.id for c in selected] == [1]


def test_a_queue_ref_absent_from_the_remote_is_selected_and_a_present_one_is_not():
    # The shapes the API really returns: the cache ref spells the queue branch `refs/heads/gh-readonly-queue/...`,
    # and a cache may also spell it bare. Both must be compared to the live listing by the same name.
    caches = [
        cache(1, "any-key", "refs/heads/gh-readonly-queue/main/pr-1-abc"),
        cache(2, "any-key", "refs/heads/gh-readonly-queue/main/pr-2-def"),
        cache(3, "any-key", "gh-readonly-queue/main/pr-3-ghi"),
        cache(4, "any-key", "gh-readonly-queue/main/pr-4-jkl"),
    ]
    live = {
        "refs/heads/gh-readonly-queue/main/pr-2-def",
        "refs/heads/gh-readonly-queue/main/pr-4-jkl",
    }
    selected = cache_prune.select(caches, live_refs=live, closed_prs=set())
    assert [c.id for c in selected] == [1, 3]


def test_main_lists_queue_refs_where_they_live_and_deletes_none_of_a_live_one(capsys):
    # The live listing is `heads/gh-readonly-queue/`; the bare and `refs/`-prefixed spellings answer [] for a
    # prefix that has refs, so asking either marked every live queue cache dead.
    live = {"refs/heads/gh-readonly-queue/main/pr-1-abc"}
    caches = [cache(1, "any-key", "refs/heads/gh-readonly-queue/main/pr-1-abc")]
    fake = FakeClient(caches, live_refs=live)
    assert cache_prune.main(["--repo", "owner/repo"], client=fake) == 0
    assert fake.prefixes == ["heads/gh-readonly-queue/"]
    assert fake.deleted == []


def test_main_protects_tool_keys_structurally():
    caches = [
        cache(1, "pip-3.12-linux-x86", MAIN, minutes=0),
        cache(2, "uv-0.5-linux-x86", MAIN, minutes=1),
        cache(3, "cosign-2.4.1", MAIN, minutes=2),
        cache(4, "writer-binaries-linux", MAIN, minutes=3),
        cache(5, "npm-quint-0.24.0", MAIN, minutes=4),
        cache(6, "codegen-bin-linux", MAIN, minutes=5),
        cache(7, "wasi-sdk-22-linux", MAIN, minutes=6),
    ]
    caches += [
        cache(10 + i, f"cargo-ci-target-Linux-X64-{i}", MAIN, minutes=10 + i) for i in range(4)
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [10, 11]
    assert all(
        c.ref == MAIN and c.key.startswith("cargo-ci-target-")
        for c in selected
    )


def test_legacy_sccache_entries_are_pruned_on_any_ref_even_recently_accessed():
    caches = [
        cache(1, "sccache/0123456789abcdef", MAIN, minutes=0, accessed=BASE + timedelta(minutes=100)),
        cache(2, "sccache/fedcba9876543210", "refs/heads/feature", minutes=1,
              accessed=BASE + timedelta(minutes=101)),
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [1, 2]


def test_each_legacy_prefix_is_deleted_on_main_even_when_recently_accessed():
    # Rule 4 has no newest-two and no accessed-since mercy, on main or anywhere: the legacy prefixes
    # sccache/ and the legacy target prefixes are replaced wholesale.
    assert cache_prune.TARGET_PREFIXES == (TARGET_PREFIX,)
    assert cache_prune.LEGACY_PREFIXES == ("sccache/", "cargo-target-", "v0-rust-")
    for prefix in cache_prune.LEGACY_PREFIXES:
        caches = [
            cache(1, prefix + "old", MAIN, minutes=0, accessed=BASE + timedelta(minutes=100)),
            cache(2, prefix + "new", MAIN, minutes=1, accessed=BASE + timedelta(minutes=101)),
            cache(3, prefix + "branch", "refs/heads/feature", minutes=2,
                  accessed=BASE + timedelta(minutes=102)),
        ]
        selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
        assert [c.id for c in selected] == [1, 2, 3], prefix


class _ConcurrentClient:
    """A CacheApi stand-in whose deletes overlap measurably."""

    def __init__(self, gone_ids=(), failing_ids=()):
        self.gone_ids = set(gone_ids)
        self.failing_ids = set(failing_ids)
        self.attempted = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def delete(self, cache_id):
        with self._lock:
            self.attempted.append(cache_id)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.05)
            if cache_id in self.failing_ids:
                raise cache_prune.ApiError("HTTP 500", 500)
            return cache_id not in self.gone_ids
        finally:
            with self._lock:
                self.active -= 1


def _plan(ids):
    return [cache(i, "cargo-ci-target-x", MAIN, minutes=i) for i in ids]


def test_delete_all_runs_concurrently_and_reports_in_plan_order():
    plan = _plan([6, 5, 4, 3, 2, 1])
    client = _ConcurrentClient()
    out = io.StringIO()
    assert cache_prune._delete_all(client, plan, out) == (6, 0)
    assert client.max_active > 1
    assert sorted(client.attempted) == [1, 2, 3, 4, 5, 6]
    reported = [int(line.split()[1]) for line in out.getvalue().splitlines()]
    assert reported == [6, 5, 4, 3, 2, 1]


def test_delete_all_counts_a_parallel_404_as_gone_not_an_error():
    plan = _plan([1, 2, 3])
    client = _ConcurrentClient(gone_ids={2})
    out = io.StringIO()
    assert cache_prune._delete_all(client, plan, out) == (2, 1)
    assert out.getvalue().splitlines()[1].startswith("gone 2 ")


def test_delete_all_attempts_every_delete_and_aggregates_the_failures():
    plan = _plan([1, 2, 3, 4])
    client = _ConcurrentClient(failing_ids={2, 4})
    out = io.StringIO()
    with pytest.raises(cache_prune.ApiError, match="failed to delete 2"):
        cache_prune._delete_all(client, plan, out)
    assert sorted(client.attempted) == [1, 2, 3, 4]
    reported = [int(line.split()[1]) for line in out.getvalue().splitlines()]
    assert reported == [1, 3]


def test_delete_all_reraises_a_lone_failure_as_itself():
    plan = _plan([1, 2])
    client = _ConcurrentClient(failing_ids={2})
    with pytest.raises(cache_prune.ApiError) as raised:
        cache_prune._delete_all(client, plan, io.StringIO())
    assert raised.value.status == 500


def test_cargo_registry_on_main_keeps_newest_two_per_os_arch_and_recently_accessed():
    caches = [
        # Linux-X64: newest is id 4 (BASE+3m); id 1 was accessed after that, so it is kept too.
        cache(1, "cargo-registry-Linux-X64-a1", MAIN, minutes=0, accessed=BASE + timedelta(minutes=10)),
        cache(2, "cargo-registry-Linux-X64-a2", MAIN, minutes=1),
        cache(3, "cargo-registry-Linux-X64-a3", MAIN, minutes=2),
        cache(4, "cargo-registry-Linux-X64-a4", MAIN, minutes=3),
        # macOS-ARM64 is an independent bucket with its own newest two.
        cache(10, "cargo-registry-macOS-ARM64-b1", MAIN, minutes=10),
        cache(11, "cargo-registry-macOS-ARM64-b2", MAIN, minutes=11),
        cache(12, "cargo-registry-macOS-ARM64-b3", MAIN, minutes=12),
        cache(13, "cargo-registry-macOS-ARM64-b4", MAIN, minutes=13),
        # cargo-registry on an open PR ref is untouched by rule 3.
        cache(20, "cargo-registry-Linux-X64-openpr", "refs/pull/7/merge", minutes=0),
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [2, 10, 11]
    assert cache_prune._cargo_registry_bucket("cargo-registry-Linux-X64-abc123") == "cargo-registry-Linux-X64-"
    assert cache_prune._cargo_registry_bucket("cargo-registry-macOS-ARM64-abc123") == "cargo-registry-macOS-ARM64-"
    assert cache_prune._cargo_registry_bucket("cargo-ci-target-x") is None
    assert cache_prune._cargo_registry_bucket("cargo-target-x") is None


def test_cargo_registry_fallback_bucket_for_short_keys_does_not_crash():
    assert cache_prune._cargo_registry_bucket("cargo-registry-short") == "cargo-registry-"
    assert cache_prune._cargo_registry_bucket("cargo-registry-Linux-X64") == "cargo-registry-"
    assert cache_prune._cargo_registry_bucket("cargo-registry--X64-hash") == "cargo-registry-"
    caches = [
        cache(1, "cargo-registry-short", MAIN, minutes=0),
        cache(2, "cargo-registry-tiny", MAIN, minutes=1),
        cache(3, "cargo-registry-small", MAIN, minutes=2),
    ]
    selected = cache_prune.select(caches, live_refs=set(), closed_prs=set())
    assert [c.id for c in selected] == [1]


def test_main_is_a_dry_run_by_default_and_apply_deletes_exactly_the_plan(capsys):
    caches = [
        cache(1, "cargo-ci-target-a", MAIN, minutes=0),
        cache(2, "cargo-ci-target-b", MAIN, minutes=1),
        cache(3, "cargo-ci-target-c", MAIN, minutes=2),
    ]

    dry = FakeClient(caches)
    assert cache_prune.main(["--repo", "owner/repo"], client=dry) == 0
    assert dry.deleted == []
    out = capsys.readouterr().out
    assert "would delete 1 cargo-ci-target-a refs/heads/main 1024 " in out
    assert "1 to delete, 2 kept, 1024 bytes freed" in out

    applied = FakeClient(caches)
    assert cache_prune.main(["--repo", "owner/repo", "--apply"], client=applied) == 0
    assert applied.deleted == [1]
    out = capsys.readouterr().out
    assert "deleted 1 cargo-ci-target-a refs/heads/main 1024 " in out
    assert "1 to delete, 2 kept, 1024 bytes freed" in out


class PagedClient(cache_prune.GitHubClient):
    """A client whose pages come from memory; records the pages its list_caches asks for."""

    def __init__(self, pages):
        super().__init__("owner/repo", "token")
        self.pages = pages
        self.requested = []

    def _request(self, method, path, *, params=None, body=None):
        self.requested.append(dict(params or {}))
        return self.pages[params["page"]]


def test_list_caches_reads_every_page_and_stops_after_a_short_one():
    first = [entry(i) for i in range(1, 101)]  # a full page: 100 entries
    client = PagedClient({
        1: {"total_count": 103, "actions_caches": first},
        2: {"actions_caches": [entry(101), entry(102), entry(103)]},
    })
    assert [c.id for c in client.list_caches()] == list(range(1, 104))
    assert [params["page"] for params in client.requested] == [1, 2]


def test_parse_reads_the_apis_iso_8601_timestamps():
    parsed = cache_prune.Cache.parse(entry(7))
    assert parsed.id == 7
    assert parsed.created_at == BASE
    assert parsed.last_accessed_at == BASE
    assert parsed.created_at.tzinfo is not None
    assert parsed.size_in_bytes == 1024


def test_a_cache_repeated_across_pages_does_not_take_a_keep_slot():
    # The issue's page shift: a cache created between two page reads shifts the rest, so the newest id appears
    # twice and an older page still holds the second-newest. Without deduplication the repeated row fills both
    # keep slots and the true second-newest is deleted.
    client = PagedClient({
        1: {"total_count": 102, "actions_caches": [entry(i) for i in range(2, 102)]},
        2: {"actions_caches": [entry(101), entry(1)]},  # 101 repeats: the listing shifted under the walk
    })
    caches = client.list_caches()
    assert len(caches) == len({c.id for c in caches}) == 101
    shifted = [
        cache(103, "cargo-ci-target-103", MAIN, minutes=30),
        cache(103, "cargo-ci-target-103", MAIN, minutes=30),
        cache(102, "cargo-ci-target-102", MAIN, minutes=20),
        cache(101, "cargo-ci-target-101", MAIN, minutes=10),
    ]
    assert [c.id for c in cache_prune.select(shifted, live_refs=set(), closed_prs=set())] == [101]


def test_a_short_page_ends_the_walk_even_when_total_count_names_more():
    # `total_count` is read with page one; a repeat on page two leaves the distinct count short of it, and a
    # later page still holds caches. The walk must end on the short page, not on the count.
    client = PagedClient({1: {"total_count": 9, "actions_caches": [entry(2), entry(1)]}})
    assert [c.id for c in client.list_caches()] == [2, 1]
    assert [params["page"] for params in client.requested] == [1]


class Gone(cache_prune.GitHubClient):
    """A client whose first delete answers 404, as GitHub's evictor does between a listing and a delete."""

    def __init__(self, caches, gone_id):
        super().__init__("owner/repo", "token")
        self.caches = caches
        self.gone_id = gone_id
        self.deleted = []

    def list_caches(self):
        return list(self.caches)

    def matching_refs(self, prefix):
        return []

    def pr(self, number):
        return {"state": "open"}

    def delete(self, cache_id):
        self.deleted.append(cache_id)
        return cache_id != self.gone_id


def test_a_404_on_delete_is_already_gone_and_the_rest_are_deleted(capsys):
    caches = [
        cache(1, "cargo-ci-target-a", MAIN, minutes=0),
        cache(2, "cargo-ci-target-b", MAIN, minutes=1),
        cache(3, "cargo-ci-target-c", MAIN, minutes=2),
    ]
    client = Gone(caches, gone_id=1)
    assert cache_prune.main(["--repo", "owner/repo", "--apply"], client=client) == 0
    assert client.deleted == [1]
    assert "gone 1 cargo-ci-target-a refs/heads/main 1024 " in capsys.readouterr().out


class Forgetful(cache_prune.GitHubClient):
    """A client that no longer knows one pull request, and lists a closed one's merge caches."""

    def __init__(self, caches):
        super().__init__("owner/repo", "token")
        self.caches = caches
        self.deleted = []

    def list_caches(self):
        return list(self.caches)

    def matching_refs(self, prefix):
        return []

    def pr(self, number):
        return None if number == 404 else {"state": "closed"}

    def delete(self, cache_id):
        self.deleted.append(cache_id)
        return True


def test_a_pull_request_the_api_no_longer_knows_is_skipped_and_the_run_continues():
    caches = [cache(1, "any-key", "refs/pull/404/merge"), cache(2, "any-key", "refs/pull/405/merge")]
    client = Forgetful(caches)
    assert cache_prune.main(["--repo", "owner/repo", "--apply"], client=client) == 0
    assert client.deleted == [2]


def test_a_json_apply_never_reports_a_plan_before_deleting(capsys):
    caches = [
        cache(1, "cargo-ci-target-a", MAIN, minutes=0),
        cache(2, "cargo-ci-target-b", MAIN, minutes=1),
        cache(3, "cargo-ci-target-c", MAIN, minutes=2),
    ]
    client = Gone(caches, gone_id=1)
    assert cache_prune.main(["--repo", "owner/repo", "--apply", "--json"], client=client) == 0
    captured = capsys.readouterr()
    document = json.loads(captured.out)  # stdout is one JSON document, not lines plus JSON
    assert document["deleted"] == 0 and document["already_gone"] == 1
    assert "deleted " not in captured.out and "would delete" not in captured.out


def test_a_null_size_in_bytes_parses_as_zero():
    payload = dict(entry(7), size_in_bytes=None)
    assert cache_prune.Cache.parse(payload).size_in_bytes == 0


def test_a_pull_ref_with_non_ascii_digits_is_ignored():
    assert cache_prune._pull_number("refs/pull/\u00b2/merge") is None


class _FakeResponse:
    """One http.client response: a status, headers and a body."""

    def __init__(self, status, headers=None, body=b""):
        self.status = status
        self._headers = dict(headers or {})
        self._body = body

    def getheaders(self):
        return list(self._headers.items())

    def read(self):
        return self._body


def _install_fake_connections(monkeypatch, responses):
    """Patch HTTPSConnection with a fake whose request() consumes `responses` in order.

    A response is a (status, headers, body) tuple answered by getresponse(); an exception instance
    is raised by request() itself, as a dropped connection would be. Returns (created, requests):
    the connection instances made and every (method, path) asked for."""
    queue = list(responses)
    created = []
    requests = []

    class FakeConnection:
        def __init__(self, host, port=None, timeout=None, context=None):
            self.host = host
            self._pending = None
            self.headers = []
            created.append(self)

        def request(self, method, path, body=None, headers=None):
            requests.append((method, path))
            self.headers.append(dict(headers or {}))
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            status, resp_headers, resp_body = item
            self._pending = _FakeResponse(status, resp_headers, resp_body)

        def getresponse(self):
            return self._pending

        def close(self):
            pass

    monkeypatch.setattr(cache_prune.http.client, "HTTPSConnection", FakeConnection)
    return created, requests


def test_the_client_maps_a_delete_404_to_false(monkeypatch):
    """The mapping the fake-based cases cannot prove: only the client's own HTTP path turns 404 into gone."""
    _install_fake_connections(monkeypatch, [(404, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.delete(7) is False


def test_the_client_still_raises_on_a_delete_error_that_is_not_404(monkeypatch):
    _install_fake_connections(monkeypatch, [(500, {}, b"boom")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    with pytest.raises(cache_prune.ApiError) as raised:
        client.delete(7)
    assert raised.value.status == 500


def test_the_client_maps_a_pull_request_404_to_none(monkeypatch):
    _install_fake_connections(monkeypatch, [(404, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.pr(7) is None


def test_the_client_still_raises_on_a_pull_request_error_that_is_not_404(monkeypatch):
    _install_fake_connections(monkeypatch, [(500, {}, b"boom")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    with pytest.raises(cache_prune.ApiError) as raised:
        client.pr(7)
    assert raised.value.status == 500


def test_the_client_retries_a_429_after_its_retry_after_and_reuses_the_connection(monkeypatch):
    delays = []
    monkeypatch.setattr(cache_prune.time, "sleep", lambda seconds: delays.append(seconds))
    created, requests = _install_fake_connections(
        monkeypatch, [(429, {"Retry-After": "0"}, b""), (204, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.delete(7) is True
    assert delays == [0.0]
    assert len(created) == 1  # keep-alive: the retry rode the same thread-local connection
    assert [method for method, _ in requests] == ["DELETE", "DELETE"]


def test_the_client_backs_off_exponentially_when_a_429_names_no_retry_after(monkeypatch):
    delays = []
    monkeypatch.setattr(cache_prune.time, "sleep", lambda seconds: delays.append(seconds))
    _install_fake_connections(
        monkeypatch, [(429, {}, b""), (429, {}, b""), (204, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.delete(7) is True
    assert delays == [1.0, 2.0]


def test_the_client_retries_a_403_rate_limit_but_not_a_plain_403(monkeypatch):
    delays = []
    monkeypatch.setattr(cache_prune.time, "sleep", lambda seconds: delays.append(seconds))
    _install_fake_connections(
        monkeypatch, [(403, {"X-RateLimit-Remaining": "0", "Retry-After": "0"}, b""), (204, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.delete(7) is True
    assert delays == [0.0]

    _install_fake_connections(monkeypatch, [(403, {}, b"forbidden")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    with pytest.raises(cache_prune.ApiError) as raised:
        client.delete(7)
    assert raised.value.status == 403


def test_the_client_reconnects_after_a_transient_drop(monkeypatch):
    monkeypatch.setattr(cache_prune.time, "sleep", lambda seconds: None)
    created, requests = _install_fake_connections(
        monkeypatch, [cache_prune.http.client.RemoteDisconnected("dropped"), (204, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.delete(7) is True
    assert len(created) == 2  # the dropped connection was closed and a fresh one made
    assert len(requests) == 2


def test_the_client_gives_up_on_a_rate_limit_after_bounded_retries(monkeypatch):
    delays = []
    monkeypatch.setattr(cache_prune.time, "sleep", lambda seconds: delays.append(seconds))
    _install_fake_connections(monkeypatch, [(429, {"Retry-After": "0"}, b"")] * 4)
    client = cache_prune.GitHubClient("owner/repo", "token")
    with pytest.raises(cache_prune.ApiError) as raised:
        client.delete(7)
    assert raised.value.status == 429
    assert delays == [0.0, 0.0, 0.0]  # three retries, then the error stands


def test_a_full_page_that_adds_no_new_id_ends_the_walk():
    """A pager that ignores `page` would otherwise be asked for pages until the job's timeout."""
    page = {"actions_caches": [entry(i) for i in range(1, 101)]}
    client = PagedClient({1: page, 2: page})
    assert len(client.list_caches()) == 100
    assert [params["page"] for params in client.requested] == [1, 2]


def test_the_client_sends_a_user_agent_header(monkeypatch):
    """GitHub REST API rejects requests missing User-Agent with HTTP 403."""
    created, _ = _install_fake_connections(monkeypatch, [(204, {}, b"")])
    client = cache_prune.GitHubClient("owner/repo", "token")
    assert client.delete(7) is True
    assert len(created) == 1
    assert created[0].headers[0].get("User-Agent") == "cargo-ci-kit-cache-prune"

def test_cli_target_prefix_flag_overrides_empty_default(monkeypatch, capsys):
    monkeypatch.setattr(cache_prune, "TARGET_PREFIXES", ())
    caches = [
        cache(index, f"custom-target-{index}", MAIN, minutes=index)
        for index in range(1, 4)
    ]
    fake = FakeClient(caches)
    assert cache_prune.main(["--repo", "owner/repo", "--json"], client=fake) == 0
    assert json.loads(capsys.readouterr().out)["delete"] == []
    assert cache_prune.main(
        ["--repo", "owner/repo", "--json", "--target-prefix", "custom-target-"],
        client=fake,
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [entry["id"] for entry in payload["delete"]] == [1]


def test_select_accepts_explicit_legacy_prefixes():
    caches = [
        cache(1, "custom-legacy-a", MAIN, minutes=1),
        cache(2, "custom-legacy-b", "refs/pull/3/merge", minutes=2),
    ]
    selected = cache_prune.select(
        caches,
        live_refs=set(),
        closed_prs=set(),
        target_prefixes=(),
        legacy_prefixes=("custom-legacy-",),
    )
    assert [c.id for c in selected] == [1, 2]

