"""Conservative event labels from recorded Besiege block poses."""

from functools import lru_cache
from itertools import combinations
import numpy as np
import quaternion

from buildarena.collider_loader import build_collider_mesh


# Only neighboring, normally rigid frame blocks participate in this diagnostic.
FRAME_TYPES = {0, 1, 15, 63}
HOLDER = 30
CONTACT_MARGIN = 0.15
FRAME_GAP = 0.25
HOLDER_GAP = 0.02
CONFIRM_SAMPLES = 3


@lru_cache(maxsize=64)
def _bounds(type_id, dump, mtime):
    mesh = build_collider_mesh(block_id=type_id, dump_path=dump)
    return None if mesh is None else mesh.bounds


def _crossing(seq, times, gap, threshold, name, guids):
    """Find the first bracketed crossing that persists across contiguous samples."""
    above = gap > threshold
    n = CONFIRM_SAMPLES
    for i in np.flatnonzero(above[1:] & ~above[:-1]) + 1:
        last = i + n - 1
        if (last < len(seq) and seq[last] - seq[i-1] == n and above[i:last+1].all()
                and np.all(np.diff(times[i-1:last+1]) > 0)):
            return dict(event=name, evidence="geometry_estimate", guids=list(guids),
                        sample_sequence=int(seq[i]), time_s=float(times[i]),
                        sample_bracket=[int(seq[i-1]), int(seq[i])],
                        time_bracket_s=[float(times[i-1]), float(times[i])],
                        confirmed_sequence=int(seq[last]), gap=float(gap[i]), threshold=threshold)


def _box_gap(a, b, indices_a, indices_b):
    # Project B's box onto A's three axes. A positive component proves a gap.
    ra, rb = a["rotation"][indices_a], b["rotation"][indices_b]
    delta = b["center"][indices_b] - a["center"][indices_a]
    relative = ra.transpose(0, 2, 1)
    local = (relative @ delta[..., None])[..., 0]
    extent = np.abs(relative @ rb) @ b["extent"]
    return np.max(np.abs(local) - a["extent"] - extent, axis=1)


class PoseEvents:
    def __init__(self, blocks):
        self.shapes = {}
        self.records = {}
        for block in blocks:
            kind = int(block.get("id"))
            if kind not in FRAME_TYPES | {HOLDER}:
                continue
            guid = block.get("guid").lower()
            scale = block.find("Transform/Scale")
            self.shapes[guid] = kind, [float(scale.get(k)) for k in "xyz"] if scale is not None else [1]*3
            self.records[guid] = []

    def observe(self, guid, row):
        if guid not in self.records:
            return
        try:
            pose = [float(row[k]) for k in ("x", "y", "z", "qw", "qx", "qy", "qz")]
            self.records[guid].append((int(row["sample_sequence"]), float(row["simulation_time"]), *pose))
        except (TypeError, ValueError, KeyError):
            pass  # Missing part poses must not invalidate the distance score.

    def labels(self, points, payload, radius, dump):
        boxes = {}
        for guid, rows in self.records.items():
            if not rows:
                continue
            data = np.asarray(rows)
            data = data[np.isfinite(data).all(axis=1) & (np.linalg.norm(data[:, 5:], axis=1) > 1e-9)]
            if not len(data) or data[0, 0] != 0 or np.any(np.diff(data[:, 0]) <= 0):
                continue
            kind, scale = self.shapes[guid]
            try:
                bounds = _bounds(kind, dump, dump.stat().st_mtime_ns)
            except (KeyError, ValueError, RuntimeError, FileNotFoundError):
                continue
            if bounds is None:
                continue
            bounds = bounds * scale
            rotation = quaternion.as_rotation_matrix(quaternion.as_quat_array(data[:, 5:]))
            boxes[guid] = dict(seq=data[:, 0].astype(int), time=data[:, 1], rotation=rotation,
                               center=data[:, 2:5] + rotation @ bounds.mean(axis=0),
                               extent=np.abs(bounds[1]-bounds[0])/2)
        events = []
        checked = 0
        frames = [g for g in boxes if self.shapes[g][0] in FRAME_TYPES]
        for a, b in combinations(frames, 2):
            first, second = boxes[a], boxes[b]
            if (max(_box_gap(first, second, [0], [0])[0], _box_gap(second, first, [0], [0])[0])
                    > CONTACT_MARGIN):
                continue
            seq, ia, ib = np.intersect1d(first["seq"], second["seq"], return_indices=True)
            same = first["time"][ia] == second["time"][ib]
            seq, ia, ib = seq[same], ia[same], ib[same]
            if not len(seq) or seq[0] != 0:
                continue
            checked += 1
            gap = np.maximum(_box_gap(first, second, ia, ib), _box_gap(second, first, ib, ia))
            event = _crossing(seq, first["time"][ia], gap, FRAME_GAP, "possible_structure_detachment", (a,b))
            if event:
                events.append(event)
        candidates = []
        if points and points[0][0] == 0:
            rock_seq = np.array([p[0] for p in points])
            rock_time = np.array([p[1] for p in points])
            centers = np.array([p[2] for p in points])
            for guid, box in boxes.items():
                if self.shapes[guid][0] != HOLDER:
                    continue
                seq, i, j = np.intersect1d(rock_seq, box["seq"], return_indices=True)
                same = rock_time[i] == box["time"][j]
                seq, i, j = seq[same], i[same], j[same]
                if not len(seq) or seq[0] != 0:
                    continue
                local = (box["rotation"][j].transpose(0, 2, 1) @
                         (centers[i] - box["center"][j])[..., None])[..., 0]
                gap = np.linalg.norm(np.maximum(np.abs(local) - box["extent"], 0), axis=1) - radius
                if gap[0] <= 0:
                    candidates.append((guid, seq, rock_time[i], gap))
        holder_count = sum(kind == HOLDER for kind, _ in self.shapes.values())
        seen_holders = sum(self.shapes[g][0] == HOLDER for g in boxes)
        if len(candidates) == 1 and seen_holders == holder_count:
            guid, seq, t, gap = candidates[0]
            event = _crossing(seq, t, gap, HOLDER_GAP, "payload_clear_of_holder", (payload,guid))
            if event:
                events.append(event)
        return events, dict(initial_holder_candidates=len(candidates), holder_count=holder_count,
                            observed_holders=seen_holders, observed_frame_blocks=len(frames), checked_frame_pairs=checked,
                            frame_types=sorted(FRAME_TYPES), confirmation_samples=CONFIRM_SAMPLES)
