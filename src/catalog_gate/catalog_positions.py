"""Catalogue matches that carry the object's position and its distance.

Why this exists
---------------
Three places verify a candidate against TNS: the SCANN pipeline gate
(``SCANN/scanner_transient_pipeline/catalog_gate.py``), the AstrBot alert worker,
and the Station night re-verifier (``STATION/reverify.py``).  All three recorded
a TNS hit as ``{"name": ..., "prefix": ...}`` and threw the rest of the response
away.

That made a false match unauditable.  A candidate on 20260923 carried
"TNS AT 2026zdb" while the reviewer could see the object was nowhere near the
coordinates -- and no record existed to check, because the only thing stored was
the name.  It also made TNS the single catalogue taken on trust: VSX
(``services/vsx.py``) and SIMBAD (``services/simbad.py``) both re-check the
separation locally and drop hits outside the radius, while the TNS branch could
not, having discarded the coordinates it would need.

``tns_match_with_position`` keeps the object's position and the separation from
the candidate, so the same local check is possible, and preserves the raw
position fields verbatim so a record stays auditable even when they arrive in a
shape this module cannot parse.
"""
from __future__ import annotations

import math
from typing import Any

# The fields TNS returns a position in, most precise first.
_RA_FIELDS = ("radeg", "ra_deg", "ra")
_DEC_FIELDS = ("decdeg", "dec_deg", "dec")


def normalize_sky_coordinates(ra: Any, dec: Any) -> tuple[float, float] | None:
    """``(ra_deg, dec_deg)`` when both are finite and in range, else ``None``."""
    try:
        ra_deg = float(ra)
        dec_deg = float(dec)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ra_deg) or not math.isfinite(dec_deg):
        return None
    if not (0.0 <= ra_deg < 360.0) or not (-90.0 <= dec_deg <= 90.0):
        return None
    return ra_deg, dec_deg


def angular_separation_arcsec(
    ra1: float, dec1: float, ra2: float, dec2: float
) -> float:
    """Great-circle separation in arcseconds."""
    d2r = math.pi / 180.0
    cos_sep = (
        math.sin(dec1 * d2r) * math.sin(dec2 * d2r)
        + math.cos(dec1 * d2r) * math.cos(dec2 * d2r) * math.cos((ra1 - ra2) * d2r)
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, cos_sep)))) * 3600.0


def tns_match_with_position(
    row: dict[str, Any], ra_deg: float, dec_deg: float
) -> dict[str, Any] | None:
    """One TNS hit carrying where the object is and how far it is from the candidate.

    Returns ``None`` when the row names no object.  When the row's position
    cannot be parsed the hit is still returned, with its raw position fields, so
    a reviewer can audit it by hand instead of being handed a bare name.
    """
    name = str(row.get("objname") or row.get("name") or "").strip()
    if not name:
        return None
    record: dict[str, Any] = {"name": name, "prefix": str(row.get("prefix") or "")}
    for key in ("ra", "dec", "radeg", "decdeg"):
        if row.get(key) is not None:
            record[f"catalog_{key}"] = row.get(key)
    position = normalize_sky_coordinates(
        _first_present(row, _RA_FIELDS),
        _first_present(row, _DEC_FIELDS),
    )
    if position is None:
        return record
    obj_ra, obj_dec = position
    record["ra_deg"] = round(obj_ra, 8)
    record["dec_deg"] = round(obj_dec, 8)
    record["separation_arcsec"] = round(
        angular_separation_arcsec(ra_deg, dec_deg, obj_ra, obj_dec), 3
    )
    return record


def separation_within(row: dict[str, Any], radius_arcsec: float) -> bool:
    """Whether a match produced by :func:`tns_match_with_position` is inside the cone.

    An unparseable position counts as *not* verified: callers keep the record
    (it is evidence) but must not treat it as a confirmed nearby object.
    """
    separation = row.get("separation_arcsec")
    if separation is None:
        return False
    try:
        return float(separation) <= float(radius_arcsec)
    except (TypeError, ValueError):
        return False


def _first_present(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None
