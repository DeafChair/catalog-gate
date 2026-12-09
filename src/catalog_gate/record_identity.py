"""Joining stored review records to the candidates they were made for.

The problem this exists to solve
--------------------------------
Every stored record -- a human label in ``next_review_labels.json``, a catalogue
verification in ``reverify_verifications.json`` -- is keyed
``<pair_id>:<candidate_id>``.  ``candidate_id`` is a POSITIONAL index inside that
pair's detection list, so the key is only meaningful within one generation of one
report.  A full target-level rerun renumbers every pair:

  * the monitor starts a whole-target pass whenever a core-alias frame arrives;
  * the M31 pass that finished 2026-09-24 17:00 replaced the very report a
    reviewer had been labelling at 16:35;
  * four of that reviewer's labels -- every one of them made at 10.4671,
    +41.1373 -- came to point at four unrelated candidates up to 16 arcmin away,
    and 117 of 2,273 verifications moved the same way.

Auditing that cost a day precisely because a key that silently means something
else looks exactly like a key that means what it says.

Why not a stable id
-------------------
The obvious fix -- mint a content-addressed ``candidate_uid`` -- does not work.
Hashing the exact position changes the id when a rerun shifts a centroid by a
fraction of an arcsecond; hashing a quantised position changes it when the object
sits near a cell edge.  What survives a rerun is the position itself, and every
record already stores it.  So the join is positional, and nothing needs
migrating.

Using this module
-----------------
Consumers must not join on keys by hand.  Build ``rows`` from the live report
(each row needs ``ra_deg``, ``dec_deg``, ``pair_id`` and optionally ``key``), pass
the stored records in, and use the returned mapping::

    for index, (source_key, record) in resolved.items():
        rows[index]["label"] = record["label"]

Anything left in ``parked`` is a record whose object no longer holds a candidate
-- report it, never guess a home for it.
"""
from __future__ import annotations

import bisect
import hashlib
import math
from typing import Any

# A stored record describes the candidate at the position it was recorded for,
# and nothing else.  5" is far tighter than a field (17') and far wider than
# centroid noise, so it separates "the same object" from "renumbered onto a
# different one".
RECORD_POSITION_TOLERANCE_ARCSEC = 5.0


def angular_separation_arcsec(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle separation in arcseconds."""
    d2r = math.pi / 180.0
    cos_sep = (
        math.sin(dec1 * d2r) * math.sin(dec2 * d2r)
        + math.cos(dec1 * d2r) * math.cos(dec2 * d2r) * math.cos((ra1 - ra2) * d2r)
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, cos_sep)))) * 3600.0


def pair_digest(pair_id: str) -> str:
    """The hash that appears in alert-preview paths and dataset sample names.

    ``station_app.review.render_candidate_triplet`` writes
    ``next_alerts/<day>/<field>/<sha1(pair_id)[:10]>/candidate_<cid>_<field>.png``.
    Anything matching a file back to a record must use the same digest, or the
    two sides will compare strings that can never be equal -- which is how the
    disk cleaner's "never touch a labelled candidate" rule came to protect
    nothing at all (5,531 reconstructed keys, zero matches, measured 2026-09-24).
    """
    return hashlib.sha1(str(pair_id).encode("utf-8")).hexdigest()[:10]


def pair_id_from_key(key: Any) -> str:
    """``<pair_id>:<candidate_id>`` -> ``<pair_id>``."""
    return str(key or "").rsplit(":", 1)[0]


def record_pair_id(key: Any, record: dict[str, Any]) -> str:
    """The pair a record belongs to, preferring the field stored on it.

    Records written after 2026-09-24 carry ``pair_id`` directly.  Older ones do
    not, and the key is the only place it survives.
    """
    stored = str(record.get("pair_id") or "").strip()
    return stored or pair_id_from_key(key)


def record_position_matches(
    record: Any, ra_deg: Any, dec_deg: Any
) -> tuple[bool, float | None]:
    """Whether a stored record still describes the candidate at this position.

    Returns ``(matches, separation_arcsec)``.  A record with no usable position is
    accepted: there is nothing to check it against, and rejecting it would hide
    honest records rather than expose dishonest ones.
    """
    try:
        record_ra = float(record.get("ra_deg"))
        record_dec = float(record.get("dec_deg"))
        now_ra = float(ra_deg)
        now_dec = float(dec_deg)
    except (AttributeError, TypeError, ValueError):
        return True, None
    separation = angular_separation_arcsec(record_ra, record_dec, now_ra, now_dec)
    return separation <= RECORD_POSITION_TOLERANCE_ARCSEC, separation


def resolve_records_by_position(
    rows: list[dict[str, Any]], records: dict[str, Any]
) -> tuple[dict[int, tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """Attach stored records to candidates by POSITION, not by key.

    See the module docstring for why.  ``rows`` are the live candidates; each
    should carry ``ra_deg`` and ``dec_deg``, and ``pair_id`` to break ties.

    Returns ``(row index -> (source key, record), parked)``.  The source key
    travels with the record so a caller can say which key a relocated record came
    from; the records themselves need not carry one.  A record whose position no
    longer holds a candidate is parked and reported rather than applied somewhere
    it does not belong.
    """
    positioned: list[tuple[float, int, float, float, str]] = []
    for index, row in enumerate(rows):
        try:
            ra = float(row["ra_deg"])
            dec = float(row["dec_deg"])
        except (KeyError, TypeError, ValueError):
            continue
        positioned.append((dec, index, ra, dec, str(row.get("pair_id") or "")))
    positioned.sort()
    decs = [entry[0] for entry in positioned]
    # The tolerance in degrees, plus slack so the dec window can never clip a
    # pair the exact test would have accepted.
    window = (RECORD_POSITION_TOLERANCE_ARCSEC / 3600.0) * 1.05

    resolved: dict[int, tuple[str, dict[str, Any]]] = {}
    resolved_score: dict[int, tuple[int, float]] = {}
    parked: list[dict[str, Any]] = []
    for key, record in records.items():
        if not isinstance(record, dict):
            continue
        try:
            rec_ra = float(record.get("ra_deg"))
            rec_dec = float(record.get("dec_deg"))
        except (TypeError, ValueError):
            # No recorded position; the key is all there is to go on.
            index = next(
                (i for i, row in enumerate(rows) if str(row.get("key") or "") == str(key)),
                None,
            )
            if index is not None:
                resolved[index] = (str(key), record)
            else:
                parked.append({
                    "key": str(key),
                    "reason": "记录没有坐标，且该 key 已不存在",
                    "record": record,
                })
            continue
        wanted_pair = record_pair_id(key, record)
        best: tuple[tuple[int, float], int] | None = None
        for _dec, index, ra, dec, row_pair in positioned[
            bisect.bisect_left(decs, rec_dec - window): bisect.bisect_right(decs, rec_dec + window)
        ]:
            separation = angular_separation_arcsec(rec_ra, rec_dec, ra, dec)
            if separation > RECORD_POSITION_TOLERANCE_ARCSEC:
                continue
            # Prefer the same exposure pair; fall back to any candidate at that
            # position, which is what keeps a record alive when its pair was
            # rebuilt under a different id.
            score = (0 if wanted_pair and row_pair == wanted_pair else 1, separation)
            if best is None or score < best[0]:
                best = (score, index)
        if best is None:
            parked.append({
                "key": str(key),
                "reason": "该位置已无候选",
                "record_ra_deg": rec_ra,
                "record_dec_deg": rec_dec,
                "record_label": str(record.get("label") or ""),
                "record_tns": record.get("tns"),
                "record": record,
            })
            continue
        index = best[1]
        if index in resolved_score and resolved_score[index] <= best[0]:
            # A better-fitting record already claimed this candidate -- four
            # labels made at one position across four exposure pairs all resolve
            # here.  Park the surplus rather than let whichever is read last win.
            parked.append({
                "key": str(key),
                "reason": "同一候选已被更匹配的记录占用",
                "record_ra_deg": rec_ra,
                "record_dec_deg": rec_dec,
                "record_label": str(record.get("label") or ""),
                "record_tns": record.get("tns"),
                "record": record,
            })
            continue
        resolved[index] = (str(key), record)
        resolved_score[index] = best[0]
    return resolved, parked
