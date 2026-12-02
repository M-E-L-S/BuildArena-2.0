"""Reproducible random-search and dependency-free CMA-ES implementations."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Callable, Sequence

import numpy as np

from buildarena.search.cma import CMAES

from .model import Experiment

BatchObjective = Callable[[list[dict[str, float | int]]], Sequence[float | None]]


@dataclass(frozen=True)
class Trial:
    index: int
    generation: int
    parameters: dict[str, float | int]
    score: float | None


@dataclass(frozen=True)
class SearchResult:
    method: str
    seed: int
    trials: tuple[Trial, ...]

    @property
    def best(self) -> Trial | None:
        return max((trial for trial in self.trials if trial.score is not None),
                   key=lambda trial: trial.score, default=None)

    def as_dict(self) -> dict:
        return {
            "method": self.method,
            "seed": self.seed,
            "best": asdict(best) if (best := self.best) is not None else None,
            "trials": [asdict(trial) for trial in self.trials],
        }


def _evaluate(
    experiment: Experiment,
    objective: BatchObjective,
    points: np.ndarray,
    *,
    generation: int,
    start: int,
) -> list[Trial]:
    candidates = [experiment.decode(point.tolist()) for point in points]
    scores = list(objective(candidates))
    if len(scores) != len(candidates):
        raise ValueError(f"Objective returned {len(scores)} scores for {len(candidates)} candidates.")
    return [
        Trial(start + index, generation, candidate, None if score is None else float(score))
        for index, (candidate, score) in enumerate(zip(candidates, scores, strict=True))
    ]


def random_search(
    experiment: Experiment,
    objective: BatchObjective,
    *,
    evaluations: int,
    batch_size: int = 1,
    seed: int = 0,
) -> SearchResult:
    if evaluations < 1 or batch_size < 1:
        raise ValueError("evaluations and batch_size must be positive.")
    rng = np.random.default_rng(seed)
    trials: list[Trial] = []
    generation = 0
    while len(trials) < evaluations:
        count = min(batch_size, evaluations - len(trials))
        points = rng.random((count, len(experiment.parameters)))
        trials.extend(_evaluate(experiment, objective, points, generation=generation, start=len(trials)))
        generation += 1
    return SearchResult("random", seed, tuple(trials))


def cma_es_search(
    experiment: Experiment,
    objective: BatchObjective,
    *,
    generations: int,
    population_size: int | None = None,
    seed: int = 0,
    initial_sigma: float = 0.25,
) -> SearchResult:
    """Maximize an objective with full-covariance CMA-ES in normalized space."""
    dimension = len(experiment.parameters)
    if generations < 1 or dimension < 1:
        raise ValueError("generations and parameter dimension must be positive.")
    optimizer = CMAES.create(
        np.full(dimension, 0.5), population_size=population_size,
        initial_sigma=initial_sigma,
    )
    trials: list[Trial] = []
    for generation in range(generations):
        points = optimizer.ask(seed)
        generation_trials = _evaluate(
            experiment, objective, points, generation=generation, start=len(trials)
        )
        trials.extend(generation_trials)
        valid = [(point, trial.score) for point, trial in zip(points, generation_trials, strict=True)
                 if trial.score is not None]
        if valid:
            valid_points, scores = zip(*valid)
            optimizer.tell(valid_points, scores)
        else:
            optimizer.reject_generation()
    return SearchResult("cma-es", seed, tuple(trials))
