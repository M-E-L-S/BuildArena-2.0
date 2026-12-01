import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

import numpy as np

from control.tasks.trajectory_events import PoseEvents
from control.tasks.boulder_throw import _damage


class EventTests(unittest.TestCase):
    def run_poses(self, offsets, *, skip=None, second_holder=False):
        blocks = '<b><Block id="30" guid="cup"/><Block id="15" guid="a"/><Block id="1" guid="b"/>'
        if second_holder:
            blocks += '<Block id="30" guid="cup2"/>'
        detector = PoseEvents(fromstring(blocks + '</b>'))
        points = []
        for i, offset in enumerate(offsets):
            angle = i * 0.45
            axis = np.array([np.cos(angle), np.sin(angle), 0])
            origin = np.array([2*i, 3*i, 0])
            points.append((i, i/10, origin + (0.1 + offset) * axis))
            for guid, distance in (("cup", 0), ("a", 0), ("b", 1 + offset), ("cup2", 0)):
                if i == skip and guid in ("cup", "b"):
                    continue
                xyz = origin + distance * axis
                detector.observe(guid, dict(zip("xyz", xyz), sample_sequence=i, simulation_time=i/10,
                                            qw=np.cos(angle/2), qx=0, qy=0, qz=np.sin(angle/2)))
        with patch("control.tasks.trajectory_events._bounds", return_value=np.array([[-.5]*3,[.5]*3])):
            return detector.labels(points, "rock", .25, Path(__file__))

    def test_common_rotation_translation_and_brief_excursion(self):
        self.assertEqual(self.run_poses([0, 0, 0, 1, 0, 0])[0], [])

    def test_sustained_separation_backdates_to_first_crossing(self):
        events, _ = self.run_poses([0, 0, 1, 1, 1])
        self.assertEqual({e["event"] for e in events}, {"payload_clear_of_holder","possible_structure_detachment"})
        for event in events:
            self.assertEqual(event["sample_bracket"], [1, 2])
            self.assertEqual(event["confirmed_sequence"], 4)

    def test_gaps_and_ambiguous_holders(self):
        self.assertEqual(self.run_poses([0, 0, 1, 1, 1], skip=1)[0], [])
        events, coverage = self.run_poses([0, 0, 1, 1, 1], second_holder=True)
        self.assertEqual(coverage["initial_holder_candidates"], 2)
        self.assertNotIn("payload_clear_of_holder", [e["event"] for e in events])

    def test_depletion_requires_consecutive_positive_to_zero(self):
        def score(samples):
            rows = [dict(block_guid="part", sample_sequence=i, simulation_time=i/10,
                         health_valid="1", health_max=4, health=h) for i,h in samples]
            return _damage(rows, {"part":15,"rock":36}, "rock")[2]
        self.assertEqual(score([(0,0),(1,0)]), [])
        self.assertEqual(score([(0,4),(2,0)]), [])
        self.assertEqual(score([(0,4),(1,0),(2,0)])[0]["sample_bracket"], [0,1])
