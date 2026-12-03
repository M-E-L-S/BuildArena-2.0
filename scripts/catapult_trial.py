"""Validate game controls and score one BuildArena catapult trial."""

from __future__ import annotations

import csv
from functools import lru_cache
import hashlib
import math
from pathlib import Path
import tomllib
import xml.etree.ElementTree as ET

import numpy as np
import quaternion

from buildarena.paths import get_collider_dump_path
from scripts.catapult_frames import ELEVATED_FRAME_HEIGHT
from scripts.run_machine_batch import CONTROL_ROOT
from besiege_cli.inspect_machine import align_blocks, rebuild_machine
from besiege_cli.machine import infer_channels, parse_bsg
from besiege_cli.timeline import resolve_timeline_events


MAX_EVENTS = 12
MIN_EVENT_TIME = 1.0
MIN_RISE = 0.25
MIN_DISTANCE = 0.5
HOLDER_ID = "30"
BOULDER_ID = "36"
HOLDER_CAGE_FACE = "f2"
MIN_HOLDER_TILT_DEG = 5.0
FRAME_IDS = {"0", "1", "15", "41", "63"}



def measure_frame(blocks, neighbors) -> dict:
    """Measure authored game-block origins. Low components are a proxy for separate footings."""
    heights = {key: float(block.geo.position.virtual[1]) for key, block in blocks.items() if block.id in FRAME_IDS}
    bottom = min(heights.values())
    low = {key for key, height in heights.items() if height <= bottom + 0.5001}
    components = 0
    while low:
        components += 1
        stack = [low.pop()]
        while stack:
            adjacent = neighbors[stack.pop()] & low
            low.difference_update(adjacent)
            stack.extend(adjacent)
    return {"height": round(max(heights.values()) - bottom, 4), "low_components": components}


def validate_payload(machine) -> None:
    holders = [block for block in machine.blocks.values() if block.id == HOLDER_ID]
    boulders = [block for block in machine.blocks.values() if block.id == BOULDER_ID]
    if len(holders) != 1 or len(boulders) != 1:
        raise ValueError("Expected exactly one Bomb Holder (ID 30) and one Boulder (ID 36).")
    holder, = holders
    boulder, = boulders
    seat = holder.faces[HOLDER_CAGE_FACE]
    mount = boulder.start_point
    mount_matches = mount is not None and mount.local_id == holder.local_id and mount.color == HOLDER_CAGE_FACE
    seat_position = seat.center.virtual + boulder.root_offset * seat.normal.vec_abs.virtual
    if not mount_matches:
        raise ValueError("Place the Boulder directly on the Bomb Holder's inner cage seat (f2).")
    offset = boulder.geo.position.virtual - seat_position
    if not np.allclose(offset, 0, rtol=0, atol=1e-4):
        raise ValueError(
            f"Boulder is mounted on Bomb Holder f2 but is displaced by {np.linalg.norm(offset):.6g} game units "
            "from the default seat. Finish adjusting the Holder, then reattach the Boulder to f2."
        )


def inspect_trial_machine(bsg: Path, catalog: Path, *, require_payload: bool = False) -> tuple[str, list, dict | None, dict[str, str]]:
    """Get the topology, controls, and authored attachment information."""
    _, exported, _ = parse_bsg(bsg, catalog_path=catalog)
    machine = rebuild_machine(bsg.with_suffix(".json"))
    if require_payload:
        validate_payload(machine)
    pairs = align_blocks(machine, exported)
    blocks = {str(block.local_id): block for _, block in pairs}
    neighbors = {key: set() for key in blocks}
    for key, block in blocks.items():
        for face in (block.start_point, getattr(block, "end_point", None)):
            if face is not None and str(face.local_id) in neighbors:
                other = str(face.local_id)
                neighbors[key].add(other)
                neighbors[other].add(key)

    labels = {key: str(block.id) for key, block in blocks.items()}
    for _ in blocks:
        labels = {
            key: hashlib.sha256("|".join([label, *sorted(labels[n] for n in neighbors[key])]).encode()).hexdigest()
            for key, label in labels.items()
        }
    fingerprint = hashlib.sha256("|".join(sorted(labels.values())).encode()).hexdigest()
    available = infer_channels(exported, catalog_path=catalog)
    channels = [channel for channel in available if channel.keylist_index >= 0 or channel.semantic_member_kind]
    control_indices = {channel.local_index for channel in channels}
    control_blocks = {
        str(raw.local_index): str(block.local_id) for raw, block in pairs if raw.local_index in control_indices
    }
    boulder = next(block for block in blocks.values() if block.id == "36")
    support = None
    if boulder.start_point is not None:
        for exported_block, block in pairs:
            if block.local_id == boulder.start_point.local_id:
                chain = []
                current = block
                seen = set()
                while current is not None and current.local_id not in seen:
                    seen.add(current.local_id)
                    chain.append({"build_id": current.local_id, "block_name": current.name, "block_id": current.id})
                    point = current.start_point
                    current = blocks.get(str(point.local_id)) if point is not None else None
                if require_payload:
                    for child, parent in zip(chain, chain[1:]):
                        if parent["block_id"] != "2":
                            continue
                        wheel = blocks[str(parent["build_id"])]
                        mounted = blocks[str(child["build_id"])]
                        face = wheel.faces[mounted.start_point.color]
                        normal = face.normal.vec_abs.real
                        gap = float((mounted.geo.position.real - face.center.real) @ normal) - mounted.root_offset
                        if gap > 1e-4:
                            raise ValueError(
                                f"Wheel {wheel.local_id} face {face.color} and block {mounted.local_id} "
                                f"have an outward mount offset of {gap:.4f} game units. "
                                "The saved attachment history alone does not verify hub contact."
                            )
                support = {
                    "guid": exported_block.guid, "build_id": block.local_id, "block_name": block.name,
                    "mount_face": boulder.start_point.color,
                    "attachment_chain": chain, "connected_to_start": chain[-1]["block_id"] == "0",
                    "frame_shape": measure_frame(blocks, neighbors),
                }
                guids = {str(part.local_id): raw.guid.lower() for raw, part in pairs}
                support["wheel_neighbors"] = [
                    {"wheel": guids[key], "neighbor": guids[other],
                     "wheel_build_id": key, "neighbor_build_id": other}
                    for key, part in blocks.items() if part.id in {"2", "22"}
                    for other in sorted(neighbors[key]) if blocks[other].id not in {"7", "9"}
                ]
                # Only walk fixed frame materials. A wooden block beyond a moving
                # joint belongs to another assembly and may move by design.
                root_key = next(k for k, part in blocks.items() if part.id == "0")
                fixed = {root_key}
                queue = [root_key]
                while queue:
                    key = queue.pop()
                    for other in neighbors[key] - fixed:
                        if blocks[other].id in FRAME_IDS | {"7"}:
                            fixed.add(other)
                            queue.append(other)
                support["fixed_frame_guids"] = {
                    raw.guid.lower(): str(part.local_id) for raw, part in pairs
                    if str(part.local_id) in fixed and part.id in FRAME_IDS - {"0"}
                }
                joint = next((item for item in chain if item["block_id"] in {"2", "5", "22"}), None)
                support["frame_shape"]["joint_origin_above_base"] = None
                support["mapper_speeds"] = {str(part.local_id): part.mapper_speed for _, part in pairs
                                           if part.mapper_speed is not None}
                support["speed_targets"] = {str(part.local_id): {"guid": raw.guid, "type": part.name}
                                            for raw, part in pairs if part.id in {"2", "22"}}
                support["mount_twists_deg"] = {str(part.local_id): part.mount_twist_deg for _, part in pairs
                                              if part.mount_twist_deg}
                if joint:
                    bottom = min(blocks[k].geo.position.virtual[1] for k in fixed if blocks[k].id in FRAME_IDS)
                    part = blocks[str(joint["build_id"])]
                    support["frame_shape"]["joint_origin_above_base"] = round(float(part.geo.position.virtual[1] - bottom), 4)
                break
    return fingerprint, channels, support, control_blocks


def write_controller(path: Path, plan: dict, channels: list, duration: float, speed_targets=None) -> None:
    events = plan.get("events")
    if set(plan) - {"events", "speeds"} or not isinstance(events, list) or len(events) > MAX_EVENTS:
        raise ValueError(f"Controller must provide an events list of at most {MAX_EVENTS} entries.")
    permitted = {(channel.local_index, channel.channel) for channel in channels}
    used = set()
    for event in events:
        if not isinstance(event, dict) or set(event) != {"time", "block", "channel", "value"}:
            raise ValueError("Each event needs exactly time, block, channel and value.")
        t, block, name, value = (event[key] for key in ("time", "block", "channel", "value"))
        if type(block) is not int or not isinstance(name, str) or (block, name) not in permitted:
            raise ValueError("The controller references an unavailable block or channel.")
        if type(t) not in (float, int) or not MIN_EVENT_TIME <= t < duration - 0.1:
            raise ValueError(f"Event times must be in [{MIN_EVENT_TIME}, {duration - 0.1}).")
        if type(value) not in (float, int) or value not in (0, 1):
            raise ValueError("Control values must be 0 or 1.")
        address = (round(t, 4), block, name)
        if address in used:
            raise ValueError("Duplicate event for the same time and channel.")
        used.add(address)
    if channels and not any(event["value"] == 1 for event in events):
        raise ValueError("A controllable machine requires at least one control event with value=1.")
    resolved = resolve_timeline_events(events, channels)
    schedule = [(event["time"], event["block_guid"], event["channel"], event["value"]) for event in resolved]
    speeds = plan.get("speeds", {})
    if not isinstance(speeds, dict) or speeds.keys() != (speed_targets or {}).keys():
        raise ValueError("Specify one speed for each listed build ID.")
    sliders = []
    for key, value in speeds.items():
        if type(value) not in (int, float) or not 0 <= value <= 2:
            raise ValueError("Choose a numeric speed multiplier in [0, 2].")
        sliders.append((speed_targets[key]["guid"], "speed", float(value)))
    extra = f", {sliders!r}" if sliders else ""
    body = (CONTROL_ROOT / "catapult_trial_controller.py").read_text(encoding="utf-8")
    path.write_text(f"{body}\n\nif __name__ == '__main__':\n    run({schedule!r}, {float(duration)!r}{extra})\n", encoding="utf-8")


@lru_cache(maxsize=1)
def boulder_collider() -> tuple[np.ndarray, float]:
    with get_collider_dump_path().open("rb") as stream:
        colliders = tomllib.load(stream).get("blocks", {}).get("36", {}).get("colliders", {})
    sphere = next((value for value in colliders.values() if value["type"] == "sphere" and value["enabled"]), None)
    if sphere is None:
        raise ValueError("Boulder collision geometry is missing. Refresh the Inspector collider dump with setup.")
    return np.array(sphere["center"], dtype=float), float(sphere["radius"])


def support_rotation(
    base: dict, support: dict, *, activation: float | None, near_ground: float | None, large_drift: float | None = None,
) -> dict:
    """Measure a virtual block's rotation after subtracting the root's rotation."""
    times = sorted(base.keys() & support.keys())
    if near_ground is not None:
        times = [t for t in times if t <= near_ground + 1e-4]
    relative = {t: base[t].conjugate() * support[t] for t in times}

    def max_change(samples: list[float], reference: float) -> float:
        initial = relative[reference]
        angles = (math.degrees(2 * math.acos(min(1.0, abs((initial.conjugate() * relative[t]).w)))) for t in samples)
        return round(max(angles), 2)

    observed = {
        "before_near_ground_deg": max_change(times, times[0]) if len(times) >= 2 else None,
        "before_planned_activation_deg": None,
        "after_planned_activation_before_near_ground_deg": None,
        "vertical_plane_before_large_drift_deg": None,
        "initial_relative_rate_deg_per_s": None,
    }
    held = times if large_drift is None else [t for t in times if t + 1e-4 < large_drift]
    if len(times) >= 2:
        first = times[0]
        second = times[1]
        delta = relative[first].conjugate() * relative[second]
        observed["initial_relative_rate_deg_per_s"] = round(
            math.degrees(2 * math.acos(min(1.0, abs(delta.w)))) / (second - first), 2
        )
        up = quaternion.rotate_vectors(base[first].conjugate(), np.array([0.0, 1.0, 0.0]))
        from_initial = relative[first].conjugate()
        alignment = min((np.dot(up, quaternion.rotate_vectors(relative[t] * from_initial, up)) for t in held),
                        default=1.0)
        tilt = math.degrees(math.acos(float(np.clip(alignment, -1, 1))))
        observed["vertical_plane_before_large_drift_deg"] = round(tilt, 2)
    if activation is not None:
        before = [t for t in times if t + 1e-4 < activation]
        after = [t for t in times if t + 1e-4 >= activation]
        if len(before) >= 2:
            observed["before_planned_activation_deg"] = max_change(before, before[0])
        if before and after:
            observed["after_planned_activation_before_near_ground_deg"] = max_change(after, before[-1])
    return observed


def base_motion(roots: dict, rotations: dict, *, until: float) -> dict:
    positions = [roots[t] for t in sorted(roots) if t <= until + 1e-4]
    orientations = [rotations[t] for t in sorted(rotations) if t <= until + 1e-4]
    displacement = None
    tilt = None
    if len(positions) >= 2:
        x0, z0 = positions[0]
        displacement = round(max(math.hypot(x - x0, z - z0) for x, z in positions), 4)
    if len(orientations) >= 2:
        up = np.array([0.0, 1.0, 0.0])
        initial = quaternion.rotate_vectors(orientations[0], up)
        alignments = [np.dot(initial, quaternion.rotate_vectors(rotation, up)) for rotation in orientations]
        tilt = round(math.degrees(math.acos(float(np.clip(min(alignments), -1, 1)))), 2)
    return {"horizontal_displacement_max": displacement, "tilt_from_initial_max_deg": tilt}


def boulder_motion_in_support_frame(
    points: list, poses: dict, *, activation: float | None, until: float, drift_threshold: float | None = None,
) -> dict:
    """Report change in virtual position relative to the authored support."""
    offsets = []
    for t, *position in points:
        if t > until + 1e-4 or t not in poses:
            continue
        support_pos, support_rotation_at_t = poses[t]
        offset = quaternion.rotate_vectors(support_rotation_at_t.conjugate(), np.asarray(position) - support_pos)
        offsets.append((t, offset))
    change = [(t, float(np.linalg.norm(p - offsets[0][1]))) for t, p in offsets]
    before = [d for t, d in change if activation is not None and t + 1e-4 < activation]
    result = {
        "max_drift_from_initial": round(max(d for _, d in change), 4) if len(change) >= 2 else None,
        "max_drift_before_planned_activation": round(max(before), 4) if len(before) >= 2 else None,
    }
    if drift_threshold is not None:
        result["first_large_drift_time"] = next((t for t, d in change if d >= drift_threshold), None)
    return result


def score_trial(
    bsg: Path, telemetry: Path, duration: float, *, first_activation: float | None = None,
    support: dict | None = None, require_holder_tilt: bool = False,
) -> dict:
    """Score the first qualifying landing in the flat BARREN EXPANSE sandbox."""
    blocks = ET.parse(bsg).findall("./Blocks/Block")
    boulder, = [block.attrib["guid"].lower() for block in blocks if block.get("id") == "36"]
    start, = [block.attrib["guid"].lower() for block in blocks if block.get("id") == "0"]
    offset, radius = boulder_collider()
    roots = {}
    points = []
    support_guid = support["guid"].lower() if support is not None else None
    rotations = {start: {}}
    support_poses = {}
    fixed_guids = (support or {}).get("fixed_frame_guids", {})
    frame_positions = {}
    root_xyz = {}
    if support_guid is not None:
        rotations.setdefault(support_guid, {})
    latest = 0.0
    with telemetry.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            t = float(row["simulation_time"])
            latest = max(latest, t)
            if t > duration + 1e-4:
                continue
            guid = row["block_guid"].lower()
            if guid in fixed_guids:
                xyz = np.array([float(row[k]) for k in "xyz"])
                if np.isfinite(xyz).all():
                    frame_positions.setdefault(t, {})[guid] = xyz
            if guid in rotations:
                components = [row.get(f"q{axis}") for axis in "wxyz"]
                if all(components):
                    rotation = np.array(components, dtype=float)
                    if np.all(np.isfinite(rotation)) and np.any(rotation):
                        rotations[guid][t] = quaternion.from_float_array(rotation).normalized()
                        if guid == support_guid:
                            position = np.array([row[axis] for axis in "xyz"], dtype=float)
                            if np.all(np.isfinite(position)):
                                support_poses[t] = position, rotations[guid][t]
            if guid == start:
                roots[t] = (float(row["x"]), float(row["z"]))
                root_xyz[t] = np.array([float(row[k]) for k in "xyz"])
            elif guid == boulder:
                p = np.array([float(row[axis]) for axis in "xyz"])
                q = np.array([float(row[f"q{axis}"]) for axis in "xyz"])
                w = float(row["qw"])
                p += 2 * np.cross(q, np.cross(q, offset) + w * offset) + offset
                if not math.isfinite(t) or not np.all(np.isfinite(p)):
                    raise ValueError("Non-finite Boulder telemetry.")
                points.append((t, *map(float, p)))

    if latest < duration - 0.12 or len(points) < 3 or not roots:
        raise ValueError("Telemetry does not cover the scoring window or lacks the tracked blocks.")
    points.sort()
    start_time, x0, y0, z0 = points[0]
    if start_time > 0.12:
        raise ValueError("Boulder telemetry started after the beginning of the trial.")
    peak = y0
    contact_height = radius + 0.15
    observations = {"first_planned_activation": first_activation, "first_near_ground": None}
    if support_poses:
        first = min(support_poses)
        before = [p[0][1] for t, p in support_poses.items() if first_activation is not None and t < first_activation]
        observations["holder_origin_height"] = {
            "initial_y": round(float(support_poses[first][0][1]), 4),
            "min_y_before_first_command": round(float(min(before)), 4) if before else None,
        }
    if fixed_guids:
        # Express sampled frame origins in Starting Block coordinates to cancel
        # whole-machine translation and rotation. Missing samples stay unknown.
        reference = {}
        worst = None
        for t in sorted(frame_positions.keys() & rotations[start].keys() & root_xyz.keys()):
            group = frame_positions[t]
            keys = list(group)
            local = quaternion.rotate_vectors(rotations[start][t].conjugate(),
                                               np.array([group[k] for k in keys]) - root_xyz[t])
            for guid, position in zip(keys, local):
                if guid not in reference:
                    if t <= start_time + 1e-4:
                        reference[guid] = position
                    continue
                delta = float(np.linalg.norm(position - reference[guid]))
                if worst is None or delta > worst[0]:
                    worst = delta, t, fixed_guids[guid]
        observations["fixed_frame_motion"] = {
            "expected_blocks": len(fixed_guids), "baseline_blocks": len(reference),
            "max_root_relative_shift": round(worst[0], 4) if worst else None,
            "peak_time": round(worst[1], 4) if worst else None,
            "build_id_at_peak": worst[2] if worst else None,
        }
    for t, x, y, z in points:
        if y <= contact_height:
            observations["first_near_ground"] = {
                "time": round(t, 4),
                "horizontal_displacement": round(math.hypot(x - x0, z - z0), 4),
                "before_planned_activation": t + 1e-4 < first_activation if first_activation is not None else None,
            }
            break
    ground = observations["first_near_ground"]
    until = ground["time"] if ground is not None else duration
    observations["starting_block_motion"] = base_motion(roots, rotations[start], until=until)
    rotation_failure = None
    if support is not None:
        drift = boulder_motion_in_support_frame(
            points, support_poses, activation=first_activation, until=until, drift_threshold=radius,
        )
        observations["boulder_motion_in_support_frame"] = drift
        observations["support_rotation"] = {
            "build_id": support["build_id"], "block_name": support["block_name"],
            **support_rotation(rotations[start], rotations[support_guid], activation=first_activation,
                               near_ground=ground["time"] if ground is not None else None,
                               large_drift=drift["first_large_drift_time"]),
        }
    if require_holder_tilt:
        rotation = observations.get("support_rotation", {}).get("vertical_plane_before_large_drift_deg")
        if support is None or support["block_name"] != "Bomb Holder" or rotation is None:
            raise ValueError("No paired Bomb Holder and Starting Block rotation telemetry was available.")
        if rotation < MIN_HOLDER_TILT_DEG:
            rotation_failure = "insufficient_vertical_holder_rotation"
    for t, x, y, z in points[1:]:
        peak = max(peak, y)
        rise = peak - y0
        if peak <= contact_height or rise < MIN_RISE or y > contact_height:
            continue
        distance = math.hypot(x - x0, z - z0)
        if t not in roots:
            raise ValueError("Starting Block position missing at Boulder landing.")
        root_x, root_z = roots[t]
        separation = math.hypot(x - root_x, z - root_z)
        valid = rotation_failure is None and distance >= MIN_DISTANCE and separation >= max(radius, distance * 0.25)
        return {
            "status": "scored", "valid": valid, "distance": round(distance, 4),
            "rise": round(rise, 4), "landing_time": round(t, 4),
            "reason": "landing_observed" if valid else rotation_failure or "insufficient_displacement_or_separation",
            "observations": observations,
        }
    reason = "no_qualifying_landing" if peak - y0 >= MIN_RISE else "no_rising_flight"
    if points[-1][0] < duration - 0.12:
        reason = "boulder_tracking_ended_before_landing"
    return {"status": "scored", "valid": False, "distance": 0.0, "rise": round(peak - y0, 4),
            "landing_time": None, "reason": rotation_failure or reason, "observations": observations}
