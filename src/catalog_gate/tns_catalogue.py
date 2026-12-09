"""A local SQLite catalogue of the TNS objects in the fields we observe.

Why this exists
---------------
The catalog gate asks one question per candidate: "is there a known TNS object
within N arcsec of this position?"  It used to ask TNS, once per candidate.
Measured 2026-09-28 on the 2026-09-27 night: 42,354 candidates were queued for
that question, and the shared TNS rate limiter serialises every request to one
per 4 s -- 47 hours of queries for a single night.  TNS answered with HTTP 429
long before that, the batch deadline expired, and the whole night was recorded
as unverified.

The question does not need to be asked that way.  The fields are FIXED, and
objects do not move:

  * one box search per field returns every TNS object in that sky region
    (``/api/get/search`` accepts ``ra_range_min/max`` + ``decl_range_min/max``);
  * ``/api/get/object`` gives one object's exact position, once, forever;
  * after that, every candidate is a local great-circle test.

Measured 2026-09-28 with the real API (see ``.dsh/audit/probe_tns_catalogue_size.py``):

    M31   482 objects   M33  79   M101   7   M81  51   M82  51
    619 unique objects, /search mean latency 2.9 s

so the one-time build is 619 object lookups (~0.7 h at the shared 4 s interval)
and a night then costs FIVE box searches (~15 s) plus whatever is genuinely new.

What this module does NOT change
--------------------------------
``/search`` returns only names (TNS APIs Manual sec. 3.5); positions come from
``/object``.  Visibility is identical to the live path: the manual's sec. 3.1
says proprietary objects are visible only to the bot associated with their
reporting group, and this catalogue is built with the same api_key, so it sees
exactly what the per-candidate cone search saw.

The freshness rule is enforced by the CALLER, not assumed here:
:func:`region_for` reports when a region was last listed, and the gate refuses to
answer from a catalogue it cannot prove is current.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .catalog_positions import angular_separation_arcsec, normalize_sky_coordinates
from .paths import state_dir

SCHEMA_VERSION = 1
DB_NAME = "tns_catalogue.sqlite"

#: The regions we actually observe, as boxes around each target's measured
#: footprint plus a 0.5 deg margin.
#:
#: These numbers are MEASURED, not guessed -- the footprint of every field comes
#: from the candidate positions in the index, and ``tools/check_tns_catalogue_coverage.py``
#: fails loudly if any candidate falls outside every box.  Three of the five were
#: wrong on the first attempt (M81/M82 written as RA 48-52 instead of ~148-150,
#: M101 as RA 13-15 hours instead of 210-211 DEGREES, M31's lower declination
#: bound 0.01 deg too high), and the only reason it showed was that the API
#: returned 2 objects where it should have returned 51.  A box that silently
#: covers the wrong sky is indistinguishable from a field with no known objects,
#: which is the false-clear this whole catalogue exists to prevent.
#:
#: Seed only: the ``tns_region`` table is the runtime truth, so a target can be
#: added without editing code, and the gate asks the table -- not this mapping --
#: whether a position is covered.  Re-seeding an existing catalogue is an explicit
#: act (``tools/refresh_tns_catalogue.py --reseed``).
#:
#:   target   RA (deg)           Dec (deg)          measured from
#:   M31       9.489 .. 11.917   39.990 .. 42.533   29,032 candidates
#:   M33      23.055 .. 23.888   30.291 .. 31.009    2,077 candidates
#:   M101    210.447 .. 211.049  54.180 .. 54.535      302 candidates
#:   M81     148.444 .. 149.432  68.888 .. 69.240      969 candidates
#:   M82     148.505 .. 149.474  69.505 .. 69.857      719 candidates
DEFAULT_REGIONS: dict[str, tuple[float, float, float, float]] = {
    "M31": (8.99, 12.42, 39.49, 43.03),
    "M33": (22.56, 24.39, 29.79, 31.51),
    "M101": (209.95, 211.55, 53.68, 55.04),
    "M81": (147.94, 149.93, 68.39, 69.74),
    "M82": (148.01, 149.97, 69.01, 70.36),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- One row per TNS object.  ``objid`` is TNS's own identifier: a stable identity
-- that does not change when a name prefix flips (AT -> SN), which is exactly the
-- kind of re-keying that makes name- or path-keyed stores wrong.
CREATE TABLE IF NOT EXISTS tns_object (
    objid             TEXT PRIMARY KEY,
    objname           TEXT NOT NULL DEFAULT '',
    name_prefix       TEXT NOT NULL DEFAULT '',
    display_name      TEXT NOT NULL DEFAULT '',
    ra_deg            REAL,
    dec_deg           REAL,
    discoverydate     TEXT NOT NULL DEFAULT '',
    discovery_mag     REAL,
    object_type       TEXT NOT NULL DEFAULT '',
    hostname          TEXT NOT NULL DEFAULT '',
    redshift          REAL,
    payload_json      TEXT NOT NULL DEFAULT '{}',
    first_listed_at   TEXT NOT NULL DEFAULT '',
    detail_fetched_at TEXT NOT NULL DEFAULT '',
    detail_error      TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_tns_object_pos  ON tns_object(dec_deg, ra_deg);
CREATE INDEX IF NOT EXISTS ix_tns_object_disc ON tns_object(discoverydate);

-- The boxes this catalogue covers, and when each was last listed from TNS.  A
-- missing or old ``listed_at`` is what makes the gate fall back to a live query
-- instead of trusting a catalogue it cannot date.
CREATE TABLE IF NOT EXISTS tns_region (
    region      TEXT PRIMARY KEY,
    ra_min      REAL NOT NULL,
    ra_max      REAL NOT NULL,
    dec_min     REAL NOT NULL,
    dec_max     REAL NOT NULL,
    listed_at   TEXT NOT NULL DEFAULT '',
    listed_utc  REAL,
    object_count INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tns_region_object (
    region TEXT NOT NULL,
    objid  TEXT NOT NULL,
    PRIMARY KEY (region, objid)
);
CREATE INDEX IF NOT EXISTS ix_tns_region_object_objid ON tns_region_object(objid);
"""

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def path_for(project_root: str | Path) -> Path:
    """The catalogue belonging to ONE project root.

    ``catalogue_path`` is the workspace default; this exists so a caller that
    knows its root (Station, and every test that builds a throwaway root) can ask
    for the catalogue that BELONGS to it rather than the process-global one.  A
    guard that consults another workspace's catalogue is worse than one that
    refuses, and being able to point it at a temporary root is what makes the
    behaviour testable.
    """
    return Path(project_root) / "runtime" / "state" / DB_NAME


def catalogue_path() -> Path:
    return state_dir() / DB_NAME


def connect(path: Path | None = None, *, create: bool = True) -> sqlite3.Connection:
    target = Path(path) if path is not None else catalogue_path()
    if create:
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    if create:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO meta (key,value) VALUES ('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    return conn


def seed_regions(conn: sqlite3.Connection) -> int:
    """Insert the default boxes if they are not described yet.  Never overwrites."""
    added = 0
    for name, (ra_min, ra_max, dec_min, dec_max) in DEFAULT_REGIONS.items():
        cursor = conn.execute(
            "INSERT OR IGNORE INTO tns_region "
            "(region, ra_min, ra_max, dec_min, dec_max) VALUES (?,?,?,?,?)",
            (name, ra_min, ra_max, dec_min, dec_max),
        )
        added += int(cursor.rowcount or 0)
    conn.commit()
    return added


def upsert_regions(
    conn: sqlite3.Connection, regions: Mapping[str, Iterable[float]]
) -> dict[str, list[str]]:
    """Define or REDEFINE region boxes.

    Changing a box INVALIDATES its listing.  The objects recorded under the old
    geometry are not the objects in the new one, so a listing timestamp that
    outlived its box would let the gate answer "no known object" from coverage it
    never actually verified -- the same silent false-clear as an uncovered
    position, only harder to see.  A corrected box therefore reads as "never
    listed" until the next listing run, and :func:`region_for`'s caller falls
    back to the live query in the meantime.

    Returns ``{"added": [...], "updated": [...], "relisted": [...]}`` so a caller
    can report what a re-seed actually changed.
    """
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    for name, box in regions.items():
        region = str(name)
        ra_min, ra_max, dec_min, dec_max = (float(value) for value in box)
        existing = conn.execute(
            "SELECT ra_min, ra_max, dec_min, dec_max FROM tns_region WHERE region=?",
            (region,),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO tns_region (region, ra_min, ra_max, dec_min, dec_max) "
                "VALUES (?,?,?,?,?)",
                (region, ra_min, ra_max, dec_min, dec_max),
            )
            added.append(region)
            continue
        same_geometry = (
            float(existing["ra_min"]) == ra_min
            and float(existing["ra_max"]) == ra_max
            and float(existing["dec_min"]) == dec_min
            and float(existing["dec_max"]) == dec_max
        )
        if same_geometry:
            unchanged.append(region)
            continue
        conn.execute(
            "UPDATE tns_region SET ra_min=?, ra_max=?, dec_min=?, dec_max=?, "
            "listed_at='', listed_utc=NULL, object_count=0, last_error='' "
            "WHERE region=?",
            (ra_min, ra_max, dec_min, dec_max, region),
        )
        updated.append(region)
    conn.commit()
    return {"added": added, "updated": updated, "unchanged": unchanged}


# --------------------------------------------------------------------- writing


def _as_float(value: Any) -> float | None:
    try:
        if value is None or str(value).strip() in {"", "--", "?", "None", "null"}:
            return None
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("name", "value", "display_name"):
            text = _text(value.get(key))
            if text:
                return text
        return ""
    return str(value).strip()


def ingest_listing(
    conn: sqlite3.Connection,
    region: str,
    entries: Iterable[Mapping[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, int]:
    """Record the names a box search returned.  Positions stay NULL until /object.

    Returns an account of what happened: how many names were new, how many were
    already known, and how many rows were touched.  A listing that finds nothing
    new is the normal case and must not look like a failure.
    """
    stamp = _stamp(now)
    known = {
        str(row[0])
        for row in conn.execute("SELECT objid FROM tns_object").fetchall()
    }
    new_names = 0
    seen: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        objid = str(entry.get("objid") or "").strip()
        objname = _text(entry.get("objname") or entry.get("name"))
        if not objid or not objname:
            continue
        prefix = _text(entry.get("prefix"))
        seen.append(objid)
        if objid in known:
            conn.execute(
                "UPDATE tns_object SET objname=?, name_prefix=?, display_name=?, "
                "updated_at=? WHERE objid=?",
                (objname, prefix, f"{prefix} {objname}".strip(), stamp, objid),
            )
        else:
            new_names += 1
            conn.execute(
                "INSERT INTO tns_object (objid, objname, name_prefix, display_name, "
                "first_listed_at, updated_at) VALUES (?,?,?,?,?,?)",
                (objid, objname, prefix, f"{prefix} {objname}".strip(), stamp, stamp),
            )
    conn.executemany(
        "INSERT OR IGNORE INTO tns_region_object (region, objid) VALUES (?,?)",
        [(region, objid) for objid in seen],
    )
    cursor = conn.execute(
        "UPDATE tns_region SET listed_at=?, listed_utc=?, object_count=?, last_error='' "
        "WHERE region=?",
        (stamp, float(now if now is not None else time.time()), len(seen), region),
    )
    if not cursor.rowcount:
        # A listing recorded against a region that does not exist would otherwise
        # be a silent no-op: the objects land in the table, the coverage row stays
        # unlisted, and the gate quietly falls back to live queries forever while
        # the crawl reports success.
        conn.rollback()
        raise ValueError(
            f"ingest_listing: region {region!r} is not defined in tns_region; "
            "define it with upsert_regions() first"
        )
    conn.commit()
    return {"listed": len(seen), "new": new_names, "known": len(seen) - new_names}


def record_region_error(conn: sqlite3.Connection, region: str, error: str) -> None:
    """A failed listing must be visible, and must NOT refresh ``listed_at``."""
    conn.execute(
        "UPDATE tns_region SET last_error=? WHERE region=?",
        (str(error)[:500], region),
    )
    conn.commit()


def ingest_object_detail(
    conn: sqlite3.Connection,
    objid: str,
    payload: Mapping[str, Any],
    *,
    now: float | None = None,
    error: str = "",
) -> bool:
    """Store one ``/object`` reply.  Marks the object's detail as attempted.

    ``detail_fetched_at`` is set even when the payload carries no position, so an
    object TNS genuinely has no coordinates for is not re-fetched every night
    forever.
    """
    stamp = _stamp(now)
    if not isinstance(payload, Mapping) or not payload:
        conn.execute(
            "UPDATE tns_object SET detail_fetched_at=?, detail_error=? WHERE objid=?",
            (stamp, str(error or "empty /object reply")[:500], objid),
        )
        conn.commit()
        return False
    position = normalize_sky_coordinates(
        payload.get("radeg") or payload.get("ra_deg"),
        payload.get("decdeg") or payload.get("dec_deg"),
    )
    if position is None:
        position = _position_from_text(_text(payload.get("ra")), _text(payload.get("dec")))
    ra_deg, dec_deg = position if position is not None else (None, None)
    objname = _text(payload.get("objname") or payload.get("name"))
    prefix = _text(payload.get("name_prefix") or payload.get("prefix"))
    conn.execute(
        "UPDATE tns_object SET "
        "objname=CASE WHEN ?<>'' THEN ? ELSE objname END, "
        "name_prefix=CASE WHEN ?<>'' THEN ? ELSE name_prefix END, "
        "display_name=CASE WHEN ?<>'' THEN ? ELSE display_name END, "
        "ra_deg=?, dec_deg=?, discoverydate=?, discovery_mag=?, object_type=?, "
        "hostname=?, redshift=?, payload_json=?, detail_fetched_at=?, detail_error='', "
        "updated_at=? WHERE objid=?",
        (
            objname, objname,
            prefix, prefix,
            f"{prefix} {objname}".strip(), f"{prefix} {objname}".strip(),
            ra_deg, dec_deg,
            _text(payload.get("discoverydate") or payload.get("discovery_date")),
            _as_float(payload.get("discoverymag") or payload.get("discovery_mag")),
            _text(payload.get("object_type") or payload.get("classification")),
            _text(payload.get("hostname")),
            _as_float(payload.get("hostz") or payload.get("host_redshift")
                      or payload.get("redshift")),
            json.dumps(dict(payload), ensure_ascii=False)[:200000],
            stamp, stamp, objid,
        ),
    )
    conn.commit()
    return position is not None


def _position_from_text(ra_text: str, dec_text: str) -> tuple[float, float] | None:
    def parse_sexagesimal(text: str) -> float | None:
        parts = re.split(r"[:\s]+", text.strip())
        try:
            values = [float(part) for part in parts if part != ""]
        except ValueError:
            return None
        if len(values) < 2:
            return None
        sign = -1.0 if values[0] < 0 or text.strip().startswith("-") else 1.0
        magnitude = abs(values[0]) + values[1] / 60.0 + (values[2] / 3600.0 if len(values) > 2 else 0.0)
        return sign * magnitude

    if not ra_text or not dec_text:
        return None
    ra_hours = parse_sexagesimal(ra_text)
    dec_deg = parse_sexagesimal(dec_text)
    if ra_hours is None or dec_deg is None:
        return None
    return normalize_sky_coordinates(ra_hours * 15.0, dec_deg)


def pending_details(
    conn: sqlite3.Connection, *, limit: int | None = None
) -> list[sqlite3.Row]:
    """Objects whose ``/object`` detail was never fetched (successfully or not).

    ``limit`` semantics are explicit because conflating them is how a
    "listings only" run silently became a 619-request detail crawl:
    ``None`` = every pending object, ``<= 0`` = none, ``> 0`` = at most that many.
    """
    if limit is not None and int(limit) <= 0:
        return []
    sql = ("SELECT objid, objname, name_prefix FROM tns_object "
           "WHERE detail_fetched_at='' ORDER BY objid")
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return list(conn.execute(sql))


# --------------------------------------------------------------------- reading


def regions_for(
    conn: sqlite3.Connection, ra_deg: float, dec_deg: float
) -> list[sqlite3.Row]:
    """Every stored box containing this position, alphabetical.

    More than one is normal (M81 and M82 overlap), and callers that care about
    how SAFELY a position is covered must look at all of them: a point resting on
    one box's edge can sit comfortably inside another, and measuring only the
    first would report a boundary risk that does not exist.
    """
    return list(conn.execute(
        "SELECT region, ra_min, ra_max, dec_min, dec_max, listed_at, listed_utc, "
        "object_count, last_error FROM tns_region "
        "WHERE ? BETWEEN dec_min AND dec_max AND ? BETWEEN ra_min AND ra_max "
        "ORDER BY region",
        (float(dec_deg), float(ra_deg)),
    ))


def region_for(
    conn: sqlite3.Connection, ra_deg: float, dec_deg: float
) -> sqlite3.Row | None:
    """The first stored box containing this position, or ``None``.

    A position outside every box is NOT covered, and the caller must not treat
    that as "no known object".
    """
    for row in regions_for(conn, ra_deg, dec_deg):
        return row
    return None


def cone_search(
    conn: sqlite3.Connection,
    ra_deg: float,
    dec_deg: float,
    radius_arcsec: float,
    *,
    max_age_days: float = 0.0,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Objects within ``radius_arcsec`` of the position, nearest first.

    Rows are shaped like a TNS ``/search`` row (``objname``/``prefix``/``radeg``/
    ``decdeg``) PLUS ``discoverydate``, so the caller's existing position check
    and its records keep working unchanged -- ``discoverydate`` is the field the
    per-candidate API path never had.

    ``max_age_days`` > 0 drops objects discovered longer ago than that from the
    result; they are still returned in the ``stale`` list so a caller can record
    what was set aside instead of losing it.  Distance is always measured here,
    so the bounding-box prefilter can only ever widen the candidate set, never
    hide a real hit.
    """
    radius_deg = max(0.0, float(radius_arcsec)) / 3600.0
    rows: list[dict[str, Any]] = []
    for row in _bbox_candidates(conn, ra_deg, dec_deg, radius_deg):
        obj_ra, obj_dec = row["ra_deg"], row["dec_deg"]
        if obj_ra is None or obj_dec is None:
            continue
        separation = angular_separation_arcsec(ra_deg, dec_deg, float(obj_ra), float(obj_dec))
        if separation > float(radius_arcsec):
            continue
        age_days = _age_days(row["discoverydate"], now)
        record: dict[str, Any] = {
            "objname": str(row["objname"] or ""),
            "prefix": str(row["name_prefix"] or ""),
            "radeg": float(obj_ra),
            "decdeg": float(obj_dec),
            "objid": str(row["objid"]),
            "discoverydate": str(row["discoverydate"] or ""),
            # 2026-11-03 椅子要求：本地核验要和在线 TNS 查询一样给出"距离 + 类型"。
            # object_type 一直在 tns_object 表里（由 /object 详情回填），旧代码只是
            # 没往输出行里带，于是所有本地命中都只能报 objname/mag，判读者看不到
            # 它是 SN / AT / 其它分类。空串表示该对象还没抓到详情，不是"没有类型"。
            "object_type": str(row["object_type"] or ""),
            "separation_arcsec": round(separation, 3),
            "age_days": age_days,
        }
        if row["discovery_mag"] is not None:
            record["discoverymag"] = row["discovery_mag"]
        if row["hostname"]:
            record["hostname"] = str(row["hostname"])
        rows.append(record)
    rows.sort(key=lambda item: item["separation_arcsec"])
    if max_age_days and float(max_age_days) > 0:
        limit = float(max_age_days)
        fresh = [
            row for row in rows
            if row["age_days"] is None or float(row["age_days"]) <= limit
        ]
        stale = [row for row in rows if row not in fresh]
        for row in stale:
            row["stale_reason"] = (
                f"discovered {row['discoverydate']} "
                f"({float(row['age_days']):.0f} d ago) > {limit:.0f} d"
                if row["age_days"] is not None
                else "no discovery date"
            )
        for row in fresh:
            row.pop("stale_reason", None)
        return fresh + stale
    return rows


def _bbox_candidates(
    conn: sqlite3.Connection, ra_deg: float, dec_deg: float, radius_deg: float
) -> list[sqlite3.Row]:
    dec_min = max(-90.0, float(dec_deg) - radius_deg)
    dec_max = min(90.0, float(dec_deg) + radius_deg)
    if dec_min <= -90.0 or dec_max >= 90.0:
        # Near a pole every right ascension is in range; a RA filter would be a
        # lie here, so drop it and let the exact separation decide.
        return list(conn.execute(
            "SELECT * FROM tns_object WHERE ra_deg IS NOT NULL AND dec_deg IS NOT NULL "
            "AND dec_deg BETWEEN ? AND ?",
            (dec_min, dec_max),
        ))
    cos_dec = math.cos(math.radians(min(89.9, max(-89.9, float(dec_deg)))))
    ra_tol = radius_deg / max(cos_dec, 1e-6)
    if ra_tol >= 180.0:
        return list(conn.execute(
            "SELECT * FROM tns_object WHERE ra_deg IS NOT NULL AND dec_deg IS NOT NULL "
            "AND dec_deg BETWEEN ? AND ?",
            (dec_min, dec_max),
        ))
    ra_min = float(ra_deg) - ra_tol
    ra_max = float(ra_deg) + ra_tol
    if ra_min < 0.0 or ra_max >= 360.0:
        # The box crosses RA 0; SQL BETWEEN will not wrap, so widen to the union
        # by keeping the dec filter and adding the wrapped RA conditions.
        low = ra_min % 360.0
        high = ra_max % 360.0
        return list(conn.execute(
            "SELECT * FROM tns_object WHERE ra_deg IS NOT NULL AND dec_deg IS NOT NULL "
            "AND dec_deg BETWEEN ? AND ? AND (ra_deg >= ? OR ra_deg <= ?)",
            (dec_min, dec_max, low, high),
        ))
    return list(conn.execute(
        "SELECT * FROM tns_object WHERE ra_deg IS NOT NULL AND dec_deg IS NOT NULL "
        "AND dec_deg BETWEEN ? AND ? AND ra_deg BETWEEN ? AND ?",
        (dec_min, dec_max, ra_min, ra_max),
    ))


#: How long a region's listing may be trusted by a consumer.  Longer than a day
#: so a missed nightly refresh does not take the gate offline, short enough that a
#: catalogue nobody has refreshed is not silently treated as current.
DEFAULT_MAX_AGE_HOURS = 36.0


def trusted_cone_search(
    ra_deg: float,
    dec_deg: float,
    *,
    radius_arcsec: float,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    max_age_days: float = 0.0,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """The cone search a CONSUMER may act on, plus why it did or did not answer.

    ``(rows, reason)``; ``rows is None`` means the catalogue is not evidence for
    this position.  Every consumer -- the SCANN catalog gate and the Station night
    re-verifier -- goes through this one function, so the rule for what counts as
    trustworthy coverage is stated once instead of being re-derived per caller:

    * a position outside every region is NOT covered;
    * a region that was never listed, or whose listing is older than
      ``max_age_hours``, is NOT current;
    * an unreadable database is NOT an empty catalogue.

    In all three cases the caller must fall back to a live TNS query, and then
    fail closed if that fails too.  Answering "no known object" from a catalogue
    that cannot be dated is the silent false-clear this whole module exists to
    prevent.

    The reason is returned even on success so a record can state which source
    answered; diagnosing the 2026-09-27 outage required guessing whether a
    candidate had been queried at all.
    """
    if max_age_hours <= 0:
        return None, "local catalogue max age disabled"
    # Check for the file FIRST.  ``sqlite3.connect`` happily CREATES a missing
    # database, so without this an absent catalogue turned into an empty one and
    # the caller was told "no such table: tns_region" -- a message that describes
    # a schema problem rather than the actual one, and leaves a stray file behind.
    target = Path(db_path) if db_path is not None else catalogue_path()
    if not target.is_file():
        return None, f"local catalogue missing: {target}"
    try:
        conn = connect(target, create=False)
    except Exception as exc:
        return None, f"local catalogue unreadable: {type(exc).__name__}: {exc}"
    try:
        region = region_for(conn, ra_deg, dec_deg)
        if region is None:
            return None, "position outside every catalogued region"
        listed_utc = region["listed_utc"]
        if not listed_utc:
            return None, f"region {region['region']} was never listed"
        age_hours = (time.time() - float(listed_utc)) / 3600.0
        if age_hours > float(max_age_hours):
            return None, (
                f"region {region['region']} listing is {age_hours:.1f} h old "
                f"> {float(max_age_hours):.0f} h"
            )
        rows = cone_search(
            conn, ra_deg, dec_deg, float(radius_arcsec), max_age_days=max_age_days
        )
        return rows, (
            f"region {region['region']} "
            f"(listed {age_hours:.1f} h ago, {region['object_count']} objects)"
        )
    except Exception as exc:
        return None, f"local catalogue query failed: {type(exc).__name__}: {exc}"
    finally:
        conn.close()


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = conn.execute("SELECT COUNT(*) FROM tns_object").fetchone()[0]
    with_position = conn.execute(
        "SELECT COUNT(*) FROM tns_object WHERE ra_deg IS NOT NULL"
    ).fetchone()[0]
    regions = [
        {
            "region": row["region"],
            "box": [row["ra_min"], row["ra_max"], row["dec_min"], row["dec_max"]],
            "listed_at": row["listed_at"],
            "listed_utc": row["listed_utc"],
            "object_count": row["object_count"],
            "last_error": row["last_error"],
        }
        for row in conn.execute("SELECT * FROM tns_region ORDER BY region")
    ]
    return {
        "db": str(catalogue_path()),
        "schema_version": SCHEMA_VERSION,
        "objects": int(total),
        "with_position": int(with_position),
        "pending_detail": int(total) - int(with_position),
        "regions": regions,
    }


# ----------------------------------------------------------------- small utils


def _stamp(now: float | None) -> str:
    moment = float(now if now is not None else time.time())
    return datetime.fromtimestamp(moment, timezone.utc).astimezone().strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


def _age_days(discoverydate: str, now: float | None) -> float | None:
    match = _DATE_RE.match(str(discoverydate or "").strip())
    if not match:
        return None
    try:
        discovered = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    moment = datetime.fromtimestamp(float(now if now is not None else time.time()))
    return (moment - discovered).total_seconds() / 86400.0
