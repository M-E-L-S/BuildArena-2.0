"""Regression coverage for repaired control indices and selected artifacts."""

import asyncio
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("openai"), "DashScope extra is required")
class CatapultRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_mcp_builds_use_independent_machine_sessions(self):
        from scripts import search_catapults as search
        from scripts import design_once

        workers = search.DEFAULT_MCP_BUILD_WORKERS
        barrier = asyncio.Barrier(workers)

        async def offline_design(session, *args, **kwargs):
            await asyncio.wait_for(barrier.wait(), timeout=45)
            await design_once.checked_call(session, "attach_block_to", {
                "base_block": "1", "face": "f0", "new_block": "Log"})
            return "stop"

        previews = {}
        async def build(client, directory, mode, examples, known, options, *, frame_target):
            directory.mkdir()
            previews[directory.name] = options.live_preview
            await design_once.run_design(None, directory, {})
            self.assertTrue(design_once.exported_bsg(directory).is_file())
            return {"id": directory.name, "mode": mode, "status": "prepared", "topology": "same",
                    "record_path": str(directory / "candidate.json")}

        with TemporaryDirectory() as tmp, patch.object(design_once, "design", offline_design), patch.object(
            search, "generate_candidate", build
        ):
            ids = [f"slot_{i}" for i in range(workers)]
            jobs = [(key, "new_topology", [], "open") for key in ids]
            records = await search.build_round(None, Path(tmp), jobs, set(), SimpleNamespace(live_preview=True), workers)
            self.assertEqual([r["status"] for r in records], ["prepared"] + ["rejected"] * (workers - 1))
            self.assertEqual(previews, {key: key == ids[0] for key in ids})

    async def test_reflection_checks_measured_field_and_reuses_valid_result(self):
        from scripts import search_catapults as search

        with TemporaryDirectory() as tmp:
            scores = []
            for key in ("ok", "bad"):
                path = Path(tmp) / key
                path.mkdir()
                scores.append(({"id": key}, {"status": "scored", "run_dir": str(path), "valid": False,
                                             "observations": {"height": 1.5}}))
            item = {"metric": "observations.height", "finding": "f", "hypothesis": "h", "next_check": "c"}
            reply = SimpleNamespace(content=json.dumps({"ok": item, "bad": {**item, "metric": "missing"}}),
                                    finish_reason="stop")
            with patch.object(search, "request_text", return_value=reply) as api:
                await search.reflect_trials(object(), scores, "test", stage="initial")
                self.assertEqual(scores[0][1].pop("reflection")["metric_value"], 1.5)
                await search.reflect_trials(object(), scores[:1], "test", stage="initial")
                self.assertEqual(api.await_count, 1)
            self.assertEqual(scores[0][1]["reflection"]["stage"], "initial")
            self.assertEqual(scores[1][1]["reflection_status"], "unavailable")
            self.assertNotIn("reflection", scores[1][1])

    def test_failed_candidates_with_equal_rise_rank_by_vertical_holder_rotation(self):
        from scripts.search_catapults import trial_rank

        stationary = {"valid": False, "rise": 0.0}
        rotating = {**stationary, "observations": {
            "support_rotation": {"vertical_plane_before_large_drift_deg": 20},
        }}

        self.assertLess(trial_rank(rotating), trial_rank(stationary))
        self.assertLess(trial_rank({**stationary, "rise": 0.1}), trial_rank(rotating))

    def test_control_reuse_remaps_the_same_build_id(self):
        from scripts.search_catapults import reuse_control_plan

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            event = {"time": 1.2, "block": 4, "channel": "ContractKey", "value": 1}
            (root / "controls.json").write_text(json.dumps({"events": [event]}), encoding="utf-8")
            source = {"controller": str(root / "controller.py"), "control_blocks": {"4": "6"}}
            self.assertEqual(reuse_control_plan(source, {"3": "6", "4": "9"}), {"events": [{**event, "block": 3}]})

    async def test_only_failed_candidate_is_repaired_and_retest_uses_chosen_bsg(self):
        from scripts import search_catapults as search

        def score(valid, distance):
            return {"status": "scored", "valid": valid, "distance": distance, "rise": float(valid)}

        attempts = []

        async def build(client, directory, mode, examples, known, options, *, source=None, frame_target="open"):
            candidate_id = directory.name if source is None else source["id"]
            if source is not None:
                attempts.append(candidate_id)
            return {
                "id": candidate_id, "mode": mode, "frame_target": frame_target,
                "status": "prepared", "topology": candidate_id + mode,
                "record_path": str(directory / "candidate.json"), "bsg": str(directory / "machine.bsg"),
                "history": str(directory / "machine.json"), "controller": str(directory / "controller.py"),
                "generation": {"block_count": 4}, "boulder_support": None, "control_blocks": {},
                "first_planned_activation": None, "control_strategy": "generated",
            }

        def evaluate(candidates, directory, options):
            if directory.name == "round_01":
                return [score(False, 0), score(True, 28)]
            if candidates[0]["id"] == "r01_01":
                self.assertEqual(Path(candidates[0]["bsg"]).parent.name, "repair")
                return [score(True, 20)]
            return [score(True, 21 if directory.name.endswith("_1") else 19)]

        options = SimpleNamespace(strategy="diverse", rounds=1, population=2, spacing=100., duration=8., catalog=Path("catalog"))
        with TemporaryDirectory() as tmp, patch.object(search, "generate_candidate", side_effect=build), patch.object(
            search, "evaluate", side_effect=evaluate,
        ):
            summary = await search.run_search(None, Path(tmp), options)
            records = json.loads((Path(tmp) / "candidates.json").read_text(encoding="utf-8"))

        self.assertEqual(attempts, ["r01_01"])
        self.assertEqual(summary["build_mode"], "interactive_mcp")
        self.assertEqual(summary["distance_target"], {"distance": 20.0,
                         "initial_candidate_ids": ["r01_01", "r01_02"],
                         "both_verifications_candidate_ids": ["r01_01"]})
        self.assertEqual([r["frame_target"] for r in records], ["elevated", "multi_base"])
        self.assertEqual(records[0]["preferred_revision"], "repair")
        self.assertFalse(records[0]["initial"]["valid"])
        winner = summary["selected"][0]
        self.assertEqual(winner["bsg"], records[0]["repair"]["bsg"])
        self.assertEqual(winner["before_repair"]["bsg"], records[0]["bsg"])

    def test_frame_coverage_uses_built_frame(self):
        from scripts.catapult_trial import measure_frame
        from scripts.search_catapults import frame_coverage, structure_key

        def block(kind, height):
            return SimpleNamespace(id=kind, geo=SimpleNamespace(position=SimpleNamespace(virtual=(0, height, 0))))

        blocks = {"left": block("0", 0), "right": block("15", 0), "upper": block("1", 3),
                  "payload": block("36", 7)}
        neighbors = {"left": {"upper"}, "right": {"upper"}, "upper": {"left", "right", "payload"}, "payload": {"upper"}}
        shape = measure_frame(blocks, neighbors)
        self.assertEqual(shape, {"height": 3, "low_components": 2})
        split = {"mode": "independent", "frame_target": "elevated_multi_base", "topology": "graph",
                 "boulder_support": {"frame_shape": shape}, "initial": {"valid": True}}
        blocks["upper"] = block("1", 0.5)
        flat = {**split, "boulder_support": {"frame_shape": measure_frame(blocks, neighbors)}}
        self.assertNotEqual(structure_key(split), structure_key(flat))
        self.assertEqual(frame_coverage([split, flat])["elevated_multi_base"],
                         {"assigned": 2, "measured": 2, "matched": 1, "matched_and_valid": 1})
        for joint_height, expected in ((2, 0), (4, 1), (None, 0)):
            measured = {**split, "boulder_support": {"frame_shape": {**shape, "joint_origin_above_base": joint_height}}}
            self.assertEqual(frame_coverage([measured])["elevated_multi_base"]["matched"], expected)

    async def test_program_build_and_repair_use_local_executor(self):
        from scripts import search_catapults as search

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "history.json"
            history.write_text("[]", encoding="utf-8")
            source = {"id": "r01_01", "history": str(history)}
            options = SimpleNamespace(build_mode="program", live_preview=False)
            # An invalid response exercises the actual dispatcher and local validation without a game or API.
            reply = SimpleNamespace(content="{}", model="offline", finish_reason="stop")
            with patch("scripts.catapult_program.request_text", return_value=reply) as request, \
                 patch.object(search, "build_brief", return_value="offline test"):
                for mode, parent, attempts in [("independent", None, 2), ("repair", source, 1)]:
                    record = await search.generate_candidate(None, root / mode, mode, [], set(), options, source=parent)
                    self.assertEqual(record["status"], "rejected")
                    self.assertEqual(record["generation"]["build_mode"], "program")
                    self.assertEqual(record["generation"]["api_requests"], attempts)
                    self.assertEqual(len(record["generation"]["model_request_seconds"]), attempts)
                    self.assertEqual(len(list((root / mode).glob("program_attempt_*.json"))), attempts)
                self.assertEqual(request.await_count, 3)

    def test_replay_reuses_inputs_and_preserves_previous_rounds(self):
        from scripts import search_catapults as search

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = {"strategy": "diverse", "rounds": 2, "population": 3, "spacing": 100., "duration": 8.}
            (root / "search_config.json").write_text(json.dumps(config))
            scores = {"status": "scored", "valid": False, "rise": 0}
            existing = {"id": "r01_01", "status": "prepared", "initial": scores, "generation": {"block_count": 3},
                        "topology": "a"}
            pending = {**existing, "id": "r02_01", "initial": {"status": "simulation_error"},
                       "controller": str(root / "controller.py"), "bsg": str(root / "saved.bsg"),
                       "record_path": str(root / "candidate.json")}
            for key in ("bsg", "controller"):
                Path(pending[key]).touch()
            others = [{**existing, "id": "r02_02"}, {"id": "r02_03", "status": "rejected"}]
            path = root / "candidates.json"
            path.write_text(json.dumps([existing, pending, *others]))
            with patch.object(search, "evaluate", return_value=[scores]) as evaluate:
                summary = search.replay_final_round(root)
                self.assertEqual(search.replay_final_round(root), summary)
            self.assertEqual(evaluate.call_count, 1)
            self.assertEqual([c["id"] for c in evaluate.call_args.args[0]], ["r02_01"])
            before, updated, *unchanged = json.loads(path.read_text())
            self.assertEqual(before, existing)
            self.assertEqual(unchanged, others)
            self.assertEqual(updated["prior_trials"], [{"status": "simulation_error"}])
            self.assertEqual(summary["scored"], 3)
            self.assertNotIn("exploration_frame_coverage", summary)

    async def test_network_resume_skips_scored_round_and_restores_interrupted_build(self):
        from scripts import search_catapults as search

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            options = SimpleNamespace(resume=root, strategy="independent", rounds=2, population=1, spacing=100.,
                                      duration=8., model="kimi-k3.1-pro", catalog=Path("catalog"), live_preview=True)
            (root / "search_config.json").write_text(json.dumps({"strategy": "independent"}))
            completed = [{"id": "r01_01", "mode": "independent", "status": "prepared", "topology": "first",
                          "initial": {"status": "scored", "valid": True}}]
            (root / "candidates.json").write_text(json.dumps(completed))
            slot = root / "r02_01"
            export = slot / "partial"
            export.mkdir(parents=True)
            (export / "partial.bsg").touch()
            history = export / "partial.json"
            history.write_text("[]")
            interrupted = {"id": slot.name, "error": "Could not reach DashScope (APIConnectionError).",
                           "status": "rejected", "generation": {"tool_calls": 14, "api_requests": 8}}
            (slot / "candidate.json").write_text(json.dumps(interrupted))
            review = {"next_check": "inspect_start", "reviews": {
                "r01_01": {"sequence": 2, "evidence_quality": "insufficient"},
            }}
            # Stop at the provider boundary. No simulation or network is needed for this test.
            with patch.object(search.design_once, "run_design", side_effect=AssertionError("provider boundary")) as design, \
                 patch.object(search, "evaluate", side_effect=AssertionError("replayed a finished round")), \
                 patch.object(search, "review_round_recordings", return_value=review):
                with self.assertRaisesRegex(AssertionError, "provider boundary"):
                    await search.run_search(None, root, options)
            self.assertEqual(design.await_count, 1)
            self.assertIn("insufficient", design.call_args.kwargs["brief"])
            self.assertEqual(options.extra_frames, (0.1,))
            self.assertEqual(options.recorder_hz, 25)
            self.assertEqual(options.build_mode, "interactive_mcp")
            _, directory, report = design.call_args.args
            self.assertEqual(directory.parent, slot)
            self.assertEqual(report["tool_calls"], 14)
            self.assertEqual(report["api_requests"], 8)
            self.assertEqual(design.call_args.kwargs["source_history"], history)
            self.assertTrue(design.call_args.kwargs["continuing_build"])
            self.assertEqual(json.loads((root / "candidates.json").read_text()), completed)
