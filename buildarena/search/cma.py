"""Stateful full-covariance CMA-ES over a normalized unit cube."""

from dataclasses import dataclass
import math

import numpy as np


@dataclass
class CMAES:
    """Minimal ask/tell CMA-ES state that can be serialized between game batches."""

    dimension: int
    population: int
    mean: np.ndarray
    sigma: float
    covariance: np.ndarray
    path_sigma: np.ndarray
    path_c: np.ndarray
    generation: int = 0

    @classmethod
    def create(cls, mean, *, population_size=None, initial_sigma=0.25):
        center = np.asarray(mean, dtype=float)
        if center.ndim != 1 or not len(center) or not np.all(np.isfinite(center)):
            raise ValueError("CMA-ES mean must be a nonempty finite vector")
        if np.any(center < 0) or np.any(center > 1):
            raise ValueError("CMA-ES mean must lie in the normalized [0, 1] space")
        population = population_size or 4 + int(3 * np.log(len(center)))
        if type(population) is not int or population < 2:
            raise ValueError("population_size must be an integer of at least 2")
        if type(initial_sigma) not in (int, float) or not 0 < initial_sigma <= 1:
            raise ValueError("initial_sigma must be in (0, 1]")
        return cls(
            len(center), population, center, float(initial_sigma), np.eye(len(center)),
            np.zeros(len(center)), np.zeros(len(center)),
        )

    @classmethod
    def from_dict(cls, value):
        required = {
            "dimension", "population", "mean", "sigma", "covariance",
            "path_sigma", "path_c", "generation",
        }
        if not isinstance(value, dict) or set(value) != required:
            raise ValueError("Invalid persisted CMA-ES state")
        state = cls(
            int(value["dimension"]), int(value["population"]),
            np.asarray(value["mean"], dtype=float), float(value["sigma"]),
            np.asarray(value["covariance"], dtype=float),
            np.asarray(value["path_sigma"], dtype=float),
            np.asarray(value["path_c"], dtype=float), int(value["generation"]),
        )
        n = state.dimension
        if (n < 1 or state.population < 2 or state.mean.shape != (n,)
                or state.covariance.shape != (n, n)
                or state.path_sigma.shape != (n,) or state.path_c.shape != (n,)
                or not 0 < state.sigma <= 1 or state.generation < 0):
            raise ValueError("Persisted CMA-ES state has invalid dimensions or values")
        arrays = (state.mean, state.covariance, state.path_sigma, state.path_c)
        if not all(np.all(np.isfinite(item)) for item in arrays):
            raise ValueError("Persisted CMA-ES state contains non-finite values")
        return state

    def as_dict(self):
        return {
            "dimension": self.dimension,
            "population": self.population,
            "mean": self.mean.tolist(),
            "sigma": float(self.sigma),
            "covariance": self.covariance.tolist(),
            "path_sigma": self.path_sigma.tolist(),
            "path_c": self.path_c.tolist(),
            "generation": self.generation,
        }

    def ask(self, seed):
        """Return one deterministic population for the current generation."""
        if type(seed) is not int:
            raise ValueError("seed must be an integer")
        eigenvalues, basis = np.linalg.eigh((self.covariance + self.covariance.T) / 2)
        eigenvalues = np.maximum(eigenvalues, 1e-12)
        transform = basis @ np.diag(np.sqrt(eigenvalues))
        rng = np.random.default_rng(np.random.SeedSequence([seed, self.generation]))
        steps = rng.standard_normal((self.population, self.dimension)) @ transform.T
        return np.clip(self.mean + self.sigma * steps, 0.0, 1.0)

    def tell(self, points, scores):
        """Maximize scores using only successfully evaluated points."""
        points = np.asarray(points, dtype=float)
        scores = np.asarray(scores, dtype=float)
        if (points.ndim != 2 or points.shape[1:] != (self.dimension,)
                or scores.shape != (len(points),) or not len(points)):
            raise ValueError("CMA-ES tell requires matching nonempty points and scores")
        if not np.all(np.isfinite(points)) or not np.all(np.isfinite(scores)):
            raise ValueError("CMA-ES tell received non-finite points or scores")

        mu = min(self.population // 2, len(points))
        weights = np.log(mu + 0.5) - np.log(np.arange(1, mu + 1))
        weights /= weights.sum()
        mu_eff = 1.0 / np.sum(weights**2)
        n = self.dimension
        c_sigma = (mu_eff + 2) / (n + mu_eff + 5)
        d_sigma = 1 + 2 * max(0.0, np.sqrt((mu_eff - 1) / (n + 1)) - 1) + c_sigma
        c_c = (4 + mu_eff / n) / (n + 4 + 2 * mu_eff / n)
        c1 = 2 / ((n + 1.3) ** 2 + mu_eff)
        c_mu = min(1 - c1, 2 * (mu_eff - 2 + 1 / mu_eff) / ((n + 2) ** 2 + mu_eff))
        expected_norm = np.sqrt(n) * (1 - 1 / (4 * n) + 1 / (21 * n**2))

        eigenvalues, basis = np.linalg.eigh((self.covariance + self.covariance.T) / 2)
        eigenvalues = np.maximum(eigenvalues, 1e-12)
        inverse_sqrt = basis @ np.diag(1 / np.sqrt(eigenvalues)) @ basis.T
        selected = points[np.argsort(-scores)[:mu]]
        old_mean = self.mean.copy()
        old_sigma = self.sigma
        self.mean = np.sum(selected * weights[:, None], axis=0)
        mean_step = (self.mean - old_mean) / old_sigma
        self.path_sigma = (
            (1 - c_sigma) * self.path_sigma
            + np.sqrt(c_sigma * (2 - c_sigma) * mu_eff) * (inverse_sqrt @ mean_step)
        )
        self.sigma *= np.exp(
            (c_sigma / d_sigma) * (np.linalg.norm(self.path_sigma) / expected_norm - 1)
        )
        self.sigma = float(np.clip(self.sigma, 1e-4, 1.0))
        indicator = float(
            np.linalg.norm(self.path_sigma)
            / np.sqrt(1 - (1 - c_sigma) ** (2 * (self.generation + 1)))
            < (1.4 + 2 / (n + 1)) * expected_norm
        )
        self.path_c = (
            (1 - c_c) * self.path_c
            + indicator * np.sqrt(c_c * (2 - c_c) * mu_eff) * mean_step
        )
        centered = (selected - old_mean) / old_sigma
        rank_mu = sum(
            weight * np.outer(step, step)
            for weight, step in zip(weights, centered, strict=True)
        )
        self.covariance = (
            (1 - c1 - c_mu) * self.covariance
            + c1 * (
                np.outer(self.path_c, self.path_c)
                + (1 - indicator) * c_c * (2 - c_c) * self.covariance
            )
            + c_mu * rank_mu
        )
        self.covariance = (self.covariance + self.covariance.T) / 2
        self.generation += 1

    def reject_generation(self):
        """Advance after a wholly invalid generation and broaden the next probe."""
        self.sigma = float(min(1.0, self.sigma * 1.5))
        self.generation += 1
