"""Regression tests for feedback from rejected Besiege build programs."""

import importlib.util
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def face(*, sticky=True, role="surface", normal=(1, 0, 0)):
    return SimpleNamespace(sticky=sticky, role=role, normal=SimpleNamespace(vec_abs=SimpleNamespace(virtual=normal)))


@unittest.skipUnless(importlib.util.find_spec("openai"), "DashScope extra is required")
class CatapultProgramTests(unittest.TestCase):
    def test_edit_step_label_does_not_allocate_or_shadow_a_block(self):
        from scripts.catapult_program import resolve_operation

        aliases = {"root": "1", "part": "4"}
        for label in ("step_label", "root"):
            operation, alias = resolve_operation(
                {"op": "twist_block", "id": label, "params": {"block_id": "part", "angle": 30}}, aliases, 20,
            )
            self.assertEqual(operation, {"op": "twist_block", "params": {"block_id": "4", "angle": 30}})
            self.assertIsNone(alias)
        with self.assertRaisesRegex(ValueError, "unknown block name"):
            resolve_operation({"op": "remove_block", "params": {"block_id": "step_label"}}, aliases, 21)
        with self.assertRaisesRegex(ValueError, "already defined"):
            resolve_operation({"op": "attach_block_to", "id": "part", "params": {}}, aliases, 21)

    def test_operation_reports_the_builder_error_before_the_logged_call(self):
        from scripts.catapult_program import attachment, execute_operation

        machine = SimpleNamespace(blocks={"1": None}, operation_history=[], operation_history_full=[])
        op = attachment(1, "f0", "Single Wooden Block")

        def refuse(**params):
            machine.operation_history_full.extend([
                {"op": "failed", "params": {"message": "Face f0 is already occupied."}},
                {"op": "attach_block_to", "params": params},
            ])

        machine.operations = {"attach_block_to": refuse}
        with self.assertRaisesRegex(ValueError, r"Operation 2: Face f0 is already occupied"):
            execute_operation(machine, op, 2, {"Single Wooden Block": {"id": "15"}}, framework=True)

    def test_retry_replays_only_the_requested_successful_prefix(self):
        from scripts.catapult_program import attachment, parse_program

        first = attachment(1, "f0", "Single Wooden Block")
        second = attachment(1, "f1", "Single Wooden Block")
        replacement = attachment(2, "f5", "Double Wooden Block")
        program = {"operations": [replacement], "keep_prefix": 1, "summary": "",
                   "payload_mount": {"base_block": 3, "face": "f2"}}
        parsed = parse_program(json.dumps(program), repair=False, prefix=[first, second])
        self.assertEqual(parsed["operations"], [first, replacement])
        self.assertEqual(parsed["payload_mount"], program["payload_mount"])
        with self.assertRaisesRegex(ValueError, "keep_prefix must be an integer from 0 to 2"):
            parse_program(json.dumps({**program, "keep_prefix": 3}), repair=False, prefix=[first, second])

    def test_omitting_summary_or_retry_prefix_does_not_reject_complete_program(self):
        from scripts.catapult_program import attachment, parse_program

        root_attachment = attachment(1, "f0", "Single Wooden Block")
        program = {"operations": [root_attachment], "payload_mount": {"base_block": 2, "face": "f2"}}
        for prefix in (None, [root_attachment]):
            with self.subTest(prefix=prefix):
                self.assertEqual(parse_program(json.dumps(program), repair=False, prefix=prefix), {
                    **program, "summary": "",
                })
        with self.assertRaisesRegex(ValueError, "Required program fields: operations, payload_mount"):
            parse_program('{"operations": []}', repair=False, prefix=None)

    def test_named_attachment_tries_allowed_faces_in_order(self):
        from scripts.catapult_program import attachment, place_attachment, resolve_operation

        item = {**attachment("beam", ["f0", "f1"], "Single Wooden Block"), "id": "arm"}
        resolved, alias = resolve_operation(item, {"root": "1", "beam": "4"}, 2)
        self.assertEqual(alias, "arm")
        self.assertEqual(resolved["params"]["base_block"], "4")
        with self.assertRaisesRegex(ValueError, "unknown block name 'beam'"):
            resolve_operation(item, {"root": "1"}, 2)

        beam = SimpleNamespace(faces={"f0": face(), "f1": face()})
        machine = SimpleNamespace(blocks={"4": beam}, operation_history=[], operation_history_full=[])
        tried = []

        def attach(**params):
            tried.append(params["face"])
            if params["face"] == "f0":
                machine.operation_history_full.append({"op": "failed", "params": {"message": "Collision"}})
            else:
                machine.operation_history.append(params)

        machine.operations = {"attach_block_to": attach}
        selected = place_attachment(machine, resolved, 2, {"Single Wooden Block": {"id": "15"}}, framework=True)
        self.assertEqual(tried, ["f0", "f1"])
        self.assertEqual(selected["params"]["face"], "f1")
        self.assertEqual(machine.operation_history, [selected["params"]])

    def test_payload_retries_after_boulder_collision_without_retaining_the_holder(self):
        from scripts.catapult_program import attachment, install_payload

        start = {"op": "start"}
        base = SimpleNamespace(faces={"f0": face(), "f1": face()})
        machine = SimpleNamespace(uid=2, blocks={"1": base}, operation_history=[start])

        def rebuild(history):
            machine.operation_history = history.copy()

        def execute(machine, operation, index, catalog):
            if operation["params"]["new_block"] == "Boulder" and machine.operation_history[-1]["params"]["face"] == "f0":
                raise ValueError("Collision")
            machine.operation_history.append(operation)

        machine.rebuild_from_history = rebuild
        with patch("scripts.catapult_program.execute_operation", side_effect=execute), patch(
            "scripts.catapult_program.validate_payload",
        ):
            holder, boulder = install_payload(machine, attachment(1, ["f0", "f1"], "Bomb Holder"), 1, {})

        self.assertEqual(holder, attachment(1, "f1", "Bomb Holder"))
        self.assertEqual(boulder, attachment(2, "f2", "Boulder"))
        self.assertEqual(machine.operation_history, [start, holder, boulder])

    def test_face_choices_use_dynamic_availability_and_world_direction(self):
        from scripts.catapult_program import attachment, attachment_options, parse_program

        base = SimpleNamespace(faces={"occupied": face(sticky=False), "joint": face(role="joint"),
                                      "side": face(), "top": face(normal=(0, 1, 0))})
        machine = SimpleNamespace(blocks={"1": base})
        options = attachment_options(machine, attachment(1, ["unknown", "occupied"], "Wheel"), 2, fallback=True)
        self.assertEqual([option["params"]["face"] for option in options], ["side", "top"])
        directed = attachment_options(machine, attachment(1, "side", "Wheel", direction="+y"), 2, fallback=True)
        self.assertEqual(directed, [attachment(1, "top", "Wheel")])
        raw = '{"operations": [], "payload_mount": {"base_block": "root", "direction": "+y"}}'
        self.assertEqual(parse_program(raw, repair=False, prefix=None)["payload_mount"], {
            "base_block": "root", "direction": "+y",
        })

    def test_connector_can_find_endpoints_without_supplied_face_labels(self):
        from scripts.catapult_program import place_connection

        first = SimpleNamespace(faces={"f0": face(sticky=False)})
        second = SimpleNamespace(faces={"f1": face(), "f2": face()})
        machine = SimpleNamespace(blocks={"1": first, "2": second}, operation_history=[], operation_history_full=[])

        def connect(**params):
            if params["face_b"] == "f1":
                machine.operation_history_full.append({"op": "failed", "params": {"message": "Too close"}})
            else:
                machine.operation_history.append(params)

        machine.operations = {"connect_blocks": connect}
        item = {"op": "connect_blocks", "params": {"block_a": 1, "block_b": 2, "connector": "Brace"}}
        selected = place_connection(machine, item, 3, {"Brace": {"id": "7", "type": "connector"}}, framework=True)
        self.assertEqual(selected["params"], {**item["params"], "face_a": "f0", "face_b": "f2"})
        self.assertEqual(machine.operation_history, [selected["params"]])
