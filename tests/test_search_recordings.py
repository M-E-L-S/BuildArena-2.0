import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from scripts.analyze_trial_recording import analyze_recording


class RecordingTests(unittest.TestCase):
    def test_counts_per_sample_and_measured_frequency(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "telemetry.csv"
            path.write_text("sample_sequence,simulation_time,block_guid\n"
                            "4,0,a\n4,0,b\n5,0.02,b\n7,0.06,b\n")
            with patch("scripts.analyze_trial_recording.trajectory_png", return_value=b"png"):
                report = analyze_recording(root, machine_bsg=root / "machine.bsg", requested_hz=50)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["samples"], 3)
            self.assertEqual(report["missing_sequences"], 1)
            self.assertAlmostEqual(report["observed_hz"], 2 / 0.06)
            self.assertEqual([f["sequence"] for f in report["frames"]], [4, 5, 7])
            path.write_text("sample_sequence,simulation_time,block_guid\n4,1,a\n4,2,b\n")
            self.assertEqual(analyze_recording(root)["status"], "incomplete")


@unittest.skipUnless(importlib.util.find_spec("openai"), "DashScope extra is required")
class VisualReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_freezes_forecast_before_simulation_and_compares_measured_plot(self):
        from scripts.motion_direction import classify_direction, compare_motion, forecast_batch
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "history.json"
            history.write_text("[]")
            (root / "controls.json").write_text('{"events":[]}')
            row = {"id": "c", "controller": str(root / "controller.py"), "history": str(history),
                   "record_path": str(root / "candidate.json"), "forecast_pending": True}
            reply = SimpleNamespace(finish_reason="stop", content='{"c":{"direction":"+X","basis":"game view"}}')
            prior = {"previous": {"comparison": "mismatch", "visual_finding": "camera direction ambiguous"}}
            with patch("scripts.motion_direction.request_text", return_value=reply) as api:
                await forecast_batch(object(), "offline", [row], prior)
                data = json.loads(api.await_args.kwargs["messages"][-1]["content"])
                self.assertEqual(data["prior_checks"], prior)
                self.assertNotIn("initial", data["builds"]["c"])
                await forecast_batch(object(), "offline", [row], {})
                await forecast_batch(object(), "offline", [{**row, "initial": {"status": "scored"}}], {})
                api.assert_awaited_once()
            frozen = json.loads((root / "motion_forecast.json").read_text())
            score = {"status": "scored", "metrics": {"origin": [0, 4, 3, 2], "landing": [1, 4, 0, -3],
                      "outcome": "landed", "path_samples": [[0.5, 3, 4, 1]]}}
            check = compare_motion(frozen, score, root)
            self.assertEqual((check["comparison"], check["actual"]), ("mismatch", "-Z"))
            with Image.open(check["plot"]) as img:
                self.assertEqual(img.format, "PNG")
            self.assertEqual(check["vertical_observation"]["peak_y"], 4)
            self.assertEqual(check["vertical_observation"]["end_label"], "first contact")
            with Image.open(check["spatial_plot"]) as img:
                img.verify()
            partial = dict(score["metrics"], landing=None, outcome="landing_unobserved", apex=[0.4, 3, 5, 1])
            partial_check = compare_motion({}, {"status": "unscored", "metrics": partial}, root)
            self.assertEqual(partial_check["comparison"], "unobserved")
            self.assertEqual(partial_check["spatial_samples"][1], partial["apex"])
            self.assertEqual(partial_check["vertical_observation"]["end_label"], "last observation")
            self.assertEqual(compare_motion(frozen, {"status": "unscored"}, root)["comparison"], "unobserved")
            self.assertEqual(classify_direction(2, -2), "diagonal")
            self.assertEqual(classify_direction(0.02, -0.02), "still")

    async def test_supplies_pixels_and_scores_checks_citations_and_caches_success(self):
        from scripts.review_round_recordings import review_round_recordings

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            Image.new("RGB", (40, 30), "blue").save(root / "frame.png")
            manifest = root / "analysis.json"
            manifest.write_text(json.dumps({"frames": [{"file": "frame.png", "time_s": 1.2, "sequence": 7}]}))
            candidates = [{"id": "one", "initial": {"status": "scored", "distance": 3.5, "valid": True,
                                                     "motion_check": {"comparison": "mismatch", "actual": "-Z",
                                                                      "plot": str(root / "frame.png")},
                                                     "recording": {"report": str(manifest)}},
                           "motion_forecast": {"direction": "+X", "basis": "test observation"}}]
            item = {"sequence": 8, "finding": "Unobserved interval", "evidence_quality": "insufficient"}
            body = {"reviews": {"one": item}, "next_check": "inspect_end", "reason": "Check late samples."}
            reply = SimpleNamespace(content=json.dumps(body), finish_reason="stop")
            with patch("scripts.review_round_recordings.request_text", return_value=reply) as provider:
                report = await review_round_recordings(object(), "vision", root, 1, candidates)
                self.assertEqual(report["status"], "unavailable")
                content = provider.await_args.kwargs["messages"][1]["content"]
                self.assertIn("3.5", content[0]["text"])
                self.assertIn("mismatch", content[0]["text"])
                self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
                self.assertTrue(content[2]["image_url"]["url"].startswith("data:image/png;base64,"))
                item["sequence"] = 7
                reply.content = json.dumps(body)
                report = await review_round_recordings(object(), "vision", root, 1, candidates)
                self.assertEqual(report["next_check"], "inspect_end")
                self.assertEqual(await review_round_recordings(object(), "vision", root, 1, candidates), report)
                self.assertEqual(provider.await_count, 2)

    async def test_spatial_evidence_reaches_model_without_forecast_or_pose_frames(self):
        from scripts.motion_direction import compare_motion
        from scripts.review_round_recordings import review_round_recordings
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            score = {"status": "unscored", "metrics": {"outcome": "landing_unobserved",
                     "path_samples": [[0.02, 1, 2, 3], [0.04, 1, 2.5, 3]]}}
            score["motion_check"] = compare_motion({}, score, root)
            body = {"reviews": {"c": {"sequence": None, "time_s": 0.04, "finding": "观测高度上升至 2.5",
                                      "evidence_quality": "insufficient"}}, "next_check": "standard", "reason": "partial"}
            reply = SimpleNamespace(content=json.dumps(body), finish_reason="stop")
            with patch("scripts.review_round_recordings.request_text", return_value=reply) as api:
                review = await review_round_recordings(object(), "offline", root, 1, [{"id": "c", "initial": score}])
            self.assertEqual(review["status"], "complete")
            content = api.await_args.kwargs["messages"][1]["content"]
            evidence = json.loads(content[0]["text"].split(" ", 1)[1])
            self.assertEqual(evidence["spatial_sample_columns"], ["time_s", "world_X", "world_Y_up", "world_Z"])
            self.assertEqual(evidence["motion_check"]["vertical_observation"]["peak_y"], 2.5)
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
