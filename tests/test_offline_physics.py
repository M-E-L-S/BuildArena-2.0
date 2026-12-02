import json
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import numpy as np

from buildarena.offline_checks import Cuts
from buildarena.offline_model import Joint, Model
from buildarena.offline_physics import assess


def primitive(kind="box", center=(0, 0, 0), size=(1, 1, 1), layer=12, trigger=False):
    return dict(type=kind, center=list(center), size=list(size), radius=.12, layer=layer,
                is_trigger=trigger, enabled=True, local_position=[0, 0, 0],
                local_scale=[1, 1, 1], local_rotation=[1, 0, 0, 0])


class PhysicsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        registry = self.path / "blocks.toml"
        registry.write_text("\n".join(f"[runtime_defs.{i}]\nweight={w}" for i, w in
                                      [(0, 1), (2, 1), (35, 1), (36, 1)]))
        self.prefabs = {
            0: dict(name="StartingBlock", colliders=[primitive()]),
            2: dict(name="Wheel", colliders=[primitive(center=(1, 0, .3), size=(.3, .2, .2)),
                                              primitive("sphere", layer=22, trigger=True)]),
            35: dict(name="Ballast", colliders=[primitive(size=(.2, .2, .2))]),
            36: dict(name="Boulder", colliders=[primitive("sphere")]),
        }
        for mock in (patch("buildarena.offline_model.get_block_registry_path", return_value=registry),
                     patch("buildarena.offline_model.load_dump", return_value=self.prefabs)):
            mock.start()
            self.addCleanup(mock.stop)
        self.machine = ET.fromstring("<Machine><Blocks/></Machine>")
        self.add(0)

    def add(self, kind, position=(0, 0, 0), **data):
        blocks = self.machine.find("Blocks")
        b = ET.SubElement(blocks, "Block", id=str(kind), guid=f"guid-{len(blocks)}")
        tr = ET.SubElement(b, "Transform")
        ET.SubElement(tr, "Position", **dict(zip("xyz", map(str, position))))
        info = ET.SubElement(b, "Data")
        for key, value in data.items():
            ET.SubElement(info, "Single", key=key).text = str(value)
        return b

    def run_check(self, kind, **options):
        path = self.path / "case.bsg"
        ET.ElementTree(self.machine).write(path)
        result = assess(path, kind, **options)
        json.dumps(result, allow_nan=False)
        return result

    def timeline(self, channel="ForwardKey", **target):
        p = self.path / "control.json"
        event = dict(time=0., value=1., channel=channel, **(target or {"block": 1}))
        p.write_text(json.dumps(dict(schema="buildarena.control_timeline.v2", events=[event])))
        return p

    def test_support_and_actual_plane(self):
        stable = self.run_check("stability")["stability"]
        self.assertEqual(stable["status"], "stable")
        self.assertAlmostEqual(stable["margin"], .5)
        self.assertEqual(self.run_check("stability", ground_y=-2)["stability"]["status"], "unsupported")
        self.assertEqual(self.run_check("stability", ground_y=0)["stability"]["status"], "penetrating_ground")

    def test_tipping_and_resting_load(self):
        self.add(2, (0, 0, .5))
        self.prefabs[2]["colliders"][0]["center"][0] = 1.5
        r = self.run_check("stability")["stability"]
        self.assertEqual(r["status"], "tipping")
        self.assertAlmostEqual(r["margin"], -.25)
        row, = self.run_check("structure", ground_y=-.5, gravity=10)["connections"]
        self.assertEqual(row["blocks"], [1, 0])
        self.assertEqual(row["resting_load"]["status"], "no_supported_equilibrium")
        self.assertAlmostEqual(row["peak_force"], 10.)
        self.assertAlmostEqual(row["peak_torque"], 10 * math.hypot(1.5, .3))

    def test_disconnected_and_fully_enclosed_solids(self):
        self.add(35, mass=3)
        r = self.run_check("stability")
        self.assertEqual(r["stability"]["status"], "disconnected_components")
        self.assertEqual(r["stability"]["mass"], 4)
        self.assertEqual(r["component_stability"][1]["status"], "unsupported")
        self.assertEqual(self.run_check("collision")["initial_intersections"][0]["blocks"], [0, 1])

    def test_load_with_ground_support_and_cut_consequence(self):
        self.prefabs[2]["colliders"][0]["center"] = [0, 0, .1]
        self.add(2, (0, 0, .5))
        result = self.run_check("structure", ground_y=-.5, gravity=60000)
        row, = result["connections"]
        self.assertEqual(row["status"], "over_limit")
        self.assertEqual(row["resting_load"]["status"], "over_limit")
        self.assertAlmostEqual(row["resting_load"]["force"], 60000)
        a, b = row["detached_slice"]
        self.assertEqual(result["detached_slice_order"][a:b], [1])

    def test_wood_joint_limits_follow_trigger_when_block_is_reversed(self):
        wood = self.add(2, (0, .5, 0))
        pos = wood.find("Transform/Position")
        rot = ET.SubElement(wood.find("Transform"), "Rotation", x="0", y="0", z="0", w="1")
        primary = dict(primitive("sphere", layer=22, trigger=True), behaviour_types=["TriggerSetJoint"])
        secondary = dict(primitive("sphere", center=(0, 2, 0), layer=22, trigger=True),
                         gameobject_name="TriggerForJoint2")
        solids = primitive(center=(0, 1, 0), size=(.2, 1.8, .2))
        for prefab, first, second in (("DoubleWoodenBlock", 5500, 35000), ("SingleWoodenBlock", 6500, 35000),
                                      ("WoodenPole", 5500, 35000), ("Log", 11000, 70000)):
            self.prefabs[2] = dict(name=prefab, colliders=[secondary, solids, primary])
            for site, limit, y, x, w in (("primary", first, ".5", "0", "1"),
                                         ("secondary", second, "2.5", "1", "0")):
                with self.subTest(prefab=prefab, site=site):
                    pos.set("y", y)
                    rot.set("x", x)
                    rot.set("w", w)
                    row, = self.run_check("structure", ground_y=-.5, gravity=15000)["connections"]
                    self.assertEqual(row["joint_site"], site)
                    self.assertEqual(row["break_limits"], (limit, limit))
                    self.assertAlmostEqual(row["peak_utilization"], 15000 / limit)
                    self.assertAlmostEqual(row["resting_load"]["utilization"], 15000 / limit)
                    self.assertEqual(row["status"], "over_limit" if site == "primary" else "below_limit")

    def test_authored_mount_with_and_without_identifiable_site(self):
        self.prefabs[2] = dict(name="DoubleWoodenBlock", colliders=[
            primitive(), dict(primitive("sphere", center=(0, 2, 0), layer=22, trigger=True),
                              behaviour_types=["TriggerSetJoint2"])])
        self.add(2, (0, 2, 0))
        for anchor, expected in (([0, 4, 0], "secondary"), ([0, 3, 0], None)):
            model = Model(self.machine, [("guid-1", "guid-0", np.array(anchor))])
            with patch("buildarena.offline_physics.read_model", return_value=model):
                row, = self.run_check("structure")["connections"]
            self.assertEqual(row["joint_site"], expected)
            self.assertEqual(row["break_limits"], (35000, 35000) if expected else None)
            if expected is None:
                self.assertEqual(row["status"], "unknown_threshold")

    def test_coincident_reciprocal_triggers_do_not_guess_a_threshold(self):
        trigger = dict(primitive("sphere", layer=22, trigger=True), gameobject_name="TriggerForJoint2")
        self.prefabs[2] = dict(name="Log", colliders=[primitive(), trigger])
        self.prefabs[0]["colliders"].append(dict(trigger, gameobject_name="TriggerForJoint"))
        self.add(2)
        row, = self.run_check("structure")["connections"]
        self.assertEqual(row["joint_site"], "ambiguous")
        self.assertIsNone(row["break_limits"])
        self.assertEqual(row["status"], "unknown_threshold")

    def test_redundant_ground_contacts(self):
        self.prefabs[2]["colliders"][0] = primitive(center=(0, 0, .25), size=(.5, 1, .5))
        self.add(2, (0, 0, .5))
        row, = self.run_check("structure", ground_y=-.5)["connections"]
        self.assertEqual(row["resting_load"]["status"], "ground_reaction_distribution_unknown")

    def test_loaded_drive_and_obstructions(self):
        self.add(2, (0, 0, .5))
        options = dict(timeline=self.timeline(), duration_s=.02, ground_y=-2)
        r = self.run_check("structure", **options)
        path = [s["motors"]["1"] for s in r["drive_path"]]
        np.testing.assert_allclose([p["speed_deg_s"] for p in path], [0., 96., 176.64])
        self.assertGreater(path[1]["motor_torque"], 10.)
        self.assertGreater(path[1]["moving_center_xyz"][1], 0)
        self.assertGreater(r["connections"][0]["peak_force"], 32.8)
        # An obstacle in the middle of the arc, clear at both 0 and 180 degrees.
        self.add(35, (0, 1, .8))
        hit = self.run_check("collision", **{**options, "duration_s": .5})["first_obstruction"]
        self.assertEqual(hit["self_pairs"], [[1, 2]])
        self.assertLess(hit["interval_s"][1] - hit["interval_s"][0], .011)
        ground = self.run_check("collision", timeline=self.timeline("BackwardKey"), duration_s=.5,
                                ground_y=-.5)["first_obstruction"]
        self.assertEqual(ground["ground_blocks"], [1])

    def test_boulders_do_not_mask_later_mechanical_obstructions(self):
        self.add(2, (0, 0, .5))
        self.add(36)  # Initially inside the starting block.
        self.add(36, (0, 1, .8))  # In the wheel's swept path.
        options = dict(timeline=self.timeline(), duration_s=.5, ground_y=-2)
        for kind in ("collision", "structure"):
            report = self.run_check(kind, **options)
            self.assertEqual(report["initial_intersections"], [])
            self.assertIsNone(report["first_obstruction"])
            self.assertAlmostEqual(report["evaluated_until_s"], .5)
        self.add(35, (0, 1, .8))
        hit = self.run_check("collision", **options)["first_obstruction"]
        self.assertEqual(hit["self_pairs"], [[1, 4]])

    def test_finite_motor_torque_against_gravity(self):
        self.add(2, (0, 0, .5), **{"bmt-acceleration": .1, "bmt-speed": 2})
        r = self.run_check("collision", timeline=self.timeline(), duration_s=.01, ground_y=-3)
        frame = r["drive_path"][-1]["motors"]["1"]
        self.assertAlmostEqual(frame["motor_torque"], 1.)
        self.assertLess(frame["speed_deg_s"], 0.)

    def test_unknown_control_and_guid(self):
        self.add(2, (0, 0, .5))
        with self.assertRaisesRegex(ValueError, "Unknown timeline block"):
            self.run_check("structure", timeline=self.timeline(block_guid="absent"))
        r = self.run_check("structure", timeline=self.timeline("UnknownKey"))
        self.assertEqual(r["evaluated_until_s"], 0)
        self.assertEqual(r["unsupported_command"]["channel"], "UnknownKey")

    def test_sphere_contact(self):
        self.prefabs[0]["colliders"] = [primitive("sphere")]
        result = self.run_check("stability")["stability"]
        self.assertEqual(result["status"], "point_support")
        self.assertAlmostEqual(result["ground_y"], -.12)

    def test_multigraph_bridges(self):
        pairs = [(0, 1), (1, 2), (2, 0), (2, 3), (3, 4), (3, 4)]
        model = SimpleNamespace(bodies=range(5), root=0, joints=[
            Joint(i, j, np.zeros(3), "test") for i, j in pairs
        ])
        cuts = Cuts(model)
        self.assertEqual(set(cuts.interval), {3})
        a, b = cuts.interval[3]
        self.assertEqual(set(cuts.order[a:b]), {3, 4})
