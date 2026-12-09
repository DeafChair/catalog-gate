"""The local VSX catalogue: response parsing, cone coverage, the age rule.

The failure this file guards against is a SILENT FALSE CLEAR: a position that the
catalogue answers "no known variable" for, when the truth is that no cone was ever
listed there or the listing expired.  Every one of those cases must come back as
``(None, reason)`` so the caller asks AAVSO, which is why the refusal cases below
outnumber the hit cases.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalog_gate import vsx_catalogue as vc  # noqa: E402


def _scratch_root() -> Path:
    """``CATALOG_GATE_TEST_TMPDIR`` override, same reason as ``test_tns_catalogue``.

    Under the DSH file sandbox a ``mkdtemp`` directory cannot host a SQLite
    database; a plainly created one can.
    """
    override = os.environ.get("CATALOG_GATE_TEST_TMPDIR", "").strip()
    base = Path(override) if override else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base


class _CatalogueCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = _scratch_root() / f"vsx-cat-{os.getpid()}-{int(time.time() * 1000)}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "vsx_catalogue.sqlite"
        self.conn = vc.connect(self.db)

    def tearDown(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def _list(self, region: str, ra: float, dec: float, radius: float) -> None:
        vc.upsert_region(self.conn, region, ra, dec, radius)
        vc.store_listing(self.conn, region, [])

    def _star(
        self,
        region: str,
        oid: str,
        ra: float,
        dec: float,
        name: str = "",
        var_type: str = "EA",
        *,
        cone: tuple[float, float, float] | None = None,
    ) -> None:
        centre = cone or (ra, dec, 0.28)
        vc.upsert_region(self.conn, region, centre[0], centre[1], centre[2])
        vc.store_listing(
            self.conn,
            region,
            [{"oid": oid, "name": name or oid, "var_type": var_type, "ra_deg": ra, "dec_deg": dec}],
        )


class ParseTests(unittest.TestCase):
    def test_flattens_the_three_api_list_shapes(self):
        entry = {
            "Name": "V* XX And",
            "RA2000": "10.50000",
            "Declination2000": "41.20000",
            "VariabilityType": "EA",
            "MaxMag": "12.30 V",
            "MinMag": "<15.1",
            "OID": "12345",
        }
        every = {"VSXObjects": {"VSXObject": [entry, entry]}}
        single = {"VSXObjects": {"VSXObject": entry}}
        empty = {"VSXObjects": {"VSXObject": []}}
        self.assertEqual(len(vc.parse_objects(every)), 2)
        self.assertEqual(len(vc.parse_objects(single)), 1)
        self.assertEqual(vc.parse_objects(empty), [])
        self.assertEqual(vc.parse_objects({"VSXObjects": {}}), [])

    def test_magnitude_text_with_band_and_inequality_is_parsed(self):
        row = vc.parse_objects(
            {
                "VSXObjects": {
                    "VSXObject": {
                        "OID": "1",
                        "Name": "x",
                        "RA2000": "1.0",
                        "Declination2000": "2.0",
                        "MaxMag": "12.30 V",
                        "MinMag": "<15.1",
                    }
                }
            }
        )[0]
        self.assertAlmostEqual(row["max_mag"], 12.30)
        self.assertAlmostEqual(row["min_mag"], 15.10)

    def test_object_without_oid_or_position_is_not_usable(self):
        payload = {
            "VSXObjects": {
                "VSXObject": [
                    {"Name": "no oid", "RA2000": "1", "Declination2000": "2"},
                    {"OID": "9", "Name": "no position"},
                    {"OID": "10", "Name": "ok", "RA2000": "1", "Declination2000": "2"},
                ]
            }
        }
        rows = vc.parse_objects(payload)
        self.assertEqual([row["oid"] for row in rows], ["10"])


class CoverageTests(_CatalogueCase):
    def test_position_inside_a_fresh_cone_answers_from_disk(self):
        vc.upsert_region(self.conn, "M31_12", 10.687, 41.622, 0.28)
        vc.store_listing(
            self.conn,
            "M31_12",
            [
                # 0.3 arcsec from the query position: inside the 10 arcsec radius.
                {"oid": "1", "name": "V1", "var_type": "EA", "ra_deg": 10.8043400, "dec_deg": 41.5571380},
                {"oid": "2", "name": "far", "var_type": "M", "ra_deg": 10.9000, "dec_deg": 41.7000},
            ],
        )
        rows, reason = vc.trusted_cone_search(
            10.804337899, 41.557137667, radius_arcsec=10.0, path=self.db
        )
        self.assertTrue(reason.startswith("region M31_12"), reason)
        self.assertIsNotNone(rows)
        self.assertEqual([row["name"] for row in rows], ["V1"])
        self.assertLess(rows[0]["separation_arcsec"], 1.0)

    def test_position_outside_every_cone_refuses(self):
        self._list("M31_12", 10.687, 41.622, 0.28)
        rows, reason = vc.trusted_cone_search(200.0, -30.0, radius_arcsec=10.0, path=self.db)
        self.assertIsNone(rows)
        self.assertIn("outside every catalogued", reason)

    def test_cone_never_listed_refuses_instead_of_answering_empty(self):
        vc.upsert_region(self.conn, "M31_12", 10.687, 41.622, 0.28)
        rows, reason = vc.trusted_cone_search(
            10.804337899, 41.557137667, radius_arcsec=10.0, path=self.db
        )
        self.assertIsNone(rows)
        self.assertIn("never listed", reason)

    def test_stale_listing_refuses(self):
        self._list("M31_12", 10.687, 41.622, 0.28)
        self.conn.execute(
            "UPDATE vsx_region SET listed_utc=? WHERE region='M31_12'",
            (time.time() - 48 * 3600.0,),
        )
        self.conn.commit()
        rows, reason = vc.trusted_cone_search(
            10.804337899, 41.557137667, radius_arcsec=10.0, max_age_hours=24.0, path=self.db
        )
        self.assertIsNone(rows)
        self.assertIn("h old", reason)

    def test_missing_database_refuses(self):
        missing = self.root / "nope.sqlite"
        rows, reason = vc.trusted_cone_search(10.0, 41.0, radius_arcsec=10.0, path=missing)
        self.assertIsNone(rows)
        self.assertIn("missing", reason)

    def test_overlapping_cone_falls_through_to_one_that_can_answer(self):
        """The nearest cone may be unlisted; a neighbour that covers it must answer."""
        # M33_02 has been listed; M_33 overlaps it and has not.
        self._list("M33_02", 23.2547, 30.4661, 0.281)
        vc.upsert_region(self.conn, "M_33", 23.4463, 30.6507, 0.273)
        vc.store_listing(
            self.conn,
            "M33_02",
            [{"oid": "7", "name": "V7", "var_type": "SR", "ra_deg": 23.2550, "dec_deg": 30.4665}],
        )
        rows, reason = vc.trusted_cone_search(
            23.2550, 30.4665, radius_arcsec=10.0, path=self.db
        )
        self.assertTrue(reason.startswith("region M33_02"), reason)
        self.assertIsNotNone(rows)
        self.assertEqual([row["oid"] for row in rows], ["7"])

    def test_every_covering_cone_unusable_reports_a_reason(self):
        vc.upsert_region(self.conn, "A", 10.0, 41.0, 0.5)
        vc.upsert_region(self.conn, "B", 10.05, 41.02, 0.5)
        rows, reason = vc.trusted_cone_search(10.01, 41.01, radius_arcsec=10.0, path=self.db)
        self.assertIsNone(rows)
        self.assertIn("never listed", reason)

    def test_moving_a_cone_invalidates_its_listing(self):
        self._star("M31_12", "1", 10.687, 41.622)
        self.assertFalse(vc.upsert_region(self.conn, "M31_12", 10.687, 41.622, 0.28))
        self.assertTrue(vc.upsert_region(self.conn, "M31_12", 10.687, 41.622, 0.30))
        rows, reason = vc.trusted_cone_search(
            10.687, 41.622, radius_arcsec=10.0, path=self.db
        )
        self.assertIsNone(rows)
        self.assertIn("never listed", reason)

    def test_failed_refresh_keeps_old_objects_but_does_not_advance_the_stamp(self):
        self._star("M31_12", "1", 10.687, 41.622)
        before = vc.regions(self.conn)["M31_12"]["listed_at"]
        vc.record_error(self.conn, "M31_12", "HTTP 503")
        after = vc.regions(self.conn)["M31_12"]
        self.assertEqual(after["listed_at"], before)
        self.assertIn("503", after["last_error"])
        rows, reason = vc.trusted_cone_search(
            10.687, 41.622, radius_arcsec=10.0, path=self.db
        )
        self.assertTrue(reason.startswith("region M31_12"), reason)
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
