"""Pre-activation ground contact should be visible even for an invalid trial."""

import csv
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import quaternion

from scripts.catapult_trial import base_motion, boulder_motion_in_support_frame, score_trial, support_rotation


class CatapultScoringTests(unittest.TestCase):
    def test_support_rotation_excludes_common_base_movement_and_late_rotation(self):
        def rotation(degrees):
            angle = math.radians(degrees) / 2
            return quaternion.from_float_array([math.cos(angle), 0, 0, math.sin(angle)])

        base = {0.04: rotation(0), 0.8: rotation(10), 1.1: rotation(50), 2.0: rotation(70)}
        support = {**base, 1.1: rotation(75), 2.0: rotation(145)}
        observed = support_rotation(base, support, activation=1.0, near_ground=1.2)

        self.assertEqual(observed["before_planned_activation_deg"], 0)
        self.assertEqual(observed["after_planned_activation_before_near_ground_deg"], 25)
        self.assertEqual(observed["vertical_plane_before_large_drift_deg"], 25)

    def test_vertical_holder_rotation_excludes_yaw_and_rotation_at_or_after_drift(self):
        yaw = quaternion.from_rotation_vector([0, math.radians(160), 0])
        tilt = quaternion.from_rotation_vector([0, 0, math.radians(30)])
        base = {0: quaternion.one, 1: quaternion.one, 2: quaternion.one}
        support = {0: quaternion.one, 1: yaw, 2: tilt}

        observed = support_rotation(base, support, activation=None, near_ground=None, large_drift=2)

        self.assertEqual(observed["before_near_ground_deg"], 160)
        self.assertEqual(observed["vertical_plane_before_large_drift_deg"], 0)
        self.assertEqual(support_rotation(base, support, activation=None, near_ground=None)[
            "vertical_plane_before_large_drift_deg"
        ], 30)

    def test_landing_requires_vertical_holder_rotation_when_enabled(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bsg = root / "test.bsg"
            bsg.write_text('<Machine><Blocks><Block id="0" guid="root"/>'
                           '<Block id="30" guid="holder"/><Block id="36" guid="boulder"/>'
                           '</Blocks></Machine>', encoding="utf-8")
            support = {"guid": "holder", "build_id": "2", "block_name": "Bomb Holder",
                       "fixed_frame_guids": {"wood": "7"}}
            telemetry = root / "telemetry.csv"
            half = math.pi / 8
            for axis, valid in (("y", False), ("z", True)):
                with self.subTest(axis=axis), telemetry.open("w", newline="", encoding="utf-8") as stream:
                    writer = csv.writer(stream)
                    writer.writerow("simulation_time block_guid x y z qx qy qz qw".split())
                    for t, point in ((0, (0, 2, 0)), (1, (0, 2, 0)), (2, (1, 3, 0)), (8, (4, 0.5, 0))):
                        holder_rotation = [0, 0, 0, 1] if not t else [
                            0, math.sin(half) if axis == "y" else 0, math.sin(half) if axis == "z" else 0, math.cos(half),
                        ]
                        writer.writerow([t, "root", 0, 0, 0, 0, 0, 0, 1])
                        writer.writerow([t, "wood", 1 if t < 2 else 1.5, 0, 0, 0, 0, 0, 1])
                        writer.writerow([t, "holder", 0, 2, 0, *holder_rotation])
                        writer.writerow([t, "boulder", *point, 0, 0, 0, 1])
                    stream.flush()
                    with patch("scripts.catapult_trial.boulder_collider", return_value=(np.zeros(3), 0.4)):
                        trial = score_trial(bsg, telemetry, 8, support=support, require_holder_tilt=True)
                    self.assertEqual(trial["valid"], valid)
                    shift = trial["observations"]["fixed_frame_motion"]
                    self.assertEqual((shift["max_root_relative_shift"], shift["build_id_at_peak"]), (0.5, "7"))

    def test_base_motion_measures_tilt_without_counting_yaw(self):
        q0 = quaternion.from_float_array([1, 0, 0, 0])
        yaw = quaternion.from_rotation_vector([0, math.pi / 2, 0])
        tip = quaternion.from_rotation_vector([0, 0, math.pi / 3])
        roots = {0: (0, 0), 1: (3, 4), 2: (9, 0)}
        rotations = {0: q0, 1: yaw, 2: tip}
        self.assertEqual(base_motion(roots, rotations, until=1), {
            "horizontal_displacement_max": 5, "tilt_from_initial_max_deg": 0,
        })
        self.assertEqual(base_motion(roots, rotations, until=2)["tilt_from_initial_max_deg"], 60)

    def test_boulder_motion_subtracts_support_translation_and_rotation(self):
        q0 = quaternion.from_float_array([1, 0, 0, 0])
        turn = quaternion.from_rotation_vector([0, 0, math.pi / 2])
        poses = {0: (np.zeros(3), q0), 1: (np.array([2, 0, 0]), turn), 2: (np.array([2, 0, 0]), turn)}
        points = [(0, 1, 0, 0), (1, 2, 1, 0), (2, 2, 2, 0)]
        self.assertEqual(boulder_motion_in_support_frame(points, poses, activation=1.5, until=2), {
            "max_drift_from_initial": 1, "max_drift_before_planned_activation": 0,
        })

    def test_failed_trial_reports_ground_contact_and_separates_it_from_score(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bsg = root / "test.bsg"
            bsg.write_text('<Machine><Blocks><Block id="0" guid="root"/>'
                           '<Block id="36" guid="boulder"/></Blocks></Machine>', encoding="utf-8")
            telemetry = root / "telemetry.csv"
            with telemetry.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow("simulation_time block_guid x y z qx qy qz qw".split())
                writer.writerow([0.04, "root", 0, 0, 0, 0, 0, 0, 1])
                writer.writerow([0.04, "boulder", 0, 2, 0, 0, 0, 0, 1])
                writer.writerow([0.64, "boulder", 0.3, 0.5, 0.4, 0, 0, 0, 1])
                writer.writerow([8, "boulder", 0.3, 0.5, 0.4, 0, 0, 0, 1])
            with patch("scripts.catapult_trial.boulder_collider", return_value=(np.zeros(3), 0.4)):
                score = score_trial(bsg, telemetry, 8, first_activation=1.0)

        self.assertFalse(score["valid"])
        self.assertEqual(score["reason"], "no_rising_flight")
        self.assertEqual(score["distance"], 0)
        self.assertEqual(score["observations"], {
            "first_planned_activation": 1.0,
            "first_near_ground": {"time": 0.64, "horizontal_displacement": 0.5, "before_planned_activation": True},
            "starting_block_motion": {"horizontal_displacement_max": None, "tilt_from_initial_max_deg": None},
        })
