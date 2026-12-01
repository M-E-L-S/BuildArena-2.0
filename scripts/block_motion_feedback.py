"""Summarize observed block motion for later rounds of a Besiege search."""

import csv
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

from buildarena.telemetry_tracks import extract_tracks


TRACKS = {"Starting Block": ["position"], "Boulder": ["position"],
          "Spinning Block": ["angular_velocity"], "Wheel": ["angular_velocity"]}


def add_block_motion(score, candidate, directory: Path):
    """Keep raw samples on disk and bounded per-instance evidence in observations."""
    observations = score.setdefault("observations", {})
    if "block_motion" in observations:
        return
    try:
        prepared = list(directory.glob("*_prepared.bsg"))
        machine = prepared[0] if len(prepared) == 1 else Path(candidate["bsg"])
        pairs = (candidate.get("boulder_support") or {}).get("wheel_neighbors", [])
        spec = dict(TRACKS)
        for pair in pairs:
            for role in ("wheel", "neighbor"):
                spec[pair[role]] = ["position"]
        tracks = extract_tracks(directory / "telemetry.csv", spec, machine)
        full = json.loads(Path(tracks["tracks_file"]).read_text(encoding="utf-8"))
        metrics = score.get("metrics") or {}
        landing = metrics.get("landing")
        samples = metrics.get("path_samples") or []
        end = landing or (samples[-1] if samples else None)
        summary = {"window_end": "first_contact" if landing else "last_observation",
                   "cutoff_s": end[0] if end else None, "first_control_input_s": candidate.get("first_control_input"),
                   "unmatched_targets": tracks["unmatched_targets"], "blocks": {}}
        positions = {}
        for item in full["series"]:
            if "position" in item["quantities"] and pairs:
                col = 2 + item["quantities"].index("position")
                positions[item["block_guid"]] = {r[0]: (r[1], r[col]) for r in item["samples"]
                                                  if (end is None or r[1] <= end[0]) and r[col] is not None}
            if item["block_name"] not in TRACKS:
                continue
            col = 2 + item["quantities"].index(TRACKS[item["block_name"]][0])
            rows = [(r[0], r[1], r[col]) for r in item["samples"]
                    if (end is None or r[1] <= end[0]) and r[col] is not None]
            block = {"name": item["block_name"], "valid_samples": len(rows)}
            summary["blocks"][item["block_guid"]] = block
            if not rows:
                continue
            block.update(first_sample_s=rows[0][1], last_sample_s=rows[-1][1])
            if TRACKS[item["block_name"]] == ["position"]:
                block["origin_delta_xyz"] = [round(b-a, 5) for a,b in zip(rows[0][2], rows[-1][2])]
            else:
                peak = max(rows, key=lambda r: math.hypot(*r[2]))
                block.update(peak_angular_speed=round(math.hypot(*peak[2]), 5), peak_time_s=peak[1])
        if pairs:
            drift_time = (observations.get("boulder_motion_in_support_frame") or {}).get("first_large_drift_time")
            summary["first_large_payload_drift_s"] = drift_time
            changes = []
            for pair in pairs:
                wheel = positions.get(pair["wheel"], {})
                neighbor = positions.get(pair["neighbor"], {})
                distances = [(wheel[k][0], math.dist(wheel[k][1], neighbor[k][1]))
                             for k in sorted(wheel.keys() & neighbor.keys())]
                change = {k: pair[k] for k in ("wheel_build_id", "neighbor_build_id")}
                change["matched_samples"] = len(distances)
                if len(distances) >= 2:
                    t, farthest = max(distances, key=lambda sample: sample[1])
                    change.update(baseline_s=distances[0][0], max_increase=round(farthest-distances[0][1], 4),
                                  peak_time_s=t)
                    early = [d for t, d in distances if drift_time is not None and t < drift_time]
                    if len(early) >= 2:
                        change["max_increase_before_payload_drift"] = round(max(early)-early[0], 4)
                changes.append(change)
            summary["wheel_neighbor_origin_separation"] = changes
        observations["block_motion"] = summary
        score["block_tracks_file"] = tracks["tracks_file"]
    except (OSError, ValueError, TypeError, KeyError, csv.Error, ET.ParseError) as exc:
        score["block_tracks_error"] = str(exc)
