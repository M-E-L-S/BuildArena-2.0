"""Trajectory scoring for a catapult projectile and its stationary frame."""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import math
from pathlib import Path
from typing import Any

import numpy as np

from buildarena.search import RunFailed


@dataclass(frozen=True)
class ScoreResult:
    score: float
    launched: bool
    landed: bool
    forward_range: float
    lateral_error: float
    max_height: float
    flight_time: float
    base_displacement: float
    landing_time: float | None
    samples: int
    release_time: float | None = None
    release_speed: float | None = None
    release_elevation_deg: float | None = None
    apex_gain_after_release: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rows(path: Path, guid: str, minimum: int) -> list[tuple[float, np.ndarray]]:
    result = []
    try:
        stream = path.open(newline="", encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise RunFailed(f"Missing telemetry file: {path}") from exc
    with stream:
        for row in csv.DictReader(stream):
            if str(row.get("block_guid", "")).lower() != guid.lower():
                continue
            try:
                values = np.array([float(row[axis]) for axis in "xyz"], dtype=float)
                time = float(row["simulation_time"])
            except (KeyError, TypeError, ValueError):
                continue
            if np.all(np.isfinite(values)) and math.isfinite(time):
                result.append((time, values))
    if len(result) < minimum:
        raise RunFailed(f"Block {guid} has {len(result)} valid samples; need {minimum}",
                        metrics={"block_guid": guid, "samples": len(result), "required_samples": minimum})
    result.sort(key=lambda item: item[0])
    return result


def _base_displacement(path: Path, guids: tuple[str, ...], *, peak: bool = False) -> float:
    displacements = []
    for guid in guids:
        rows = _rows(path, guid, minimum=2)
        origin = rows[0][1][[0, 2]]
        samples = rows if peak else rows[-1:]
        displacements.append(max(float(np.linalg.norm(pos[[0, 2]] - origin)) for _, pos in samples))
    return max(displacements, default=0.0)


def score_telemetry(
    telemetry_csv: str | Path,
    *,
    projectile_guid: str,
    base_guids: tuple[str, ...],
    holder_guid: str | None = None,
    config: dict[str, Any] | None = None,
) -> ScoreResult:
    """Score the first post-apex ground crossing, excluding later rolling/bounces."""
    config = dict(config or {})
    path = Path(telemetry_csv)
    rows = _rows(path, projectile_guid, minimum=3)
    failure_score = float(config.get("failure_score", -100.0))

    times = np.array([item[0] for item in rows])
    positions = np.array([item[1] for item in rows])
    initial = positions[0]
    ground_height = float(config.get("ground_height", 0.0))
    projectile_radius = float(config.get("projectile_radius", 0.5))
    landing_tolerance = float(config.get("landing_tolerance", 0.15))
    minimum_clearance = float(config.get("minimum_clearance", 0.5))
    landing_height = ground_height + projectile_radius + landing_tolerance
    release_index = 0
    release_verified = True
    strict = "holder_separation" in config
    flight_end = len(positions)
    if strict:
        release_verified = False
        if not holder_guid:
            raise RunFailed("Holder separation scoring requires a holder GUID")
        holder_rows = _rows(path, holder_guid, minimum=2)
        # Discard all samples following the first ground contact, including bounces.
        contacts = np.flatnonzero(positions[:, 1] <= landing_height)
        flight_end = int(contacts[0]) if len(contacts) else len(positions)
        if flight_end >= 4:
            holder_times = np.array([t for t, _ in holder_rows])
            holder_positions = np.array([p for _, p in holder_rows])
            aligned = np.column_stack([
                np.interp(times, holder_times, holder_positions[:, axis]) for axis in range(3)
            ])
            separated = np.linalg.norm(positions - aligned, axis=1) > float(config["holder_separation"])
            for index in range(1, flight_end - 2):
                if times[index - 1] < holder_times[0] or times[index + 2] > holder_times[-1]:
                    continue
                if not separated[index - 1] and np.all(separated[index:index + 3]):
                    release_index = index
                    release_verified = True
                    break
    apex = int(np.argmax(positions[:max(1, flight_end), 1]))
    max_height = float(positions[apex, 1])
    if not release_verified:
        return ScoreResult(failure_score, False, False, 0.0, 0.0, max_height, 0.0,
                           _base_displacement(path, base_guids, peak=strict), None, len(rows))
    release_apex = float(np.max(positions[release_index:max(1, flight_end), 1]))
    apex_gain_after_release = release_apex - float(positions[release_index, 1])
    velocity_index = min(max(release_index, 1), len(positions) - 2)
    dt = float(times[velocity_index + 1] - times[velocity_index - 1])
    release_velocity = (
        (positions[velocity_index + 1] - positions[velocity_index - 1]) / dt
        if dt > 1e-9 else np.zeros(3, dtype=float)
    )
    horizontal_speed = float(np.linalg.norm(release_velocity[[0, 2]]))
    release_speed = float(np.linalg.norm(release_velocity))
    release_elevation_deg = float(np.degrees(np.arctan2(release_velocity[1], horizontal_speed)))
    cleared_release = max_height >= max(float(initial[1]), landing_height) + minimum_clearance
    cleared_release = cleared_release and apex_gain_after_release >= float(
        config.get("minimum_apex_gain_after_release", 0.0)
    )
    cleared_release = cleared_release and release_elevation_deg >= float(
        config.get("minimum_release_elevation_deg", -90.0)
    )
    cleared_release = cleared_release and release_elevation_deg <= float(
        config.get("maximum_release_elevation_deg", 90.0)
    )
    if strict and not cleared_release:
        return ScoreResult(failure_score, False, False, 0.0, 0.0, max_height, 0.0,
                           _base_displacement(path, base_guids, peak=True), None, len(rows),
                           float(times[release_index]), release_speed,
                           release_elevation_deg, apex_gain_after_release)

    landing_index = None
    if cleared_release:
        for index in range(max(apex + 1, release_index + 1), len(rows)):
            if positions[index, 1] <= landing_height:
                landing_index = index
                break
        # Barren Expanse is not perfectly represented by one global Y plane,
        # and a shattered Boulder target can freeze slightly above that plane.
        # Treat the first sustained post-descent rest as impact, without using
        # later rolling displacement as range.
        if landing_index is None:
            rest_speed = float(config.get("rest_landing_speed", 0.5))
            rest_samples = max(2, int(config.get("rest_landing_samples", 3)))
            maximum_landing_height = float(config.get("maximum_landing_height", 2.0))
            step_dt = np.diff(times)
            step_distance = np.linalg.norm(np.diff(positions, axis=0), axis=1)
            step_speed = np.divide(
                step_distance, step_dt,
                out=np.full_like(step_distance, np.inf), where=step_dt > 1e-9,
            )
            start = max(apex + 1, release_index + 1)
            for index in range(start, len(rows) - rest_samples):
                if positions[index, 1] > maximum_landing_height:
                    continue
                if np.all(step_speed[index:index + rest_samples] <= rest_speed):
                    landing_index = index
                    break
    landed = landing_index is not None
    endpoint = positions[landing_index if landed else -1]
    delta = endpoint[[0, 2]] - positions[release_index, [0, 2]]
    direction = np.asarray(config.get("forward_direction", [1.0, 0.0]), dtype=float)
    if direction.shape != (2,) or not np.all(np.isfinite(direction)) or np.linalg.norm(direction) <= 1e-12:
        raise ValueError("scoring.forward_direction must contain two finite, nonzero XZ values.")
    direction /= np.linalg.norm(direction)
    lateral_axis = np.array([-direction[1], direction[0]])
    forward_range = float(np.dot(delta, direction))
    lateral_error = abs(float(np.dot(delta, lateral_axis)))
    base_displacement = _base_displacement(path, base_guids, peak=strict)
    landing_time = float(times[landing_index]) if landed else None
    flight_time = (landing_time if landed else float(times[-1])) - float(times[release_index])
    horizontal_range = float(np.linalg.norm(delta))
    launched = (
        release_verified
        and cleared_release
        and flight_time >= float(config.get("minimum_flight_time", 0.0))
        and horizontal_range >= float(config.get("minimum_horizontal_range", 0.0))
    )

    if not launched or (strict and (
        not landed or base_displacement > float(config.get("maximum_base_displacement", math.inf))
    )):
        score = failure_score
    else:
        score = forward_range
        score += float(config.get("apex_gain_reward", 0.0)) * apex_gain_after_release
        score -= float(config.get("lateral_penalty", 0.5)) * lateral_error
        score -= float(config.get("base_penalty", 2.0)) * base_displacement
        if not landed:
            score -= float(config.get("not_landed_penalty", 10.0))
    return ScoreResult(
        float(score), launched, landed, forward_range, lateral_error, max_height,
        float(flight_time), base_displacement, landing_time, len(rows),
        float(times[release_index]) if strict and release_verified else None,
        release_speed, release_elevation_deg, apex_gain_after_release,
    )
