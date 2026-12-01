"""Validated experiment configuration and candidate-plan rendering."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Literal

SCHEMA = "buildarena.catapult_search.v1"
PLAN_SCHEMA = "buildarena.catapult_plan.v1"


@dataclass(frozen=True)
class ParameterSpec:
    name: str
    minimum: float
    maximum: float
    kind: Literal["float", "int"] = "float"

    def __post_init__(self) -> None:
        if not self.name or not self.name.isidentifier():
            raise ValueError(f"Invalid parameter name {self.name!r}.")
        if self.kind not in ("float", "int"):
            raise ValueError(f"Parameter {self.name!r} has unsupported kind {self.kind!r}.")
        if not all(math.isfinite(value) for value in (self.minimum, self.maximum)):
            raise ValueError(f"Parameter {self.name!r} bounds must be finite.")
        if self.minimum >= self.maximum:
            raise ValueError(f"Parameter {self.name!r} requires minimum < maximum.")

    def from_unit(self, value: float) -> float | int:
        value = min(1.0, max(0.0, float(value)))
        physical = self.minimum + value * (self.maximum - self.minimum)
        return int(round(physical)) if self.kind == "int" else float(physical)

    def to_unit(self, value: float) -> float:
        return min(1.0, max(0.0, (float(value) - self.minimum) / (self.maximum - self.minimum)))


@dataclass(frozen=True)
class Experiment:
    path: Path
    machine: Path
    projectile_guid: str
    base_guids: tuple[str, ...]
    holder_guid: str | None
    duration: float
    sandbox: str
    parameters: tuple[ParameterSpec, ...]
    plan: dict[str, Any]
    scoring: dict[str, Any]
    simulation: dict[str, Any]

    @property
    def tracked_guids(self) -> tuple[str, ...]:
        values = (self.projectile_guid, *self.base_guids)
        if self.holder_guid:
            values += (self.holder_guid,)
        feedback_tracks = self.simulation.get("feedback_tracks", {})
        if isinstance(feedback_tracks, dict):
            values += tuple(str(guid) for guid in feedback_tracks)
        return tuple(dict.fromkeys(value.lower() for value in values))

    def decode(self, unit_values: list[float]) -> dict[str, float | int]:
        if len(unit_values) != len(self.parameters):
            raise ValueError(f"Expected {len(self.parameters)} normalized values, got {len(unit_values)}.")
        return {spec.name: spec.from_unit(value) for spec, value in zip(self.parameters, unit_values, strict=True)}

    def render_plan(self, candidate: dict[str, float | int]) -> dict[str, Any]:
        expected = {spec.name for spec in self.parameters}
        if set(candidate) != expected:
            raise ValueError(
                f"Candidate parameters differ from configuration: missing={sorted(expected - set(candidate))}, "
                f"extra={sorted(set(candidate) - expected)}."
            )
        for spec in self.parameters:
            value = candidate[spec.name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"Candidate parameter {spec.name!r} must be a finite number.")
            if not spec.minimum <= float(value) <= spec.maximum:
                raise ValueError(
                    f"Candidate parameter {spec.name!r}={value} is outside "
                    f"[{spec.minimum}, {spec.maximum}]."
                )
        plan = _resolve(self.plan, candidate)
        if not isinstance(plan, dict):
            raise ValueError("Plan must resolve to an object.")
        sliders = plan.get("sliders", ())
        events = plan.get("events", ())
        if not isinstance(sliders, list) or not isinstance(events, list):
            raise ValueError("Plan sliders and events must be arrays.")
        for index, slider in enumerate(sliders):
            try:
                value = float(slider["value"])
                block, name = str(slider["block"]).strip(), str(slider["name"]).strip()
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid slider at index {index}.") from exc
            if not block or not name or not math.isfinite(value):
                raise ValueError(f"Invalid slider at index {index}.")
        for index, event in enumerate(events):
            try:
                time = float(event["time"])
                value = float(event.get("value", 1.0))
                block = str(event["block"]).strip()
                channel = str(event["channel"]).strip()
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid event at index {index}.") from exc
            if not block or not channel or not all(math.isfinite(item) for item in (time, value)):
                raise ValueError(f"Invalid event at index {index}.")
            if not 0 <= time <= self.duration:
                raise ValueError(
                    f"Event {index} time {time} is outside the experiment duration [0, {self.duration}]."
                )
        return {"schema": PLAN_SCHEMA, "duration": self.duration, **plan}


def _guid(value: Any, label: str) -> str:
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError(f"{label} must not be empty.")
    return text


def _resolve(value: Any, candidate: dict[str, float | int]) -> Any:
    if isinstance(value, dict):
        if set(value) == {"parameter"}:
            name = str(value["parameter"])
            if name not in candidate:
                raise ValueError(f"Plan references unknown parameter {name!r}.")
            return candidate[name]
        return {key: _resolve(item, candidate) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, candidate) for item in value]
    return value


def load_experiment(path: str | Path, *, require_machine: bool = True) -> Experiment:
    path = Path(path).resolve()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema") != SCHEMA:
        raise ValueError(f"Expected schema {SCHEMA!r}, got {raw.get('schema')!r}.")
    machine = Path(raw["machine"])
    if not machine.is_absolute():
        machine = (path.parent / machine).resolve()
    if require_machine and not machine.is_file():
        raise FileNotFoundError(f"Catapult machine does not exist: {machine}")

    parameters = tuple(
        ParameterSpec(
            name=str(item["name"]),
            minimum=float(item["min"]),
            maximum=float(item["max"]),
            kind=str(item.get("kind", "float")),
        )
        for item in raw.get("parameters", ())
    )
    names = [spec.name for spec in parameters]
    if not parameters:
        raise ValueError("At least one parameter is required.")
    if len(names) != len(set(names)):
        raise ValueError("Parameter names must be unique.")

    duration = float(raw.get("duration", 10.0))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("duration must be positive and finite.")
    base_guids = tuple(_guid(value, "base_guid") for value in raw.get("base_guids", ()))
    if not base_guids:
        raise ValueError("At least one base_guid is required to measure frame movement.")
    holder = raw.get("holder_guid")
    scoring = dict(raw.get("scoring") or {})
    if "holder_separation" in scoring and not holder:
        raise ValueError("holder_guid is required when scoring.holder_separation is set.")
    simulation = dict(raw.get("simulation") or {})
    feedback_tracks = simulation.get("feedback_tracks", {})
    if not isinstance(feedback_tracks, dict):
        raise ValueError("simulation.feedback_tracks must be an object")
    if any(not str(guid).strip() or not isinstance(fields, list) or not fields
           for guid, fields in feedback_tracks.items()):
        raise ValueError("Each feedback track needs a GUID and nonempty quantity list")
    experiment = Experiment(
        path=path,
        machine=machine,
        projectile_guid=_guid(raw.get("projectile_guid"), "projectile_guid"),
        base_guids=base_guids,
        holder_guid=_guid(holder, "holder_guid") if holder else None,
        duration=duration,
        sandbox=str(raw.get("sandbox", "BARREN EXPANSE")),
        parameters=parameters,
        plan=dict(raw.get("plan") or {}),
        scoring=scoring,
        simulation=simulation,
    )
    # Resolve a midpoint candidate now so invalid references fail before a game is launched.
    experiment.render_plan(experiment.decode([0.5] * len(parameters)))
    return experiment
