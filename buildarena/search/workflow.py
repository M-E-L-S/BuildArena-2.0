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
from . import BuildRejected, Evaluation, RunFailed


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


PLANNER_REPAIR_GUIDANCE = (
    "Before assigning checks, review the consequence of each named rule for this slot. "
    "A matching static finding blocks that revision before simulation: it gets no new score, "
    "trajectory, damage observation or keyframes for the Improver to verify. A blocked baseline "
    "goes to the Fixer up to the repair budget; a blocked CMA variant is recorded as build_rejected. "
    "Compare each proposed gate with the brief and any parent Improver evidence. If the behaviour "
    "could be intentional, beneficial, or needs simulation to judge, leave that rule out of checks. "
    "Rules listed in task.observe still produce a static report when omitted from checks. "
    "For each rule you keep, state in the slot brief why its finding warrants blocking this design "
    "before measuring it. An empty checks list is valid. The allowed-block constraint always applies."
)


def ask(folder, role, payload, adapter):
    request = {"role": role, **payload}
    request["request_id"] = digest(request)
    if role == "planner":
        request["repair_guidance"] = PLANNER_REPAIR_GUIDANCE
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
    files = {"machine": artifact(machine), "controller": artifact(controller)}
    if simulation.is_dir():
        files["simulation"] = str(simulation)
    save(folder / "artifacts.json", files)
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
                failed_run = stage / "baseline-run-error.json"
                if failed_run.exists():
                    receipt = read(failed_run)
                    if receipt["identity"] != identity:
                        raise ValueError("Failed baseline and proposed design differ")
                elif handoff.exists() or design.get("handoff"):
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
                    try:
                        result = evaluate(machine, control, baseline_dir)
                    except RunFailed as exc:
                        receipt = {"identity": identity, "status": "run_error", "error": str(exc),
                                   "metrics": exc.metrics or {}}
                        if (baseline_dir / "simulation").is_dir():
                            receipt["simulation"] = str(baseline_dir / "simulation")
                        save(failed_run, receipt)
                    else:
                        receipt = {"identity": identity, **read(baseline_dir / "artifacts.json"), **asdict(result)}
                        save(handoff, receipt)
                break
            except BuildRejected as exc:
                failure = {"reason": str(exc), "design": design, "directory": str(baseline_dir)}
                save(refused, failure)
        else:
            raise BuildRejected(failure["reason"])
        from .improver import improve
        feedback = improve(stage, context, template, receipt, adapter)
        feedback["repairs"] = revision
        if feedback["status"] == "run_error":
            feedback.update(design=design, directory=str(stage))
    except AwaitingReply as exc:
        return {"pending": str(exc)}
    except (BuildRejected, RunFailed) as exc:
        feedback = {"status": "build_rejected" if isinstance(exc, BuildRejected) else "run_error",
                    "reason": str(exc), "metrics": getattr(exc, "metrics", None) or {},
                    "design": design, "directory": str(stage)}
    feedback.update(candidate=folder.name, slot={k: v for k, v in slot.items() if k != "parent_feedback"})
    save(done, feedback)
    return feedback


def plan_round(directory, payload, adapter):
    return consult_with_reviews(directory / "planner", "planner", payload, payload["feedback"], adapter)[0]


def consult_with_reviews(folder, role, payload, archive, adapter):
    from .planner_review import review
    evidence = []
    while True:
        turn = folder if not evidence else folder / f"followup-{len(evidence):03d}"
        request = {**payload, "reviews": evidence} if evidence else payload
        answer = ask(turn, role, request, adapter)
        if "inspect" not in answer:
            return answer, evidence
        calls = answer["inspect"]
        if set(answer) != {"inspect"} or not isinstance(calls, list) or not calls:
            raise ValueError(f"{role} must submit inspection calls separately from its decision")
        for i, call in enumerate(calls):
            destination = turn / f"inspection-{i:03d}"
            destination.mkdir(exist_ok=True)
            record = destination / "result.json"
            if record.exists():
                result = read(record)
                if result["call"] != call:
                    raise ValueError("Inspection request changed after execution")
            else:
                result = {"call": call, "result": review(archive, call, destination)}
                save(record, result)
            evidence.append({**result, "evidence_id": str(record)} if role == "improver" else result)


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
                plan = plan_round(directory, {"task": task, "round": number, "feedback": archive,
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
