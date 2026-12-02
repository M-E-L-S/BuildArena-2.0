"""Offline Besiege stability, collision and connection-load evaluators."""
import argparse
import json
import math
from pathlib import Path

import numpy as np

from .offline_checks import Cuts, Loads, overlaps, stability
from .offline_model import read_model
from .offline_motion import make_rotors
from .paths import resolve_project_path


def controller_events(path, model):
    if not path:
        return [], None
    payload = json.loads(resolve_project_path(path=path).read_text("utf-8-sig"))
    if payload.get("schema") != "buildarena.control_timeline.v2" or not isinstance(payload.get("events"), list):
        raise ValueError("Expected buildarena.control_timeline.v2 JSON with events.")
    events = []
    for e in payload["events"]:
        if ("block" in e) == ("block_guid" in e):
            raise ValueError("Each event needs either an inspect-machine block index or its BSG GUID.")
        index = e.get("block") if "block" in e else model.guids.get(str(e["block_guid"]).lower())
        if type(index) is not int or not 0 <= index < len(model.bodies):
            raise ValueError(f"Unknown timeline block: {e}")
        t, value = float(e["time"]), float(e["value"])
        if not math.isfinite(t) or t < 0 or not math.isfinite(value):
            raise ValueError(f"Invalid timeline time or value: {e}")
        events.append((t, index, str(e["channel"]), value))
    return sorted(events, key=lambda e: e[0]), payload.get("duration_seconds")


def assess(source, kind, timeline=None, duration_s=None, ground_y=None, gravity=32.8):
    if kind not in ("stability", "collision", "structure"):
        raise ValueError(f"Unknown assessment {kind}")
    if not math.isfinite(gravity) or gravity < 0:
        raise ValueError("gravity must be a finite nonnegative acceleration.")
    model = read_model(source)
    n = len(model.bodies)
    identity = np.eye(4)
    rest = [[p.placed(identity) for p in b.solids] for b in model.bodies]
    placed = [p for parts in rest for p in parts]
    if not placed:
        raise ValueError("No solid collider geometry available.")
    # A free Boulder does not follow the fixed-base motion model.
    collision_rest = [parts if body.name != "Boulder" else []
                      for body, parts in zip(model.bodies, rest)]
    collision_parts = [part for parts in collision_rest for part in parts]
    if ground_y is None:
        use_spawn = isinstance(source, Path) and source.suffix.lower() == ".bsg" and kind != "stability"
        ground_parts = placed if kind == "stability" else collision_parts
        ground_y = 0. if use_spawn else min((p.low[1] for p in ground_parts), default=0.)
    if not math.isfinite(ground_y):
        raise ValueError("ground_y must be finite.")
    cuts = Cuts(model)
    report = dict(assessment=kind, coordinates="Unity XYZ, +Y up", ground_y=float(ground_y),
                  components=cuts.components, mass_model="registry/ballast mass, volume-weighted prefab solids",
                  blocks=[dict(index=i, guid=b.guid, build_id=model.build_ids.get(b.guid),
                               prefab=b.name, mass=b.mass, center_xyz=b.center.tolist())
                          for i, b in enumerate(model.bodies)], limitations=model.notes)
    if kind == "stability":
        if timeline or duration_s:
            raise ValueError("Stability uses the saved rest pose.")
        report["stability"] = stability(model.bodies, placed, ground_y)
        if len(cuts.components) > 1:
            report["component_stability"] = [
                stability([model.bodies[i] for i in group], [p for i in group for p in rest[i]], ground_y)
                for group in cuts.components
            ]
            report["stability"] = dict(status="disconnected_components", margin=None,
                                       center_of_mass_xyz=report["stability"]["center_of_mass_xyz"],
                                       mass=report["stability"]["mass"])
        if model.notes:
            report["stability"]["coverage"] = "partial geometry"
        return report

    loads = Loads(model, cuts) if kind == "structure" else None
    events, declared = controller_events(timeline, model)
    if duration_s is None:
        duration_s = declared if declared is not None else (events[-1][0] + .1 if events else 0.)
    duration_s = float(duration_s)
    if not math.isfinite(duration_s) or duration_s < 0:
        raise ValueError("duration_s must be finite and nonnegative.")
    rotors = make_rotors(model, cuts) if duration_s else {}
    baseline = overlaps(collision_parts)
    initial_low = {i: min(p.low[1] for p in parts) for i, parts in enumerate(collision_rest) if parts}
    report.update(initial_intersections=[dict(blocks=list(pair), depth=v) for pair, v in sorted(baseline.items())],
                  initial_ground_clearance={str(i): float(y-ground_y) for i, y in initial_low.items()},
                  first_obstruction=None, drive_path=[], fixed_base_index=model.root,
                  motion_model="fixed base, rigid branches, dry v1 motor, no ground reactions or impacts")
    rotors_by_block = {i: r for r in rotors.values() for i in r.group}
    group_ids = {i: r.index for i, r in rotors_by_block.items()}
    report["drives"] = {str(i): dict(moving_blocks=r.group, pivot_xyz=r.pivot.tolist(),
                                     axis_xyz=r.axis.tolist(), inertia=r.inertia) for i, r in rotors.items()}
    transforms = np.tile(identity, (n, 1, 1))
    initial_centers = np.asarray([b.center for b in model.bodies])
    centers = initial_centers.copy()
    accels, moments = np.zeros((n, 3)), np.zeros((n, 3))
    if loads:
        loads.resting_support(model, placed, ground_y, gravity)
        loads.observe(model, 0., transforms, centers, accels, moments, gravity)

    def sample(t):
        return dict(time_s=round(t, 9), motors={str(i): r.record() for i, r in rotors.items()})

    if duration_s:
        report["drive_path"].append(sample(0.))
    report["requested_duration_s"] = duration_s
    report["unsupported_command"] = None
    for event_time, index, channel, value in events:
        if event_time > duration_s:
            break
        if index not in rotors or channel not in ("ForwardKey", "BackwardKey"):
            report["unsupported_command"] = dict(time_s=event_time, block=index, channel=channel)
            model.notes.append(f"No calibrated motion model for {model.bodies[index].name}[{index}].{channel}")
            duration_s = event_time
            break
        if value not in (0., 1.):
            raise ValueError("Wheel key channels expect 0 or 1.")
    t, cursor, step = 0., 0, 0
    last_clear = 0.
    if duration_s and not rotors:
        model.notes.append("No supported moving drive. Only the initial pose was evaluated.")
    while t < duration_s - 1e-10 and rotors:
        while cursor < len(events) and events[cursor][0] <= t + 1e-10:
            _, i, channel, value = events[cursor]
            rotors[i].command(channel, value)
            cursor += 1
        end = min(t + .01, duration_s)
        if cursor < len(events):
            end = min(end, events[cursor][0])
        dt = end - t
        old = {i: r.angle for i, r in rotors.items()}
        for r in rotors.values():
            r.advance(dt, gravity)
        # Check intermediate geometry during each physics tick, at most 2 degrees per subdivision.
        subdivisions = max(1, math.ceil(max(abs(r.angle-old[i]) for i, r in rotors.items()) / math.radians(2.)))
        for k in range(1, subdivisions + 1):
            fraction = k / subdivisions
            stamp = t + dt * fraction
            for i, r in rotors.items():
                transforms[r.group] = r.pose(old[i] + (r.angle-old[i]) * fraction)
            placed = []
            ground_hits = []
            for i, parts in enumerate(collision_rest):
                if i in rotors_by_block and parts:
                    parts = [p.placed(transforms[i]) for p in model.bodies[i].solids]
                    low = min(p.low[1] for p in parts)
                    if low < min(ground_y, initial_low[i]) - 1e-5:
                        ground_hits.append(i)
                placed.extend(parts)
            collisions = overlaps(placed, group_ids)
            hits = [list(pair) for pair, depth in collisions.items()
                    if depth > baseline.get(pair, 0.) + 1e-5]
            if loads:
                for i, r in rotors_by_block.items():
                    rot = transforms[i, :3, :3]
                    centers[i] = rot @ initial_centers[i] + transforms[i, :3, 3]
                    radius = centers[i] - r.pivot
                    omega = r.omega * r.axis
                    alpha = r.alpha * r.axis
                    accels[i] = np.cross(alpha, radius) + np.cross(omega, np.cross(omega, radius))
                    inertia = rot @ model.bodies[i].inertia @ rot.T
                    moments[i] = inertia @ alpha + np.cross(omega, inertia @ omega)
                loads.observe(model, stamp, transforms, centers, accels, moments, gravity)
            if ground_hits or hits:
                report["first_obstruction"] = dict(interval_s=[last_clear, stamp], ground_blocks=ground_hits,
                                                    self_pairs=hits)
                # The obstructed sample marks the end of the unconstrained estimate.
                for i, r in rotors.items():
                    r.angle = old[i] + (r.angle-old[i]) * fraction
                break
            last_clear = stamp
        step += 1
        t = stamp
        if step <= 2 or step % 5 == 0 or t >= duration_s-1e-10 or report["first_obstruction"]:
            report["drive_path"].append(sample(t))
        if report["first_obstruction"]:
            break
    report["evaluated_until_s"] = t
    if loads:
        report.update(connections=loads.rows, detached_slice_order=cuts.order)
    report["limitations"] = sorted(set(model.notes))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("stability", "collision", "structure"))
    parser.add_argument("machine", type=Path, help="BSG or valid-only build history JSON")
    parser.add_argument("--timeline", type=Path)
    parser.add_argument("--duration-s", type=float)
    parser.add_argument("--ground-y", type=float)
    parser.add_argument("--gravity", type=float, default=32.8)
    args = parser.parse_args()
    print(json.dumps(assess(resolve_project_path(path=args.machine), args.kind, args.timeline,
                            args.duration_s, args.ground_y, args.gravity), ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
