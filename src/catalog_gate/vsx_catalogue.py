"""A local SQLite catalogue of the VSX variables inside the fields we observe.

Why this exists
---------------
The VSX leg of the catalog gate asked AAVSO once per candidate.  ``REVERIFY_VSX_INTERVAL``
serialises those requests to one per 3 s, so a night with 245 alert-eligible
candidates spends ~12 minutes waiting on a question whose answer cannot change
between candidates.

The question does not need to be asked that way.  The fields are FIXED, the
pointing barely moves, and variable stars do not move at all:

  * ``api.list`` returns every VSX object inside one cone
    (``view=api.list&ra=&dec=&radius=&format=json``);
  * measured 2026-11-02 against the live API: r=1.75 deg -> 1,681 objects in
    3.9 s, r=0.25 deg -> 151 objects in 2.3 s, each carrying a stable ``OID``;
  * after that, every candidate is a local great-circle test.

So the one-time build is one cone per observed field (the same
``field_centers()`` the field-batch backfill already uses), and a night then
costs zero queries instead of 245.

Why not the whole 10.3M-row VSX table
-------------------------------------
We observe a handful of fields.  Pulling the global table to answer "is there a
known variable within 10 arcsec of this position" would store ~10M rows to serve
a few thousand, and it would go stale between monthly drops anyway.  A per-field
cone keeps the database at megabytes and makes the freshness question answerable
per field, which is the only granularity the gate can act on.

The freshness rule is enforced by the CALLER, not assumed here
--------------------------------------------------------------
:func:`trusted_cone_search` returns ``(rows, reason)``.  ``rows`` is ``None``
whenever the catalogue is not evidence: position outside every catalogued cone,
cone never listed, listing older than the allowed age, unreadable database.  A
caller must then ask the live API -- never read ``None`` as "no known variable".
This is the same fail-closed contract as :mod:`shared.tns_catalogue`, because an
undated snapshot answering "clear" is exactly the false-clear that silently puts
a known variable into the alert group.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .catalog_positions import angular_separation_arcsec
from .paths import state_dir

SCHEMA_VERSION = 1
DB_NAME = "vsx_catalogue.sqlite"

#: VSX is a slow catalogue (AAVSO ships it in monthly drops), so a month-old
#: listing is still a correct answer for "is there a known variable here".
#: Anything older hands the candidate back to the live API.
DEFAULT_MAX_AGE_HOURS = 24.0 * 30.0

VSX_API_URL = "https://vsx.aavso.org/index.php"
USER_AGENT = "SCANN-Scanner-AstrBot/0.2"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- One row per (cone, object).  ``oid`` is AAVSO's own identifier: a stable
-- identity for the star, unlike the display name (which is what the cone search
-- returns and what any name-keyed store would re-key on).
CREATE TABLE IF NOT EXISTS vsx_star (
    region        TEXT NOT NULL,
    oid           TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    var_type      TEXT NOT NULL DEFAULT '',
    ra_deg        REAL,
    dec_deg       REAL,
    max_mag       REAL,
    min_mag       REAL,
    spectral_type TEXT NOT NULL DEFAULT '',
    category      TEXT NOT NULL DEFAULT '',
    constellation TEXT NOT NULL DEFAULT '',
    listed_at     TEXT NOT NULL DEFAULT '',
    payload_json  TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (region, oid)
);
CREATE INDEX IF NOT EXISTS ix_vsx_star_pos    ON vsx_star(dec_deg, ra_deg);
CREATE INDEX IF NOT EXISTS ix_vsx_star_region ON vsx_star(region, dec_deg);

-- The cones this catalogue covers, and when each was last listed from VSX.  A
-- missing or old ``listed_at`` is what makes the gate fall back to a live query
-- instead of trusting a catalogue it cannot date.
CREATE TABLE IF NOT EXISTS vsx_region (
    region      TEXT PRIMARY KEY,
    ra_deg      REAL NOT NULL,
    dec_deg     REAL NOT NULL,
    radius_deg  REAL NOT NULL,
    listed_at   TEXT NOT NULL DEFAULT '',
    listed_utc  REAL,
    object_count INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT NOT NULL DEFAULT ''
);
"""


def path_for(project_root: str | Path) -> Path:
    """The catalogue belonging to ONE project root (see ``tns_catalogue.path_for``)."""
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


def _utc_now() -> tuple[str, float]:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), now


def upsert_region(
    conn: sqlite3.Connection,
    region: str,
    ra_deg: float,
    dec_deg: float,
    radius_deg: float,
) -> bool:
    """Define or REDEFINE one cone.  Returns ``True`` when the geometry changed.

    Changing a cone INVALIDATES its listing.  The objects recorded under the old
    geometry are not the objects in the new one, so a listing timestamp that
    outlived its cone would let the gate answer "no known variable" from coverage
    it never verified -- the same silent false-clear as an uncovered position,
    only harder to see.  A moved cone therefore reads as "never listed" until the
    next listing run, and the caller falls back to the live API meanwhile.
    """
    name = str(region)
    row = conn.execute(
        "SELECT ra_deg, dec_deg, radius_deg FROM vsx_region WHERE region=?", (name,)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO vsx_region (region, ra_deg, dec_deg, radius_deg) VALUES (?,?,?,?)",
            (name, float(ra_deg), float(dec_deg), float(radius_deg)),
        )
        conn.commit()
        return True
    same = (
        abs(float(row["ra_deg"]) - float(ra_deg)) < 1e-6
        and abs(float(row["dec_deg"]) - float(dec_deg)) < 1e-6
        and abs(float(row["radius_deg"]) - float(radius_deg)) < 1e-6
    )
    if same:
        return False
    conn.execute(
        "UPDATE vsx_region SET ra_deg=?, dec_deg=?, radius_deg=?, listed_at='', "
        "listed_utc=NULL, object_count=0, last_error='' WHERE region=?",
        (float(ra_deg), float(dec_deg), float(radius_deg), name),
    )
    conn.commit()
    return True


def _as_float(value: Any) -> float | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    # VSX writes magnitudes like "15.56 G" (band suffix) or "&lt;14.2".
    cleaned = "".join(ch for ch in text if ch.isdigit() or ch in "+-.")
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_objects(payload: Any) -> list[dict[str, Any]]:
    """Flatten an ``api.list`` response into plain rows.

    ``api.list`` answers ``{"VSXObjects": {"VSXObject": [...]}}``; an empty
    answer can omit the inner list entirely, and a single object comes back as a
    dict rather than a list.  Both shapes mean "this cone holds N objects", so
    they are normalised here instead of at every call site.
    """
    objects: Any = payload
    if isinstance(payload, dict):
        objects = payload.get("VSXObjects", payload)
        if isinstance(objects, dict):
            objects = objects.get("VSXObject", [])
    if isinstance(objects, dict):
        objects = [objects]
    if not isinstance(objects, list):
        return []

    rows: list[dict[str, Any]] = []
    for entry in objects:
        if not isinstance(entry, dict):
            continue
        oid = str(entry.get("OID") or "").strip()
        name = str(entry.get("Name") or "").strip()
        ra = _as_float(entry.get("RA2000"))
        dec = _as_float(entry.get("Declination2000"))
        if not oid or ra is None or dec is None:
            # No stable identity or no position: it cannot answer a cone search.
            continue
        rows.append(
            {
                "oid": oid,
                "name": name,
                "var_type": str(entry.get("VariabilityType") or "").strip(),
                "ra_deg": ra,
                "dec_deg": dec,
                "max_mag": _as_float(entry.get("MaxMag")),
                "min_mag": _as_float(entry.get("MinMag")),
                "spectral_type": str(entry.get("SpectralType") or "").strip(),
                "category": str(entry.get("Category") or "").strip(),
                "constellation": str(entry.get("Constellation") or "").strip(),
                "payload_json": json.dumps(entry, ensure_ascii=False, sort_keys=True),
            }
        )
    return rows


def store_listing(
    conn: sqlite3.Connection,
    region: str,
    rows: Sequence[Mapping[str, Any]],
) -> int:
    """Replace one cone's objects and stamp its listing time.

    The cone is rebuilt as a unit (delete + insert inside one transaction):
    VSX can retire an entry, and keeping rows from a previous listing would let
    the catalogue hold objects the source no longer reports.
    """
    name = str(region)
    listed_at, listed_utc = _utc_now()
    with conn:
        conn.execute("DELETE FROM vsx_star WHERE region=?", (name,))
        conn.executemany(
            "INSERT OR REPLACE INTO vsx_star "
            "(region, oid, name, var_type, ra_deg, dec_deg, max_mag, min_mag, "
            " spectral_type, category, constellation, listed_at, payload_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    name,
                    str(row["oid"]),
                    str(row.get("name") or ""),
                    str(row.get("var_type") or ""),
                    row.get("ra_deg"),
                    row.get("dec_deg"),
                    row.get("max_mag"),
                    row.get("min_mag"),
                    str(row.get("spectral_type") or ""),
                    str(row.get("category") or ""),
                    str(row.get("constellation") or ""),
                    listed_at,
                    str(row.get("payload_json") or "{}"),
                )
                for row in rows
            ],
        )
        conn.execute(
            "UPDATE vsx_region SET listed_at=?, listed_utc=?, object_count=?, last_error='' "
            "WHERE region=?",
            (listed_at, listed_utc, len(rows), name),
        )
    return len(rows)


def record_error(conn: sqlite3.Connection, region: str, message: str) -> None:
    """Keep the old objects but say the last refresh failed.

    ``listed_at`` is deliberately left untouched: the data on disk is still the
    previous listing, and :func:`region_state` reports it as stale once its age
    passes the caller's allowance.  Advancing the stamp on a failed refresh is
    how a catalogue starts lying about how current it is.
    """
    with conn:
        conn.execute(
            "UPDATE vsx_region SET last_error=? WHERE region=?",
            (str(message)[:500], str(region)),
        )


def regions(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT region, ra_deg, dec_deg, radius_deg, listed_at, listed_utc, "
        "object_count, last_error FROM vsx_region"
    ):
        out[str(row["region"])] = dict(row)
    return out


def covering_regions(
    conn: sqlite3.Connection, ra_deg: float, dec_deg: float
) -> list[tuple[float, str]]:
    """Every catalogued cone holding this position, tightest first.

    Several fields overlap (M33_02 and M_33 are 0.2 deg apart, M31_12 and M31CORE
    likewise), so "the nearest cone" is not the right answer on its own: the
    nearest one may never have been listed while its neighbour was.  Returning the
    whole covering set lets the caller use the tightest cone that can actually
    answer, and only fall back to the live API when NONE of them can.
    """
    covered: list[tuple[float, str]] = []
    for name, region in regions(conn).items():
        separation = angular_separation_arcsec(
            ra_deg, dec_deg, float(region["ra_deg"]), float(region["dec_deg"])
        )
        if separation <= float(region["radius_deg"]) * 3600.0:
            covered.append((separation, name))
    covered.sort(key=lambda item: item[0])
    return covered


def region_for(
    conn: sqlite3.Connection, ra_deg: float, dec_deg: float
) -> tuple[str, str]:
    """The tightest covered cone holding this position, or ``("", reason)``."""
    covered = covering_regions(conn, ra_deg, dec_deg)
    if covered:
        return covered[0][1], ""
    return "", "position is outside every catalogued VSX cone"


def region_state(
    conn: sqlite3.Connection, region: str, max_age_hours: float
) -> tuple[bool, str]:
    """``(usable, reason)`` for one cone's listing age."""
    row = conn.execute(
        "SELECT listed_at, listed_utc FROM vsx_region WHERE region=?", (str(region),)
    ).fetchone()
    if row is None:
        return False, f"region {region} is not described in the catalogue"
    stamp = row["listed_at"] or ""
    if not stamp:
        return False, f"region {region} was never listed from VSX"
    age_hours = float(max_age_hours)
    if age_hours <= 0:
        return False, "listing max age is disabled (max_age_hours<=0)"
    listed_utc = row["listed_utc"]
    if listed_utc is None:
        try:
            listed_utc = time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError:
            return False, f"region {region} has an unreadable listing stamp {stamp!r}"
    age = (time.time() - float(listed_utc)) / 3600.0
    if age > age_hours:
        return False, (
            f"region {region} listing is {age:.1f} h old (allowance {age_hours:.1f} h)"
        )
    return True, ""


def trusted_cone_search(
    ra_deg: float,
    dec_deg: float,
    *,
    radius_arcsec: float,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    path: Path | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Rows within ``radius_arcsec``, or ``None`` plus the reason it is not evidence.

    A caller MUST treat ``(None, reason)`` as "ask VSX live".  Returning an empty
    list is reserved for a covered, freshly listed cone that genuinely holds no
    object near the position.
    """
    target = Path(path) if path is not None else catalogue_path()
    if not target.is_file():
        return None, f"catalogue is missing: {target}"
    try:
        conn = connect(target, create=False)
    except sqlite3.Error as exc:
        return None, f"catalogue is unreadable: {type(exc).__name__}: {exc}"
    try:
        covered = covering_regions(conn, float(ra_deg), float(dec_deg))
        if not covered:
            return None, "position is outside every catalogued VSX cone"
        region = ""
        reason = ""
        for _separation, name in covered:
            usable, why = region_state(conn, name, max_age_hours)
            if usable:
                region = name
                break
            # Remember the first reason so an overlap where NO cone is usable
            # still names why (stale beats never-listed as an explanation).
            reason = reason or why
        if not region:
            return None, reason
        rows: list[dict[str, Any]] = []
        # A cone radius is <2 deg, so a dec band of the same width plus the search
        # radius is a complete prefilter; the great-circle test below decides.
        dec_margin = abs(float(radius_arcsec)) / 3600.0
        band = (
            min(90.0, max(-90.0, float(dec_deg) - dec_margin)),
            min(90.0, max(-90.0, float(dec_deg) + dec_margin)),
        )
        for row in conn.execute(
            "SELECT oid, name, var_type, ra_deg, dec_deg, max_mag, min_mag, "
            "spectral_type, category, constellation FROM vsx_star "
            "WHERE region=? AND dec_deg BETWEEN ? AND ?",
            (region, band[0], band[1]),
        ):
            separation = angular_separation_arcsec(
                float(ra_deg), float(dec_deg), float(row["ra_deg"]), float(row["dec_deg"])
            )
            if separation > float(radius_arcsec):
                continue
            item = dict(row)
            item["separation_arcsec"] = round(separation, 3)
            rows.append(item)
        rows.sort(key=lambda value: value["separation_arcsec"])
        # 成功时也报出处（与 tns_catalogue.trusted_cone_search 对称）：调用方要把
        # "这条腿是被哪个锥在什么时候答的"写进报告，诊断时才不用猜。旧实现成功
        # 分支返回空串，于是 next_verify 的 detail 出现"源: "后面一片空白。
        stamp = conn.execute(
            "SELECT listed_at, object_count FROM vsx_region WHERE region=?", (region,)
        ).fetchone()
        if stamp is not None and stamp["listed_at"]:
            listed = str(stamp["listed_at"])
            note = f"region {region} (listed {listed}, {int(stamp['object_count'] or 0)} objects)"
        else:
            note = f"region {region}"
        return rows, note
    finally:
        conn.close()


async def fetch_cone(
    client: Any,
    ra_deg: float,
    dec_deg: float,
    radius_deg: float,
    *,
    timeout_seconds: float = 60.0,
) -> list[dict[str, Any]]:
    """One live ``api.list`` cone, parsed into rows.  Raises on a bad answer."""
    response = await client.get(
        VSX_API_URL,
        params={
            "view": "api.list",
            "ra": f"{float(ra_deg):.6f}",
            "dec": f"{float(dec_deg):.6f}",
            "radius": f"{float(radius_deg):.4f}",
            "format": "json",
        },
        timeout=timeout_seconds,
        headers={"User-Agent": USER_AGENT},
    )
    if response.status_code != 200:
        raise RuntimeError(f"VSX api.list HTTP {response.status_code}")
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - the caller reports the reason verbatim
        raise RuntimeError(f"VSX api.list JSON parse failed: {exc}") from exc
    return parse_objects(payload)
