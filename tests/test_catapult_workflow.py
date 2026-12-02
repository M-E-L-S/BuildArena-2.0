from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from buildarena.search import Evaluation, RunFailed
from buildarena.search import workflow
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
