"""Unit tests for catapult search without launching Besiege."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from optimization.catapult.model import load_experiment
from optimization.catapult.framework import cma_es_template_search, template_from_experiment
from optimization.catapult.scoring import score_telemetry
from optimization.catapult.search import cma_es_search, random_search
from buildarena.search import Evaluation, Parameter, RunFailed, Template


def _configuration(path: Path) -> Path:
    machine = path / "machine.bsg"
    machine.write_text("placeholder", encoding="utf-8")
    config = path / "experiment.json"
    config.write_text(json.dumps({
        "schema": "buildarena.catapult_search.v1",
        "machine": "machine.bsg",
        "projectile_guid": "projectile",
        "base_guids": ["base"],
        "parameters": [
            {"name": "mass", "min": 0.2, "max": 3.0},
            {"name": "release", "min": 0.0, "max": 4.0},
        ],
        "plan": {
            "sliders": [{"block": "ballast", "name": "mass", "value": {"parameter": "mass"}}],
            "events": [{"time": {"parameter": "release"}, "block": "spring",
                        "channel": "ContractKey", "value": 0}],
        },
    }), encoding="utf-8")
    return config


class CatapultOptimizationTests(unittest.TestCase):
    def test_configuration_resolves_candidate_parameters(self):
        with TemporaryDirectory() as directory:
            experiment = load_experiment(_configuration(Path(directory)))
            plan = experiment.render_plan({"mass": 1.5, "release": 2.25})
            self.assertEqual(plan["sliders"][0]["value"], 1.5)
            self.assertEqual(plan["events"][0]["time"], 2.25)

    def test_missing_projectile_samples_fail_native_validation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            experiment = load_experiment(_configuration(root))
            template = template_from_experiment(experiment, grid_step=.2)
            telemetry = root / "telemetry.csv"
            telemetry.write_text("simulation_time,block_guid,x,y,z\n", encoding="utf-8")
            output = root / "search"
            with patch("optimization.catapult.framework.simulate", return_value=root):
                result = cma_es_template_search(template, output, generations=1)
            self.assertIsNone(result.as_dict()["best"])
            trial, = json.loads((output / "search.json").read_text())["trials"]
            self.assertEqual(trial["status"], "run_error")
            self.assertEqual(trial["metrics"]["samples"], 0)
            self.assertIsNone(result.trials[0].score)

    def test_insufficient_required_tracks_are_unscored(self):
        with TemporaryDirectory() as directory:
            telemetry = Path(directory) / "telemetry.csv"
            header = "simulation_time,block_guid,x,y,z\n"
            points = "0,stone,0,1,0\n1,stone,0,1,0\n2,stone,0,1,0\n"
            for rows, guid, config in ((points.splitlines(True)[0], "stone", {}),
                                       (points, "base", {}),
                                       (points, "holder", {"holder_separation": 1})):
                telemetry.write_text(header + rows, encoding="utf-8")
                with self.subTest(guid=guid), self.assertRaises(RunFailed) as raised:
                    score_telemetry(telemetry, projectile_guid="stone", base_guids=("base",),
                                    holder_guid="holder", config=config)
                self.assertEqual(raised.exception.metrics["block_guid"], guid)

    def test_legacy_cma_excludes_unscored_trials(self):
        with TemporaryDirectory() as directory:
            experiment = load_experiment(_configuration(Path(directory)))
            with patch("optimization.catapult.search.CMAES.tell", autospec=True) as update:
                result = cma_es_search(experiment, lambda candidates: [None, -150.0],
                                       generations=1, population_size=2)
            self.assertEqual(list(update.call_args.args[2]), [-150.0])
            self.assertEqual(result.best.score, -150.0)
            self.assertIsNone(result.trials[0].score)

    def test_configuration_rejects_out_of_range_candidate(self):
        with TemporaryDirectory() as directory:
            experiment = load_experiment(_configuration(Path(directory)))
            with self.assertRaisesRegex(ValueError, "outside"):
                experiment.render_plan({"mass": 9.0, "release": 2.25})

    def test_scores_first_landing_not_later_roll(self):
        with TemporaryDirectory() as directory:
            telemetry = Path(directory) / "telemetry.csv"
            with telemetry.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["simulation_time", "block_guid", "x", "y", "z"])
                projectile = [(0, 0, 1, 0), (1, 3, 4, 0.5), (2, 7, 2, 1),
                              (3, 10, 0.5, 2), (4, 14, 0.5, 3)]
                for time, x, y, z in projectile:
                    writer.writerow([time, "projectile", x, y, z])
                writer.writerow([0, "base", 0, 0, 0])
                writer.writerow([4, "base", 0.1, 0, 0])
            result = score_telemetry(
                telemetry, projectile_guid="projectile", base_guids=("base",),
                config={"forward_direction": [1, 0], "lateral_penalty": 0.5, "base_penalty": 2},
            )
            self.assertTrue(result.launched)
            self.assertTrue(result.landed)
            self.assertAlmostEqual(result.forward_range, 10)
            self.assertAlmostEqual(result.lateral_error, 2)
            self.assertAlmostEqual(result.score, 8.8)

    def test_detects_first_sustained_rest_on_raised_terrain(self):
        with TemporaryDirectory() as directory:
            telemetry = Path(directory) / "telemetry.csv"
            with telemetry.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["simulation_time", "block_guid", "x", "y", "z"])
                points = [
                    (0, 0, 3), (1, 2, 6), (2, 5, 4), (3, 9, 1.1),
                    (4, 9, 1.1), (5, 9, 1.1), (6, 9, 1.1), (7, 30, 1.1),
                ]
                for time, x, y in points:
                    writer.writerow([time, "projectile", x, y, 0])
                    writer.writerow([time, "base", 0, 0, 0])
            result = score_telemetry(
                telemetry, projectile_guid="projectile", base_guids=("base",),
                config={"maximum_landing_height": 2, "rest_landing_speed": 0.1,
                        "rest_landing_samples": 3},
            )
            self.assertTrue(result.landed)
            self.assertEqual(result.landing_time, 3)
            self.assertEqual(result.forward_range, 9)

    def test_rejects_drop_and_roll_without_ballistic_flight(self):
        with TemporaryDirectory() as directory:
            telemetry = Path(directory) / "telemetry.csv"
            with telemetry.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["simulation_time", "block_guid", "x", "y", "z"])
                for row in [(0, 0, 6.0, 0), (0.2, 0.2, 6.3, 0), (0.5, 0.5, 0.5, 0),
                            (2.0, 8.0, 0.5, 0), (2.2, 9.0, 7.5, 0)]:
                    writer.writerow([row[0], "projectile", row[1], row[2], row[3]])
                    writer.writerow([row[0], "holder", 0, 5.5, 0])
                writer.writerow([0, "base", 0, 0, 0])
                writer.writerow([2, "base", 0, 0, 0])
            result = score_telemetry(
                telemetry, projectile_guid="projectile", base_guids=("base",), holder_guid="holder",
                config={"holder_separation": 1.5, "minimum_clearance": 1.0, "minimum_flight_time": 1.0,
                        "minimum_horizontal_range": 2.0},
            )
            self.assertFalse(result.launched)
            self.assertEqual(result.score, -100.0)

    def test_rejects_downward_release_when_high_arc_is_required(self):
        with TemporaryDirectory() as directory:
            telemetry = Path(directory) / "telemetry.csv"
            with telemetry.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["simulation_time", "block_guid", "x", "y", "z"])
                projectile = [
                    (0, 0, 3), (1, 1, 4), (2, 3, 3.5), (3, 6, 3),
                    (4, 9, 2), (5, 12, 1), (6, 15, 0.5),
                ]
                holder = [
                    (0, 0, 3), (1, 1, 4), (2, 1, 4), (3, 1, 4),
                    (4, 1, 4), (5, 1, 4), (6, 1, 4),
                ]
                for (time, x, y), (_, hx, hy) in zip(projectile, holder, strict=True):
                    writer.writerow([time, "projectile", x, y, 0])
                    writer.writerow([time, "holder", hx, hy, 0])
                    writer.writerow([time, "base", 0, 0, 0])
            result = score_telemetry(
                telemetry, projectile_guid="projectile", holder_guid="holder",
                base_guids=("base",), config={
                    "holder_separation": 1.5, "minimum_release_elevation_deg": 10,
                    "minimum_apex_gain_after_release": 0.5,
                },
            )
            self.assertFalse(result.launched)
            self.assertLess(result.release_elevation_deg, 0)

    def test_random_search_is_reproducible(self):
        with TemporaryDirectory() as directory:
            experiment = load_experiment(_configuration(Path(directory)))
            objective = lambda candidates: [item["mass"] - item["release"] for item in candidates]
            first = random_search(experiment, objective, evaluations=8, batch_size=3, seed=7)
            second = random_search(experiment, objective, evaluations=8, batch_size=3, seed=7)
            self.assertEqual(first.trials, second.trials)

    def test_strict_scoring_starts_at_upward_separation(self):
        with TemporaryDirectory() as directory:
            telemetry = Path(directory) / "telemetry.csv"
            with telemetry.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["simulation_time", "block_guid", "x", "y", "z"])
                for time, x, y in [(0, 0, 2), (1, 0, 2), (2, 1, 3), (3, 2, 4),
                                   (4, 3, 2), (5, 4, 0.5), (6, 20, 5)]:
                    writer.writerow([time, "projectile", x, y, 0])
                    writer.writerow([time, "holder", 0, 1.5, 0])
                    writer.writerow([time, "base", 0, 0, 0])
            result = score_telemetry(
                telemetry, projectile_guid="projectile", holder_guid="holder",
                base_guids=("base",), config={"holder_separation": 1.5},
            )
            self.assertTrue(result.launched and result.landed)
            self.assertEqual(result.release_time, 2)
            self.assertEqual(result.flight_time, 3)
            self.assertEqual(result.forward_range, 3)
            self.assertEqual(result.max_height, 4)

    def test_cma_es_moves_toward_smooth_optimum(self):
        with TemporaryDirectory() as directory:
            experiment = load_experiment(_configuration(Path(directory)))
            def objective(candidates):
                return [-(item["mass"] - 2.2) ** 2 - (item["release"] - 1.0) ** 2 for item in candidates]
            result = cma_es_search(
                experiment, objective, generations=18, population_size=8, seed=11
            )
            self.assertGreater(result.best.score, -0.08)

    def test_fixed_experiment_exposes_native_parameter_template(self):
        with TemporaryDirectory() as directory:
            experiment = load_experiment(_configuration(Path(directory)))
            template = template_from_experiment(experiment, grid_step=0.2)
            self.assertEqual(set(template.space), {"control.mass", "control.release"})
            folder = Path(directory) / "candidate"
            folder.mkdir()
            machine = template.build({}, folder)
            artifact = template.control({"mass": 1.4, "release": 2.0}, machine, folder)
            plan = json.loads(artifact.plan.read_text(encoding="utf-8"))
            self.assertEqual(plan["sliders"][0]["value"], 1.4)
            self.assertEqual(plan["events"][0]["time"], 2.0)

    def test_feedback_tracks_are_added_to_runtime_targets_and_artifact(self):
        with TemporaryDirectory() as directory:
            config = _configuration(Path(directory))
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["simulation"] = {
                "feedback_tracks": {"spinner": ["angular_velocity"]},
            }
            config.write_text(json.dumps(raw), encoding="utf-8")
            experiment = load_experiment(config)
            self.assertIn("spinner", experiment.tracked_guids)
            template = template_from_experiment(experiment, grid_step=0.2)
            folder = Path(directory) / "candidate"
            folder.mkdir()
            artifact = template.control(
                {"mass": 1.4, "release": 2.0}, template.build({}, folder), folder,
            )
            tracks = json.loads(artifact.track_spec.read_text(encoding="utf-8"))
            self.assertEqual(tracks["spinner"], ["angular_velocity"])

    def test_template_cma_uses_native_template_lifecycle(self):
        with TemporaryDirectory() as directory:
            def build(design, folder):
                return design["width"]

            def control(control, machine, folder):
                return control["pulse"]

            def evaluate(machine, pulse, folder):
                score = -((machine - 3) ** 2) - ((pulse - 0.6) ** 2)
                return Evaluation(score, {"width": machine, "pulse": pulse})

            template = Template("fake/v1", {
                "design.width": Parameter.grid(1, 5, 1, 2, "width"),
                "control.pulse": Parameter.grid(0.2, 1.0, 0.2, 0.4, "pulse"),
            }, build, control, evaluate)
            result = cma_es_template_search(
                template, directory, generations=12, population_size=8, seed=9,
            )
            self.assertEqual(result.method, "template-cma")
            self.assertGreater(result.best.score, -0.05)
            trials = list(Path(directory).glob("trial-*"))
            self.assertEqual(len(trials), 97)


if __name__ == "__main__":
    unittest.main()
