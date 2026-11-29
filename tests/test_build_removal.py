"""Removing connectors preserves occupied faces and writes a replayable operation."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from buildarena.build import Connector, Machine


class BuildRemovalTests(unittest.TestCase):
    def test_remove_connector_records_success_and_keeps_existing_mount(self):
        for name in ("Brace", "Spring"):
            with self.subTest(name=name), patch("buildarena.build.Blocks"):
                machine = Machine(name="test", write_full_history=False)
                connector = Connector.__new__(Connector)
                attached_face = object()
                connector.local_id = "3"
                connector.name = name
                connector.start_point = SimpleNamespace(sticky=False, att_to=attached_face)
                connector.faces = {}
                machine.blocks["3"] = connector

                result = machine.remove_block(3)

                self.assertIn(f"removed <ID 3: {name}>", result)
                self.assertNotIn("3", machine.blocks)
                self.assertFalse(connector.start_point.sticky)
                self.assertIs(connector.start_point.att_to, attached_face)
                self.assertEqual(machine.operation_history, machine.operation_history_full)
                self.assertEqual(machine.operation_history[0]["op"], "remove_block")
                self.assertEqual(machine.operation_history[0]["params"], {"block_id": 3})
