import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from buildarena.telemetry_tracks import extract_tracks


class TelemetryTrackTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "telemetry.csv"
        self.machine = self.root / "demo_prepared.bsg"
        self.machine.write_text('<Machine><Blocks><Block id="2" guid="a"/><Block id="2" guid="b"/>'
                                '<Block id="0" guid="c"/></Blocks></Machine>')
        self.source.write_text("sample_sequence,simulation_time,block_guid,qx,qy,qz,qw,avx,avy,avz,health,health_valid\n"
                               "0,0.02,a,0,1,0,1,1,2,3,0,0\n0,0.02,b,0,0,0,1,,,,4,1\n"
                               "2,0.06,a,0,0,0,0,3,2,1,0,1\n")

    def test_legacy_join_instances_gaps_direction_and_validity(self):
        result = extract_tracks(self.source, {"Wheel":["direction","angular_velocity","health"],
                                              "Starting Block":["position"], "Boulder":["position"]})
        self.assertEqual(result["unmatched_targets"], ["Boulder"])
        a, b, c = result["series"]
        self.assertAlmostEqual(a["samples"][0][2][0], 1)
        self.assertAlmostEqual(a["samples"][0][2][2], 0)
        self.assertEqual(a["samples"][0][3:], [[1, 2, 3], None])
        self.assertEqual(a["samples"][1][:3], [2, 0.06, None])
        self.assertEqual(a["valid_counts"]["direction"], 1)
        self.assertEqual(b["valid_counts"]["angular_velocity"], 0)
        self.assertEqual(c["sample_count"], 0)
        full = json.loads(Path(result["tracks_file"]).read_text())
        self.assertEqual([s["block_guid"] for s in full["series"]], ["a","b","c"])

    def test_named_csv_without_bsg_and_explicit_guid(self):
        self.machine.unlink()
        with self.source.open() as stream:
            rows = list(csv.DictReader(stream))
        with self.source.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=[*rows[0], "block_name", "block_type_id"])
            writer.writeheader()
            for row in rows:
                writer.writerow({**row, "block_name":"Wheel", "block_type_id":2})
        result = extract_tracks(self.source, {"B":["angular_velocity"]})
        self.assertEqual(len(result["series"]), 1)
        self.assertEqual(result["series"][0]["block_guid"], "b")
        with self.assertRaisesRegex(ValueError, "Unknown quantities"):
            extract_tracks(self.source, {"Wheel":["typo"]})

    def test_wrong_bsg_fails(self):
        self.machine.write_text('<Machine><Blocks><Block id="2" guid="other"/></Blocks></Machine>')
        with self.assertRaisesRegex(ValueError, "matching candidate BSG"):
            extract_tracks(self.source, {"Wheel":["position"]})
