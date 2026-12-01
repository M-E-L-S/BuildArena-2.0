"""Score a Besiege boulder's first observed flat-ground landing and summarize telemetry."""

import argparse
import csv
from functools import lru_cache
import json
import math
from pathlib import Path
import tomllib
import xml.etree.ElementTree as ET

import numpy as np
import quaternion

from buildarena.paths import get_collider_dump_path
from buildarena.block_identity import canonical_block_name
from buildarena.search import Evaluation, RunFailed
from buildarena.search.runner import simulate
from control.controller_sdk.protocol import FLAT_LEVEL_RECEIPT_FILE, FLAT_LEVEL_SCHEMA
from .trajectory_events import PoseEvents


@lru_cache(maxsize=4)
def _sphere(path, mtime_ns):
    with path.open("rb") as stream:
        block = tomllib.load(stream)["blocks"]["36"]
    colliders = [c for c in block["colliders"].values() if c["enabled"] and not c["is_trigger"]]
    if len(colliders) != 1 or colliders[0]["type"] != "sphere":
        raise ValueError("Expected one solid sphere collider for Boulder")
    c = colliders[0]
    rotation = quaternion.as_rotation_matrix(np.quaternion(*c["local_rotation"]))
    center = rotation @ (np.array(c["center"]) * c["local_scale"]) + c["local_position"]
    return center, c["radius"] * max(map(abs, c["local_scale"]))


def _number(row, name):
    value = float(row[name])
    if not math.isfinite(value):
        raise ValueError(f"Nonfinite {name}")
    return value


def _center(row, offset):
    q = np.quaternion(*[_number(row, k) for k in ("qw", "qx", "qy", "qz")])
    if abs(q) < 1e-9:
        raise ValueError("Invalid boulder quaternion")
    position = np.array([_number(row, axis) for axis in "xyz"])
    return (position + quaternion.as_rotation_matrix(q) @ offset).tolist()


def _damage(rows, parts, payload):
    events = {}
    observed = {}
    health_seen = set()
    last_health = {}
    depleted = {}
    maxima = {}
    last_seq = -1
    for row in rows:
        guid = row["block_guid"].lower()
        seq, t = int(row["sample_sequence"]), _number(row, "simulation_time")
        last_seq = max(last_seq, seq)
        for field in ("alive_block_count", "machine_integrity"):
            if row.get(field):
                value = _number(row, field)
                peak = maxima.get(field, value)
                if value < peak - 1e-6:
                    events.setdefault(field, dict(signal=field, time_s=t, before=peak, value=value))
                maxima[field] = max(peak, value)
        if guid == payload or guid not in parts:
            continue
        observed[guid] = (seq, t)
        if row.get("health_valid") == "1":
            health, maximum = _number(row, "health"), _number(row, "health_max")
            if maximum > 0:
                health_seen.add(guid)
                previous = last_health.get(guid)
                if previous and previous[0] == seq - 1 and previous[2] > 0 >= health and previous[1] < t:
                    depleted.setdefault(guid, dict(event="part_health_depleted", evidence="recorded_health",
                                        guids=[guid], sample_sequence=seq, time_s=t,
                                        sample_bracket=[seq-1, seq], time_bracket_s=[previous[1], t]))
                last_health[guid] = seq, t, health
                if health < maximum - 1e-6:
                    events.setdefault((guid, "health"), dict(signal="health_below_max", guid=guid,
                                      type_id=parts[guid], time_s=t, health=health, health_max=maximum))
        if row.get("fire_valid") == "1" and row.get("fire_burned") == "1":
            events.setdefault((guid, "burned"), dict(signal="burned", guid=guid, type_id=parts[guid], time_s=t))
    for guid, (seq, t) in observed.items():
        if seq < last_seq:
            events[(guid, "missing")] = dict(signal="tracking_ended", guid=guid, type_id=parts[guid],
                                              last_seen_s=t)
    direct_signals = {"health_below_max", "burned"}
    evidence = sorted(events.values(), key=lambda e: e["signal"] not in direct_signals)
    if evidence and evidence[0]["signal"] in direct_signals:
        status = "part_damage_observed"
    elif evidence:
        status = "possible_damage"
    elif health_seen or maxima:
        status = "no_obvious_damage_observed"
    else:
        status = "unknown"
    return dict(status=status, evidence_count=len(evidence), evidence=evidence[:12],
                structure_blocks=len(parts) - 1, observed_blocks=len(observed),
                health_covered_blocks=len(health_seen), machine_fields=sorted(maxima)), last_seq, list(depleted.values())


def score_trajectory(machine, trajectory, *, ground_y=0.0, tolerance=0.02, collider_dump=None,
                     ground_bounds=None):
    """Use first recorded center as XZ origin. Raise RunFailed if landing is unresolved."""
    path = Path(trajectory).resolve()
    if not math.isfinite(ground_y) or not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("Expected a finite ground height and nonnegative contact tolerance")
    blocks = ET.parse(machine).findall("./Blocks/Block")
    rocks = [b for b in blocks if b.get("id") == "36"]
    if len(rocks) != 1:
        raise RunFailed("Expected exactly one Boulder (type 36)")
    rock = rocks[0]
    guid = rock.attrib["guid"].lower()
    parts = {b.attrib["guid"].lower(): int(b.attrib["id"]) for b in blocks}
    scale = [float(rock.find("Transform/Scale").attrib[k]) for k in "xyz"]
    dump = get_collider_dump_path(dump_path=collider_dump)
    offset, radius = _sphere(dump, dump.stat().st_mtime_ns)
    offset = offset * scale
    radius *= max(map(abs, scale))
    try:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            rows = csv.DictReader(stream)
            if not {"sample_sequence", "simulation_time", "block_guid", *"xyz", "qw", "qx", "qy", "qz"} <= set(rows.fieldnames or ()):
                raise ValueError("Missing pose, time or identity columns")
            points = []
            pose_events = PoseEvents(blocks)
            def record_rock():
                for row in rows:
                    block_guid = row["block_guid"].lower()
                    pose_events.observe(block_guid, row)
                    if block_guid == guid:
                        points.append((int(row["sample_sequence"]), _number(row, "simulation_time"),
                                       _center(row, offset)))
                    yield row
            damage, final_seq, depleted = _damage(record_rock(), parts, guid)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RunFailed(f"Cannot read trajectory {path}: {exc}") from exc

    # A tolerance band accommodates sampled solver contacts. Interpolate a
    # crossing of the nominal plane when bracketed, otherwise use the sample.
    plane = ground_y + radius
    airborne = False
    end = None
    bracket = None
    method = None
    status = "no_airborne_sample"
    track = []
    landing_event = None
    for index, (seq, t, xyz) in enumerate(points):
        if (index == 0 and seq != 0) or (index and (seq != points[index-1][0] + 1 or t <= points[index-1][1])):
            status = "incomplete_track"
            break
        if ground_bounds is not None:
            min_x, max_x, min_z, max_z = ground_bounds
            if not (min_x + radius <= xyz[0] <= max_x - radius
                    and min_z + radius <= xyz[2] <= max_z - radius):
                track.append([t, *xyz])
                status = "outside_flat_level"
                break
        if airborne and index >= 2:
            # A near-floor reversal can be a bounce entirely between samples.
            # A later crossing would then overstate the first landing distance.
            _, prev_t, prev = points[index-1]
            _, earlier_t, earlier = points[index-2]
            descent = earlier[1] - prev[1]
            if (descent > 0 and xyz[1] > prev[1] and
                    prev[1] - plane <= descent * (t - prev_t) / (prev_t - earlier_t)):
                track.append([t, *xyz])
                bracket = [prev_t, t]
                status = "possible_missed_contact"
                break
        if airborne and xyz[1] <= plane + tolerance:
            _, prev_t, prev = points[index-1]
            bracket = [prev_t, t]
            method = "interpolated_ground_crossing" if xyz[1] <= plane else "sample_in_contact_band"
            fraction = min(1., (prev[1] - plane) / (prev[1] - xyz[1]))
            end = [prev_t + fraction * (t - prev_t),
                   *[a + fraction * (b-a) for a, b in zip(prev, xyz)]]
            track.append(end)
            status = "landed"
            landing_event = dict(event="first_landing", evidence=method, guids=[guid],
                                 time_s=end[0], sample_sequence=seq,
                                 sample_bracket=[seq-1, seq], time_bracket_s=bracket)
            break
        track.append([t, *xyz])
        if xyz[1] > plane + tolerance:
            airborne = True
            status = "landing_unobserved"
    if not points:
        status = "missing_payload"
    elif status in ("no_airborne_sample", "landing_unobserved") and points[-1][0] < final_seq:
        status = "payload_tracking_ended"
    elif len(points) == 1 and status == "no_airborne_sample":
        status = "incomplete_track"
    metrics = dict(outcome=status, payload_guid=guid, ground_y=ground_y, contact_tolerance=tolerance,
                   origin=track[0] if track else None, landing=end, landing_bracket_s=bracket,
                   landing_method=method, damage=damage, trajectory_file=str(path),
                   path_columns=["time_s", "center_x", "center_y", "center_z"])
    indices = np.linspace(0, len(track)-1, min(12, len(track)), dtype=int)
    metrics["path_samples"] = [track[i] for i in indices]
    metrics["apex"] = max(track, key=lambda point: point[2], default=None)
    inferred, coverage = pose_events.labels(points, guid, radius, dump)
    primary = ([landing_event] if landing_event else []) + [e for e in inferred if e["event"] == "payload_clear_of_holder"]
    faults = sorted(depleted + [e for e in inferred if e["event"] == "possible_structure_detachment"],
                    key=lambda e: e["time_s"])
    metrics["events"] = sorted(primary + faults[:16], key=lambda e: e["time_s"])
    for event in metrics["events"]:
        event["block_names"] = [canonical_block_name(parts[g]) for g in event["guids"]]
    metrics["event_coverage"] = {**coverage, "omitted_fault_events": max(0, len(faults)-16)}
    if status not in ("landed", "no_airborne_sample"):
        raise RunFailed(f"Boulder first landing unresolved: {status}", metrics=metrics)
    distance = math.hypot(end[1] - track[0][1], end[3] - track[0][3]) if end else 0.
    metrics["horizontal_displacement"] = distance
    return Evaluation(distance, metrics)


def score_run(machine, trajectory):
    """Pick up the recorded plane and member-local bounds from the runner."""
    receipt = Path(trajectory).with_name(FLAT_LEVEL_RECEIPT_FILE)
    if not receipt.is_file():
        return score_trajectory(machine, trajectory)
    try:
        level = json.loads(receipt.read_text(encoding="utf-8"))
        if level["schema"] != FLAT_LEVEL_SCHEMA:
            raise ValueError("unsupported schema")
        x, z, y, width, depth = (float(level[k]) for k in ("x", "z", "ground_y", "width", "depth"))
        if not all(math.isfinite(v) for v in (x, z, y, width, depth)) or min(width, depth) <= 0:
            raise ValueError("invalid platform dimensions")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RunFailed(f"Cannot read flat level receipt {receipt}: {exc}") from exc
    bounds = (x - width / 2, x + width / 2, z - depth / 2, z + depth / 2)
    return score_trajectory(machine, trajectory, ground_y=y, ground_bounds=bounds)


def score_controlled_run(machine, trajectory, first_input):
    """Apply the native Superflat template's first-input eligibility rule."""
    result = score_run(machine, trajectory)
    landing = result.metrics["landing"]
    if first_input is not None and landing is not None and landing[0] <= first_input:
        raise RunFailed("Payload landed before the first control input", metrics=result.metrics)
    return result


def evaluate(machine, controller, folder, *, flat_level=None, native_level=None):
    """Template.evaluate for a sandbox or a flat custom level."""
    options = ["--reload-sandbox", "--recorder-hz", "50", "--post-completion-hold", "10"]
    if flat_level is not None:
        options.extend(["--flat-level", str(Path(flat_level).resolve())])
    if native_level is not None:
        options.extend(["--native-level", str(Path(native_level).resolve())])
    run = simulate(machine, controller, folder, sandbox="BARREN EXPANSE", options=options)
    return score_run(machine, run / "telemetry.csv")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("machine", type=Path)
    parser.add_argument("trajectory", type=Path)
    parser.add_argument("--ground-y", type=float, help="Override the recorded ground height")
    args = parser.parse_args()
    try:
        if args.ground_y is None:
            result = score_run(args.machine, args.trajectory)
        else:
            result = score_trajectory(args.machine, args.trajectory, ground_y=args.ground_y)
        print(json.dumps(dict(score=result.score, metrics=result.metrics), indent=2))
    except RunFailed as exc:
        print(json.dumps(dict(error=str(exc), metrics=exc.metrics), indent=2))
        raise SystemExit(1)
