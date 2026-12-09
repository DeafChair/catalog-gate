"""The local TNS catalogue: bounding box, coverage refusal, and the age rule.

The bounding-box prefilter is the part most likely to be wrong in a way nobody
notices -- an RA wrap or a pole is a silent MISS, and a silent miss here means a
candidate that coincides with a known transient gets reported as new.  So the
first test compares it against a brute-force scan over random sky, including
positions on the RA=0 seam and near both poles.
"""
from __future__ import annotations

import math
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalog_gate.catalog_positions import angular_separation_arcsec  # noqa: E402
from catalog_gate.tns_catalogue import (  # noqa: E402
    connect,
    cone_search,
    ingest_listing,
    ingest_object_detail,
    region_for,
    regions_for,
    seed_regions,
    trusted_cone_search,
    upsert_regions,
)


def _scratch_root() -> Path:
    """Where per-test scratch directories go.

    ``CATALOG_GATE_TEST_TMPDIR`` overrides it, because under the DSH file sandbox the
    system temp area (``C:\\Users\\...\\Temp\\dsh-*``) is NOT writable and every
    test in this file failed inside ``setUp``.  Defaults to the platform temp dir
    so the test is portable and does not depend on the sandbox's quirks.
    """
    override = os.environ.get("CATALOG_GATE_TEST_TMPDIR", "").strip()
    base = Path(override) if override else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base


class CatalogueTests(unittest.TestCase):
    def setUp(self) -> None:
        # NOT tempfile.mkdtemp: measured 2026-09-28, a mkdtemp-created directory
        # under the DSH file sandbox cannot host a SQLite database at all
        # ("unable to open database file", with os.access reporting it writable and
        # os.chmod failing with WinError 5), while a plainly mkdir'd directory
        # beside it works.  Creating it directly is portable and avoids the quirk.
        self._dir = _scratch_root() / f"tns_{self._testMethodName}_{uuid.uuid4().hex[:10]}"
        self._dir.mkdir(parents=True, exist_ok=True)
        self.db = self._dir / "tns_catalogue.sqlite"
        self.conn = connect(self.db)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    # ------------------------------------------------------------------ helpers

    def _add_object(self, objid: str, name: str, ra: float, dec: float,
                    discoverydate: str = "2026-09-01 00:00:00") -> None:
        # A listing needs a defined region (that is now enforced), so seed one.
        # Deliberately a sliver at the south pole, named so it sorts after the
        # regions under test: a whole-sky seed region would make every position
        # "covered" and quietly defeat the outside-every-region case.
        upsert_regions(self.conn, {"ZSEED": (0.0, 0.1, -90.0, -89.0)})
        ingest_listing(
            self.conn, "ZSEED",
            [{"objid": objid, "objname": name, "prefix": "AT"}],
            now=time.time(),
        )
        ingest_object_detail(
            self.conn, objid,
            {"objname": name, "name_prefix": "AT", "radeg": ra, "decdeg": dec,
             "discoverydate": discoverydate},
            now=time.time(),
        )

    def _add_region(self, name: str, box: tuple[float, float, float, float],
                    *, listed: bool = True) -> None:
        upsert_regions(self.conn, {name: box})
        if listed:
            self.conn.execute(
                "UPDATE tns_region SET listed_at='2026-09-28T00:00:00', listed_utc=?, "
                "object_count=1 WHERE region=?",
                (time.time(), name),
            )
            self.conn.commit()

    # ------------------------------------------- the prefilter must not hide hits

    def test_bounding_box_prefilter_agrees_with_brute_force(self) -> None:
        rng = random.Random(20260928)
        objects: list[tuple[str, float, float]] = []
        # Deliberate hard cases on top of uniform sky: the RA=0 seam and the poles,
        # which is where a naive BETWEEN filter silently drops objects.
        for index in range(200):
            ra = rng.uniform(0.0, 360.0)
            dec = math.degrees(math.asin(rng.uniform(-1.0, 1.0)))
            objects.append((f"o{index}", ra, dec))
        for index, ra in enumerate((0.0, 359.999, 0.001, 180.0)):
            objects.append((f"seam{index}", ra, 5.0))
        for index, dec in enumerate((89.99, -89.99, 89.5, -89.5)):
            objects.append((f"pole{index}", (index * 97.0) % 360.0, dec))

        for objid, ra, dec in objects:
            self._add_object(objid, objid.upper(), ra, dec)

        radius = 30.0
        queries = [
            (0.0, 0.0), (359.99, 0.0), (0.01, 0.0), (180.0, 89.9), (0.0, -89.9),
            (350.0, 0.5), (10.0, -0.5), (180.0, 0.0), (90.0, 45.0),
        ]
        queries += [(rng.uniform(0, 360), math.degrees(math.asin(rng.uniform(-1, 1))))
                    for _ in range(200)]

        mismatches = []
        for ra, dec in queries:
            expected = sorted(
                objid for objid, ora, odec in objects
                if angular_separation_arcsec(ra, dec, ora, odec) <= radius
            )
            got = sorted(row["objid"] for row in cone_search(self.conn, ra, dec, radius))
            if expected != got:
                mismatches.append((ra, dec, expected, got))
        self.assertEqual(
            mismatches, [],
            f"prefilter disagreed with brute force at {len(mismatches)} position(s): "
            f"{mismatches[:3]}",
        )

    def test_result_is_nearest_first(self) -> None:
        # Query at 10.5: "near" is 3.6 arcsec away, "far" is 7.2 arcsec away.
        self._add_object("far", "FAR", 10.503, 41.0)
        self._add_object("near", "NEAR", 10.501, 41.0)
        rows = cone_search(self.conn, 10.5, 41.0, 30.0)
        self.assertEqual([row["objid"] for row in rows], ["near", "far"])
        self.assertLess(rows[0]["separation_arcsec"], rows[1]["separation_arcsec"])

    # ------------------------------------------------- coverage refusals

    def test_trusted_search_refuses_when_nothing_can_be_proved(self) -> None:
        # No database at all is NOT an empty catalogue.
        missing = self._dir / "absent.sqlite"
        rows, reason = trusted_cone_search(
            10.5, 41.0, radius_arcsec=5.0, db_path=missing
        )
        self.assertIsNone(rows)
        self.assertIn("missing", reason)
        # ... and asking must not CREATE it as a side effect.
        self.assertFalse(missing.exists(), "a read-only lookup created a database")

        self._add_object("x1", "X1", 10.5, 41.0)

        # A covered position in a region that was never listed.
        upsert_regions(self.conn, {"NEVER": (10.0, 11.0, 40.5, 41.5)})
        rows, reason = trusted_cone_search(
            10.5, 41.0, radius_arcsec=5.0, db_path=self.db
        )
        self.assertIsNone(rows, reason)
        self.assertIn("never listed", reason)

        # Outside every region: the same refusal, and NOT an empty result.
        rows, reason = trusted_cone_search(
            200.0, -30.0, radius_arcsec=5.0, db_path=self.db
        )
        self.assertIsNone(rows)
        self.assertIn("outside every catalogued region", reason)

        # A stale listing is not evidence either.  Use a box that does not overlap
        # the unlisted one, so the case under test is the one that answers.
        self._add_region("STALE", (50.0, 51.0, 10.0, 11.0), listed=True)
        self.conn.execute(
            "UPDATE tns_region SET listed_utc=? WHERE region='STALE'",
            (time.time() - 90 * 3600,),
        )
        self.conn.commit()
        rows, reason = trusted_cone_search(
            50.5, 10.5, radius_arcsec=5.0, max_age_hours=36.0, db_path=self.db
        )
        self.assertIsNone(rows, reason)
        self.assertIn("listing is", reason)

    def test_trusted_search_answers_when_coverage_is_current(self) -> None:
        self._add_object("hit", "HIT", 10.5, 41.0)
        self._add_region("TEST", (10.0, 11.0, 40.5, 41.5), listed=True)
        rows, reason = trusted_cone_search(
            10.5, 41.0, radius_arcsec=5.0, db_path=self.db
        )
        self.assertIsNotNone(rows, reason)
        self.assertEqual([row["objname"] for row in rows], ["HIT"])
        self.assertIn("region TEST", reason)

    def test_changing_a_box_invalidates_its_listing(self) -> None:
        """A corrected box must not inherit the old listing's credibility."""
        self._add_region("TEST", (10.0, 11.0, 40.5, 41.5), listed=True)
        self.assertIsNotNone(region_for(self.conn, 10.5, 41.0))
        changed = upsert_regions(self.conn, {"TEST": (10.0, 12.0, 40.5, 41.5)})
        self.assertEqual(changed["updated"], ["TEST"])
        row = region_for(self.conn, 10.5, 41.0)
        self.assertEqual(row["listed_utc"], None)
        self.assertEqual(row["listed_at"], "")
        # Re-seeding the identical box must NOT clobber a good listing.
        self._add_region("TEST2", (10.0, 12.0, 40.5, 41.5), listed=True)
        same = upsert_regions(self.conn, {"TEST2": (10.0, 12.0, 40.5, 41.5)})
        self.assertEqual(same["unchanged"], ["TEST2"])
        test2 = self.conn.execute(
            "SELECT listed_utc FROM tns_region WHERE region='TEST2'"
        ).fetchone()
        self.assertIsNotNone(test2["listed_utc"])

    def test_listing_against_an_undefined_region_is_an_error(self) -> None:
        """Recording coverage for a region nobody defined must fail loudly.

        It used to be a silent no-op: the objects went into the table, the coverage
        row stayed unlisted, and the gate would fall back to live TNS queries for
        ever while the crawl reported success.
        """
        with self.assertRaises(ValueError):
            ingest_listing(
                self.conn, "NOPE",
                [{"objid": "z1", "objname": "Z1", "prefix": "AT"}],
                now=time.time(),
            )

    # ------------------------------------------------------------- age rule

    def test_age_rule_sets_stale_hits_aside_without_losing_them(self) -> None:
        self._add_object("old", "OLD", 10.5, 41.0, discoverydate="1885-09-01 00:00:00")
        self._add_object("new", "NEW", 10.5005, 41.0, discoverydate="2026-09-20 00:00:00")
        self._add_region("TEST", (10.0, 11.0, 40.5, 41.5), listed=True)

        # Rule off (the default): both are returned, neither is marked stale.
        rows = cone_search(self.conn, 10.5, 41.0, 30.0)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("stale_reason" not in row for row in rows))

        # Rule on: the old object is still RETURNED (it is evidence) but carries
        # the reason it was set aside, and the fresh one sorts first.
        rows = cone_search(self.conn, 10.5, 41.0, 30.0, max_age_days=365.0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["objname"], "NEW")
        self.assertNotIn("stale_reason", rows[0])
        self.assertEqual(rows[1]["objname"], "OLD")
        self.assertIn("stale_reason", rows[1])
        self.assertIsNotNone(rows[1]["age_days"])
        self.assertGreater(rows[1]["age_days"], 365.0)

    # --------------------------------------------------------- ingest hygiene

    def test_object_without_a_position_is_attempted_once_only(self) -> None:
        self._add_region("TEST", (0.0, 360.0, 0.0, 90.0), listed=True)
        ingest_listing(self.conn, "TEST",
                       [{"objid": "nopos", "objname": "NOPOS", "prefix": "AT"}],
                       now=time.time())
        pending = self.conn.execute(
            "SELECT COUNT(*) FROM tns_object WHERE detail_fetched_at=''"
        ).fetchone()[0]
        self.assertEqual(pending, 1)
        # TNS genuinely returns no position for some objects; that must be
        # recorded as attempted, or the crawl retries it every single night.
        positioned = ingest_object_detail(
            self.conn, "nopos", {"objname": "NOPOS", "name_prefix": "AT"},
            now=time.time(), error="no ra/dec",
        )
        self.assertFalse(positioned)
        pending = self.conn.execute(
            "SELECT COUNT(*) FROM tns_object WHERE detail_fetched_at=''"
        ).fetchone()[0]
        self.assertEqual(pending, 0)
        self.assertIsNone(cone_search(self.conn, 10.0, 41.0, 600.0)[0]["radeg"]
                          if cone_search(self.conn, 10.0, 41.0, 600.0) else None)

    def test_empty_listing_is_recorded_not_silently_successful(self) -> None:
        upsert_regions(self.conn, {"EMPTY": (0.0, 1.0, 0.0, 1.0)})
        account = ingest_listing(self.conn, "EMPTY", [], now=time.time())
        self.assertEqual(account["listed"], 0)
        row = self.conn.execute(
            "SELECT listed_at, object_count FROM tns_region WHERE region='EMPTY'"
        ).fetchone()
        # The listing happened (a timestamp proves coverage was checked) while the
        # count being zero is what the coverage tool flags as suspicious.
        self.assertTrue(row["listed_at"])
        self.assertEqual(row["object_count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
