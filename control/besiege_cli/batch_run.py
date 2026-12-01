"""Opt-in grouping of compatible CLI submissions into one Besiege run."""

from __future__ import annotations

import argparse
import csv
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import time
from uuid import uuid4
import xml.etree.ElementTree as ET

from controller_sdk.protocol import (
    FLAT_LEVEL_RECEIPT_FILE, TELEMETRY_SAMPLE_RATE_HZ, TIMELINE_SCHEMA, atomic_write_json,
    normalize_telemetry_target_guids,
)

from .batch_env import member_environment
from buildarena.telemetry_tracks import extract_tracks
from .batch_machine import BatchPlacement, assemble_batch
from .batch_queue import BatchRequest, coordinate_run, game_queue_dir
from .control_bindings import build_control_bindings
from .machine import guids_for_block_indices, infer_channels, parse_bsg, prepare_machine_bsg
from .paths import datacache_dir, resolve_besiege_data, resolve_channel_catalog
from .run_status import RunStatus
from .timeline import (
    PHYSICS_STEP_SECONDS, installed_timeline_payload, read_timeline_json,
    release_timeline_controls, resolve_timeline_events, shift_timeline_events,
)


def prepare_batch_args(args: argparse.Namespace) -> None:
    """Resolve and fingerprint a submission before it enters the batch runner."""
    if args.batch_size < 2:
        raise ValueError("--batch-size must be at least 1.")
    if not math.isfinite(args.batch_spacing) or args.batch_spacing <= 0:
        raise ValueError("--batch-spacing must be positive and finite.")
    if args.batch_max_wait is not None and (
        not math.isfinite(args.batch_max_wait) or args.batch_max_wait <= 0
    ):
        raise ValueError("--batch-max-wait must be positive and finite.")

    args.bsg = str(Path(args.bsg).resolve(strict=True))
    args.controller = str(Path(args.controller).resolve(strict=True))
    args.besiege_data = str(resolve_besiege_data(args.besiege_data).resolve())
    args.catalog = str(resolve_channel_catalog(args.catalog).resolve())
    args.batch_kind = Path(args.controller).suffix.lower()
    args.batch_env = {key: os.environ.get(key) for key in args.batch_env}
    inputs = [args.bsg, args.controller]
    for option in ("flat_level", "native_level"):
        if path := getattr(args, option, None):
            resolved = str(Path(path).resolve(strict=True))
            setattr(args, option, resolved)
            inputs.append(resolved)
    args.batch_fingerprints = {path: _fingerprint(path) for path in inputs}
    if not args.run_dir:
        args.run_dir = str(
            datacache_dir() / "control_experiments" / (args.experiment or "unspecified") / "runs"
            / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
        )


def dispatch_run(args: argparse.Namespace) -> int:
    prepare_batch_args(args)

    # A batch has one sandbox, time base, recorder, and telemetry subscription.
    # Run features that require exclusive use of those services on the same queue.
    independent = _requires_independent_run(args)
    if independent:
        print("This request uses exclusive run settings and will run individually on the queue.", flush=True)
    ignored = {
        "func", "bsg", "controller", "run_dir", "experiment", "batch_env", "batch_fingerprints",
        "track_blocks", "track_guids", "track_spec",
    }
    group = json.dumps(
        {key: value for key, value in vars(args).items() if key not in ignored},
        sort_keys=True,
    )
    return coordinate_run(
        args, partial(execute_batch, worker_env_names=tuple(args.batch_env)),
        queue_dir=game_queue_dir(Path(args.besiege_data)),
        batch_size=1 if independent else args.batch_size,
        max_wait=args.batch_max_wait,
        group_key=group,
    )


def _requires_independent_run(args: argparse.Namespace) -> bool:
    return (
        args.batch_kind not in {".json", ".py"}
        or args.edit_before_start or bool(args.camera_bsg) or bool(args.camera_follow)
        or args.record or args.protocol_benchmark or args.controller_prestart
        or args.bulk_hz is not None or args.bulk_batch is not None
        or (args.batch_kind != ".py" and bool(args.track_blocks or args.track_guids))
        or args.telemetry_profile == "custom"
        or args.telemetry_fields is not None or args.machine_fields is not None
    )


def _fingerprint(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _verify_inputs(args: argparse.Namespace) -> None:
    for path, fingerprint in args.batch_fingerprints.items():
        if _fingerprint(path) != fingerprint:
            raise ValueError(f"Queued input changed before execution: {path}")


def _set_member_status(request: BatchRequest, phase: str, *, error: str = "") -> None:
    status = RunStatus(Path(request.args.run_dir) / "run_status.json", run_id=request.request_id)
    status.set_phase(phase, result={"completed": "ok", "failed": "failed"}.get(phase, "running"), error=error)


def _run_individually(request: BatchRequest, env_names: set[str]) -> int:
    from .run import cmd_run

    previous_dir = Path.cwd()
    try:
        os.chdir(request.cwd)
        return cmd_run(request.args, controller_env=member_environment(env_names, request.args.batch_env))
    finally:
        os.chdir(previous_dir)


def execute_batch(
    requests: list[BatchRequest], batch_dir: Path, *, worker_env_names: tuple[str, ...] = (),
    require_shared: bool = False,
) -> dict[str, int]:
    from .run import cmd_run

    # The process holding the queue lock may be a submitter from another group.
    env_names = set(worker_env_names).union(*(request.args.batch_env for request in requests))
    if require_shared and len(requests) < 2:
        raise ValueError("A shared simulation needs at least two valid submissions.")

    outcomes = {}
    members = []
    prepared = []
    for request in requests:
        try:
            _verify_inputs(request.args)
            if len(requests) == 1:
                return {request.request_id: _run_individually(request, env_names)}
            machine, events = _prepare_member(request)
        except (OSError, ValueError, RuntimeError, ET.ParseError) as exc:
            _set_member_status(request, "failed", error=str(exc))
            outcomes[request.request_id] = 1
        else:
            members.append(request)
            prepared.append((machine, events))
    if require_shared and len(members) != len(requests):
        for member in members:
            _set_member_status(member, "failed", error="A member failed preparation; the shared simulation did not start.")
            outcomes[member.request_id] = 1
        return outcomes
    if not members:
        return outcomes
    if len(members) == 1:
        member = members[0]
        try:
            outcomes[member.request_id] = _run_individually(member, env_names)
        except (OSError, ValueError, RuntimeError, ET.ParseError) as exc:
            _set_member_status(member, "failed", error=str(exc))
            outcomes[member.request_id] = 1
        return outcomes

    first = members[0].args
    composite_bsg = batch_dir / "combined.bsg"
    try:
        placements = assemble_batch([machine for machine, _ in prepared], composite_bsg, spacing=first.batch_spacing)
    except ValueError as exc:
        if require_shared:
            for member in members:
                _set_member_status(member, "failed", error=f"Shared machine could not be assembled: {exc}")
                outcomes[member.request_id] = 1
            return outcomes
        # Some BSG-level settings can only be applied to a whole game run.
        print(f"Shared machine could not be assembled ({exc}); running its members individually.", flush=True)
        for member in members:
            try:
                outcomes[member.request_id] = _run_individually(member, env_names)
            except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
                _set_member_status(member, "failed", error=str(error))
                outcomes[member.request_id] = 1
        return outcomes

    args = argparse.Namespace(**vars(first))
    args.track_spec = None  # Each member extracts from its own GUIDs and coordinates after splitting.
    args.bsg = str(composite_bsg)
    args.run_dir = str(batch_dir / "simulation")
    args.batch_size = 1
    live = first.batch_kind == ".py"
    results_file = batch_dir / "controller_results.json"
    if live:
        args.track_blocks = ()
        args.track_guids = [
            placement.guid_map[guid]
            for member, placement in zip(members, placements, strict=True)
            for guid in (member.args.batch_targets or placement.guid_map)
        ] if any(member.args.batch_targets for member in members) else ()
        args.controller = str(_live_plan(batch_dir, members, prepared, placements, results_file, env_names))
        args.controller_timeout += 15
    else:
        args.controller = str(_batch_timeline(
            batch_dir, prepared, placements,
            pre_hold=args.pre_controller_hold, post_hold=args.post_completion_hold,
        ))
        # Timeline runs can advance by game-side playback ticks even when the
        # ToolKit does not publish a live BAT4 stream in timeline mode.
        args.pre_controller_hold = 0.0
        args.post_completion_hold = 0.0
    error = ""
    try:
        exit_code = cmd_run(args)
    except (OSError, ValueError, RuntimeError) as exc:
        exit_code, error = 1, str(exc)
    shared = Path(args.run_dir)
    if exit_code and not error:
        status_path = shared / "run_status.json"
        if status_path.is_file():
            error = json.loads(status_path.read_text(encoding="utf-8")).get("error", "")
        error = error or f"Shared simulation exited with code {exit_code}."
    results = (
        json.loads(results_file.read_text(encoding="utf-8"))["members"]
        if live and results_file.is_file()
        else {}
    )
    outcomes.update(_publish_results(members, prepared, placements, shared, results, error))
    return outcomes


def _prepare_member(request: BatchRequest) -> tuple[Path, list[dict]]:
    args = request.args
    destination = Path(args.run_dir)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / FLAT_LEVEL_RECEIPT_FILE).unlink(missing_ok=True)
    _set_member_status(request, "prepared")
    bsg = destination / f"{Path(args.bsg).stem}_prepared.bsg"
    prepare_machine_bsg(
        args.bsg, bsg,
        run_id=request.request_id,
        recorder_enabled=not args.no_recorder,
        recorder_hz=args.recorder_hz or TELEMETRY_SAMPLE_RATE_HZ,
    )
    snapshot = destination / ("controller_snapshot.py" if args.batch_kind == ".py" else "timeline_source.json")
    shutil.copyfile(args.controller, snapshot)
    events = []
    if args.batch_kind == ".json":
        _, blocks, _ = parse_bsg(bsg, catalog_path=args.catalog)
        channels = infer_channels(blocks, catalog_path=args.catalog)
        events = resolve_timeline_events(read_timeline_json(snapshot)["events"], channels)
        if any(event["time"] < 0 or not math.isfinite(event["time"]) or not math.isfinite(event["value"])
               for event in events):
            raise ValueError("Timeline times must be nonnegative and times and values must be finite.")
        atomic_write_json(
            destination / "control_bindings.json",
            build_control_bindings(blocks, channels, run_id=request.request_id),
        )
        atomic_write_json(
            destination / "timeline_resolved.json",
            installed_timeline_payload(
                shift_timeline_events(events, args.pre_controller_hold), run_id=request.request_id,
            ),
        )
    else:
        _, blocks, _ = parse_bsg(bsg)
        selected = normalize_telemetry_target_guids(args.track_guids)
        indexed = guids_for_block_indices(blocks, args.track_blocks)
        args.batch_targets = normalize_telemetry_target_guids(
            guid.lower() for guid in (*selected, *indexed)
        )
        unknown = set(args.batch_targets) - {block.guid.lower() for block in blocks}
        if unknown:
            raise ValueError(f"Telemetry targets not in candidate BSG: {', '.join(sorted(unknown))}.")
    return bsg, events


def _batch_timeline(
    batch_dir: Path,
    prepared: list[tuple[Path, list[dict]]],
    placements: tuple[BatchPlacement, ...],
    *,
    pre_hold: float,
    post_hold: float,
) -> Path:
    end = max(float(events[-1]["time"]) for _, events in prepared)
    combined = []
    for (_, events), placement in zip(prepared, placements, strict=True):
        member_events = []
        for event in events:
            guid = placement.guid_map[str(event["block_guid"]).lower()]
            channel = str(event["channel"])
            member_events.append({
                "time": float(event["time"]) + pre_hold,
                "block_guid": guid, "channel": channel, "value": event["value"],
            })
        combined.extend(member_events)
        member_end = float(events[-1]["time"])
        if member_end < end or post_hold > 0:
            combined.extend(release_timeline_controls(member_events, member_end + pre_hold))
    if post_hold > 0:
        final_channel = combined[-1]
        playback_end = end + pre_hold + max(post_hold, PHYSICS_STEP_SECONDS)
        combined.append({**final_channel, "time": playback_end, "value": 0.0})
    path = batch_dir / "combined_timeline.json"
    atomic_write_json(path, {"schema": TIMELINE_SCHEMA, "events": combined})
    return path


def _live_plan(batch_dir: Path, members, prepared, placements, results_file: Path, env_names: set[str]) -> Path:
    plan = []
    for member, (bsg, _), placement in zip(members, prepared, placements, strict=True):
        args = member.args
        plan.append({
            "request_id": member.request_id, "controller": args.controller, "run_dir": args.run_dir,
            "bsg": str(bsg), "guid_map": placement.guid_map, "block_index_map": placement.block_index_map,
            "offset": placement.offset, "timeout": args.controller_timeout,
            "cwd": str(member.cwd), "env": args.batch_env, "tracked_guids": args.batch_targets,
        })
    atomic_write_json(batch_dir / "live_plan.json", {
        "members": plan, "results": str(results_file), "env_names": sorted(env_names),
    })
    runner = batch_dir / "combined_controller.py"
    runner.write_text(
        "from pathlib import Path\nfrom besiege_cli.batch_live import run_live_batch\n\n"
        "raise SystemExit(run_live_batch(Path(__file__).with_name('live_plan.json')))\n",
        encoding="utf-8",
    )
    return runner


def _publish_results(members, prepared, placements, shared: Path, live_results: dict, shared_error: str):
    summary_path = shared / "summary.json"
    shared_summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    receipt = shared / FLAT_LEVEL_RECEIPT_FILE
    flat_level = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else None
    cutoffs = {}
    summaries = {}
    outcomes = {}
    for member, (bsg, events), placement in zip(members, prepared, placements, strict=True):
        args = member.args
        result = live_results.get(member.request_id, {})
        failure = shared_error
        if args.batch_kind == ".py" and not failure:
            failure = result.get("error") or ""
            if result.get("exit_code") != 0:
                failure = failure or "Candidate controller did not complete successfully."
        finished = result.get("finished_at")
        if events:
            finished = float(events[-1]["time"]) + args.pre_controller_hold
            # An event between two physics ticks applies on the next tick.
            finished += PHYSICS_STEP_SECONDS
        if finished is not None:
            cutoffs[member.request_id] = float(finished) + args.post_completion_hold
        destination = Path(args.run_dir)
        omitted = sorted(set(shared_summary.get("omitted_outputs", ())) | {
            "machine_integrity", "alive_block_count", "key_events.csv",
        })
        if args.no_recorder and "telemetry.csv" not in omitted:
            omitted.append("telemetry.csv")
        summary = {
            **shared_summary,
            "schema": "buildarena.run_summary.v1", "run_id": member.request_id,
            "result": "failed" if failure else "ok", "batch_run_dir": str(shared),
            "prepared_bsg": str(bsg), "offset": placement.offset, "omitted_outputs": omitted,
            "machine_fields": [],
        }
        if args.batch_kind == ".py":
            summary["controller_exit_code"] = result.get("exit_code")
        atomic_write_json(destination / "batch_placement.json", {
            "offset": placement.offset, "guid_map": placement.guid_map,
            "block_index_map": placement.block_index_map,
        })
        if flat_level is not None:
            atomic_write_json(destination / FLAT_LEVEL_RECEIPT_FILE, {
                **flat_level, "x": flat_level["x"] - placement.offset[0],
                "z": flat_level["z"] - placement.offset[2],
            })
        summaries[member.request_id] = summary, failure
        outcomes[member.request_id] = int(bool(failure))

    if (shared / "telemetry.csv").is_file():
        _split_telemetry(shared / "telemetry.csv", members, placements, cutoffs)
    for member in members:
        summary, failure = summaries[member.request_id]
        directory = Path(member.args.run_dir)
        if not failure and getattr(member.args, "track_spec", None):
            try:
                summary["telemetry_tracks"] = extract_tracks(
                    directory / "telemetry.csv", member.args.track_spec, Path(summary["prepared_bsg"]))
            except (ValueError, OSError, ET.ParseError) as exc:
                failure = f"Telemetry extraction failed: {exc}"
                summary.update(result="failed", error=failure)
                outcomes[member.request_id] = 1
        atomic_write_json(directory / "summary.json", summary)
        _set_member_status(member, "failed" if failure else "completed", error=failure)
    return outcomes


def _split_telemetry(source: Path, members, placements: tuple[BatchPlacement, ...], cutoffs: dict) -> None:
    from contextlib import ExitStack

    with ExitStack() as stack:
        stream = stack.enter_context(source.open(newline="", encoding="utf-8"))
        reader = csv.DictReader(stream)
        owners = {}
        for member, placement in zip(members, placements, strict=True):
            if member.args.no_recorder:
                continue
            output = stack.enter_context(
                (Path(member.args.run_dir) / "telemetry.csv").open("w", newline="", encoding="utf-8")
            )
            writer = csv.DictWriter(output, fieldnames=reader.fieldnames)
            writer.writeheader()
            for original, merged in placement.guid_map.items():
                owners[merged.lower()] = (member.request_id, original, placement.offset, writer)
        for row in reader:
            owner = owners.get(row["block_guid"].lower())
            if owner is None:
                continue
            request_id, guid, offset, writer = owner
            if float(row["simulation_time"]) > cutoffs.get(request_id, math.inf) + 1e-6:
                continue
            row["block_guid"] = guid
            for axis, displacement in zip(("x", "y", "z"), offset, strict=True):
                if row.get(axis):
                    row[axis] = str(float(row[axis]) - displacement)
            for field in ("machine_integrity", "alive_block_count"):
                if field in row:
                    row[field] = ""
            writer.writerow(row)
