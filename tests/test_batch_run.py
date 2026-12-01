"""Regression coverage for routing, merging, and independent result projection."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "control"))
sys.path.insert(0, str(REPO_ROOT))

from besiege_cli.batch_machine import assemble_batch
from besiege_cli.batch_live import LiveMember
from besiege_cli.batch_queue import BatchRequest, coordinate_run
from besiege_cli.batch_run import PHYSICS_STEP_SECONDS, _batch_timeline, _publish_results, _split_telemetry, execute_batch
from besiege_cli.flat_level import load_flat_level
from besiege_cli.machine import prepare_machine_bsg
from controller_sdk.action_codec import encode_action
from controller_sdk.protocol import ARMED_FLAG_FILE, ENV_CHANNEL_CATALOG


SOURCE = """<Machine name="Sample" bsgVersion="1">
  <Global><Position x="0" y="1" z="0"/><Rotation x="0" y="0" z="0" w="1"/></Global>
  <Data/><Blocks>
    <Block id="0" guid="830aed67-8cb8-4156-8d30-f19729f1cbf3">
      <Transform><Position x="0" y="0" z="0"/><Rotation x="0" y="0" z="0" w="1"/>
      <Scale x="1" y="1" z="1"/></Transform><Data/>
    </Block>
  </Blocks>
</Machine>"""
ORIGINAL = "830aed67-8cb8-4156-8d30-f19729f1cbf3"


class BatchRunTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REPO_ROOT)
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.bsg = self.path / "sample.bsg"
        self.bsg.write_text(SOURCE, encoding="utf-8")

    def test_spatial_remapping_and_separate_telemetry(self):
        combined = self.path / "combined.bsg"
        placements = assemble_batch([self.bsg, self.bsg], combined, spacing=10)
        blocks = ET.parse(combined).findall("./Blocks/Block")
        self.assertEqual(len({b.attrib["guid"] for b in blocks}), 2)
        self.assertEqual(placements[1].block_index_map, {0: 1})
        self.assertEqual(self.bsg.read_text(encoding="utf-8"), SOURCE)
        members = []
        trajectory = self.path / "combined.csv"
        with trajectory.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["simulation_time", "block_guid", "x", "y", "z", "machine_integrity", "alive_block_count"])
            for index, placement in enumerate(placements):
                output = self.path / str(index)
                output.mkdir()
                args = argparse.Namespace(run_dir=str(output), no_recorder=False)
                members.append(BatchRequest(str(index), args, 0, self.path))
                x, y, z = placement.offset
                writer.writerow([1, placement.guid_map[ORIGINAL], x + index, y, z, 0.5, 2])
                writer.writerow([2, placement.guid_map[ORIGINAL], x + index, y, z, 0.5, 2])
        _split_telemetry(trajectory, members, placements, {"0": 1.5})
        for index, member in enumerate(members):
            with (Path(member.args.run_dir) / "telemetry.csv").open(newline="", encoding="utf-8") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), index + 1)
            self.assertEqual(rows[0]["block_guid"], ORIGINAL)
            self.assertEqual(float(rows[0]["x"]), index)
            self.assertEqual(rows[0]["machine_integrity"], "")

    def test_transient_windows_action_lock_is_retried(self):
        member = LiveMember.from_plan({
            "request_id": "candidate", "controller": str(self.path / "controller.py"),
            "run_dir": str(self.path / "run"), "bsg": str(self.bsg),
            "offset": [0, 0, 0], "guid_map": {}, "block_index_map": {},
            "tracked_guids": [], "timeout": 10, "cwd": str(self.path), "env": {},
        })
        member.protocol_dir.mkdir(parents=True)
        (member.protocol_dir / ARMED_FLAG_FILE).write_text("armed\n", encoding="ascii")
        with patch("besiege_cli.batch_live.read_shared_bytes", side_effect=PermissionError("busy")):
            self.assertEqual(member.accept_action(), (False, False))
        self.assertEqual(member.forwarded, 0)

    def test_short_timeline_releases_on_later_physics_step(self):
        placements = assemble_batch([self.bsg, self.bsg], self.path / "combined.bsg", spacing=10)
        event = {"block_guid": ORIGINAL, "channel": "ForwardKey", "time": 0.031, "value": 1.0}
        prepared = [(self.bsg, [event]), (self.bsg, [{**event, "time": 1.0, "value": 0.0}])]
        combined = _batch_timeline(self.path, prepared, placements, pre_hold=0.3, post_hold=0.1)
        events = json.loads(combined.read_text(encoding="utf-8"))["events"]
        first = [item for item in events if item["block_guid"] == placements[0].guid_map[ORIGINAL]]
        self.assertEqual([item["value"] for item in first], [1.0, 0.0])
        self.assertAlmostEqual(first[1]["time"] - first[0]["time"], PHYSICS_STEP_SECONDS)
        self.assertAlmostEqual(events[-1]["time"], 1.4)

    def test_flat_level_preserves_source_and_projects_ground_into_each_member(self):
        level = load_flat_level(REPO_ROOT / "control" / "flat_level" / "superflat.blv")
        combined = self.path / "combined.bsg"
        placements = assemble_batch([self.bsg, self.bsg], combined, spacing=10)
        shared = self.path / "shared"
        shared.mkdir()
        prepared = prepare_machine_bsg(combined, shared / "prepared.bsg", run_id="flat",
                                       ground_y_offset=level.ground_y)
        pos = ET.parse(prepared).find("./Global/Position")
        self.assertEqual(float(pos.get("y")), 1 + level.ground_y)
        self.assertEqual(self.bsg.read_text(encoding="utf-8"), SOURCE)
        (shared / "flat_level.json").write_text(json.dumps({"ground_y": level.ground_y,
                                                           "x": level.x, "z": level.z}), encoding="utf-8")
        members = []
        for index in range(2):
            run = self.path / f"member-{index}"
            run.mkdir()
            members.append(BatchRequest(str(index), argparse.Namespace(
                run_dir=str(run), batch_kind=".json", no_recorder=True), 0, self.path))
        _publish_results(members, [(self.bsg, [])] * 2, placements, shared, {}, "")
        moved = json.loads((self.path / "member-1" / "flat_level.json").read_text(encoding="utf-8"))
        self.assertEqual(moved["x"], level.x - placements[1].offset[0])
        self.assertEqual(moved["ground_y"], level.ground_y)

    def test_native_flat_level_requires_a_blank_environment(self):
        maps = REPO_ROOT / "control" / "flat_level"
        level = load_flat_level(maps / "BuildArenaSuperflat.blv", native=True)
        self.assertEqual(level.ground_y, 0.0)
        with self.assertRaisesRegex(ValueError, "blank environment"):
            load_flat_level(maps / "superflat.blv", native=True)

    def test_queued_fallback_does_not_inherit_another_groups_explicit_variable(self):
        args = argparse.Namespace(batch_env={"EMPTY_SETTING": ""}, batch_fingerprints={})
        request = BatchRequest("member", args, 0, self.path)
        worker = {"PULSE_SETTING": "0.8", "EMPTY_SETTING": "worker", "COMMON_SETTING": "shared"}
        with patch.dict(os.environ, worker), patch("besiege_cli.run.cmd_run", return_value=0) as run:
            self.assertEqual(execute_batch([request], self.path, worker_env_names=("PULSE_SETTING",)), {"member": 0})
            environment = run.call_args.kwargs["controller_env"]
            self.assertNotIn("PULSE_SETTING", environment)
            self.assertEqual(environment["EMPTY_SETTING"], "")
            self.assertEqual(environment["COMMON_SETTING"], "shared")
            self.assertEqual(os.environ["PULSE_SETTING"], "0.8")

    def test_live_member_receives_its_value_or_leaves_the_parameter_unset(self):
        frame = SimpleNamespace(simulation_time=0., machine=SimpleNamespace(alive_block_count=None),
                                records=np.empty(0, dtype=[("target_index", "i4"), ("valid", "i4")]))
        table = {"schema": "test", "targets": [], "channels": []}
        worker = {"PULSE_SETTING": "0.8", "UNSET_SETTING": "worker", ENV_CHANNEL_CATALOG: "catalog"}
        scenarios = ({"PULSE_SETTING": "1.0", "UNSET_SETTING": None}, {})
        with patch.dict(os.environ, worker), patch("besiege_cli.batch_live.subprocess.Popen") as spawn:
            for i, values in enumerate(scenarios):
                member = LiveMember.from_plan({
                    "request_id": str(i), "controller": "controller.py", "run_dir": str(self.path / str(i)),
                    "bsg": str(self.bsg), "offset": (0, 0, 0), "guid_map": {}, "block_index_map": {},
                    "timeout": 1, "env": values,
                })
                member.attach(table, {"blocks": []}, frame, set(), {"PULSE_SETTING", "UNSET_SETTING"})
                environment = spawn.call_args.kwargs["env"]
                self.assertEqual(environment.get("PULSE_SETTING"), values.get("PULSE_SETTING"))
                self.assertNotIn("UNSET_SETTING", environment)
                self.assertEqual(environment[ENV_CHANNEL_CATALOG], "catalog")

    def test_live_relay_retries_a_temporarily_locked_action(self):
        member = LiveMember("test", self.path / "controller.py", self.path, self.bsg, (0, 0, 0),
                            {}, {}, frozenset(), 5, None, {}, channel_indices={1: 8})
        member.protocol_dir.mkdir(parents=True)
        (member.protocol_dir / ARMED_FLAG_FILE).touch()
        action = encode_action([(1, 1.0)], sequence=1)
        with patch("besiege_cli.batch_live.read_shared_bytes", side_effect=[PermissionError(), action]) as read:
            self.assertEqual(member.accept_action(), (False, False))
            self.assertEqual(member.forwarded, 0)
            self.assertEqual(member.accept_action(), (True, False))
            self.assertEqual(read.call_args_list[0], read.call_args_list[1])
        self.assertEqual(member.forwarded, 1)
        self.assertEqual(member.snapshot, [(8, 1.0)])

    def test_full_queue_returns_each_members_exit_code(self):
        def execute(members, batch_dir):
            self.assertEqual(len(members), 2)
            return {member.request_id: member.args.code for member in members}

        def submit(code):
            return coordinate_run(
                argparse.Namespace(run_dir=str(self.path / f"run-{code}"), code=code), execute,
                queue_dir=self.path / "queue", batch_size=2, max_wait=3,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(submit, [0, 7])), [0, 7])
        receipts = [
            json.loads((self.path / f"run-{code}" / "batch_result.json").read_text(encoding="utf-8"))
            for code in (0, 7)
        ]
        self.assertEqual(receipts[0]["batch_id"], receipts[1]["batch_id"])
        self.assertNotEqual(receipts[0]["request_id"], receipts[1]["request_id"])
