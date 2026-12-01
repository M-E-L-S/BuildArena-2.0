import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from buildarena.search import (
    BuildRejected, Evaluation, Parameter, Template, run_cma_batch, run_cma_search,
)


def smooth_template():
    def build(design, folder):
        return design["x"]

    def control(control, machine, folder):
        return control["y"]

    def evaluate(x, y, folder):
        return Evaluation(-((x - 2.0) ** 2) - ((y + 1.5) ** 2), {"x": x, "y": y})

    return Template("smooth/v1", {
        "design.x": Parameter.grid(-5.0, 5.0, 0.25, 0.0, "continuous design coordinate"),
        "control.y": Parameter.grid(-5.0, 5.0, 0.25, 0.0, "continuous control coordinate"),
        "control.mode": Parameter(("safe", "fast"), "safe", "fixed categorical mode"),
    }, build, control, evaluate)


class CMASearchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name)

    def test_converges_persists_and_freezes_unlisted_parameters(self):
        template = smooth_template()
        result = run_cma_search(
            template, self.out, generations=12,
            vary=["design.x", "control.y"], population_size=8, seed=11,
        )
        self.assertEqual(result["stop"], "generations")
        self.assertGreater(result["best"]["score"], -0.13)
        self.assertTrue(all(t["params"]["control.mode"] == "safe" for t in result["trials"]))
        self.assertEqual(len(result["trials"]), 1 + 12 * 8)
        state = json.loads((self.out / "search.json").read_text(encoding="utf-8"))
        self.assertEqual(state["algorithm"], "cma-es")
        self.assertEqual(state["optimizer"]["generation"], 12)
        self.assertEqual(len(state["optimizer"]["covariance"]), 2)
        resumed = run_cma_search(
            template, self.out, generations=12,
            vary=["design.x", "control.y"], population_size=8, seed=11,
        )
        self.assertEqual(resumed["added"], 0)
        self.assertEqual(resumed["trials"], result["trials"])

    def test_default_candidate_validates_before_cma_generations(self):
        evaluate = Mock(return_value=Evaluation(1, {}))
        template = Template(
            "validation/v1", {"control.x": Parameter.grid(0, 4, 1, 2, "x")},
            Mock(side_effect=BuildRejected("static geometry failure")), Mock(), evaluate,
        )
        result = run_cma_search(template, self.out, generations=3, vary=["control.x"])
        self.assertEqual(result["stop"], "validation_failed")
        self.assertTrue(result["needs_agent"])
        self.assertEqual(result["trials"][0]["status"], "build_rejected")
        evaluate.assert_not_called()

    def test_failed_generation_returns_control_to_agent(self):
        def build(design, folder):
            if folder.name != "trial-00001":
                raise BuildRejected("candidate failed static validation")
            return design["x"]

        template = Template(
            "failure/v1", {"design.x": Parameter.grid(0, 4, 1, 2, "x")},
            build, lambda control, machine, folder: None,
            lambda machine, controller, folder: Evaluation(machine, {}),
        )
        result = run_cma_search(
            template, self.out, generations=4, vary=["design.x"], population_size=4,
        )
        self.assertEqual(result["stop"], "no_valid_candidates")
        self.assertTrue(result["needs_agent"])
        self.assertEqual(result["failures"], 4)
        self.assertEqual(result["optimizer"]["generation"], 1)

    def test_vary_is_explicit_and_numeric_ordered(self):
        template = smooth_template()
        for vary in (None, [], ["missing"], ["control.mode"]):
            with self.subTest(vary=vary), self.assertRaises(ValueError):
                run_cma_batch(template, self.out / str(vary), generations=2, vary=vary)

    def test_configuration_must_match_when_resuming(self):
        template = smooth_template()
        first = run_cma_batch(
            template, self.out, generations=3, vary=["design.x"], population_size=4,
        )
        self.assertEqual(first["stop"], "validation_complete")
        with self.assertRaisesRegex(ValueError, "configuration differs"):
            run_cma_batch(
                template, self.out, generations=3, vary=["design.x"], population_size=6,
            )

    def test_completed_search_can_extend_generation_limit(self):
        template = smooth_template()
        first = run_cma_search(
            template, self.out, generations=2,
            vary=["design.x", "control.y"], population_size=4,
        )
        self.assertEqual(first["optimizer"]["generation"], 2)
        extended = run_cma_search(
            template, self.out, generations=3,
            vary=["design.x", "control.y"], population_size=4,
        )
        self.assertEqual(extended["optimizer"]["generation"], 3)
        self.assertEqual(len(extended["trials"]), 1 + 3 * 4)

    def test_covariance_dimension_follows_three_explicit_parameters(self):
        template = Template(
            "three-dimensional/v1",
            {
                "design.x": Parameter.grid(-2, 2, 0.5, 0, "x"),
                "control.y": Parameter.grid(-2, 2, 0.5, 0, "y"),
                "control.z": Parameter.grid(-2, 2, 0.5, 0, "z"),
            },
            lambda design, folder: design["x"],
            lambda control, machine, folder: (control["y"], control["z"]),
            lambda x, yz, folder: Evaluation(-(x * x + yz[0] ** 2 + yz[1] ** 2), {}),
        )
        result = run_cma_search(
            template, self.out, generations=1,
            vary=["design.x", "control.y", "control.z"], population_size=6,
        )
        covariance = result["optimizer"]["covariance"]
        self.assertEqual(len(covariance), 3)
        self.assertTrue(all(len(row) == 3 for row in covariance))


if __name__ == "__main__":
    unittest.main()
