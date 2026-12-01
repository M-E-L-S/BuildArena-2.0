"""Besiege batch-run adapter for catapult search candidates."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from .model import Experiment
from .scoring import score_telemetry

ENV_PLAN = "BUILDARENA_CATAPULT_PLAN"


class BesiegeEvaluator:
    def __init__(self, experiment: Experiment, output_dir: str | Path):
        self.experiment = experiment
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.repo = Path(__file__).resolve().parents[2]
        self.controller = Path(__file__).with_name("controller.py")
        self.next_index = 0

    def __call__(self, candidates: list[dict[str, float | int]]) -> list[float]:
        start = self.next_index
        self.next_index += len(candidates)
        batch_size = int(self.experiment.simulation.get("batch_size", len(candidates)))
        batch_size = max(1, min(batch_size, len(candidates)))
        jobs = [(start + index, candidate, batch_size) for index, candidate in enumerate(candidates)]
        with ThreadPoolExecutor(max_workers=batch_size) as executor:
            return list(executor.map(lambda job: self._evaluate(*job), jobs))

    def _evaluate(self, index: int, candidate: dict[str, float | int], batch_size: int) -> float:
        run_dir = self.output_dir / "runs" / f"trial-{index:05d}"
        run_dir.mkdir(parents=True, exist_ok=False)
        plan_path = run_dir / "candidate_plan.json"
        plan_path.write_text(
            json.dumps(self.experiment.render_plan(candidate), indent=2) + "\n", encoding="utf-8"
        )
        env = dict(os.environ)
        env[ENV_PLAN] = str(plan_path)
        control_root = str(self.repo / "control")
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (control_root, str(self.repo), env.get("PYTHONPATH", ""))))
        simulation = self.experiment.simulation
        command = [
            sys.executable, "-m", "besiege_cli", "run",
            "--bsg", str(self.experiment.machine),
            "--controller", str(self.controller),
            "--run-dir", str(run_dir),
            "--experiment", "catapult-search",
            "--sandbox", self.experiment.sandbox,
            "--telemetry-hz", str(simulation.get("telemetry_hz", 25)),
            "--telemetry-profile", "position-only",
            "--recorder-hz", str(simulation.get("recorder_hz", 25)),
            "--pre-controller-hold", str(simulation.get("pre_controller_hold", 0)),
            "--post-completion-hold", str(simulation.get("post_completion_hold", 0)),
            "--controller-timeout", str(simulation.get("controller_timeout", max(60, self.experiment.duration * 4))),
            "--batch-size", str(batch_size),
            "--batch-max-wait", str(simulation.get("batch_max_wait", 5)),
            "--batch-spacing", str(simulation.get("batch_spacing", 100)),
            "--batch-env", ENV_PLAN,
            "--track-guids", *self.experiment.tracked_guids,
        ]
        if simulation.get("reload_sandbox"):
            command.append("--reload-sandbox")
        completed = subprocess.run(
            command, cwd=self.repo, env=env, text=True, capture_output=True, check=False
        )
        (run_dir / "search_subprocess.log").write_text(
            completed.stdout + ("\nSTDERR:\n" + completed.stderr if completed.stderr else ""),
            encoding="utf-8",
        )
        error = None
        telemetry = run_dir / "telemetry.csv"
        if completed.returncode != 0:
            error = f"Besiege run exited with code {completed.returncode}."
        elif not telemetry.is_file():
            error = "Besiege run produced no telemetry.csv."
        if error:
            score = float(self.experiment.scoring.get("failure_score", -100.0))
            result: dict[str, Any] = {"score": score, "error": error}
        else:
            metrics = score_telemetry(
                telemetry,
                projectile_guid=self.experiment.projectile_guid,
                holder_guid=self.experiment.holder_guid,
                base_guids=self.experiment.base_guids,
                config=self.experiment.scoring,
            )
            score = metrics.score
            result = metrics.as_dict()
        (run_dir / "evaluation.json").write_text(
            json.dumps({"trial": index, "parameters": candidate, **result}, indent=2) + "\n",
            encoding="utf-8",
        )
        return float(score)
