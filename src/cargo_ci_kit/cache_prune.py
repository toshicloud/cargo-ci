"""Prune superseded GitHub Actions caches.

Runs against a repository's Actions caches so caches it no longer needs stop counting
toward storage. It applies four rules:

Rule 1: delete every cache whose ref is `refs/pull/<n>/merge` when PR <n> is closed.
Rule 2: delete every cache whose ref names a merge-queue branch (`refs/heads/gh-readonly-queue/`,
    `refs/gh-readonly-queue/` or `gh-readonly-queue/`) when that branch no longer exists.
Rule 3: for refs/heads/main ONLY:
    - for keys starting with any configured target prefix (`--target-prefix`, repeatable), AND
    - for `cargo-registry-*` keys, grouped independently per `<os>-<arch>` bucket:
    keep the newest `KEEP_NEWEST` entries by `(created_at, id)`, plus any entry whose
    `last_accessed_at` is later than the newest entry's `created_at`; delete the rest.
Rule 4: delete any cache (any ref) whose key starts with a configured legacy prefix
    (`--legacy-prefix`, repeatable; defaults to `sccache/`, `cargo-target-`, `v0-rust-`).

Unmatched refs/heads/main tool caches stay protected. A dry run is the default because
deletion is irreversible: only --apply deletes anything.

The module uses the standard library only and never prints or logs the token.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import ssl
import sys
import threading
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Protocol, TextIO

MAIN_REF = "refs/heads/main"
PULL_PREFIX = "refs/pull/"
PULL_SUFFIX = "/merge"
QUEUE_LIST_PREFIX = "heads/gh-readonly-queue/"
QUEUE_REF_PREFIXES = ("refs/heads/gh-readonly-queue/", "refs/gh-readonly-queue/", "gh-readonly-queue/")
TARGET_PREFIXES: tuple[str, ...] = ()
LEGACY_PREFIXES = ("sccache/", "cargo-target-", "v0-rust-")
DELETE_CONCURRENCY = 8
RATE_LIMIT_RETRIES = 3
TRANSIENT_RETRIES = 3
CARGO_REGISTRY_PREFIX = "cargo-registry-"
KEEP_NEWEST = 2
PER_PAGE = 100


def _timestamp(value: str) -> datetime:
    """The API's ISO-8601 string as a datetime; its `Z` suffix is UTC."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Cache:
    """One entry of GET /repos/{repo}/actions/caches."""

    id: int
    key: str
    ref: str
    created_at: datetime
    last_accessed_at: datetime
    size_in_bytes: int

    @classmethod
    def parse(cls, payload: Mapping[str, object]) -> "Cache":
        """Read one cache from the API's JSON object, ISO-8601 timestamps included."""
        created_at = _timestamp(str(payload["created_at"]))
        accessed = payload.get("last_accessed_at")
        last_accessed_at = _timestamp(str(accessed)) if accessed else created_at
        return cls(
            id=int(str(payload["id"])),
            key=str(payload["key"]),
            ref=str(payload["ref"]),
            created_at=created_at,
            last_accessed_at=last_accessed_at,
            size_in_bytes=int(str(payload.get("size_in_bytes") or 0)),
        )


def _pull_number(ref: str) -> int | None:
    """The n of a `refs/pull/<n>/merge` ref, else None."""
    if not ref.startswith(PULL_PREFIX) or not ref.endswith(PULL_SUFFIX):
        return None
    number = ref[len(PULL_PREFIX):-len(PULL_SUFFIX)]
    return int(number) if number.isascii() and number.isdigit() else None


def _is_queue_ref(ref: str) -> bool:
    """Whether a ref names a merge-queue branch, under any of the spellings the API and git use."""
    return ref.startswith(QUEUE_REF_PREFIXES)


def _queue_name(ref: str) -> str:
    """A queue ref's name without `refs/heads/` or `refs/`, so both sides of the comparison agree."""
    return ref.removeprefix("refs/heads/").removeprefix("refs/")


def _cargo_registry_bucket(key: str) -> str | None:
    """The `<os>-<arch>` bucket prefix of a `cargo-registry-*` key, or None for any other key.

    `cargo-registry-Linux-X64-<hash>` buckets as `cargo-registry-Linux-X64-`; a key with fewer than 3
    `-`-separated segments after the prefix (or an empty os/arch segment) falls back to `cargo-registry-`.
    """
    if not key.startswith(CARGO_REGISTRY_PREFIX):
        return None
    rest = key[len(CARGO_REGISTRY_PREFIX):]
    parts = rest.split("-", 2)
    if len(parts) == 3 and parts[0] and parts[1]:
        return f"{CARGO_REGISTRY_PREFIX}{parts[0]}-{parts[1]}-"
    return CARGO_REGISTRY_PREFIX


def select(
    caches: list[Cache],
    *,
    live_refs: set[str],
    closed_prs: set[int],
    target_prefixes: Sequence[str] | None = None,
    legacy_prefixes: Sequence[str] | None = None,
) -> list[Cache]:
    """The caches the four rules delete, in id order. No I/O."""
    target_prefixes = TARGET_PREFIXES if target_prefixes is None else target_prefixes
    legacy_prefixes = LEGACY_PREFIXES if legacy_prefixes is None else legacy_prefixes
    caches = list(caches)
    doomed: dict[int, Cache] = {}

    def mark(cache: Cache) -> None:
        doomed.setdefault(cache.id, cache)

    live_queue = {_queue_name(ref) for ref in live_refs}
    for cache in caches:
        if cache.key.startswith(tuple(legacy_prefixes)):
            mark(cache)
        number = _pull_number(cache.ref)
        if number is not None:
            if number in closed_prs:
                mark(cache)
        elif _is_queue_ref(cache.ref):
            if _queue_name(cache.ref) not in live_queue:
                mark(cache)

    def prune_group(group: list[Cache]) -> None:
        """Rule 3 retention for one MAIN_REF group: dedup by id, keep newest 2 + accessed-since-newest."""
        group_by_id: dict[int, Cache] = {}
        for cached in group:
            seen = group_by_id.get(cached.id)
            if seen is None or cached.last_accessed_at > seen.last_accessed_at:
                group_by_id[cached.id] = cached
        deduped = list(group_by_id.values())
        if len(deduped) <= KEEP_NEWEST:
            return
        newest = sorted(deduped, key=lambda c: (c.created_at, c.id), reverse=True)[:KEEP_NEWEST]
        newest_created_at = newest[0].created_at
        kept = {c.id for c in newest}
        kept.update(c.id for c in deduped if c.last_accessed_at > newest_created_at)
        for candidate in deduped:
            if candidate.id not in kept:
                mark(candidate)

    for prefix in target_prefixes:
        prune_group(
            [c for c in caches if c.ref == MAIN_REF and c.key.startswith(prefix)]
        )
    registry_groups: dict[str, list[Cache]] = {}
    for cache in caches:
        if cache.ref != MAIN_REF:
            continue
        bucket = _cargo_registry_bucket(cache.key)
        if bucket is not None:
            registry_groups.setdefault(bucket, []).append(cache)
    for group in registry_groups.values():
        prune_group(group)

    return sorted(doomed.values(), key=lambda cache: cache.id)


class ApiError(RuntimeError):
    """An HTTP call to the GitHub API failed; the token is never part of the message."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class CacheApi(Protocol):
    """What main() needs from a client, so a test can pass its own without the network."""

    def list_caches(self) -> list[Cache]: ...

    def matching_refs(self, prefix: str) -> list[str]: ...

    def pr(self, number: int) -> Mapping[str, object] | None: ...

    def delete(self, cache_id: int) -> bool: ...


def _header_value(headers: object, name: str) -> str | None:
    """One response header (case-insensitive) from a mapping, a (name, value) list, or a getheader callable."""
    wanted = name.lower()
    if headers is None:
        return None
    getheader = getattr(headers, "getheader", None)
    if callable(getheader):
        try:
            value = getheader(name)
        except Exception:
            value = None
        if value is not None:
            return str(value)
    get = getattr(headers, "get", None)
    if callable(get):
        for key in (name, wanted, name.title()):
            try:
                value = get(key)
            except Exception:
                value = None
            if value is not None:
                return str(value)
    items = getattr(headers, "items", None)
    pairs = items() if callable(items) else headers
    try:
        for key, value in pairs:
            if str(key).lower() == wanted:
                return str(value)
    except (TypeError, ValueError):
        return None
    return None


def _response_headers(response: object) -> dict[str, str]:
    """A response's headers as a lower-cased dict, from getheaders() or a headers mapping/list."""
    getheaders = getattr(response, "getheaders", None)
    if callable(getheaders):
        try:
            return {str(k).lower(): str(v) for k, v in getheaders()}
        except Exception:
            pass
    headers = getattr(response, "headers", None)
    if headers is not None:
        items = getattr(headers, "items", None)
        if callable(items):
            try:
                return {str(k).lower(): str(v) for k, v in items()}
            except Exception:
                return {}
        try:
            return {str(k).lower(): str(v) for k, v in headers}
        except Exception:
            return {}
    return {}


def _retry_after_delay(headers: object, attempt: int) -> float:
    """Seconds to wait out a rate limit: a numeric Retry-After capped at 60s, else 1, 2, 4 (by attempt)."""
    raw = _header_value(headers, "Retry-After")
    if raw is not None:
        try:
            return min(60.0, max(0.0, float(raw.strip())))
        except ValueError:
            pass
    return float(2 ** attempt)


def _is_rate_limited(status: int, headers: object) -> bool:
    """Whether a response is a rate limit worth waiting out: 429, or 403 that names itself one."""
    if status == 429:
        return True
    if status != 403:
        return False
    if _header_value(headers, "Retry-After") is not None:
        return True
    remaining = _header_value(headers, "X-RateLimit-Remaining")
    return remaining is not None and remaining.strip() == "0"


class GitHubClient:
    """The slice of the GitHub API this script needs, on http.client from the standard library.

    Each thread keeps one keep-alive connection (threading.local), so the parallel deletes in
    `_delete_all` share no connection between threads; a transient drop closes the thread's
    connection and reconnects. Rate-limit responses (429, or a 403 naming itself one) are retried
    with bounded backoff; a 404 stays the caller's idempotency signal (see `delete` and `pr`).
    """

    def __init__(self, repo: str, token: str, *, base_url: str = "https://api.github.com",
                 timeout: float = 30.0) -> None:
        self.repo = repo
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._token = token
        self._local = threading.local()
        self._ssl_context = ssl.create_default_context()
        parsed = urllib.parse.urlparse(self.base_url if "://" in self.base_url else f"https://{self.base_url}")
        self._scheme = (parsed.scheme or "https").lower()
        self._host = parsed.hostname or ""
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")

    def __repr__(self) -> str:
        return f"GitHubClient(repo={self.repo!r})"

    def _thread_connection(self) -> http.client.HTTPConnection:
        conn = getattr(self._local, "connection", None)
        if conn is None:
            if self._scheme == "https":
                conn = http.client.HTTPSConnection(self._host, self._port, timeout=self.timeout,
                                                     context=self._ssl_context)
            else:
                conn = http.client.HTTPConnection(self._host, self._port, timeout=self.timeout)
            self._local.connection = conn
        return conn

    def _drop_thread_connection(self) -> None:
        conn = getattr(self._local, "connection", None)
        self._local.connection = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close this thread's keep-alive connection, if it has one."""
        self._drop_thread_connection()

    def _raw_request(self, method: str, full_path: str, headers: dict[str, str],
                     body: bytes | None) -> tuple[int, dict[str, str], bytes]:
        conn = self._thread_connection()
        conn.request(method, full_path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        status = response.status if isinstance(getattr(response, "status", None), int) else response.getcode()
        resp_headers = _response_headers(response)
        if resp_headers.get("connection", "").lower() == "close":
            self._drop_thread_connection()
        return int(status), resp_headers, raw or b""

    def _request(self, method: str, path: str, *, params: Mapping[str, str | int] | None = None,
                 body: bytes | None = None) -> object:
        full_path = self._base_path + path
        if params:
            full_path += "?" + urllib.parse.urlencode(params)
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "cargo-ci-kit-cache-prune",
        }
        transient_retries = 0
        rate_retries = 0
        while True:
            try:
                status, resp_headers, raw = self._raw_request(method, full_path, headers, body)
            except (http.client.RemoteDisconnected, http.client.HTTPException, BrokenPipeError,
                    ConnectionResetError, ConnectionError, OSError) as error:
                self._drop_thread_connection()
                transient_retries += 1
                if transient_retries > TRANSIENT_RETRIES:
                    raise ApiError(f"{method} {path} failed: {error}") from error
                time.sleep(min(60.0, 0.1 * 2 ** (transient_retries - 1)))
                continue
            if _is_rate_limited(status, resp_headers) and rate_retries < RATE_LIMIT_RETRIES:
                time.sleep(_retry_after_delay(resp_headers, rate_retries))
                rate_retries += 1
                continue
            break
        if status >= 400:
            raise ApiError(f"{method} {path} failed: HTTP {status}", status)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError(f"{method} {path} returned no JSON") from error

    def list_caches(self) -> list[Cache]:
        """Every cache, page by page, deduplicated by id.

        A cache created between two page fetches shifts the rest and appears again on the next page, so the
        listing can repeat one id and leave another unseen; the repeated row would take a keep slot that a
        different cache needs. The walk ends on a short page: `total_count` is the count when the first page was
        read, so a repeat leaves the distinct count short of it and a later page still holds caches.
        """
        by_id: dict[int, Cache] = {}
        page = 1
        while True:
            payload = self._request(
                "GET",
                f"/repos/{self.repo}/actions/caches",
                params={"per_page": PER_PAGE, "page": page},
            )
            if not isinstance(payload, Mapping):
                raise ApiError("the cache listing is not a JSON object")
            batch = payload.get("actions_caches") or []
            if not isinstance(batch, list):
                raise ApiError("the cache listing's actions_caches is not a list")
            if any(not isinstance(item, Mapping) for item in batch):
                raise ApiError("a cache in the listing is not a JSON object")
            try:
                parsed = [Cache.parse(item) for item in batch]
            except (KeyError, TypeError, ValueError) as error:
                raise ApiError("a cache in the listing has no usable fields") from error
            before = len(by_id)
            for cache in parsed:
                seen = by_id.get(cache.id)
                if seen is None or cache.last_accessed_at > seen.last_accessed_at:
                    by_id[cache.id] = cache
            if len(batch) < PER_PAGE:
                return list(by_id.values())
            if len(by_id) == before:
                # A full page that adds nothing means the walk is not moving (a pager that ignores `page`);
                # stopping is the safe side, since a cache never seen is never selected for deletion.
                return list(by_id.values())
            page += 1

    def matching_refs(self, prefix: str) -> list[str]:
        """The full refs under `prefix` that still exist on the remote."""
        path = f"/repos/{self.repo}/git/matching-refs/{urllib.parse.quote(prefix, safe='/')}"
        payload = self._request("GET", path)
        if not isinstance(payload, list):
            raise ApiError("the matching-refs response is not a JSON list")
        refs: list[str] = []
        for item in payload:
            ref = item.get("ref") if isinstance(item, Mapping) else None
            if not isinstance(ref, str):
                raise ApiError("a matching ref has no ref name")
            refs.append(ref)
        return refs

    def pr(self, number: int) -> Mapping[str, object] | None:
        """One pull request, or None when it is gone: its state is "open" or "closed" (a merged PR is closed)."""
        try:
            payload = self._request("GET", f"/repos/{self.repo}/pulls/{number}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        if not isinstance(payload, Mapping):
            raise ApiError("the pull request response is not a JSON object")
        return payload

    def delete(self, cache_id: int) -> bool:
        """Delete one cache by id; True when deleted, False when GitHub had already evicted it (404)."""
        try:
            self._request("DELETE", f"/repos/{self.repo}/actions/caches/{cache_id}")
        except ApiError as error:
            if error.status == 404:
                return False
            raise
        return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cache-prune",
        description="Prune superseded GitHub Actions caches: closed pull requests, queue refs that no "
                    "longer exist, and all but the newest target caches on main. Dry run unless --apply.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY"),
        help="Repository as owner/name; defaults to the GITHUB_REPOSITORY environment variable.",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GITHUB_TOKEN"),
        help="API token; defaults to the GITHUB_TOKEN environment variable. It is never printed.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete the selected caches. Without it the run is a dry run and deletes nothing.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the plan as one JSON object on stdout instead of one line per cache.",
    )
    parser.add_argument(
        "--target-prefix",
        action="append",
        default=[],
        help="main-ref cache key prefix to retain the newest entries for, repeatable",
    )
    parser.add_argument(
        "--legacy-prefix",
        action="append",
        default=[],
        help="cache key prefix to delete on any ref, repeatable (default: sccache/, cargo-target-, v0-rust-)",
    )
    return parser


def _plan_entry(cache: Cache) -> dict[str, object]:
    return {
        "id": cache.id,
        "key": cache.key,
        "ref": cache.ref,
        "created_at": cache.created_at.isoformat(),
        "size_in_bytes": cache.size_in_bytes,
    }


def _delete_all(api: CacheApi, plan: Sequence[Cache], out: TextIO | None = None,
                *, concurrency: int = DELETE_CONCURRENCY) -> tuple[int, int]:
    """Delete every planned cache concurrently; print the outcome in plan order.

    Submitting every delete up front keeps the pool busy while results are still reported (lines,
    counts, errors) in the deterministic plan order, and one failure never stops the other deletes:
    failures are collected and raised together (a lone failure re-raises as itself). A 404 from the
    API is not an error here -- `delete` returns False for it, counted as `gone`, which is the
    idempotency that makes a re-run of the prune after a partial run safe.
    """
    out = out if out is not None else sys.stdout
    deleted = gone = 0
    if not plan:
        return deleted, gone
    errors: list[tuple[Cache, BaseException]] = []
    with concurrent.futures.ThreadPoolExecutor(min(concurrency, len(plan))) as pool:
        futures = [pool.submit(api.delete, record.id) for record in plan]
        for record, future in zip(plan, futures):
            try:
                removed = future.result()
            except BaseException as error:
                errors.append((record, error))
                continue
            if removed:
                deleted += 1
                print(f"deleted {record.id} {record.key} {record.ref} {record.size_in_bytes} "
                      f"{record.created_at.isoformat()}", file=out)
            else:
                gone += 1
                print(f"gone {record.id} {record.key} {record.ref} {record.size_in_bytes} "
                      f"{record.created_at.isoformat()}", file=out)
    if errors:
        if len(errors) == 1:
            raise errors[0][1]
        detail = "; ".join(f"{record.id}: {error}" for record, error in errors)
        raise ApiError(f"failed to delete {len(errors)} cache(s): {detail}")
    return deleted, gone


def _run(args: argparse.Namespace, api: CacheApi) -> int:
    caches = api.list_caches()
    live_refs = set(api.matching_refs(QUEUE_LIST_PREFIX))
    numbers = sorted({number for cache in caches if (number := _pull_number(cache.ref)) is not None})
    states = {number: api.pr(number) for number in numbers}
    # A pull request the API no longer knows is neither open nor closed: its caches are left alone, and one
    # missing pull request never stops the run.
    closed_prs = {number for number, pr in states.items() if pr is not None and pr.get("state") == "closed"}
    target_prefixes = tuple(getattr(args, "target_prefix", ()) or TARGET_PREFIXES)
    legacy_prefixes = tuple(getattr(args, "legacy_prefix", ()) or LEGACY_PREFIXES)
    plan = select(
        caches,
        live_refs=live_refs,
        closed_prs=closed_prs,
        target_prefixes=target_prefixes,
        legacy_prefixes=legacy_prefixes,
    )
    kept = len(caches) - len(plan)
    freed = sum(cache.size_in_bytes for cache in plan)
    summary = f"{len(plan)} to delete, {kept} kept, {freed} bytes freed"

    if args.json:
        result: dict[str, object] = {
            "apply": bool(args.apply),
            "repo": args.repo,
            "delete": [_plan_entry(cache) for cache in plan],
            "kept": kept,
            "bytes_freed": freed,
        }
        # The summary is printed after the deletes, so a failure mid-loop never reports a plan as done.
        if args.apply:
            deleted, gone = _delete_all(api, plan, sys.stderr)
            result["deleted"] = deleted
            result["already_gone"] = gone
        print(json.dumps(result))
        return 0

    if args.apply:
        _delete_all(api, plan)
    else:
        for cache in plan:
            print(f"would delete {cache.id} {cache.key} {cache.ref} {cache.size_in_bytes} "
                  f"{cache.created_at.isoformat()}")
    print(summary)
    return 0


def main(argv: list[str] | None = None, client: CacheApi | None = None) -> int:
    """Run the prune; returns 0 on success, 1 when an API call fails, 2 on usage error."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if client is None:
        if not args.repo:
            parser.error("--repo or GITHUB_REPOSITORY is required")
        if not args.token:
            parser.error("--token or GITHUB_TOKEN is required")
        client = GitHubClient(args.repo, args.token)
    try:
        return _run(args, client)
    except ApiError as error:
        print(f"cache_prune: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
