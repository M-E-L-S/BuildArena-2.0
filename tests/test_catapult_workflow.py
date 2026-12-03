from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from buildarena.search import Evaluation, RunFailed
from buildarena.search import workflow
from buildarena.search.history_template import from_history
from control.tasks import catapult_workflow as catapult


def roles(request, folder):
    if request["role"] == "planner":
        return {"slots": [{"brief": "Check the game fixture", "checks": [], "parent": None}]}
    if request["role"] == "improver":
        if request["remaining_generations"]:
            return {"vary": ["design.offset"]}
        best = request["best_trial"]["id"]
        return {"vary": [], "report": {"finding": "Fixture result", "next_check": "Check trajectory",
                "evidence_quality": "insufficient", "evidence": [], "assessments": [
                    {"trial": best, "rule": rule, "observation": "insufficient", "effect": "unknown",
                     "finding": "No fixture telemetry for this rule", "evidence": []}
                    for rule in request["review_rules"]]}}
    history = [{"op": "start", "params": {"init_shift": [{"parameter": "offset"}, 0, 0]}},
               {"op": "attach_block_to", "params": {"base_block": 1, "face": "f2", "new_block": "Bomb Holder"}},
               {"op": "attach_block_to", "params": {"base_block": 2, "face": "f2", "new_block": "Boulder"}}]
    template = folder / "template.json"
    workflow.save(template, {"history": history, "timeline": {"schema": "buildarena.control_timeline.v2", "events": []},
                             "space": {"design.offset": {"values": [-1, -0.5, 0, 0.5, 1], "default": 0,
                                       "description": "Fixture offset", "ordered": True}}})
    return {"template": str(template)}


class CatapultWorkflowTests(unittest.TestCase):
    def test_protected_parent_rejects_no_op_and_verifies_actual_rotation(self):
        from scripts.workflow_mcp_build import starting_history

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "parent"
            parent.mkdir()
            template = Path(roles({"role": "builder"}, parent)["template"])
            original = workflow.read(template)
            original["history"].pop()
            original["history"][1]["params"]["new_block"] = "Log"
            workflow.save(template, original)
            source = from_history(template, None)
            machine = source.build({"offset": 0.5}, parent)
            control = source.control({}, machine, parent)
            receipt = parent / "best.json"
            identity = {"template": str(template), "key": source.key, "params": {"design.offset": 0.5}}
            workflow.save(receipt, {"identity": identity, "machine": workflow.artifact(machine),
                                    "controller": workflow.artifact(control), "score": 15})
            target = {"kind": "relative_rotation", "block_id": 2, "reference_id": 1}
            slot = {"brief": "Twist the arm", "checks": [], "parent": "r001-001", "change_target": target,
                    "parent_feedback": {"candidate": "r001-001", "best": str(receipt)}}
            task = {"verify_parent_variants": True, "max_repairs": 1,
                    "scorer": "control.tasks.catapult_workflow:evaluate"}
            folder = root / "r002-001"
            job = folder, task, slot, None
            request = Path(workflow.run_candidate(job)["pending"])
            payload = workflow.read(request)
            snapshot = payload["parent_snapshot"]
            self.assertEqual(snapshot["identity"]["params"], identity["params"])
            self.assertNotEqual(snapshot["identity"]["template"], str(template))
            restored = workflow.read(starting_history(payload, request.parent))
            self.assertEqual(restored[0]["params"]["init_shift"][0], 0.5)

            clone = root / "clone.json"
            workflow.save(clone, {**original, "notes": "Text and generated GUIDs differ"})
            workflow.save(request.with_name("reply.json"), {"request_id": payload["request_id"],
                          "answer": {"template": str(clone), "params": identity["params"]}})
            with patch.object(workflow, "inspect_and_score", side_effect=AssertionError("no-op was evaluated")):
                fixer = Path(workflow.run_candidate(job)["pending"])
            self.assertEqual(fixer.parent.name, "fixer")
            self.assertIn("same exported machine and controls", workflow.read(fixer)["previous_failure"]["reason"])
            comparison = workflow.read(folder / "revision-0/baseline/parent_diff.json")
            self.assertFalse(comparison["machine_changed"])
            self.assertFalse(comparison["controls_changed"])

            rotated = root / "rotated.json"
            history = restored + [{"op": "twist_block", "params": {"block_id": 2, "angle": 30}}]
            workflow.save(rotated, {**original, "history": history, "space": {}})
            workflow.save(fixer.with_name("reply.json"), {"request_id": workflow.read(fixer)["request_id"],
                          "answer": {"template": str(rotated)}})

            def scored(machine, controller, directory, task, checks):
                workflow.save(directory / "artifacts.json", {"machine": workflow.artifact(machine),
                              "controller": workflow.artifact(controller)})
                return Evaluation(16, {})

            with patch.object(workflow, "inspect_and_score", side_effect=scored) as score:
                result = workflow.run_candidate(job)
                self.assertIn("pending", result)
                score.assert_called_once()
            comparison = workflow.read(folder / "revision-1/baseline/parent_diff.json")
            self.assertTrue(comparison["target_result"]["matched"])
            self.assertAlmostEqual(comparison["target_result"]["relative_angle_change_deg"], 30, places=5)
            self.assertEqual(comparison["block_changes"], [{"build_id": 2, "change": "modified", "fields": ["rotation"]}])
            for original_artifact in snapshot["originals"].values():
                self.assertEqual(workflow.artifact(original_artifact["path"])["sha256"], original_artifact["sha256"])

    def test_legacy_run_stops_after_repair_budget_without_a_legal_machine(self):
        task = workflow.read(catapult.LEVEL.parents[1] / "tasks/catapult_workflow.json")
        task.update(rounds=1, population=1, require_legal_delivery=True)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            def pending():
                result = workflow.run(task, root)
                self.assertEqual(result["status"], "awaiting_reply")
                return Path(result["requests"][0])
            def reply(path, answer):
                workflow.save(path.with_name("reply.json"),
                              {"request_id": workflow.read(path)["request_id"], "answer": answer})
            reply(pending(), {"slots": [{"brief": "fixture", "checks": []}]})
            for _ in range(2):
                reply(pending(), {"rejection": "Malformed design"})
            slot = root / "round-001/r001-001"
            result = workflow.run(task, root)
            self.assertEqual(result["status"], "complete")
            row, = result["candidates"]
            self.assertEqual(row["status"], "build_rejected")
            self.assertNotIn("score", row)
            self.assertFalse((slot / "revision-2").exists())
            self.assertEqual(workflow.run(task, root), result)

    def test_parent_reuse_requires_a_measured_parent_and_builder_slot(self):
        from scripts.workflow_roles import design_reply

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "best.json"
            workflow.save(path, {"identity": {"template": "example.json", "params": {}}})
            for role, parent in (("builder", None), ("builder", {"status": "run_error"}),
                                 ("fixer", {"best": str(path)})):
                request = {"role": role, "slot": {"parent_feedback": parent}}
                self.assertIn("rejection", design_reply(request, folder, {"reuse_parent": True}))
            request = {"role": "builder", "slot": {"parent_feedback": {"best": str(path)}}}
            self.assertEqual(design_reply(request, folder, {"reuse_parent": True})["handoff"], str(path))

    def test_two_level_run_retests_and_resume(self):
        calls = []

        def simulate(machine, controller, folder, *, sandbox, options):
            self.assertEqual(controller.name, "passive.py")
            self.assertEqual(Path(options[1]), catapult.LEVEL)
            self.assertEqual(options[-2:], ["--post-completion-hold", "10"])
            calls.append(folder)
            directory = folder / "simulation"
            workflow.save(directory / catapult.FLAT_LEVEL_RECEIPT_FILE,
                          {"mode": "native", "source_sha256": workflow.artifact(catapult.LEVEL)["sha256"]})
            return directory

        def score(machine, csv, first):
            self.assertIsNone(first)
            if "revision-0" in csv.parts:
                raise RunFailed("baseline landing unobserved", metrics={"outcome": "landing_unobserved"})
            if "retests" in csv.parts and csv.parents[1].name == "2":
                raise RunFailed("landing unobserved", metrics={"outcome": "landing_unobserved"})
            return Evaluation(21, {})

        task = workflow.read(catapult.LEVEL.parents[1] / "tasks/catapult_workflow.json")
        task.update(rounds=1, population=1)
        with TemporaryDirectory() as tmp, patch.object(catapult, "simulate", simulate), patch.object(
            catapult, "score_controlled_run", score
        ):
            adapter = __name__ + ":roles"
            result = workflow.run(task, tmp, adapter)
            report = result["verification"]
            self.assertEqual(report["initial_pass"], ["r001-001"])
            self.assertEqual(report["both_single_retests_pass"], [])
            self.assertEqual(report["finalists"][0]["retests"], [21, None])
            self.assertEqual(result["best"]["repairs"], 1)
            self.assertTrue(any("phase-001" in folder.parts for folder in calls))
            count = len(calls)
            self.assertEqual(workflow.run(task, tmp, adapter), result)
            self.assertEqual(len(calls), count)
