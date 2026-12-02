"""Read retained per-candidate recordings while the Planner is deciding its next round."""
import csv
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

from buildarena.rendering.trajectory import trajectory_png
from buildarena.telemetry_tracks import extract_tracks


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def resolve_run(row, trial):
    stage = Path(row["best"]).parent if row.get("best") else Path(row["directory"])
    if trial == "best" and not row.get("best"):
        trial = "baseline"
    if trial == "best":
        receipt = read(row["best"])
        local = Path(row["static"]).parent
    elif trial == "baseline" or type(trial) is int and trial == 1:
        handoff = stage / "handoff.json"
        receipt = read(handoff) if handoff.exists() else {}
        local = stage / "baseline"
    elif type(trial) is int and row.get("search"):
        history = read(row["search"])
        item = next((t for t in history["trials"] if t["id"] == trial), None)
        if item is None:
            raise ValueError("Unknown trial ID")
        if item.get("directory"):
            return Path(item["directory"]) / "simulation"
        return Path(row["search"]).parent / f"trial-{trial:05d}" / "simulation"
    else:
        raise ValueError("Expected best, baseline or an existing numeric trial ID")
    if receipt.get("simulation"):
        return Path(receipt["simulation"])
    # Earlier receipts often have a renderer manifest or a tracked CSV.
    metrics = receipt.get("metrics", {})
    tracks = metrics.get("telemetry_tracks") or {}
    if tracks.get("trajectory_file"):
        return Path(tracks["trajectory_file"]).parent
    recording = metrics.get("recording") or {}
    if recording.get("path"):
        return Path(recording["path"]).parent.parent
    return local / "simulation"


def review(archive, call, folder):
    rows = {r["candidate"]: r for r in archive}
    try:
        row = rows[call["candidate"]]
        tool = call["tool"]
        if tool == "trials":
            trials = read(row["search"])["trials"] if row.get("search") else []
            return {"trials": [{k: t[k] for k in ("id", "status", "score", "params", "error") if k in t}
                               for t in trials], "candidate_status": row["status"]}
        if tool == "static":
            trial = call.get("trial", "best")
            if trial == "best":
                path = Path(row["static"])
            elif trial == "baseline" or trial == 1:
                stage = Path(row["best"]).parent if row.get("best") else Path(row["directory"])
                path = stage / "baseline" / "static.json"
            else:
                history = read(row["search"])
                item = next((t for t in history["trials"] if t["id"] == trial), None)
                if item is None:
                    raise ValueError("Unknown trial")
                directory = item.get("directory") or Path(row["search"]).parent / f"trial-{trial:05d}"
                path = Path(directory) / "static.json"
            return {"static": read(path)}
        run = resolve_run(row, call.get("trial", "best"))
        csv_path = run / "telemetry.csv"
        prepared = list(run.glob("*_prepared.bsg"))
        if not csv_path.is_file() or len(prepared) != 1:
            raise ValueError("No retained telemetry.csv and unique prepared BSG for this run")
        if tool == "inventory":
            blocks = [{k: b.attrib[k] for k in ("id", "guid")} for b in ET.parse(prepared[0]).findall("./Blocks/Block")]
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                first = last = None
                for entry in reader:
                    last = [int(entry["sample_sequence"]), float(entry["simulation_time"])]
                    if first is None:
                        first = last
                return {"blocks": blocks, "columns": reader.fieldnames, "first": first, "last": last}
        if tool == "frame":
            selection = {k: call[k] for k in ("sample_sequence", "time_s") if k in call}
            png = trajectory_png(csv_path, machine_bsg=prepared[0], **selection)
            path = folder / "frame.png"
            path.write_bytes(png)
            return {"image": str(path), **selection}
        if tool == "tracks":
            start, end = call.get("start_s", -math.inf), call.get("end_s", math.inf)
            if start > end:
                raise ValueError("start_s exceeds end_s")
            result = extract_tracks(csv_path, call["tracks"], prepared[0], output_dir=folder)
            data = read(result["tracks_file"])
            for preview, series in zip(result["series"], data["series"], strict=True):
                samples = [s for s in series["samples"] if start <= s[1] <= end]
                preview["window_count"] = len(samples)
                # Show actual interior samples as well as endpoints; narrower follow-up windows
                # let the Planner inspect an individual transition at recorded resolution.
                count = min(16, len(samples))
                preview["samples"] = [samples[round(i*(len(samples)-1)/max(1, count-1))] for i in range(count)]
            return result
        raise ValueError("Unknown review tool")
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, ET.ParseError, csv.Error) as exc:
        return {"error": str(exc)}
