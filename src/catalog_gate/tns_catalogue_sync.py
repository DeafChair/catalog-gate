"""Refresh the local TNS catalogue from the TNS API.

Two phases, both resumable:

1. **List** -- one box search per region.  Cheap (one request each) and it is
   what makes the catalogue's coverage honest: a region whose listing is missing
   or stale is a region the gate must not answer from.
2. **Detail** -- one ``/object`` call per object that has no position yet, to get
   the coordinates and the discovery date.  This is the only expensive part and
   it happens once per object, ever: objects do not move.

Every request goes through the SAME cross-process limiter the gate and the night
re-verifier use (``shared/catalog_rate_limit.py``), and a retry re-acquires the
slot rather than sleeping through it -- backing off outside the limiter would
make this crawl exceed the shared interval it is supposed to respect.

Rate limiting is treated as information, not as a fault.  Measured 2026-09-28: a
build running at the project's shared 4 s interval plus one concurrent
verification query produced HTTP 429 from TNS, so the one-time crawl defaults to
a slower interval and honours ``Retry-After``.

Deliberately uses stdlib ``urllib``: this is a standalone batch job, it was
measured working against the live API, and it keeps the module importable from
the gate's process without pulling httpx into it.
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .paths import tns_env_path
from .catalog_rate_limit import CrossProcessIntervalLimiter
from .tns_catalogue import (
    connect,
    ingest_listing,
    ingest_object_detail,
    pending_details,
    record_region_error,
    seed_regions,
    stats,
)

#: The shared TNS slot interval used by the gate and the re-verifier.
DEFAULT_TNS_INTERVAL = 4.0
#: Starting interval for the one-time crawl.  NOT 4 s: measured 2026-09-28, a
#: 4 s crawl plus one concurrent query produced HTTP 429, and a later isolated
#: request was answered 429 with ``Retry-After: 30`` -- so TNS's own tolerance is
#: about 7x slower than this project's shared interval, which is also why the
#: 2026-09-27 night collected 613 rate-limit responses.
DEFAULT_CRAWL_INTERVAL = 10.0
#: Never wait longer than this between crawl requests.
MAX_CRAWL_INTERVAL = 120.0
DEFAULT_BASE_URL = "https://www.wis-tns.org/api/get"

#: Attempts per request.  A 429 is retried after the advertised delay; the object
#: simply stays pending if every attempt is refused.
_MAX_ATTEMPTS = 4


class TNSPacing:
    """Self-tuning request interval.

    A fixed interval has to be pessimistic to be safe (TNS asks for 30 s after a
    burst) and is then needlessly slow when the API is relaxed.  This tracks what
    TNS actually allows: a 429 doubles the interval or adopts its ``Retry-After``,
    and each success creeps back toward the base.  The measured behaviour ends up
    encoded in the crawl's log rather than in a guessed constant.
    """

    def __init__(self, base: float = DEFAULT_CRAWL_INTERVAL,
                 *, maximum: float = MAX_CRAWL_INTERVAL) -> None:
        self.base = max(0.5, float(base))
        self.maximum = max(self.base, float(maximum))
        self.current = self.base
        self.rate_limits = 0

    def record_success(self) -> None:
        self.current = max(self.base, self.current * 0.85)

    def record_rate_limit(self, retry_after: float) -> float:
        self.rate_limits += 1
        self.current = min(
            self.maximum, max(self.current * 2.0, float(retry_after), self.base)
        )
        return self.current


class TNSRateLimited(RuntimeError):
    """TNS asked us to slow down (HTTP 429)."""

    def __init__(self, retry_after: float, message: str = "") -> None:
        super().__init__(message or f"TNS HTTP 429 (retry after {retry_after:g}s)")
        self.retry_after = float(retry_after)


def tns_credentials(env_path: Path | None = None) -> dict[str, str]:
    path = Path(env_path) if env_path is not None else tns_env_path()
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return {
        "api_key": values.get("TNS_API_KEY", ""),
        "base_url": values.get("TNS_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL,
        "marker": values.get("TNS_MARKER", "") or "catalog-gate/1.0",
    }


def _retry_after_seconds(headers: Any, default: float) -> float:
    try:
        raw = str(headers.get("Retry-After") or "").strip()
    except AttributeError:
        return default
    try:
        return max(0.0, min(600.0, float(raw)))
    except (TypeError, ValueError):
        return default


def _post(
    url: str, api_key: str, marker: str, body: Mapping[str, Any], *, timeout: float = 90.0
) -> dict[str, Any]:
    """One TNS API call.  Raises :class:`TNSRateLimited` on HTTP 429."""
    data = urllib.parse.urlencode(
        {"api_key": api_key, "data": json.dumps(dict(body), ensure_ascii=False)}
    ).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": marker, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise TNSRateLimited(
                _retry_after_seconds(getattr(exc, "headers", None), 30.0)
            ) from exc
        raise


async def _post_with_retries(
    url: str,
    body: Mapping[str, Any],
    *,
    api_key: str,
    marker: str,
    limiter: CrossProcessIntervalLimiter,
    pacing: TNSPacing,
    log: Callable[[str], None],
    attempts: int = _MAX_ATTEMPTS,
) -> dict[str, Any]:
    """Acquire the shared slot, call TNS, and on 429 back off and acquire again.

    The back-off sleeps OUTSIDE the limiter and then re-acquires, so a retry never
    sneaks past the interval it is supposed to respect.
    """
    last: TNSRateLimited | None = None
    for attempt in range(max(1, attempts)):
        await limiter.acquire(
            "tns",
            min_interval_seconds=pacing.current,
            max_wait_seconds=180.0,
        )
        try:
            payload = await asyncio.to_thread(_post, url, api_key, marker, body)
        except TNSRateLimited as exc:
            last = exc
            level = pacing.record_rate_limit(exc.retry_after)
            if attempt == max(1, attempts) - 1:
                break
            delay = max(exc.retry_after, pacing.current)
            log(f"[TNS] HTTP 429; interval -> {level:.1f}s, waiting {delay:.0f}s "
                f"(attempt {attempt + 2}/{attempts})")
            await asyncio.sleep(delay)
            continue
        pacing.record_success()
        return payload
    raise last if last is not None else RuntimeError("unreachable")


async def list_region(
    region: str,
    box: Iterable[float],
    *,
    api_key: str,
    marker: str,
    base_url: str,
    limiter: CrossProcessIntervalLimiter,
    pacing: TNSPacing,
    log: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """One box search.  Returns the raw name entries TNS reports for the region."""
    ra_min, ra_max, dec_min, dec_max = (float(value) for value in box)
    payload = await _post_with_retries(
        f"{base_url.rstrip('/')}/search",
        {
            "ra_range_min": f"{ra_min:g}",
            "ra_range_max": f"{ra_max:g}",
            "decl_range_min": f"{dec_min:g}",
            "decl_range_max": f"{dec_max:g}",
            "isTNS_AT": "all",
            "public": "all",
        },
        api_key=api_key,
        marker=marker,
        limiter=limiter,
        pacing=pacing,
        log=log,
    )
    code = payload.get("id_code")
    if code not in (200, "200"):
        raise RuntimeError(f"TNS /search id_code={code} message={payload.get('id_message')!r}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError(f"TNS /search returned {type(data).__name__}, expected a list")
    return [item for item in data if isinstance(item, dict)]


async def fetch_detail(
    objid: str,
    objname: str,
    *,
    api_key: str,
    marker: str,
    base_url: str,
    limiter: CrossProcessIntervalLimiter,
    pacing: TNSPacing,
    log: Callable[[str], None] = print,
) -> tuple[dict[str, Any], str]:
    payload = await _post_with_retries(
        f"{base_url.rstrip('/')}/object",
        {"objname": objname, "objid": str(objid), "photometry": "0", "spectra": "0"},
        api_key=api_key,
        marker=marker,
        limiter=limiter,
        pacing=pacing,
        log=log,
    )
    reply = payload.get("data")
    if isinstance(reply, dict) and isinstance(reply.get("reply"), dict):
        reply = reply["reply"]
    if not isinstance(reply, dict):
        return {}, f"unexpected /object reply: {type(reply).__name__}"
    return reply, ""


async def sync(
    *,
    regions: list[str] | None = None,
    detail_limit: int | None = None,
    interval: float = DEFAULT_CRAWL_INTERVAL,
    env_path: Path | None = None,
    db_path: Path | None = None,
    log: Callable[[str], None] = print,
    now: float | None = None,
) -> dict[str, Any]:
    """Bring the catalogue up to date.  Idempotent; safe to interrupt and re-run.

    ``detail_limit``: ``None`` fetches every pending object (the one-time build),
    ``0`` skips the detail phase entirely (a listings-only run), ``N`` bounds it.
    """
    credentials = tns_credentials(env_path)
    if not credentials["api_key"]:
        raise RuntimeError(f"no TNS_API_KEY in {env_path or tns_env_path()}")
    conn = connect(db_path)
    limiter = CrossProcessIntervalLimiter()
    pacing = TNSPacing(interval)
    listing: dict[str, Any] = {}
    details = {"attempted": 0, "positioned": 0, "failed": 0, "rate_limited": 0}
    try:
        seed_regions(conn)
        wanted = regions or [
            str(row["region"])
            for row in conn.execute("SELECT region FROM tns_region ORDER BY region")
        ]
        for region in wanted:
            row = conn.execute(
                "SELECT ra_min, ra_max, dec_min, dec_max FROM tns_region WHERE region=?",
                (region,),
            ).fetchone()
            if row is None:
                listing[region] = {"error": "region not defined"}
                continue
            started = time.perf_counter()
            try:
                entries = await list_region(
                    region,
                    (row["ra_min"], row["ra_max"], row["dec_min"], row["dec_max"]),
                    api_key=credentials["api_key"],
                    marker=credentials["marker"],
                    base_url=credentials["base_url"],
                    limiter=limiter,
                    pacing=pacing,
                    log=log,
                )
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                record_region_error(conn, region, message)
                listing[region] = {"error": message}
                log(f"[TNS] list {region}: FAILED {message}")
                continue
            account = ingest_listing(conn, region, entries, now=now)
            account["seconds"] = round(time.perf_counter() - started, 2)
            listing[region] = account
            log(
                f"[TNS] list {region}: {account['listed']} objects "
                f"({account['new']} new) in {account['seconds']}s"
            )

        pending = pending_details(conn, limit=detail_limit)
        log(f"[TNS] details pending in this run: {len(pending)}")
        for index, row in enumerate(pending, start=1):
            objid = str(row["objid"])
            objname = str(row["objname"] or "")
            try:
                payload, error = await fetch_detail(
                    objid,
                    objname,
                    api_key=credentials["api_key"],
                    marker=credentials["marker"],
                    base_url=credentials["base_url"],
                    limiter=limiter,
                    pacing=pacing,
                    log=log,
                )
            except TNSRateLimited as exc:
                # Rate limited through every attempt: the object stays pending
                # (detail_fetched_at untouched) and is retried on the next run.
                details["rate_limited"] += 1
                log(f"[TNS] detail {objname or objid}: rate limited after "
                    f"{_MAX_ATTEMPTS} attempts ({exc}); left pending")
                continue
            except Exception as exc:
                details["failed"] += 1
                log(f"[TNS] detail {objname or objid}: FAILED {type(exc).__name__}: {exc}")
                continue
            positioned = ingest_object_detail(conn, objid, payload, now=now, error=error)
            details["attempted"] += 1
            details["positioned"] += int(positioned)
            if not positioned:
                log(f"[TNS] detail {objname or objid}: no usable position "
                    f"({error or 'no ra/dec'})")
            if index % 25 == 0:
                log(f"[TNS] details {index}/{len(pending)} "
                    f"({details['positioned']} positioned, {details['failed']} failed, "
                    f"{details['rate_limited']} rate-limited)")
        return {
            "listing": listing,
            "details": details,
            # What pace TNS actually allowed, so the next run can start there
            # instead of rediscovering it by collecting 429s.
            "pacing": {
                "base_interval": pacing.base,
                "final_interval": round(pacing.current, 2),
                "rate_limits": pacing.rate_limits,
            },
            "stats": stats(conn),
        }
    finally:
        conn.close()
