"""Run the Planner / Builder / Fixer / Improver workflow over native search templates."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
import sqlite3
import sys
import xml.etree.ElementTree as ET

from control.controller_sdk.protocol import atomic_write_json as save
from . import BuildRejected, Evaluation, RunFailed, run_cma_search


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def symbol(spec):
    module, name = spec.rsplit(":", 1)
    if module.endswith(".py"):
        path = Path(module).resolve(strict=True)
        definition = spec_from_file_location("workflow_" + sha256(str(path).encode()).hexdigest(), path)
        obj = module_from_spec(definition)
        sys.modules[definition.name] = obj
        definition.loader.exec_module(obj)
    else:
        obj = import_module(module)
    for part in name.split("."):
        obj = getattr(obj, part)
    return obj


class AwaitingReply(Exception):
    pass


def ask(folder, role, payload, adapter):
    request = {"role": role, **payload}
    request["request_id"] = digest(request)
    path = folder / "request.json"
    save(path, request)
    reply = folder / "reply.json"
    if not reply.exists():
        if not adapter:
            raise AwaitingReply(str(path))
        answer = symbol(adapter)(request, folder)
        save(reply, {"request_id": request["request_id"], "answer": answer})
    response = read(reply)
    if response["request_id"] != request["request_id"]:
        raise ValueError(f"Reply belongs to another request: {reply}")
    return response["answer"]


def artifact(path):
    path = Path(path).resolve(strict=True)
    return {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()}


RULES = {"tipping", "initial_intersections", "first_obstruction", "over_limit"}


def inspect(machine, controller, folder, task, checks):
    from buildarena.offline_physics import assess
    blocks = ET.parse(machine).findall("./Blocks/Block")
    illegal = sorted({int(b.attrib["id"]) for b in blocks} - set(task["allowed_blocks"]))
    issues = []
    if illegal or not blocks:
        issues.append({"rule": "allowed_blocks", "ids": illegal, "count": len(blocks)})
    reports = {}
    observed = set(task.get("observe", [])) | set(checks)
    for kind, rules in (("stability", {"tipping"}), ("collision", {"initial_intersections", "first_obstruction"}),
                        ("structure", {"over_limit"})):
        selected = rules.intersection(checks)
        if illegal or not blocks or not observed.intersection(rules):
            continue
        options = dict(task.get("physics", {}))
        if kind == "stability":
            options = {k: v for k, v in options.items() if k == "ground_y"}
        elif controller.suffix.lower() == ".json" and read(controller).get("schema") == "buildarena.control_timeline.v2":
            options["timeline"] = controller
        report = assess(machine, kind, **options)
        reports[kind] = report
        for rule in sorted(selected):
            if rule == "tipping":
                findings = [s for s in report.get("component_stability", [report["stability"]])
                            if s["status"] == "tipping"]
            elif rule == "over_limit":
                findings = [c for c in report["connections"] if c["status"] == rule
                            or c.get("resting_load", {}).get("status") == rule]
            else:
                findings = report[rule]
            if findings:
                issues.append({"rule": rule, "evidence": findings})
    save(folder / "static.json", {"issues": issues, "reports": reports})
    if issues:
        raise BuildRejected(json.dumps(issues))


def inspect_and_score(machine, controller, folder, task, checks):
    machine, controller = Path(machine), Path(controller)
    inspect(machine, controller, folder, task, checks)
    result = symbol(task["scorer"])(machine, controller, folder)
    if not isinstance(result, Evaluation) or not math.isfinite(result.score):
        raise ValueError("Task scorer must return a finite Evaluation")
    metrics = dict(result.metrics)
    simulation = folder / "simulation"
    if task.get("tracks") or task.get("render"):
        prepared = list(simulation.glob("*_prepared.bsg"))
        if len(prepared) != 1 or not (simulation / "telemetry.csv").is_file():
            raise RunFailed("Missing candidate telemetry or matching prepared BSG for trajectory feedback")
        if task.get("tracks"):
            from buildarena.telemetry_tracks import extract_tracks
            metrics["telemetry_tracks"] = extract_tracks(simulation / "telemetry.csv", task["tracks"], prepared[0])
        if task.get("render"):
            from scripts.analyze_trial_recording import analyze_recording
            report = analyze_recording(simulation, machine_bsg=prepared[0], motion_metrics=metrics)
            metrics["recording"] = {"status": report["status"], "path": str(simulation / "trajectory/analysis.json")}
    save(folder / "artifacts.json", {"machine": artifact(machine), "controller": artifact(controller)})
    return Evaluation(result.score, metrics)


def run_candidate(job):
    folder, task, slot, adapter = job
    done = folder / "feedback.json"
    if done.exists():
        return read(done)
    context = {"task": task, "slot": slot, "candidate": folder.name}
    failure = None
    try:
        for revision in range(task.get("max_repairs", 1) + 1):
            stage = folder / f"revision-{revision}"
            role = "fixer" if revision or slot.get("action") == "repair" else "builder"
            refused = stage / "rejected.json"
            if refused.exists():
                failure = read(refused)
                design = failure["design"]
                continue
            design = ask(stage / role, role, {**context, "previous_failure": failure}, adapter)
            baseline_dir = stage / "baseline"
            baseline_dir.mkdir(parents=True, exist_ok=True)
            handoff = stage / "handoff.json"
            try:
                if design["template"].endswith(".json"):
                    from .history_template import from_history
                    source = from_history(design["template"], symbol(task["scorer"]))
                else:
                    source = symbol(design["template"])
                space = dict(source.space)
                for key, value in design.get("params", {}).items():
                    space[key] = replace(space[key], default=value)
                params = {k: p.default for k, p in space.items()}
                identity = {"task": digest(task), "template": design["template"], "key": source.key, "params": params}

                def evaluate(machine, controller, folder):
                    return inspect_and_score(machine, controller, folder, task, slot["checks"])

                template = replace(source, space=space, evaluate=evaluate)
                if handoff.exists() or design.get("handoff"):
                    receipt = read(handoff if handoff.exists() else design["handoff"])
                    if receipt["identity"] != identity:
                        raise ValueError("Handoff task, template or parameters differ")
                    for key in ("machine", "controller"):
                        if artifact(receipt[key]["path"]) != receipt[key]:
                            raise ValueError(f"Handoff {key} hash differs")
                    if type(receipt["score"]) not in (float, int) or not math.isfinite(receipt["score"]):
                        raise ValueError("Invalid handoff score")
                    if not isinstance(receipt["metrics"], dict):
                        raise ValueError("Invalid handoff metrics")
                    if not handoff.exists():
                        inspect(Path(receipt["machine"]["path"]), Path(receipt["controller"]["path"]),
                                baseline_dir, task, slot["checks"])
                        save(handoff, receipt)
                else:
                    machine = template.build({k[7:]: v for k, v in params.items() if k.startswith("design.")}, baseline_dir)
                    control = template.control({k[8:]: v for k, v in params.items() if k.startswith("control.")},
                                               machine, baseline_dir)
                    result = evaluate(machine, control, baseline_dir)
                    receipt = {"identity": identity, **read(baseline_dir / "artifacts.json"), **asdict(result)}
                    save(handoff, receipt)
                break
            except BuildRejected as exc:
                failure = {"reason": str(exc), "design": design, "directory": str(baseline_dir)}
                save(refused, failure)
        else:
            raise BuildRejected(failure["reason"])
        decision = ask(stage / "improver", "improver", {**context, "space": {k: asdict(p) for k, p in space.items()},
                       "baseline": receipt, "static": str(baseline_dir / "static.json")}, adapter)
        winner = receipt
        winner_dir = baseline_dir
        history = None
        stop = "baseline_only"
        if decision["vary"]:
            output = stage / "search"
            result = run_cma_search(replace(template, key=digest(receipt)), output,
                                    vary=decision["vary"], baseline=Evaluation(receipt["score"], receipt["metrics"]),
                                    **task["cma"])
            best = result["best"]
            stop = result["stop"]
            history = str(output / "search.json")
            if best["id"] != 1:
                trial = output / f"trial-{best['id']:05d}"
                winner_dir = trial
                winner = {"identity": {**identity, "params": best["params"]}, **read(trial / "artifacts.json"),
                          "score": best["score"], "metrics": best["metrics"]}
        best_file = stage / "best.json"
        save(best_file, winner)
        feedback = {"status": stop, "score": winner["score"], "gain": winner["score"] - receipt["score"],
                    "best": str(best_file), "metrics": winner["metrics"], "search": history,
                    "static": str(winner_dir / "static.json"), "repairs": revision}
    except AwaitingReply as exc:
        return {"pending": str(exc)}
    except (BuildRejected, RunFailed) as exc:
        feedback = {"status": "build_rejected" if isinstance(exc, BuildRejected) else "run_error",
                    "reason": str(exc), "metrics": getattr(exc, "metrics", None) or {},
                    "design": design, "directory": str(stage)}
    feedback.update(candidate=folder.name, slot={k: v for k, v in slot.items() if k != "parent_feedback"})
    save(done, feedback)
    return feedback


def run(task, output, adapter=None, workers=1):
    for key in ("population", "rounds"):
        if type(task[key]) is not int or task[key] < 1:
            raise ValueError(f"Expected positive {key}")
    if workers < 1 or task.get("max_repairs", 1) < 0 or not task["allowed_blocks"]:
        raise ValueError("Invalid workers, repair budget or block palette")
    if set(task.get("observe", [])) - RULES:
        raise ValueError("Unknown observation rule")
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "workflow.sqlite", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        config = root / "task.json"
        if config.exists() and read(config) != task:
            raise ValueError("Task changed; use a new experiment directory")
        save(config, task)
        archive = []
        for number in range(1, task["rounds"] + 1):
            directory = root / f"round-{number:03d}"
            count = task["population"]
            parents = {row["candidate"]: row for row in archive}
            variants = count // 2 if parents else 0
            try:
                plan = ask(directory / "planner", "planner", {"task": task, "round": number, "feedback": archive,
                           "explore": count - variants, "variants": variants}, adapter)
            except AwaitingReply as exc:
                return {"status": "awaiting_reply", "requests": [str(exc)]}
            slots = plan["slots"]
            if len(slots) != count or sum(s.get("parent") is not None for s in slots) != variants:
                raise ValueError("Planner must fill the declared exploration and variant slots")
            jobs = []
            for i, s in enumerate(slots, 1):
                if set(s["checks"]) - RULES or not isinstance(s["brief"], str):
                    raise ValueError("Invalid Planner brief or check name")
                if s.get("action") == "repair" and s.get("parent") is None:
                    raise ValueError("Repair slots require a parent")
                parent = parents[s["parent"]] if s.get("parent") is not None else None
                jobs.append((directory / f"r{number:03d}-{i:03d}", task, {**s, "parent_feedback": parent}, adapter))
            committed = directory / "plan.json"
            if committed.exists() and read(committed) != plan:
                raise ValueError("Planner changed a dispatched round; use a new directory")
            save(committed, plan)
            if workers == 1:
                rows = list(map(run_candidate, jobs))
            else:
                with ProcessPoolExecutor(max_workers=min(workers, count)) as pool:
                    rows = list(pool.map(run_candidate, jobs))
            pending = [row["pending"] for row in rows if "pending" in row]
            if pending:
                return {"status": "awaiting_reply", "requests": pending}
            archive.extend(rows)
            save(directory / "feedback.json", {"candidates": rows})
        best = max((row for row in archive if "score" in row), key=lambda row: row["score"], default=None)
        summary = {"status": "complete", "best": best, "candidates": archive}
        save(root / "summary.json", summary)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--adapter", help="Importable module:function answering role requests")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    result = run(read(args.task), args.out, args.adapter, args.workers)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
