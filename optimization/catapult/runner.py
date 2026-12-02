"""Command-line entry point for fixed-topology catapult parameter search."""

from __future__ import annotations

import argparse
import csv
from dataclasses import replace
import json
from pathlib import Path

from .evaluator import BesiegeEvaluator
from .framework import cma_es_template_search, template_from_experiment
from .model import load_experiment
from .scoring import score_telemetry
from .search import cma_es_search, random_search


def _write_result(output: Path, result) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "search_result.json").write_text(
        json.dumps(result.as_dict(), indent=2) + "\n", encoding="utf-8"
    )
    with (output / "trials.csv").open("w", newline="", encoding="utf-8") as stream:
        names = list(result.trials[0].parameters)
        writer = csv.DictWriter(stream, fieldnames=["index", "generation", *names, "score"])
        writer.writeheader()
        for trial in result.trials:
            writer.writerow({
                "index": trial.index, "generation": trial.generation,
                **trial.parameters, "score": trial.score,
            })


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate = subparsers.add_parser("validate", help="Validate configuration without launching Besiege.")
    validate.add_argument("config", type=Path)

    score = subparsers.add_parser("score", help="Score an existing telemetry CSV.")
    score.add_argument("config", type=Path)
    score.add_argument("telemetry", type=Path)

    repeat = subparsers.add_parser("repeat", help="Rerun the best saved candidate one machine at a time.")
    repeat.add_argument("config", type=Path)
    repeat.add_argument("result", type=Path)
    repeat.add_argument("--count", type=int, default=3)
    repeat.add_argument("--output", type=Path, required=True)

    search = subparsers.add_parser("search", help="Run random search or CMA-ES in Besiege.")
    search.add_argument("config", type=Path)
    search.add_argument("--method", choices=("random", "cma-es", "template-cma"), default="random")
    search.add_argument("--output", type=Path, required=True)
    search.add_argument("--seed", type=int, default=0)
    search.add_argument("--evaluations", type=int, default=32)
    search.add_argument("--generations", type=int, default=10)
    search.add_argument("--population", type=int)
    search.add_argument(
        "--grid-step", type=float, default=0.05,
        help="Legal native Parameter grid spacing used by template-cma (default: 0.05).",
    )
    args = parser.parse_args()

    experiment = load_experiment(args.config)
    if args.command == "validate":
        print(f"Valid: {len(experiment.parameters)} parameters, machine={experiment.machine}")
        return 0
    if args.command == "score":
        result = score_telemetry(
            args.telemetry, projectile_guid=experiment.projectile_guid, holder_guid=experiment.holder_guid,
            base_guids=experiment.base_guids, config=experiment.scoring,
        )
        print(json.dumps(result.as_dict(), indent=2))
        return 0
    if args.command == "repeat":
        if args.count < 1:
            parser.error("--count must be positive")
        saved = json.loads(args.result.read_text(encoding="utf-8"))["best"]
        if saved is None:
            parser.error("Saved search has no scored candidate to repeat.")
        candidate = saved["parameters"]
        expected = {spec.name for spec in experiment.parameters}
        if set(candidate) != expected:
            unqualified = {
                name.removeprefix("control."): value
                for name, value in candidate.items()
                if name.startswith("control.")
            }
            if set(unqualified) != expected:
                raise ValueError("Saved best parameters do not match this catapult experiment.")
            candidate = unqualified
        experiment.render_plan(candidate)
        experiment = replace(experiment, simulation={**experiment.simulation, "batch_size": 1})
        evaluator = BesiegeEvaluator(experiment, args.output)
        reports = []
        attempt = 0
        for _ in range(args.count):
            trial_dir = args.output / "runs" / f"trial-{attempt:05d}"
            evaluator([candidate])
            attempt += 1
            report = json.loads((trial_dir / "evaluation.json").read_text(encoding="utf-8"))
            reports.append(report)
            print(json.dumps(report), flush=True)
            if "error" in report and "Can't start local sim while in global sim!" in (
                trial_dir / "search_subprocess.log"
            ).read_text(encoding="utf-8"):
                trial_dir = args.output / "runs" / f"trial-{attempt:05d}"
                evaluator([candidate])
                attempt += 1
                report = json.loads((trial_dir / "evaluation.json").read_text(encoding="utf-8"))
                reports.append(report)
                print(json.dumps(report), flush=True)
        (args.output / "repeat_result.json").write_text(
            json.dumps(reports, indent=2) + "\n", encoding="utf-8"
        )
        return 0 if sum("error" not in report for report in reports) == args.count else 2

    evaluator = BesiegeEvaluator(experiment, args.output)
    if args.method == "random":
        result = random_search(
            experiment, evaluator, evaluations=args.evaluations,
            batch_size=int(experiment.simulation.get("batch_size", 1)), seed=args.seed,
        )
    elif args.method == "cma-es":
        result = cma_es_search(
            experiment, evaluator, generations=args.generations,
            population_size=args.population, seed=args.seed,
        )
    else:
        template = template_from_experiment(experiment, grid_step=args.grid_step)
        result = cma_es_template_search(
            template, args.output, generations=args.generations,
            population_size=args.population, seed=args.seed,
            failure_score=float(experiment.scoring.get("failure_score", -100.0)),
        )
    _write_result(args.output, result)
    if result.best is None:
        print("No candidate produced a valid evaluation.")
        return 2
    if "holder_separation" in experiment.scoring and all(
        trial.score == float(experiment.scoring.get("failure_score", -100.0))
        for trial in result.trials if trial.score is not None
    ):
        print("No candidate passed the launch, landing, and stability checks.")
        return 2
    print(json.dumps(result.as_dict()["best"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
