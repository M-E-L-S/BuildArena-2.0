"""Run an explicit list of machines in one shared Besiege simulation."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

from buildarena.paths import PROJECT_ROOT, get_besiege_data_path


CONTROL_ROOT = PROJECT_ROOT / "control"
if str(CONTROL_ROOT) not in sys.path:
    sys.path.insert(0, str(CONTROL_ROOT))

from besiege_cli.batch_queue import BatchRequest, standalone_game_lock
from besiege_cli.batch_run import execute_batch, prepare_batch_args
from besiege_cli.cli import build_parser
from besiege_cli.native_level import NATIVE_SCENE
from besiege_cli.session import DEFAULT_SANDBOX_LEVEL
from controller_sdk.protocol import atomic_write_json


def load_manifest(path: Path) -> list[tuple[Path, Path]]:
    entries = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list) or len(entries) < 2:
        raise ValueError("The batch manifest must list at least two machines.")

    inputs = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(key), str) and entry[key].strip() for key in ("bsg", "controller")
        ):
            raise ValueError(f"Machine {index} must provide 'bsg' and 'controller' paths.")
        bsg = (path.parent / entry["bsg"]).resolve(strict=True)
        controller = (path.parent / entry["controller"]).resolve(strict=True)
        if not bsg.is_file() or bsg.suffix.lower() != ".bsg" or not controller.is_file():
            raise ValueError(f"Machine {index} must reference a BSG and a controller file.")
        inputs.append((bsg, controller))

    kinds = {controller.suffix.lower() for _, controller in inputs}
    if kinds not in ({".json"}, {".py"}):
        raise ValueError("Use one controller type for the whole batch, either JSON timelines or Python scripts.")
    return inputs


def run_machine_batch(
    inputs: list[tuple[Path, Path]], run_dir: Path, *, sandbox: str, spacing: float, holds: float | None = None,
    controller_prestart: bool = False, reload_sandbox: bool = False, recorder_hz: int | None = None,
    native_level: Path | None = None, post_completion_hold: float | None = None,
) -> dict:
    game = get_besiege_data_path()
    cli = build_parser()
    requests = []
    for slot, (bsg, controller) in enumerate(inputs, start=1):
        member = cli.parse_args([
            "run", "--bsg", str(bsg), "--controller", str(controller), "--besiege-data", str(game),
            "--sandbox", sandbox, "--batch-size", str(len(inputs)), "--batch-spacing", str(spacing),
            "--run-dir", str(run_dir / f"machine_{slot:02d}"),
            *(["--recorder-hz", str(recorder_hz)] if recorder_hz is not None else []),
            *(["--native-level", str(native_level.resolve(strict=True))] if native_level is not None else []),
        ])
        if holds is not None:
            member.pre_controller_hold = member.post_completion_hold = holds
        if post_completion_hold is not None:
            member.post_completion_hold = post_completion_hold
        if controller_prestart:
            member.controller_prestart = True
        if reload_sandbox:
            member.reload_sandbox = True
        if len(inputs) > 1:
            prepare_batch_args(member)
        requests.append(BatchRequest(uuid4().hex, member, time.time(), Path.cwd()))

    run_dir.mkdir(parents=True)
    print(f"Preparing {len(requests)} machines for one Besiege simulation. Outputs: {run_dir}", flush=True)
    if len(requests) == 1:
        request = requests[0]
        exits = {request.request_id: request.args.func(request.args)}
        shared_dir = None
    else:
        with standalone_game_lock(game):
            exits = execute_batch(requests, run_dir / "shared", require_shared=True)
        shared = run_dir / "shared" / "simulation"
        shared_dir = str(shared) if shared.is_dir() else None

    results = [
        {
            "bsg": request.args.bsg,
            "controller": request.args.controller,
            "run_dir": request.args.run_dir,
            "exit_code": exits[request.request_id],
        }
        for request in requests
    ]
    passed = sum(result["exit_code"] == 0 for result in results)
    summary = {
        "sandbox": NATIVE_SCENE if native_level else sandbox, "spacing": spacing, "shared_run_dir": shared_dir,
        "passed": passed, "machines": results,
    }
    if native_level is not None:
        summary["native_level"] = str(native_level.resolve())
    atomic_write_json(run_dir / "batch_summary.json", summary)
    print(f"Batch completed: {passed}/{len(requests)} machine runs succeeded. Outputs: {run_dir}", flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="JSON list of BSG and controller pairs, with paths relative to the list.")
    parser.add_argument("--sandbox", default=DEFAULT_SANDBOX_LEVEL)
    parser.add_argument("--spacing", type=float, default=100.0, help="Minimum horizontal gap between block-center bounds.")
    parser.add_argument("--run-dir", type=Path, help="New directory for shared and per-machine results.")
    args = parser.parse_args()

    default_dir = PROJECT_ROOT / "datacache" / "machine_batches" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    run_dir = (args.run_dir or default_dir).resolve()
    try:
        inputs = load_manifest(args.manifest.resolve(strict=True))
        summary = run_machine_batch(inputs, run_dir, sandbox=args.sandbox, spacing=args.spacing)
        return 0 if summary["passed"] == len(inputs) else 1
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
