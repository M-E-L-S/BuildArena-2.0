import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from buildarena.search import RunFailed, Template, Parameter, run_batch
from control.tasks.boulder_throw import score_controlled_run, score_run, score_trajectory
from control.controller_sdk.protocol import FLAT_LEVEL_RECEIPT_FILE, FLAT_LEVEL_SCHEMA


class BoulderScoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.machine = self.root / "machine.bsg"
        self.machine.write_text('<Machine><Blocks><Block id="0" guid="frame"/>'
                                '<Block id="36" guid="stone"><Transform><Scale x="1" y="1" z="1"/>'
                                '</Transform></Block></Blocks></Machine>')
        self.dump = self.root / "dump.toml"
        self.dump.write_text('[blocks.36.colliders.c0]\ntype="sphere"\nenabled=true\nis_trigger=false\n'
                             'radius=0.5\ncenter=[1,0,0]\nlocal_scale=[1,1,1]\n'
                             'local_position=[0,0,0]\nlocal_rotation=[1,0,0,0]\n')
        self.csv = self.root / "telemetry.csv"

    def score(self, heights, *, damaged=False, health=True, rotation=False, missing_part=False):
        fields = "sample_sequence simulation_time block_guid x y z qw qx qy qz health_valid health health_max".split()
        with self.csv.open("w", newline="") as f:
            writer = csv.DictWriter(f, fields)
            writer.writeheader()
            for i, y in enumerate(heights):
                row = dict(sample_sequence=i, simulation_time=i/10, x=3*i, y=y, z=4*i,
                           qw=1, qx=0, qy=0, qz=0)
                if not missing_part or i == 0:
                    writer.writerow({**row, "block_guid":"frame", "health_valid":int(health),
                                     "health":2 if damaged and i else 4, "health_max":4})
                if y is not None:
                    if rotation:
                        row.update(qw=2**-0.5, qz=2**-0.5)
                    writer.writerow({**row, "block_guid":"stone"})
        return score_trajectory(self.machine, self.csv, collider_dump=self.dump)

    def test_first_landing_ignores_bounce_and_roll_but_monitors_structure_through_end(self):
        result = self.score([0.5, 2, 1.5, -0.5, 3, 0.5, 0.5], damaged=True)
        self.assertAlmostEqual(result.score, 12.5)
        self.assertEqual(result.metrics["landing_bracket_s"], [0.2, 0.3])
        landing = next(e for e in result.metrics["events"] if e["event"] == "first_landing")
        self.assertEqual(landing["sample_bracket"], [2, 3])
        self.assertAlmostEqual(landing["time_s"], 0.25)
        self.assertEqual(result.metrics["apex"], [0.1, 4, 2, 4])
        self.assertEqual(result.metrics["damage"]["status"], "part_damage_observed")
        self.assertEqual(result.metrics["damage"]["evidence"][0]["guid"], "frame")

    def test_rotated_sphere_offset_and_ground_only_run(self):
        result = self.score([1, 0, -0.5], rotation=True, health=False)
        self.assertAlmostEqual(result.score, 10)
        self.assertEqual(result.metrics["damage"]["status"], "unknown")
        result = self.score([0.5, 0.5, 0.5], missing_part=True)
        self.assertEqual(result.score, 0)
        self.assertEqual(result.metrics["damage"]["status"], "possible_damage")

    def test_shared_template_rule_uses_first_control_time_and_preserves_zero(self):
        baseline = self.score([0.5, 2, 1.5, -0.5])
        with patch("control.tasks.boulder_throw.get_collider_dump_path", return_value=self.dump):
            self.assertEqual(score_controlled_run(self.machine, self.csv, None), baseline)
            with self.assertRaises(RunFailed) as caught:
                score_controlled_run(self.machine, self.csv, baseline.metrics["landing"][0])
            self.assertEqual(caught.exception.metrics, baseline.metrics)
            self.score([0.5, 0.5, 0.5])
            self.assertEqual(score_controlled_run(self.machine, self.csv, 0.1).score, 0)

    def test_unfinished_flight_preserves_search_feedback(self):
        tpl = Template("feedback", {"design.i":Parameter((0,), 0, "index")},
                       lambda p, d: self.machine, lambda p, m, d: None,
                       lambda m, c, d: self.score([1, 3, 2]))
        result = run_batch(tpl, self.root / "search", budget=1)
        self.assertIsNone(result["best"])
        trial = result["trials"][0]
        self.assertEqual(trial["status"], "run_error")
        self.assertEqual(trial["metrics"]["outcome"], "landing_unobserved")
        self.assertEqual(len(trial["metrics"]["path_samples"]), 3)

    def test_missing_payload_rows_cannot_be_used_to_infer_impact(self):
        for heights, outcome in [([None, None], "missing_payload"), ([2, None, 0.5], "incomplete_track"),
                                 ([2, None, None], "payload_tracking_ended")]:
            with self.subTest(heights=heights), self.assertRaises(RunFailed) as caught:
                self.score(heights)
            self.assertEqual(caught.exception.metrics["outcome"], outcome)

    def test_possible_bounce_between_samples_does_not_score_later_contact(self):
        with self.assertRaises(RunFailed) as caught:
            self.score([2, 0.55, 0.8, 0.5])
        self.assertEqual(caught.exception.metrics["outcome"], "possible_missed_contact")
        self.assertNotIn("first_landing", [e["event"] for e in caught.exception.metrics["events"]])

    def test_run_receipt_sets_the_plane_and_rejects_trajectories_outside_it(self):
        with self.assertRaises(RunFailed):
            self.score([66, 65, 64.5])
        receipt = self.root / FLAT_LEVEL_RECEIPT_FILE
        level = {"schema": FLAT_LEVEL_SCHEMA, "ground_y": 64, "x": 0, "z": 0,
                 "width": 100, "depth": 100}
        receipt.write_text(json.dumps(level), encoding="utf-8")
        with patch("control.tasks.boulder_throw.get_collider_dump_path", return_value=self.dump):
            result = score_run(self.machine, self.csv)
            self.assertEqual(result.metrics["landing"][2], 64.5)
            receipt.write_text(json.dumps({**level, "depth": 8}), encoding="utf-8")
            with self.assertRaises(RunFailed) as caught:
                score_run(self.machine, self.csv)
        self.assertEqual(caught.exception.metrics["outcome"], "outside_flat_level")
