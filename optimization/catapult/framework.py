"""Expose the local fixed catapult through the native BuildArena search API."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from buildarena.search import Evaluation, Parameter, Template, run_cma_search
from buildarena.search.runner import simulate
from buildarena.paths import PROJECT_ROOT

from .model import Experiment
from .scoring import score_telemetry
from .search import SearchResult, Trial


ENV_PLAN = "BUILDARENA_CATAPULT_PLAN"


@dataclass(frozen=True)
class CatapultControl:
    """Per-candidate files consumed by the generic catapult controller."""

    plan: Path
    track_spec: Path


def template_from_experiment(experiment: Experiment, *, grid_step: float = 0.05) -> Template:
    """Expose one fixed local catapult and its runtime sliders as a Template."""

    if not math.isfinite(grid_step) or grid_step <= 0:
        raise ValueError("grid_step must be positive and finite")

    def parameter(spec) -> Parameter:
        span = spec.maximum - spec.minimum
        count = round(span / grid_step)
        if count < 1 or not math.isclose(count * grid_step, span, abs_tol=1e-9):
            raise ValueError(f"grid_step {grid_step} does not divide the range for {spec.name}")
        default_index = count // 2
        default = spec.minimum + default_index * grid_step
        return Parameter.grid(
            spec.minimum, spec.maximum, grid_step, default,
            f"Runtime {spec.name} slider for the fixed catapult",
        )

    space = {f"control.{spec.name}": parameter(spec) for spec in experiment.parameters}

    def build(_design: dict, _folder: Path) -> Path:
        return experiment.machine

    def control(values: dict, _machine: Path, folder: Path) -> CatapultControl:
        plan = folder / "candidate_plan.json"
        plan.write_text(
            json.dumps(experiment.render_plan(values), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        tracks = {
            experiment.projectile_guid: ["position", "velocity"],
            experiment.base_guids[0]: ["position"],
        }
        if experiment.holder_guid:
            tracks[experiment.holder_guid] = ["position"]
        for target, quantities in experiment.simulation.get("feedback_tracks", {}).items():
            tracks[str(target)] = list(quantities)
        track_spec = folder / "track-spec.json"
        track_spec.write_text(json.dumps(tracks, indent=2) + "\n", encoding="utf-8")
        return CatapultControl(plan, track_spec)

    def evaluate(machine: Path, artifact: CatapultControl, folder: Path) -> Evaluation:
        simulation = experiment.simulation
        options = [
            "--experiment", "catapult-template-cma",
            "--telemetry-hz", str(simulation.get("telemetry_hz", 50)),
            "--telemetry-profile", "position-only",
            "--recorder-hz", str(simulation.get("recorder_hz", 50)),
            "--pre-controller-hold", str(simulation.get("pre_controller_hold", 0)),
            "--post-completion-hold", str(simulation.get("post_completion_hold", 0)),
            "--batch-spacing", str(simulation.get("batch_spacing", 100)),
            "--controller-timeout", str(
                simulation.get("controller_timeout", max(60, experiment.duration * 4))
            ),
            "--track-guids", *experiment.tracked_guids,
        ]
        if simulation.get("reload_sandbox"):
            options.append("--reload-sandbox")
        if native_level := simulation.get("native_level"):
            level = Path(native_level)
            if not level.is_absolute():
                level = PROJECT_ROOT / level
            options.extend(["--native-level", str(level.resolve(strict=True))])
        run = simulate(
            machine, Path(__file__).with_name("controller.py"), folder,
            sandbox=experiment.sandbox, options=options,
            env={ENV_PLAN: str(artifact.plan), "BUILDARENA_TRACK_SPEC": str(artifact.track_spec)},
        )
        result = score_telemetry(
            run / "telemetry.csv", projectile_guid=experiment.projectile_guid,
            holder_guid=experiment.holder_guid, base_guids=experiment.base_guids,
            config=experiment.scoring,
        )
        return Evaluation(result.score, result.as_dict())

    return Template(
        key="fixed_trebuchet_high_arc/template-cma-v3",
        space=space, build=build, control=control, evaluate=evaluate,
    )


def cma_es_template_search(
    template: Template,
    output: str | Path,
    *,
    generations: int,
    population_size: int | None = None,
    seed: int = 0,
    vary: Sequence[str] | None = None,
    anchor: Mapping[str, Any] | None = None,
    failure_score: float = -100.0,
) -> SearchResult:
    """Compatibility wrapper around the repository-level CMA-ES search.

    The local fixed-catapult template contains only numeric control parameters,
    so all of them are selected when ``vary`` is omitted. Generic callers of
    :func:`buildarena.search.run_cma_search` must list ``vary`` explicitly.
    Fixed values belong in the defaults of the outer-search parameter table.
    """
    if anchor is not None:
        raise ValueError("Set fixed CMA-ES values as Parameter defaults instead of passing anchor")
    names = list(vary or template.space)
    result = run_cma_search(
        template, output, generations=generations, vary=names,
        population_size=population_size, simulation_batch_size=population_size or 1,
        seed=seed,
    )
    trials = tuple(
        Trial(
            int(trial["id"]) - 1, int(trial.get("generation", -1)),
            dict(trial["params"]), trial.get("score") if trial["status"] == "ok" else None,
        )
        for trial in result["trials"]
    )
    return SearchResult("template-cma", seed, trials)
