"""Alternate a single CMA generation with evidence-based Improver decisions."""
from dataclasses import asdict, replace
from pathlib import Path

from . import Evaluation, _cma_configuration, run_cma_batch
from .workflow import consult_with_reviews, digest, enabled_static_rules, read, save


def trial_evidence(trial):
    prefix = f"trial-{trial['id']}:"
    refs = {prefix + key: trial[key] for key in ("score", "params", "error")
            if key in trial and trial[key] is not None}
    refs.update({prefix + key: value for key, value in trial.get("metrics", {}).items()
                 if key not in {"score", "params", "error"} and value is not None})
    return refs


def register_evidence(catalog, evidence, best_id):
    for e in evidence:
        call, result = e["call"], e["result"]
        trial_id = call.get("trial", "best")
        if trial_id in ("best", "baseline"):
            trial_id = best_id if trial_id == "best" else 1
        measured = "image" in result or any(
            any(any(v is not None for v in sample[2:]) for sample in series["samples"])
            for series in result.get("series", []))
        catalog[e["evidence_id"]] = {"trial": trial_id, "call": call, "measured": measured,
                                     "available": "error" not in result}


def check_report(report, trials, inspections, rules, best_id):
    if not isinstance(report, dict) or not all(isinstance(report.get(k), str) and report[k].strip()
                                               for k in ("finding", "next_check")):
        raise ValueError("Improver report requires finding and next_check")
    if report.get("evidence_quality") not in {"consistent", "conflict", "insufficient"}:
        raise ValueError("Invalid evidence_quality")
    refs = {key for key, entry in inspections.items() if entry["available"]}
    for t in trials:
        refs.update(trial_evidence(t))
    cited = report.get("evidence")
    validate_citations(cited, refs, "Report")
    if report["evidence_quality"] != "insufficient" and not cited:
        raise ValueError("A supported finding requires evidence")
    covered = set()
    if not isinstance(report.get("assessments"), list):
        raise ValueError("Expected a list of static assessments")
    for item in report["assessments"]:
        trial_id = item["trial"]
        if type(trial_id) is not int or not 1 <= trial_id <= len(trials) or item["rule"] not in rules:
            raise ValueError("Invalid static rule or trial for assessment")
        trial = trials[trial_id - 1]
        if not isinstance(item.get("finding"), str) or not item["finding"].strip():
            raise ValueError("Assessment requires a finding")
        if item["observation"] not in {"observed", "not_observed", "insufficient"} or item["effect"] not in {
                "fault", "intended", "beneficial", "unknown"}:
            raise ValueError("Invalid observation or effect")
        sim_metrics = {f"trial-{trial_id}:{key}" for key, value in trial.get("metrics", {}).items()
                       if key not in {"score", "params", "error"} and value is not None
                       and trial.get("simulation")}
        observations = sim_metrics | {key for key, value in inspections.items()
                                      if value["trial"] == trial_id and value["measured"]}
        evidence = item["evidence"]
        validate_citations(evidence, refs, f"Trial {trial_id} {item['rule']} assessment")
        if item["effect"] in {"intended", "beneficial"} and item["observation"] != "observed":
            raise ValueError("An intended or beneficial effect requires an observed event")
        if item["observation"] == "insufficient":
            if item["effect"] != "unknown":
                raise ValueError("Insufficient observations require unknown effect")
        elif not observations.intersection(evidence):
            raise ValueError("Physical conclusions require same-trial simulation evidence")
        if trial_id == best_id:
            covered.add(item["rule"])
    if rules - covered:
        raise ValueError("Review every requested static rule on the best trial, or mark it insufficient")
    return report


def validate_citations(citations, available, label):
    if not isinstance(citations, list):
        raise ValueError(f"{label} evidence must be a list of evidence IDs")
    unknown = [ref for ref in citations if not isinstance(ref, str) or ref not in available]
    if unknown:
        raise ValueError(f"{label} cites unavailable evidence IDs: {unknown!r}")


def improve(stage, context, template, baseline, adapter):
    task = context["task"]
    candidate = context["candidate"]
    options = dict(task.get("cma", {}))
    limit = options.pop("generations", 1)
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected a positive CMA generation budget")
    root = stage / "improver"
    index = root / "trials.json"
    baseline_dir = stage / "baseline"
    failed = baseline.get("status") == "run_error"
    first = dict(id=1, source="handoff", status="run_error" if failed else "ok", params=baseline["identity"]["params"],
                 metrics=baseline["metrics"], directory=str(baseline_dir),
                 simulation=baseline.get("simulation"))
    if failed:
        first["error"] = baseline["error"]
        limit = 0
    else:
        first["score"] = baseline["score"]
    state = read(index) if index.exists() else {
        "baseline_digest": digest(baseline), "trials": [first], "best_id": 1, "batches": [],
        "inspections": {}, "reviews": []}
    if state["baseline_digest"] != digest(baseline):
        raise ValueError("Baseline changed during Improver search")
    rules = enabled_static_rules(task).intersection(set(task.get("observe", [])) | set(context["slot"]["checks"]))

    while True:
        trials = state["trials"]
        best = trials[state["best_id"] - 1]
        best_dir = Path(best["directory"])
        winner = baseline if best["id"] == 1 else {
            "identity": {**baseline["identity"], "params": best["params"]},
            **read(best_dir / "artifacts.json"), "score": best["score"], "metrics": best["metrics"]}
        best_path = stage / "best.json"
        if not failed:
            save(best_path, winner)
        save(index, state)
        batches = state["batches"]
        remaining = limit - len(batches)
        row = {"candidate": candidate, "best": None if failed else str(best_path), "search": str(index),
               "directory": str(stage), "static": str(best_dir / "static.json"), "status": first["status"]}
        latest = batches[-1] if batches else None
        recent = [t for t in trials if t.get("batch") == len(batches)] if batches else [first]
        # Include reports for the batch that was just measured, including rejected variants.
        static = {}
        for t in {t["id"]: t for t in [best, *recent]}.values():
            path = Path(t["directory"]) / "static.json"
            if path.exists():
                static[str(t["id"])] = read(path)
        payload = {**context, "space": {k: asdict(p) for k, p in template.space.items()}, "baseline": baseline,
                   "best_trial": best, "static": static, "review_rules": sorted(rules),
                   "batch": latest, "batch_trials": recent, "remaining_generations": remaining,
                   "evidence_ids": [key for t in trials for key in trial_evidence(t)],
                   "previous_inspections": state["inspections"], "previous_reviews": state["reviews"]}
        turn = root / f"decision-{len(batches):03d}"
        decision_dir = turn
        while True:
            request_path = decision_dir / "request.json"
            if request_path.is_file():
                # Reuse the evidence list and correction text shown in a saved exchange.
                previous = read(request_path)
                for key in ("evidence_ids", "correction"):
                    if key in previous:
                        payload[key] = previous[key]
            decision, evidence = consult_with_reviews(decision_dir, "improver", payload, [row], adapter)
            register_evidence(state["inspections"], evidence, best["id"])
            try:
                if isinstance(decision, dict) and "inspect" in decision:
                    raise ValueError(
                        "Return inspection calls as objects with candidate and tool in a nonempty inspect list, "
                        "separately from vary and report."
                    )
                vary = decision["vary"]
                if not isinstance(vary, list) or (vary and not remaining):
                    raise ValueError("Expected vary list within the remaining batch budget")
                if vary:
                    _cma_configuration(template.space, vary, options.get("population_size"), options.get("initial_sigma", .25))
                report = decision.get("report")
                if report is not None or not vary:
                    report = check_report(report, trials, state["inspections"], rules, best["id"])
                    state["reviews"].append({"after_batches": len(batches), "report": report})
                break
            except (KeyError, ValueError, TypeError) as exc:
                if "correction" in payload:
                    print(f"[{candidate}] Improver report rejected after correction: {exc}", flush=True)
                    vary = []
                    report = {"finding": f"Improver decision could not be validated: {exc}",
                              "next_check": "Review the retained trial evidence before assigning a repair.",
                              "evidence_quality": "insufficient", "evidence": [], "assessments": [
                                  {"trial": best["id"], "rule": rule, "observation": "insufficient",
                                   "effect": "unknown", "finding": "No validated assessment.", "evidence": []}
                                  for rule in sorted(rules)]}
                    state["reviews"].append({"after_batches": len(batches), "report": report})
                    break
                payload = {**payload, "correction": {"previous_reply": decision, "error": str(exc)}}
                decision_dir = turn / "correction"
        if not vary:
            # Keep the decision input in trials.json reproducible if interrupted before feedback.json.
            save(stage / "improver-report.json", {"report": report, "reviews": state["reviews"],
                                                 "trials": str(index), "inspections": state["inspections"]})
            feedback = {"metrics": winner["metrics"], "search": str(index), "static": row["static"],
                        "improver_report": report, "review_file": str(stage / "improver-report.json")}
            if failed:
                return {**feedback, "status": "run_error", "reason": baseline["error"]}
            return {**feedback, "status": "generations" if not remaining else ("improver_stop" if batches else "baseline_only"),
                    "score": winner["score"], "gain": winner["score"] - baseline["score"], "best": str(best_path)}
        # Keep covariance on continuation. Changing the selected coordinates starts
        # a new optimizer centred on the best measured parameters, without replay.
        if latest and set(vary) == set(latest["vary"]):
            vary = latest["vary"]
            phase, anchor_id, generation = latest["phase"], latest["anchor"], latest["generation"] + 1
        else:
            phase, anchor_id, generation = len(batches) + 1, best["id"], 1
        anchor = trials[anchor_id - 1]
        space = {k: replace(p, default=anchor["params"][k]) for k, p in template.space.items()}
        local = replace(template, space=space, key=digest([baseline["identity"], anchor_id, phase]))
        folder = root / f"phase-{phase:03d}"
        while True:
            result = run_cma_batch(local, folder, generations=generation, vary=vary,
                                   baseline=Evaluation(anchor["score"], anchor["metrics"]), **options)
            if result["stop"] != "validation_complete":
                break
        if result["optimizer"]["generation"] != generation:
            raise ValueError("CMA checkpoint does not match the requested generation")
        batch_number = len(batches) + 1
        for t in result["trials"][-result["optimizer"]["population"]:]:
            directory = folder / f"trial-{t['id']:05d}"
            item = {**t, "id": len(trials) + 1, "batch": batch_number, "directory": str(directory)}
            if (directory / "simulation").is_dir():
                item["simulation"] = str(directory / "simulation")
            trials.append(item)
            if item["status"] == "ok" and item["score"] > trials[state["best_id"] - 1]["score"]:
                state["best_id"] = item["id"]
        batches.append({"phase": phase, "anchor": anchor_id, "generation": generation, "vary": vary,
                        "reason": decision.get("reason", ""), "stop": result["stop"]})
        save(index, state)
