"""Budgeted, resumable parameter search over a machine template."""

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
from itertools import islice
import math
from pathlib import Path
from random import Random
import sqlite3
from typing import Any

from control.controller_sdk.protocol import atomic_write_json
from .sampling import Parameter, candidates, resolve_policy
from .chat import request_advice, read_policy
from .cma import CMAES

__all__ = [
    "Parameter", "Template", "Evaluation", "BuildRejected", "RunFailed",
    "run_batch", "run_search", "run_cma_batch", "run_cma_search",
]

# Each concurrent evaluator passes its own wave width to the regular simulate() API.
_simulation_width = ContextVar("buildarena_simulation_width", default=1)
_simulation_feedback = ContextVar("buildarena_simulation_feedback", default=None)


class BuildRejected(Exception):
    """This parameter combination did not produce an admissible machine."""


class RunFailed(Exception):
    """A known runner or telemetry failure; this trial has no objective value."""

    def __init__(self, message, *, metrics=None):
        super().__init__(message)
        self.metrics = metrics


@dataclass(frozen=True)
class Evaluation:
    score: float
    metrics: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Template:
    key: str
    space: Mapping[str, Parameter]
    build: Callable[[dict, Path], Any]
    control: Callable[[dict, Any, Path], Any]
    evaluate: Callable[[Any, Any, Path], Evaluation]


def _context(state, budget):
    trials = state["trials"]
    valid = (t for t in trials if t["status"] == "ok")
    best = max(valid, key=lambda t: t["score"], default=None)
    return {**state, "best": best, "remaining": max(0, budget - len(trials))}


def _prepare(template, params, folder):
    design = {k[7:]: v for k, v in params.items() if k.startswith("design.")}
    control = {k[8:]: v for k, v in params.items() if k.startswith("control.")}
    machine = template.build(design, folder)
    return machine, template.control(control, machine, folder)


def _score(template, machine, controller, folder, width):
    token = _simulation_width.set(width)
    feedback = {}
    feedback_token = _simulation_feedback.set(feedback)
    try:
        result = template.evaluate(machine, controller, folder)
    except RunFailed as exc:
        if feedback:
            exc.metrics = {**(exc.metrics or {}), **feedback}
        raise
    finally:
        _simulation_feedback.reset(feedback_token)
        _simulation_width.reset(token)
    if not isinstance(result, Evaluation) or type(result.score) not in (int, float):
        raise TypeError("evaluate must return Evaluation with a numeric score")
    if not math.isfinite(result.score) or not isinstance(result.metrics, dict):
        raise ValueError("Expected a finite score and a JSON metrics object")
    json.dumps(result.metrics, allow_nan=False)
    return dict(status="ok", score=result.score, metrics={**result.metrics, **feedback})


def _evaluate_wave(template, selected, root, state, batch, checkpoint):
    ready = []
    errors = []

    def failed(trial, exc):
        if isinstance(exc, BuildRejected):
            trial.update(status="build_rejected", error=str(exc))
        elif isinstance(exc, RunFailed):
            trial.update(status="run_error", error=str(exc))
            if exc.metrics is not None:
                trial["metrics"] = exc.metrics
        else:
            trial.update(status="error", error=f"{type(exc).__name__}: {exc}")
            errors.append(exc)
        checkpoint()

    # Build sequentially: templates may use shared authoring state. Only evaluate
    # independent, fully prepared artifacts concurrently.
    for params, source in selected:
        number = len(state["trials"]) + 1
        trial = dict(id=number, batch=batch, params=params, policy=source, status="running")
        if "generation" in source:
            trial["generation"] = source["generation"]
        state["trials"].append(trial)
        checkpoint()
        folder = root / f"trial-{number:05d}"
        try:
            folder.mkdir()
            machine, controller = _prepare(template, params, folder)
            ready.append((trial, machine, controller, folder))
        except Exception as exc:
            failed(trial, exc)

    width = len(ready)
    if width == 1:
        trial, machine, controller, folder = ready[0]
        try:
            trial.update(_score(template, machine, controller, folder, width))
        except Exception as exc:
            failed(trial, exc)
        else:
            checkpoint()
    elif width > 1:
        with ThreadPoolExecutor(max_workers=width) as pool:
            pending = {pool.submit(_score, template, m, c, folder, width): trial
                       for trial, m, c, folder in ready}
            for future in as_completed(pending):
                trial = pending[future]
                try:
                    trial.update(future.result())
                except Exception as exc:
                    failed(trial, exc)
                else:
                    checkpoint()
    if errors:
        raise errors[0]


def run_batch(template: Template, output, *, budget: int, batch_size: int = 4,
              simulation_batch_size: int = 1, seed: int = 0, policy: dict | None = None,
              should_consult: Callable[[dict], bool] | None = None,
              suggest: Callable[[dict], dict | None] | None = None,
              chat: bool = False, reply: dict | None = None) -> dict:
    """Run at most one batch; subsequent calls with the same output resume it."""
    if any(type(n) is not int or n < 1 for n in (budget, batch_size, simulation_batch_size)):
        raise ValueError("budget, batch_size and simulation_batch_size must be positive integers")
    if type(seed) is not int or not template.key or not template.space:
        raise ValueError("Expected an integer seed, template key and nonempty space")
    if chat and suggest is not None:
        raise ValueError("chat delivers advice through reply; omit suggest")
    if reply is not None and (not chat or policy is not None):
        raise ValueError("Use reply with chat=True and omit policy")
    if not chat and (should_consult is None) != (suggest is None):
        raise ValueError("Supply should_consult and suggest together")
    for name in template.space:
        if not isinstance(name, str) or not name.startswith(("design.", "control.")) or not name.split(".", 1)[1].isidentifier():
            raise ValueError(f"Expected design.<name> or control.<name>, got {name!r}")
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    # A transaction on a separate lock DB survives atomic checkpoint rewrites.
    # The OS releases it if the evaluator or agent process terminates.
    with closing(sqlite3.connect(root / "writer.sqlite", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        path = root / "search.json"
        space = dict(sorted(template.space.items()))
        signature = {k: {**asdict(v), "values": list(v.values)} for k, v in space.items()}
        identity = dict(version=1, template=template.key, space=signature, seed=seed)
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if any(state.get(k) != v for k, v in identity.items()):
                raise ValueError("Template, space or seed differs from this search directory")
        else:
            state = {**identity, "policy": {"operator": "sample_global"}, "trials": []}
        trials = state["trials"]
        interrupted = [t for t in trials if t["status"] == "running"]
        for trial in interrupted:
            trial.update(status="interrupted", error="Previous worker stopped before recording a result")
        if interrupted:
            atomic_write_json(path, state, durable=True)
        context = _context(state, budget)
        pending = state.get("advice_request")
        if reply is not None:
            policy = read_policy(reply, pending)
        if not context["remaining"]:
            return {**context, "added": 0, "stop": "budget"}
        if pending and reply is None:
            return {**context, "added": 0, "stop": "awaiting_advice"}
        if not chat and policy is None and should_consult is not None and should_consult(deepcopy(context)):
            policy = suggest(deepcopy(context))
        rule, base = resolve_policy(state["policy"] if policy is None else policy, space, trials)
        if pending:
            del state["advice_request"]
        if rule["operator"] != "repeat":
            state["policy"] = rule
        atomic_write_json(path, state, durable=True)
        start = len(trials)
        limit = min(start + batch_size, budget)
        batch = trials[-1]["batch"] + 1 if trials else 1
        rng = Random(f"{seed}:{start}")
        seen = {tuple(t["params"][k] for k in space) for t in trials}

        def proposals():
            if not trials:
                defaults = {k: p.default for k, p in space.items()}
                seen.add(tuple(defaults.values()))
                yield defaults, {"operator": "baseline"}
            for params in candidates(rule, space, base, rng):
                key = tuple(params[k] for k in space)
                if rule["operator"] != "repeat" and key in seen:
                    continue
                seen.add(key)
                yield params, rule

        def checkpoint():
            atomic_write_json(path, state, durable=True)

        selected = islice(proposals(), limit - start)
        while wave := list(islice(selected, simulation_batch_size)):
            _evaluate_wave(template, wave, root, state, batch, checkpoint)
        stop = "scope_exhausted"
        if len(trials) >= budget:
            stop = "budget"
        elif len(trials) == limit and rule["operator"] != "repeat":
            stop = "batch_complete"
        if chat and stop != "budget":
            if len(seen) == math.prod(len(p.values) for p in space.values()):
                stop = "space_exhausted"
            elif stop == "scope_exhausted" or should_consult is None or should_consult(deepcopy(_context(state, budget))):
                reason = stop if stop == "scope_exhausted" or should_consult is None else "consult_condition"
                state["advice_request"] = request_advice(root, _context(state, budget), reason)
                checkpoint()
                stop = "awaiting_advice"
        return {**_context(state, budget), "added": len(trials) - start, "stop": stop}


def run_search(template: Template, output, *, budget: int, batch_size: int = 4,
               simulation_batch_size: int = 1, seed: int = 0, policy: dict | None = None,
               should_consult=None, suggest=None, chat: bool = False, reply: dict | None = None):
    """Continue across batches until the budget or the active policy's scope is exhausted."""
    while True:
        result = run_batch(template, output, budget=budget, batch_size=batch_size, seed=seed,
                           simulation_batch_size=simulation_batch_size,
                           policy=policy, should_consult=should_consult, suggest=suggest,
                           chat=chat, reply=reply)
        policy = None  # An explicit first policy becomes the persisted policy.
        reply = None
        if result["stop"] != "batch_complete":
            return result


def _cma_configuration(space, vary, population_size, initial_sigma):
    if not isinstance(vary, (list, tuple)) or not vary or len(set(vary)) != len(vary):
        raise ValueError("CMA-ES vary must explicitly list distinct parameter names")
    unknown = set(vary) - space.keys()
    if unknown:
        raise ValueError(f"Unknown CMA-ES parameters: {sorted(unknown)}")
    for name in vary:
        parameter = space[name]
        if not parameter.ordered or len(parameter.values) < 2:
            raise ValueError(f"CMA-ES parameter {name!r} must be an ordered grid")
        if any(type(value) not in (int, float) or isinstance(value, bool)
               for value in parameter.values):
            raise ValueError(f"CMA-ES parameter {name!r} must contain only numbers")
    anchor = {name: parameter.default for name, parameter in space.items()}
    mean = [space[name].values.index(anchor[name]) / (len(space[name].values) - 1) for name in vary]
    optimizer = CMAES.create(
        mean, population_size=population_size, initial_sigma=initial_sigma,
    )
    return anchor, optimizer


def _decode_cma(space, vary, anchor, point):
    candidate = dict(anchor)
    for name, unit in zip(vary, point, strict=True):
        values = space[name].values
        index = round(min(1.0, max(0.0, float(unit))) * (len(values) - 1))
        candidate[name] = values[index]
    return candidate


def run_cma_batch(template: Template, output, *, generations: int, vary,
                  population_size: int | None = None, simulation_batch_size: int = 1,
                  seed: int = 0, initial_sigma: float = 0.25,
                  baseline: Evaluation | None = None) -> dict:
    """Validate the default fixed model, then run at most one CMA-ES generation.

    ``vary`` is deliberately explicit: ordered structural integers are not
    automatically assumed to be appropriate continuous optimization knobs.
    Known build and run failures are recorded without a score.  A generation
    containing failures returns control to the caller so an Agent can inspect
    the trial artifacts before continuing.
    """
    if type(generations) is not int or generations < 1:
        raise ValueError("generations must be a positive integer")
    if type(simulation_batch_size) is not int or simulation_batch_size < 1:
        raise ValueError("simulation_batch_size must be a positive integer")
    if type(seed) is not int or not template.key or not template.space:
        raise ValueError("Expected an integer seed, template key and nonempty space")
    for name in template.space:
        if (not isinstance(name, str) or not name.startswith(("design.", "control."))
                or not name.split(".", 1)[1].isidentifier()):
            raise ValueError(f"Expected design.<name> or control.<name>, got {name!r}")

    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "writer.sqlite", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        path = root / "search.json"
        space = dict(sorted(template.space.items()))
        anchor, initial = _cma_configuration(
            space, vary, population_size, initial_sigma,
        )
        signature = {k: {**asdict(v), "values": list(v.values)} for k, v in space.items()}
        config = {
            "vary": list(vary), "population": initial.population,
            "initial_sigma": float(initial_sigma),
        }
        identity = {
            "version": 2, "algorithm": "cma-es", "template": template.key,
            "space": signature, "seed": seed, "cma_config": config,
        }
        if baseline is not None:
            if type(baseline.score) not in (int, float) or not isinstance(baseline.metrics, dict):
                raise ValueError("Expected a numeric baseline score and a metrics object")
            identity["baseline"] = json.loads(json.dumps(asdict(baseline), allow_nan=False))
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if ("baseline" in state) != (baseline is not None) or any(
                state.get(key) != value for key, value in identity.items()
            ):
                raise ValueError("Template, space, seed or CMA-ES configuration differs from this directory")
        else:
            state = {
                **identity, "policy": {"operator": "cma_es", "vary": list(vary)},
                "anchor": anchor, "optimizer": initial.as_dict(),
                "requested_generations": generations, "trials": [],
            }
        state["requested_generations"] = max(
            int(state.get("requested_generations", 0)), generations,
        )
        trials = state["trials"]
        interrupted = [trial for trial in trials if trial["status"] == "running"]
        for trial in interrupted:
            trial.update(status="interrupted", error="Previous worker stopped before recording a result")

        def checkpoint():
            atomic_write_json(path, state, durable=True)

        if interrupted:
            checkpoint()
        total_budget = 1 + generations * initial.population
        if not trials:
            policy = {"operator": "cma_validation", "generation": -1}
            if baseline is None:
                _evaluate_wave(template, [(anchor, policy)], root, state, 1, checkpoint)
            else:
                trials.append(dict(id=1, batch=1, params=anchor, policy=policy, generation=-1,
                                   source="handoff", status="ok", **identity["baseline"]))
                checkpoint()
            valid = state["trials"][-1]["status"] == "ok"
            stop = "validation_complete" if valid else "validation_failed"
            return {
                **_context(state, total_budget), "added": 1, "stop": stop,
                "needs_agent": not valid,
            }

        validation = trials[0]
        if validation["policy"].get("operator") != "cma_validation" or validation["status"] != "ok":
            return {
                **_context(state, total_budget), "added": 0,
                "stop": "validation_failed", "needs_agent": True,
            }
        optimizer = CMAES.from_dict(state["optimizer"])
        if optimizer.generation >= generations:
            return {
                **_context(state, total_budget), "added": 0,
                "stop": "generations", "needs_agent": False,
            }

        points = optimizer.ask(seed)
        generation = optimizer.generation
        selected = [
            (
                _decode_cma(space, vary, state["anchor"], point),
                {"operator": "cma_es", "generation": generation, "point": point.tolist()},
            )
            for point in points
        ]
        start = len(trials)
        batch = generation + 2
        for offset in range(0, len(selected), simulation_batch_size):
            _evaluate_wave(
                template, selected[offset:offset + simulation_batch_size],
                root, state, batch, checkpoint,
            )
        added_trials = trials[start:]
        valid = [trial for trial in added_trials if trial["status"] == "ok"]
        if valid:
            optimizer.tell(
                [trial["policy"]["point"] for trial in valid],
                [trial["score"] for trial in valid],
            )
        else:
            optimizer.reject_generation()
        state["optimizer"] = optimizer.as_dict()
        checkpoint()
        failures = len(added_trials) - len(valid)
        if not valid:
            stop = "no_valid_candidates"
        elif failures:
            stop = "generation_complete_with_failures"
        elif optimizer.generation >= generations:
            stop = "generations"
        else:
            stop = "generation_complete"
        return {
            **_context(state, total_budget), "added": len(added_trials), "stop": stop,
            "generation": generation, "failures": failures,
            "needs_agent": bool(failures),
        }


def run_cma_search(template: Template, output, *, generations: int, vary,
                   population_size: int | None = None, simulation_batch_size: int = 1,
                   seed: int = 0, initial_sigma: float = 0.25,
                   baseline: Evaluation | None = None) -> dict:
    """Continue validated CMA-ES generations until completion or Agent intervention."""
    while True:
        result = run_cma_batch(
            template, output, generations=generations, vary=vary,
            population_size=population_size, simulation_batch_size=simulation_batch_size,
            seed=seed, initial_sigma=initial_sigma, baseline=baseline,
        )
        if result["stop"] not in {"validation_complete", "generation_complete"}:
            return result
