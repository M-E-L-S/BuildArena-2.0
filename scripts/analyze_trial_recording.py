"""Summarize a per-machine telemetry CSV and render three observed game poses."""

import argparse
import csv
from itertools import groupby
import math
from pathlib import Path
from statistics import median
import xml.etree.ElementTree as ET

from buildarena.rendering.structure import save_png
from buildarena.rendering.trajectory import trajectory_png
from control.controller_sdk.protocol import atomic_write_json


def read_samples(path: Path):
    """Keep one timestamp and observed block count per sample, not one per CSV row."""
    samples = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not {"sample_sequence", "simulation_time", "block_guid"}.issubset(reader.fieldnames or ()):
            raise ValueError("Missing sequence, time or block GUID column.")
        for seq, rows in groupby(reader, lambda row: int(row["sample_sequence"])):
            guids = set()
            time_s = None
            for row in rows:
                guid = (row["block_guid"] or "").strip().lower()
                t = float(row["simulation_time"])
                if not guid or guid in guids or not math.isfinite(t) or (time_s is not None and t != time_s):
                    raise ValueError(f"Inconsistent block or timestamp in sample {seq}.")
                guids.add(guid)
                time_s = t
            if samples and (seq <= samples[-1][0] or time_s <= samples[-1][1]):
                raise ValueError(f"Sequence or time did not advance at sample {seq}.")
            samples.append((seq, time_s, len(guids)))
    if not samples:
        raise ValueError("Recording contains no samples.")
    return samples


def analyze_recording(run_dir: Path, *, machine_bsg=None, output_dir=None, requested_hz=None, extra_frames=(),
                      motion_metrics=None):
    telemetry = run_dir / "telemetry.csv"
    destination = output_dir or run_dir / "trajectory"
    report = {"telemetry_csv": str(telemetry.resolve()), "requested_hz": requested_hz, "frames": []}
    errors = (OSError, ValueError, KeyError, TypeError, RuntimeError, ET.ParseError, csv.Error)
    try:
        samples = read_samples(telemetry)
        first, last = samples[0], samples[-1]
        intervals = [b[1] - a[1] for a, b in zip(samples, samples[1:])]
        report.update(
            samples=len(samples), first_time_s=first[1], last_time_s=last[1],
            observed_hz=(len(intervals) / (last[1] - first[1])) if intervals else None,
            median_interval_s=median(intervals) if intervals else None,
            max_interval_s=max(intervals, default=None),
            missing_sequences=last[0] - first[0] + 1 - len(samples),
            min_recorded_blocks=min(s[2] for s in samples), max_recorded_blocks=max(s[2] for s in samples),
        )
        if machine_bsg is None:
            prepared = list(run_dir.glob("*_prepared.bsg"))
            if len(prepared) != 1:
                raise ValueError("Supply --machine-bsg with this recording's matching BSG.")
            machine_bsg = prepared[0]
        metrics = motion_metrics or {}
        path_samples = metrics.get("path_samples") or []
        end = metrics.get("landing") or (path_samples[-1] if path_samples else None)
        end_s = min(last[1], max(first[1], end[0])) if end else last[1]
        selected = set()
        for fraction in (0, 0.5, 1, *extra_frames):
            target = first[1] + fraction * (end_s - first[1])
            selected.add(min(samples, key=lambda sample: abs(sample[1] - target)))
        if metrics.get("apex"):
            selected.add(min(samples, key=lambda sample: abs(sample[1] - metrics["apex"][0])))
        for seq, t, count in sorted(selected):
            path = destination / f"sample_{seq:06d}.png"
            png = trajectory_png(telemetry, sample_sequence=seq, machine_bsg=machine_bsg)
            save_png(path, png)
            report["frames"].append({"sequence": seq, "time_s": t, "blocks": count, "file": path.name})
        report["status"] = "complete"
    except errors as exc:
        report.update(status="incomplete", error=f"{type(exc).__name__}: {exc}")
    atomic_write_json(destination / "analysis.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Per-machine run directory containing telemetry.csv.")
    parser.add_argument("--machine-bsg", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if not args.run_dir.is_dir():
        parser.error("Run directory does not exist.")
    report = analyze_recording(args.run_dir, machine_bsg=args.machine_bsg, output_dir=args.output_dir)
    print((args.output_dir or args.run_dir / "trajectory") / "analysis.json")
    if report["status"] != "complete":
        print(report["error"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
