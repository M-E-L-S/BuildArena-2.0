"""Regression coverage for empty and inactive Besiege control plans."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.catapult_trial import write_controller
from besiege_cli.machine import ControlChannel
from catapult_trial_controller import run


class CatapultControlTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REPO_ROOT)
        self.addCleanup(temp.cleanup)
        self.controller = Path(temp.name) / "controller.py"
        self.channels = [ControlChannel(
            channel_id="sample:ContractKey", block_guid="sample", block_id="9", block_name="Spring",
            channel="ContractKey", keys=(), local_index=1, keylist_index=0,
        )]

    def test_controllable_machine_requires_an_activation(self):
        release = {"time": 2, "block": 1, "channel": "ContractKey", "value": 0}
        for events in ([], [release]):
            with self.subTest(events=events), self.assertRaisesRegex(ValueError, "value=1"):
                write_controller(self.controller, {"events": events}, self.channels, 8)
            self.assertFalse(self.controller.exists())

    def test_activated_machine_gets_a_controller(self):
        event = {"time": 2, "block": 1, "channel": "ContractKey", "value": 1}
        write_controller(self.controller, {"events": [event]}, self.channels, 8)
        self.assertIn("run([(2.0, 'sample', 'ContractKey', 1.0)], 8.0)", self.controller.read_text())

    def test_machine_without_controls_can_run_passively(self):
        write_controller(self.controller, {"events": []}, [], 8)
        self.assertIn("run([], 8.0)", self.controller.read_text())

    def test_slider_only_and_keyed_controller_send_chosen_speed_once(self):
        targets = {"17": {"guid": "wheel", "type": "Wheel"}}
        for keyed in (False, True):
            events = [{"time": 1, "block": 1, "channel": "ContractKey", "value": 1}] if keyed else []
            write_controller(self.controller, {"speeds": {"17": 1.5}, "events": events},
                             self.channels if keyed else [], 8, targets)
            client = Mock(run_id="test", sliders=[SimpleNamespace(block_guid="wheel", name="speed", clip=float)])
            client.block_table_path.is_file.return_value = True
            client.wait_until_running.return_value = SimpleNamespace(simulation_time=0.02)
            client.next_sample.side_effect = [SimpleNamespace(simulation_time=t) for t in (1, 8)]
            client.send_sliders.return_value = 1
            ready = self.controller.with_name("ready.json")
            with patch.dict("os.environ", {"BUILDARENA_CONTROLLER_READY": str(ready)}), patch(
                "controller_sdk.ControllerClient.from_environment", return_value=client
            ):
                import runpy
                runpy.run_path(str(self.controller), run_name="__main__")
            client.send_sliders.assert_called_once_with([("wheel", "speed", 1.5)])
            self.assertEqual(client.send_channels.call_count, int(keyed))
            receipt = json.loads(ready.with_name("speed_commands.json").read_text())
            self.assertEqual(receipt["sample_time_at_send"], 1 if keyed else 0.02)
            client.close.assert_called_once()

    def test_controller_reports_ready_before_waiting_for_simulation(self):
        ready = self.controller.with_name("controller_ready.json")
        client = Mock(run_id="trial")

        def wait_for_simulation(*, timeout):
            self.assertEqual(json.loads(ready.read_text()), {
                "schema": "buildarena.controller_ready.v1", "run_id": "trial",
            })
            return SimpleNamespace(simulation_time=0.04)

        client.wait_until_running.side_effect = wait_for_simulation
        client.block_table_path.is_file.side_effect = [False, True]
        client.next_sample.side_effect = [SimpleNamespace(simulation_time=1.0), SimpleNamespace(simulation_time=8.0)]
        with patch.dict("os.environ", {"BUILDARENA_CONTROLLER_READY": str(ready)}), patch(
            "catapult_trial_controller.ControllerClient.from_environment", return_value=client
        ):
            run([(1.0, "sample", "ContractKey", 1.0)], 8.0)

        client.send_channels.assert_called_once_with(channels=[("sample", "ContractKey", 1.0)])
        client.load_block_table.assert_called_once()
        client.close.assert_called_once()
