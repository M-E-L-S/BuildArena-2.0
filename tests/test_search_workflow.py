from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from buildarena.search import BuildRejected, Evaluation, Parameter, RunFailed, Template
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


def disconnected_mcp(request, folder):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    error = McpError(ErrorData(code=-32000, message="Connection closed"))
    raise ExceptionGroup("MCP startup failed", [error])


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = {"goal": "wheel", "rounds": 1, "population": 1, "allowed_blocks": [2],
                     "scorer": __name__ + ":evaluate", "cma": {"generations": 1, "population_size": 2}}
        self.spec = __name__ + ":TEMPLATE"

    def stop(self, trial=1):
        return {"vary": [], "report": {"finding": "Fixture result", "next_check": "Compare wheel spacing",
                "evidence_quality": "consistent", "evidence": [f"trial-{trial}:score"], "assessments": []}}

    def advance(self):
        return workflow.run(self.task, self.root)

    def test_worker_preserves_mcp_exception_without_breaking_pool(self):
        job = (self.root / "r001-001", self.task, {"brief": "Fixture", "checks": []},
               __name__ + ":disconnected_mcp")
        with ProcessPoolExecutor(max_workers=1) as pool:
            failed = pool.submit(workflow.run_candidate_in_worker, job)
            with self.assertRaisesRegex(RuntimeError, r"\[r001-001\] Candidate worker failed"):
                failed.result()
            self.assertIn("McpError: Connection closed", str(failed.exception()))
            self.assertEqual(pool.submit(abs, -1).result(), 1)

    def test_frame_rotation_survives_resume_and_skips_interleaved_variants(self):
        from scripts.catapult_frames import FRAME_BRIEFS, FRAME_CYCLE
        self.task.update(rounds=3, population=3, exploration_frames="scripts.catapult_frames:FRAME_BRIEFS")
        def finish(job):
            folder, _, slot, _ = job
            return {"candidate": folder.name, "slot": slot}
        targets = []
        with patch.object(workflow, "run_candidate", side_effect=finish):
            for number in range(1, 4):
                pending = self.advance()
                request = workflow.read(pending["requests"][0])
                slots = [{"brief": "test", "checks": [], "frame_target": "ignored"} for _ in range(3)]
                if number > 1:
                    slots[1]["parent"] = "r001-001"
                self.reply(pending, "planner", {"slots": slots})
                result = self.advance()
                saved = workflow.read(self.root / f"round-{number:03d}/plan.json")["slots"]
                actual = [s["frame_target"] for s in saved if s.get("parent") is None]
                self.assertEqual(actual, [s["frame_target"] for s in request["exploration_assignments"]])
                for slot in saved:
                    if slot.get("parent"):
                        self.assertNotIn("frame_target", slot)
                        self.assertEqual(slot["brief"], "test")
                    else:
                        self.assertIn(FRAME_BRIEFS[slot["frame_target"]], slot["brief"])
                targets.extend(actual)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(self.advance(), result)
        self.assertEqual(targets, list(FRAME_CYCLE) + list(FRAME_CYCLE[:2]))

    def test_cached_unknown_parent_requests_correction_and_resumes(self):
        parents = {"r001-001": {"candidate": "r001-001", "status": "build_rejected"}}
        payload = {"task": {"population": 2}, "variants": 1}
        def get_plan():
            return workflow.round_plan(self.root, payload, parents, None)
        def supply(path, answer):
            request = workflow.read(path)
            workflow.save(path.with_name("reply.json"), {"request_id": request["request_id"], "answer": answer})
        plan = {"slots": [{"brief": "Explore", "checks": []},
                          {"brief": "Repair", "checks": [], "parent": "explore-A"}]}
        with self.assertRaises(workflow.AwaitingReply) as initial:
            get_plan()
        original = Path(str(initial.exception))
        supply(original, plan)
        with self.assertRaises(workflow.AwaitingReply) as correction:
            get_plan()
        path = Path(str(correction.exception))
        self.assertEqual(workflow.read(path)["allowed_parent_ids"], list(parents))
        corrected = {"slots": [plan["slots"][0], {**plan["slots"][1], "parent": "r001-001"}]}
        supply(path, corrected)
        self.assertEqual(get_plan(), corrected)
        self.assertEqual(workflow.read(original.with_name("reply.json"))["answer"], plan)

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

    def test_observation_failure_still_reaches_scorer(self):
        machine = build({"width": 1}, self.root)
        controller = control({"pulse": .5}, machine, self.root)
        self.task["observe"] = ["first_obstruction"]
        with patch("buildarena.offline_physics.assess", side_effect=ValueError("geometry unavailable")):
            result = workflow.inspect_and_score(machine, controller, self.root, self.task, [])
            self.assertEqual(result.score, -.25)
            report = workflow.read(self.root / "static.json")
            self.assertEqual(report["issues"], [])
            self.assertEqual(report["reports"]["collision"],
                             {"status": "inconclusive", "error": "geometry unavailable", "error_type": "ValueError"})
            with self.assertRaisesRegex(BuildRejected, "Cannot assess collision"):
                workflow.inspect(machine, controller, self.root, self.task, ["first_obstruction"])

    def test_disabled_initial_intersections_are_removed_from_checks_and_report(self):
        self.task.update(disabled_static_rules=["initial_intersections"], observe=["first_obstruction"])
        self.reply(self.advance(), "planner", {"slots": [
            {"brief": "Wheel", "checks": ["initial_intersections", "first_obstruction"]}]})
        pending = self.advance()
        request = workflow.read(pending["requests"][0])
        self.assertEqual(request["slot"]["checks"], ["first_obstruction"])

        machine = build({"width": 1}, self.root)
        controller = control({"pulse": .5}, machine, self.root)
        report = {"initial_intersections": [{"blocks": [0, 1], "depth": .005}], "first_obstruction": None}
        with patch("buildarena.offline_physics.assess", return_value=report):
            workflow.inspect(machine, controller, self.root, self.task, ["initial_intersections"])
        self.assertEqual(workflow.read(self.root / "static.json"),
                         {"issues": [], "reports": {"collision": {"first_obstruction": None}}})

    def test_planner_requests_track_then_frame_before_dispatch(self):
        stage = self.root / "source"
        sim = stage / "baseline" / "simulation"
        sim.mkdir(parents=True)
        (sim / "machine_prepared.bsg").write_text('<Machine><Blocks><Block id="2" guid="w"/></Blocks></Machine>')
        (sim / "telemetry.csv").write_text("sample_sequence,simulation_time,block_guid,x,y,z\n"
                                          "0,0,w,0,0,0\n1,0.25,w,1,0,0\n2,0.5,w,2,0,0\n")
        best = stage / "best.json"
        workflow.save(best, {"simulation": str(sim)})
        payload = {"feedback": [{"candidate": "parent", "best": str(best), "static": str(stage / "static.json")}]}
        turn = self.root / "round-002"

        def pending():
            with self.assertRaises(workflow.AwaitingReply) as raised:
                workflow.plan_round(turn, payload, None)
            return {"requests": [str(raised.exception)]}

        self.reply(pending(), "planner", {"reason": "Check the middle of the trajectory",
                   "inspect": [{"candidate": "parent", "tool": "tracks",
                   "tracks": {"w": ["position"]}, "start_s": .2, "end_s": .4}]})
        with patch("buildarena.telemetry_tracks.canonical_block_name", return_value="Wheel"):
            second = pending()
        req = self.reply(second, "planner", {"inspect": [{"candidate": "parent", "tool": "frame", "sample_sequence": 1}]})
        self.assertEqual(req["reviews"][0]["result"]["series"][0]["samples"], [[1, .25, [1, 0, 0]]])
        with patch("buildarena.search.planner_review.trajectory_png", return_value=b"PNG") as render:
            third = pending()
            plan = {"slots": [{"brief": "Inspect wheel mounting", "checks": []}]}
            req = self.reply(third, "planner", plan)
            self.assertEqual(Path(req["reviews"][1]["result"]["image"]).read_bytes(), b"PNG")
            self.assertEqual(workflow.plan_round(turn, payload, None), plan)
            render.assert_called_once()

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
        self.reply(self.advance(), "improver", [{"control.pulse": 0.5}])
        request = self.reply(self.advance(), "improver", {"vary": ["control.pulse"]})
        self.assertEqual(request["correction"]["previous_reply"], [{"control.pulse": 0.5}])
        self.assertEqual(request["baseline"]["score"], -.25)
        with patch(__name__ + ".evaluate", wraps=evaluate) as score:
            pending = self.advance()
            req = self.reply(pending, "improver", self.stop())
            self.assertEqual(len(req["batch_trials"]), 2)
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
            self.reply({"requests": [path]}, "improver", self.stop())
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

    def test_improver_switches_axes_and_checks_motion_before_final_report(self):
        self.task["cma"]["generations"] = 3
        self.task["observe"] = ["first_obstruction"]
        self.reply(self.advance(), "planner", {"slots": [{"checks": [], "brief": "Observe wheel contact"}]})
        self.reply(self.advance(), "builder", {"template": self.spec, "params": {"design.width": 1}})

        def simulation(machine, controller, folder):
            sim = folder / "simulation"
            sim.mkdir()
            (sim / "machine_prepared.bsg").write_text('<Machine><Blocks><Block id="2" guid="w"/></Blocks></Machine>')
            (sim / "telemetry.csv").write_text("sample_sequence,simulation_time,block_guid,x,y,z\n0,0,w,0,0,0\n")
            return TEMPLATE.evaluate(machine, controller, folder)

        with patch("buildarena.offline_physics.assess", return_value={"first_obstruction": {"self_pairs": [[0, 1]]}}), \
                patch(__name__ + ".evaluate", side_effect=simulation) as scorer:
            self.reply(self.advance(), "improver", {"vary": ["control.pulse"]})
            request = self.reply(self.advance(), "improver", {"vary": ["design.width"]})
            self.assertEqual(request["remaining_generations"], 2)
            self.assertEqual(len(request["batch_trials"]), 2)
            request = self.reply(self.advance(), "improver", {"vary": ["design.width"]})
            self.assertEqual(request["batch"]["phase"], 2)
            pending = self.advance()
            count = scorer.call_count
            request = self.reply(pending, "improver", {"inspect": [
                {"candidate": "r001-001", "trial": 2, "tool": "tracks", "tracks": {"w": ["position"]}},
                {"candidate": "r001-001", "trial": "best", "tool": "frame", "sample_sequence": 0}]})
            self.assertEqual(request["remaining_generations"], 0)
            self.assertEqual(request["batch"]["generation"], 2)
            with patch("buildarena.telemetry_tracks.canonical_block_name", return_value="Wheel"), \
                    patch("buildarena.search.planner_review.trajectory_png", return_value=b"frame"):
                pending = self.advance()
            request = workflow.read(pending["requests"][0])
            self.assertEqual(len(request["reviews"][0]["result"]["series"]), 1)
            best = request["best_trial"]["id"]
            ref = request["reviews"][1]["evidence_id"]
            answer = self.stop(best)
            answer["report"]["assessments"] = [{"trial": best, "rule": "first_obstruction",
                "observation": "observed", "effect": "intended", "finding": "Expected wheel contact at frame 0",
                "evidence": [ref]}]
            self.reply(pending, "improver", answer)
            final = self.advance()["best"]
            self.assertEqual(final["improver_report"], answer["report"])
            self.assertTrue(Path(ref).is_file())
            ledger = workflow.read(final["search"])
            self.assertEqual(len(ledger["trials"]), 7)
            self.assertEqual([b["phase"] for b in ledger["batches"]], [1, 2, 2])
            self.assertEqual(scorer.call_count, count)
            self.assertEqual(self.advance()["best"], final)

    def test_score_or_other_trial_cannot_overrule_static_prediction(self):
        from buildarena.search.improver import check_report
        trials = [{"id": n, "score": 1, "params": {"width": 1}, "metrics": {"tilt": 0},
                   "simulation": "/sim"} for n in (1, 2)]
        report = self.stop()["report"]
        claim = {"trial": 1, "rule": "tipping", "observation": "not_observed", "effect": "unknown",
                 "finding": "Did not tip within the recorded interval"}
        for ref in ("trial-1:score", "trial-1:params", "trial-2:tilt"):
            report["assessments"] = [{**claim, "evidence": [ref]}]
            with self.assertRaisesRegex(ValueError, "same-trial"):
                check_report(report, trials, {}, {"tipping"}, 1)

    def test_invalid_corrected_report_preserves_measured_result_on_resume(self):
        self.reply(self.advance(), "planner", {"slots": [{"checks": [], "brief": "Wheel"}]})
        self.reply(self.advance(), "builder", {"template": self.spec, "params": {"design.width": 1}})
        reply = self.stop()
        reply["report"]["evidence"] = ["trial-1:unknown"]
        mixed = {**reply, "inspect": [{"candidate": "r001-001", "tool": "trials"}]}
        request = self.reply(self.advance(), "improver", mixed)
        self.assertIn("trial-1:params", request["evidence_ids"])
        request = self.reply(self.advance(), "improver", reply)
        self.assertIn("separately from vary and report", request["correction"]["error"])
        with patch(__name__ + ".evaluate", side_effect=AssertionError("replayed baseline")):
            result = self.advance()
            self.assertEqual(self.advance(), result)
        self.assertEqual(result["best"]["score"], -.25)
        self.assertEqual(result["best"]["improver_report"]["evidence_quality"], "insufficient")

    def test_unscored_baseline_goes_to_improver_without_rerun(self):
        self.reply(self.advance(), "planner", {"slots": [{"checks": [], "brief": "Wheel"}]})
        self.reply(self.advance(), "builder", {"template": self.spec, "params": {"design.width": 1}})
        with patch(__name__ + ".evaluate", side_effect=RunFailed("tracking ended")) as score:
            pending = self.advance()
            self.assertEqual(self.advance(), pending)
            req = self.reply(pending, "improver", {"vary": [], "report": {
                "finding": "Tracking ended before measurement", "next_check": "Inspect recorder",
                "evidence_quality": "insufficient", "evidence": [], "assessments": []}})
            self.assertEqual(req["remaining_generations"], 0)
            result = self.advance()
            self.assertIsNone(result["best"])
            self.assertEqual(result["candidates"][0]["improver_report"]["evidence_quality"], "insufficient")
            score.assert_called_once()

    def test_payload_tracking_failures_bypass_fixer_with_repair_budget(self):
        task = {**self.task, "max_repairs": 1, "repair_unscored_baseline": True}
        for outcome in ("missing_payload", "payload_tracking_ended"):
            with self.subTest(outcome=outcome):
                root = self.root / outcome
                self.reply(workflow.run(task, root), "planner", {"slots": [{"checks": [], "brief": "Wheel"}]})
                self.reply(workflow.run(task, root), "builder", {"template": self.spec, "params": {"design.width": 1}})
                error = RunFailed("Payload data unavailable", metrics={"outcome": outcome})
                with patch(__name__ + ".evaluate", side_effect=error) as score:
                    pending = workflow.run(task, root)
                    self.assertEqual(workflow.run(task, root), pending)
                    req = self.reply(pending, "improver", {"vary": [], "report": {
                        "finding": "Missing trajectory evidence", "next_check": "Inspect recorder",
                        "evidence_quality": "insufficient", "evidence": [], "assessments": []}})
                    self.assertEqual(req["remaining_generations"], 0)
                    self.assertEqual(req["baseline"]["metrics"]["outcome"], outcome)
                    candidate, = workflow.run(task, root)["candidates"]
                    self.assertEqual(candidate["repairs"], 0)
                    self.assertNotIn("score", candidate)
                    score.assert_called_once()
