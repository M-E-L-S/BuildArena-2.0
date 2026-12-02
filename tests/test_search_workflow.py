from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from buildarena.search import BuildRejected, Evaluation, Parameter, Template
from buildarena.search import workflow


def build(params, folder):
    machine = folder / "machine.bsg"
    kind = 2 if params["width"] else 35
    machine.write_text(f'<Machine><Blocks><Block id="{kind}"/></Blocks></Machine>')
    return machine


def control(params, machine, folder):
    path = folder / "control.txt"
    path.write_text(str(params["pulse"]))
    return path


def evaluate(machine, controller, folder):
    return Evaluation(-abs(float(controller.read_text()) - .75), {"measured": True})


TEMPLATE = Template("workflow-test/v1", {
    "design.width": Parameter.grid(0, 2, 1, 0, "Width"),
    "control.pulse": Parameter.grid(0, 1, .25, .5, "Pulse duration"),
}, build, control, evaluate)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = {"goal": "wheel", "rounds": 1, "population": 1, "allowed_blocks": [2],
                     "scorer": __name__ + ":evaluate", "cma": {"generations": 1, "population_size": 2}}
        self.spec = __name__ + ":TEMPLATE"

    def advance(self):
        return workflow.run(self.task, self.root)

    def test_only_planner_selected_findings_require_repair(self):
        machine = build({"width": 1}, self.root)
        controller = control({"pulse": .5}, machine, self.root)
        self.task["observe"] = ["first_obstruction"]
        report = {"first_obstruction": {"self_pairs": [[1, 2]]}}
        with patch("buildarena.offline_physics.assess", return_value=report):
            workflow.inspect(machine, controller, self.root, self.task, [])
            saved = workflow.read(self.root / "static.json")
            self.assertEqual(saved, {"issues": [], "reports": {"collision": report}})
            with self.assertRaisesRegex(BuildRejected, "first_obstruction"):
                workflow.inspect(machine, controller, self.root, self.task, ["first_obstruction"])

    def reply(self, result, role, answer):
        path = Path(result["requests"][0])
        request = workflow.read(path)
        self.assertEqual(request["role"], role)
        workflow.save(path.with_name("reply.json"), {"request_id": request["request_id"], "answer": answer})
        return request

    def test_repair_and_import_baseline_then_resume(self):
        self.reply(self.advance(), "planner", {"slots": [{"checks": [], "brief": "Wheel"}]})
        self.reply(self.advance(), "builder", {"template": self.spec})
        request = self.reply(self.advance(), "fixer", {"template": self.spec, "params": {"design.width": 1}})
        self.assertIn("allowed_blocks", request["previous_failure"]["reason"])
        request = self.reply(self.advance(), "improver", {"vary": ["control.pulse"]})
        self.assertEqual(request["baseline"]["score"], -.25)
        with patch(__name__ + ".evaluate", wraps=evaluate) as score:
            completed = self.advance()
            self.assertEqual(completed, self.advance())
            self.assertEqual(score.call_count, 2)
        best = completed["best"]
        self.assertEqual(best["repairs"], 1)
        trials = workflow.read(best["search"])["trials"]
        self.assertEqual(trials[0]["source"], "handoff")
        self.assertEqual(len(trials), 3)
        self.assertTrue(Path(workflow.read(best["best"])["machine"]["path"]).is_file())

    def test_two_pending_builders_and_parent_feedback(self):
        self.task.update(rounds=2, population=2)
        self.reply(self.advance(), "planner", {"slots": [{"checks": [], "brief": "A"}] * 2})
        builders = self.advance()["requests"]
        self.assertEqual(len(builders), 2)
        for path in builders:
            self.reply({"requests": [path]}, "builder", {"template": self.spec, "params": {"design.width": 1}})
        for path in self.advance()["requests"]:
            self.reply({"requests": [path]}, "improver", {"vary": []})
        plan = self.advance()
        request = self.reply(plan, "planner", {"slots": [
            {"checks": [], "brief": "A"}, {"checks": [], "brief": "B", "parent": "r001-001"}]})
        self.assertEqual((request["explore"], request["variants"]), (1, 1))
        parent = request["feedback"][0]
        children = self.advance()["requests"]
        packet = workflow.read(parent["best"])
        self.reply({"requests": children[1:]}, "builder", {"template": self.spec,
                   "handoff": parent["best"], "params": packet["identity"]["params"]})
        with patch(__name__ + ".evaluate", side_effect=AssertionError("replayed imported baseline")):
            pending = self.advance()
        self.assertEqual(workflow.read(pending["requests"][1])["role"], "improver")
        Path(packet["machine"]["path"]).write_text("<changed/>")
        with self.assertRaisesRegex(ValueError, "hash differs"):
            self.advance()
