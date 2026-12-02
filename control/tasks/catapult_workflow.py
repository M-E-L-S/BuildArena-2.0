"""Native Superflat evaluation and single-machine verification for two-level search."""
import math
from pathlib import Path
from uuid import uuid4

from buildarena.paths import PROJECT_ROOT, get_block_channel_catalog_path
from buildarena.search import BuildRejected, RunFailed
from buildarena.search.runner import simulate
from buildarena.search.workflow import artifact, read, save
from control.controller_sdk.protocol import FLAT_LEVEL_RECEIPT_FILE
from control.tasks.boulder_throw import score_controlled_run
from scripts.catapult_trial import validate_payload
from besiege_cli.machine import infer_channels, parse_bsg
from besiege_cli.native_level import NATIVE_SCENE
from besiege_cli.timeline import read_timeline_json, resolve_timeline_events


LEVEL = PROJECT_ROOT / "control/flat_level/BuildArenaSuperflat.blv"
SCORER = "control.tasks.boulder_throw.score_controlled_run"


def validate_machine(machine):
    try:
        validate_payload(machine)
    except ValueError as exc:
        raise BuildRejected(str(exc)) from exc
    block = next(block for block in machine.blocks.values() if block.id == "30")
    visited = set()
    while block.id != "0":
        if block.local_id in visited or block.start_point is None:
            raise BuildRejected("Bomb Holder must be connected to the Starting Block.")
        visited.add(block.local_id)
        parent_id = str(block.start_point.local_id)
        parent = machine.blocks.get(parent_id)
        if parent is None:
            raise BuildRejected(
                f"Bomb Holder must be connected to the Starting Block. "
                f"Block {block.local_id} ({block.name}) in its attachment chain references missing block {parent_id}."
            )
        block = parent


def evaluate(machine, controller, folder):
    timeline = read(controller)
    options = ["--native-level", str(LEVEL), "--reload-sandbox", "--recorder-hz", "50",
               "--pre-controller-hold", "0", "--post-completion-hold", "10"]
    first = None
    if timeline.get("schema") == "buildarena.control_timeline.v2" and timeline.get("events") == []:
        # The game CLI accepts only nonempty JSON timelines. Use a no-input live controller.
        controller = folder / "passive.py"
        controller.write_text('"""No controller inputs."""\n', encoding="utf-8")
    else:
        catalog = get_block_channel_catalog_path()
        _, blocks, _ = parse_bsg(machine, catalog_path=catalog)
        try:
            events = read_timeline_json(controller)["events"]
            if any(not math.isfinite(float(e["time"])) or float(e["time"]) < 0
                   or not math.isfinite(float(e["value"])) for e in events):
                raise ValueError("Control times must be finite and nonnegative, values finite")
            resolved = resolve_timeline_events(events, infer_channels(blocks, catalog_path=catalog))
            first = min(e["time"] for e in resolved)
        except (ValueError, KeyError, TypeError) as exc:
            raise BuildRejected(f"Invalid controller timeline: {exc}") from exc
    # Preserve an interrupted attempt when resuming the same baseline or retest.
    previous = folder / "simulation"
    if previous.exists():
        previous.rename(folder / f"simulation-interrupted-{uuid4().hex}")
    run = simulate(machine, controller, folder, sandbox=NATIVE_SCENE, options=options)
    receipt = run / FLAT_LEVEL_RECEIPT_FILE
    if not receipt.is_file():
        raise RunFailed(f"Missing native level receipt: {receipt}")
    level = read(receipt)
    if level.get("mode") != "native" or level.get("source_sha256") != artifact(LEVEL)["sha256"]:
        raise RunFailed(f"Native Superflat receipt mismatch: {receipt}")
    return score_controlled_run(machine, run / "telemetry.csv", first)


def verify_finalists(task, root, candidates):
    target = task["target"]
    scored = [row for row in candidates if "score" in row]
    qualified = [row for row in scored if row["score"] >= target]
    finalists = qualified or sorted(scored, key=lambda row: row["score"], reverse=True)[:1]
    report = {"experiment": str(root), "map": artifact(LEVEL), "scorer": SCORER,
              "target": target, "initial_pass": [row["candidate"] for row in qualified],
              "both_single_retests_pass": [], "finalists": []}
    for row in finalists:
        best = read(row["best"])
        files = {key: best[key] for key in ("machine", "controller")}
        for entry in files.values():
            if artifact(entry["path"]) != entry:
                raise ValueError(f"Finalist artifact changed: {entry['path']}")
        results = []
        for number in (1, 2):
            folder = root / "retests" / row["candidate"] / str(number)
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "result.json"
            if path.exists():
                result = read(path)
                if result["artifacts"] != files:
                    raise ValueError(f"Retest belongs to different artifacts: {path}")
            else:
                try:
                    measured = evaluate(Path(files["machine"]["path"]), Path(files["controller"]["path"]), folder)
                    result = {"score": measured.score, "metrics": measured.metrics}
                except (RunFailed, BuildRejected) as exc:
                    result = {"score": None, "reason": str(exc), "metrics": getattr(exc, "metrics", None)}
                result["artifacts"] = files
                save(path, result)
            results.append(result["score"])
        report["finalists"].append({"candidate": row["candidate"], "initial_score": row["score"],
                                    "retests": results, "artifacts": files})
        if all(score is not None and score >= target for score in results):
            report["both_single_retests_pass"].append(row["candidate"])
    save(root / "verification.json", report)
    return report
