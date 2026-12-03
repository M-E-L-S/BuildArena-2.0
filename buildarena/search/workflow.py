"""Run the Planner / Builder / Fixer / Improver workflow over native search templates."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import json
from itertools import count
import math
import os
from pathlib import Path
import sqlite3
import sys
import traceback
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


def enabled_static_rules(task):
    return RULES.difference(task.get("disabled_static_rules", []))


def inspect(machine, controller, folder, task, checks):
    from buildarena.offline_physics import assess
    blocks = ET.parse(machine).findall("./Blocks/Block")
    illegal = sorted({int(b.attrib["id"]) for b in blocks} - set(task["allowed_blocks"]))
    issues = []
    if illegal or not blocks:
        issues.append({"rule": "allowed_blocks", "ids": illegal, "count": len(blocks)})
    reports = {}
    enabled = enabled_static_rules(task)
    checks = enabled.intersection(checks)
    observed = enabled.intersection(set(task.get("observe", [])) | checks)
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
        try:
            report = assess(machine, kind, **options)
        except (ValueError, KeyError, TypeError) as exc:
            if selected:
                raise BuildRejected(f"Cannot assess {kind}: {exc}") from exc
            reports[kind] = {"status": "inconclusive", "error": str(exc), "error_type": type(exc).__name__}
            continue
        reports[kind] = {key: value for key, value in report.items() if key not in rules or key in enabled}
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
    record_delivery = task.get("build_mode") == "interactive_mcp" or task.get("require_legal_delivery", False)
    delivery = folder / "legal_machine.json"
    def verified_delivery():
        record = read(delivery)
        for key in ("machine", "controller"):
            if artifact(record[key]["path"]) != record[key]:
                raise ValueError(f"Delivered {key} changed: {delivery}")
        return record

    if done.exists():
        if record_delivery and delivery.exists():
            verified_delivery()
        return read(done)
    context = {"task": task, "slot": slot, "candidate": folder.name}
    parent = slot.get("parent_feedback")
    snapshot = None
    if task.get("verify_parent_variants") and parent and parent.get("best"):
        from .parent_variant import snapshot_parent, verify_variant

        try:
            snapshot = snapshot_parent(folder, parent)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            feedback = {"candidate": folder.name, "status": "run_error",
                        "reason": f"Cannot protect parent {slot['parent']}: {exc}",
                        "slot": {k: v for k, v in slot.items() if k != "parent_feedback"}}
            save(done, feedback)
            return feedback
        context["parent_snapshot"] = snapshot
    failure = None
    try:
        budget = task.get("max_repairs", 1)
        for revision in count():
            if revision > budget:
                raise BuildRejected(failure["reason"])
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
                if "rejection" in design:
                    raise BuildRejected(design["rejection"])
                if design["template"].endswith(".json"):
                    from .history_template import from_history
                    validator = task.get("validate_machine")
                    source = from_history(design["template"], symbol(task["scorer"]),
                                          symbol(validator) if validator else None)
                else:
                    source = symbol(design["template"])
                space = dict(source.space)
                for key, value in design.get("params", {}).items():
                    space[key] = replace(space[key], default=value)
                params = {k: p.default for k, p in space.items()}
                identity = {"task": digest(task), "template": design["template"], "key": source.key, "params": params}

                def evaluate(machine, controller, folder):
                    if snapshot is not None:
                        verify_variant(snapshot, machine, controller, folder, identity, slot.get("change_target"))
                    return inspect_and_score(machine, controller, folder, task, slot["checks"])

                template = replace(source, space=space, evaluate=evaluate)
                failed_run = stage / "baseline-run-error.json"
                if failed_run.exists():
                    receipt = read(failed_run)
                    if receipt["identity"] != identity:
                        raise ValueError("Failed baseline and proposed design differ")
                elif handoff.exists() or (design.get("handoff") and not record_delivery):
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
                        # A measured trajectory outcome also proves the machine passed the
                        # task checks and ran, even when no distance can be awarded.
                        if record_delivery and (exc.metrics or {}).get("outcome") and not delivery.exists():
                            save(delivery, {"candidate": folder.name, "revision": revision,
                                            "machine": artifact(machine), "controller": artifact(control),
                                            "reason": str(exc), "metrics": exc.metrics,
                                            "static": str(baseline_dir / "static.json")})
                        receipt = {"identity": identity, "status": "run_error", "error": str(exc),
                                   "metrics": exc.metrics or {}}
                        if (baseline_dir / "simulation").is_dir():
                            receipt["simulation"] = str(baseline_dir / "simulation")
                        save(failed_run, receipt)
                    else:
                        receipt = {"identity": identity, **read(baseline_dir / "artifacts.json"), **asdict(result)}
                        save(handoff, receipt)
                if receipt.get("status") == "run_error":
                    outcome = receipt["metrics"].get("outcome")
                    if (task.get("repair_unscored_baseline") and revision < budget and outcome
                            and outcome not in ("missing_payload", "payload_tracking_ended")):
                        failure = {"reason": receipt["error"], "metrics": receipt["metrics"], "design": design,
                                   "directory": str(baseline_dir)}
                        save(refused, failure)
                        continue
                elif record_delivery:
                    save(delivery, {"candidate": folder.name, "revision": revision,
                                    "machine": receipt["machine"], "controller": receipt["controller"],
                                    "static": str(baseline_dir / "static.json")})
                break
            except BuildRejected as exc:
                failure = {"reason": str(exc), "design": design, "directory": str(baseline_dir)}
                save(refused, failure)
        if (stage / "improver/request.json").exists() and receipt.get("status") != "run_error":
            payload = {**context, "space": {k: asdict(p) for k, p in space.items()},
                       "baseline": receipt, "static": str(baseline_dir / "static.json")}
            role_folder = stage / "improver"
            decision = ask(role_folder, "improver", payload, adapter)
            eligible = [k for k, p in space.items() if p.ordered and len(p.values) >= 2
                        and all(type(v) in (int, float) for v in p.values)]
            correction_sent = False
            while True:
                vary = decision.get("vary") if isinstance(decision, dict) else None
                if (isinstance(vary, list) and all(isinstance(k, str) and k in eligible for k in vary)
                        and len(set(vary)) == len(vary)):
                    break
                correction = {**payload, "previous_answer": decision, "allowed_parameters": eligible,
                              "previous_request": role_folder.name,
                              "error": 'Return {"vary": [...]} with distinct allowed parameter names, or {"vary": []}.'}
                role_folder = stage / "improver" / f"correction-{digest(correction)[:16]}"
                missing = not (role_folder / "reply.json").exists()
                decision = ask(role_folder, "improver", correction, None if correction_sent else adapter)
                correction_sent |= missing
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
        else:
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
    if snapshot is not None:
        feedback["parent_snapshot"] = str(folder / "parent_snapshot" / "manifest.json")
        diff = Path(feedback.get("static") or stage / "baseline" / "static.json").with_name("parent_diff.json")
        if diff.is_file():
            feedback["parent_diff"] = str(diff)
    if record_delivery and delivery.exists():
        feedback["legal_machine"] = verified_delivery()
        if "score" not in feedback and feedback["legal_machine"].get("reason"):
            feedback.update(status="legal_unscored", reason=feedback["legal_machine"]["reason"],
                            metrics=feedback["legal_machine"]["metrics"])
    save(done, feedback)
    return feedback


def run_candidate_in_worker(job):
    try:
        return run_candidate(job)
    except Exception:
        # Some SDK exceptions (including nested MCP errors) cannot be unpickled.
        folder = job[0]
        raise RuntimeError(f"[{folder.name}] Candidate worker failed:\n{traceback.format_exc()}") from None


def plan_round(directory, payload, adapter):
    return consult_with_reviews(directory / "planner", "planner", payload, payload.get("feedback", []), adapter)[0]


def consult_with_reviews(folder, role, payload, archive, adapter):
    from .planner_review import review
    evidence = []
    while True:
        turn = folder if not evidence else folder / f"followup-{len(evidence):03d}"
        request = {**payload, "reviews": evidence} if evidence else payload
        answer = ask(turn, role, request, adapter)
        if not isinstance(answer, dict) or "inspect" not in answer:
            return answer, evidence
        calls = answer["inspect"]
        if (set(answer) - {"inspect", "reason"} or not isinstance(calls, list) or not calls
                or any(not isinstance(call, dict) for call in calls)):
            if role == "improver":
                return answer, evidence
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


def plan_error(plan, count, variants, parents, verify_parent_variants=False):
    slots = plan.get("slots") if isinstance(plan, dict) else None
    if not isinstance(slots, list) or len(slots) != count:
        return f"Return exactly {count} slots."
    for number, slot in enumerate(slots, 1):
        if not isinstance(slot, dict) or not isinstance(slot.get("brief"), str):
            return f"Slot {number} requires a brief."
        if not isinstance(slot.get("checks"), list) or any(
            not isinstance(rule, str) or rule not in RULES for rule in slot["checks"]
        ):
            return f"Slot {number} requires a list of supported checks."
        parent = slot.get("parent")
        if parent is not None and (not isinstance(parent, str) or parent not in parents):
            return f"Slot {number} has unknown parent {parent!r}. Use a previous-round candidate ID."
        if parent is None and slot.get("action") == "repair":
            return f"Repair slot {number} requires a previous-round parent."
        if verify_parent_variants and "change_target" in slot:
            from .parent_variant import valid_change_target

            if parent is None or not parents[parent].get("best") or not valid_change_target(slot["change_target"]):
                return (f"Slot {number} change_target needs a scored parent and kind machine, control, "
                        "or relative_rotation with two distinct positive integer build IDs "
                        "(block_id and reference_id).")
    if sum(slot.get("parent") is not None for slot in slots) != variants:
        return f"Use exactly {variants} parent slots and {count - variants} exploration slots."
    return None


def round_plan(directory, payload, parents, adapter):
    folder = directory / "planner"
    plan = plan_round(directory, payload, adapter)
    committed = directory / "plan.json"
    correction_sent = False
    while error := plan_error(plan, payload["task"]["population"], payload["variants"], parents,
                              payload["task"].get("verify_parent_variants", False)):
        if committed.exists() and read(committed) == plan:
            raise ValueError(f"Invalid dispatched plan: {error}")
        correction = {**payload, "invalid_plan": plan, "error": error, "allowed_parent_ids": list(parents)}
        # Keep the original exchange and replay saved corrections on resume.
        # A repeated identical invalid answer needs its own request and receipt.
        correction["previous_request"] = folder.name
        folder = directory / "planner" / f"correction-{digest(correction)[:16]}"
        missing = not (folder / "reply.json").exists()
        plan, _ = consult_with_reviews(folder, "planner", correction, payload.get("feedback", []),
                                       None if correction_sent else adapter)
        correction_sent |= missing
    if disabled := payload["task"].get("disabled_static_rules"):
        return {**plan, "slots": [{**slot, "checks": [rule for rule in slot["checks"] if rule not in disabled]}
                                  for slot in plan["slots"]]}
    return plan


def run(task, output, adapter=None, workers=1):
    for key in ("population", "rounds"):
        if type(task[key]) is not int or task[key] < 1:
            raise ValueError(f"Expected positive {key}")
    if workers < 1 or task.get("max_repairs", 1) < 0 or not task["allowed_blocks"]:
        raise ValueError("Invalid workers, repair budget or block palette")
    if set(task.get("disabled_static_rules", [])) - RULES:
        raise ValueError("Unknown disabled static rule")
    if set(task.get("observe", [])) - enabled_static_rules(task):
        raise ValueError("Unknown or disabled observation rule")
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "workflow.sqlite", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        config = root / "task.json"
        if config.exists() and read(config) != task:
            raise ValueError("Task changed; use a new experiment directory")
        save(config, task)
        archive = []
        frames = list(symbol(task["exploration_frames"]).items()) if task.get("exploration_frames") else []
        exploration_index = 0
        for number in range(1, task["rounds"] + 1):
            directory = root / f"round-{number:03d}"
            count = task["population"]
            parents = {row["candidate"]: row for row in archive}
            variants = count // 2 if parents else 0
            payload = {"task": task, "round": number, "feedback": archive,
                       "explore": count - variants, "variants": variants}
            if frames:
                assigned = [frames[(exploration_index + i) % len(frames)] for i in range(count - variants)]
                payload["exploration_assignments"] = [{"frame_target": target, "guidance": brief}
                                                       for target, brief in assigned]
                exploration_index += len(assigned)
            try:
                plan = round_plan(directory, payload, parents, adapter)
            except AwaitingReply as exc:
                return {"status": "awaiting_reply", "requests": [str(exc)]}
            slots = plan["slots"]
            if frames:
                assignments = iter(payload["exploration_assignments"])
                slots = [dict(slot) for slot in slots]
                for slot in slots:
                    slot.pop("frame_target", None)
                    if slot.get("parent") is None:
                        assignment = next(assignments)
                        slot["frame_target"] = assignment["frame_target"]
                        if assignment["guidance"]:
                            slot["brief"] += "\n本名额的框架要求：" + assignment["guidance"]
                plan = {**plan, "slots": slots}
            jobs = []
            for i, s in enumerate(slots, 1):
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
                    rows = list(pool.map(run_candidate_in_worker, jobs))
            pending = [row["pending"] for row in rows if "pending" in row]
            if pending:
                return {"status": "awaiting_reply", "requests": pending}
            archive.extend(rows)
            save(directory / "feedback.json", {"candidates": rows})
        best = max((row for row in archive if "score" in row), key=lambda row: row["score"], default=None)
        summary = {"status": "complete", "best": best, "candidates": archive}
        if task.get("finalize"):
            summary["verification"] = symbol(task["finalize"])(task, root, archive)
        save(root / "summary.json", summary)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--adapter", help="Importable module:function answering role requests")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--live-preview", action="store_true", help="Show interactive MCP build updates in Besiege.")
    args = parser.parse_args()
    if args.live_preview:
        os.environ["BUILDARENA_WORKFLOW_PREVIEW"] = "all" if args.workers == 1 else "first"
    result = run(read(args.task), args.out, args.adapter, args.workers)
    # Keep piped JSON writable on Windows consoles using legacy code pages.
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
