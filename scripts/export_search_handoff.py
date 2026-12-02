"""Package verified Besiege game saves and per-machine parameter manifests for group two."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile


def parameter_manifest(machine, controls, speed_targets=None):
    parameters = {}
    runtime_guids = set()
    for build_id, value in controls.get("speeds", {}).items():
        guid = speed_targets[build_id]["guid"]
        runtime_guids.add(guid.lower())
        parameters[f"control.speed_{build_id}"] = {
            "target": {"build_id": build_id, "guid": guid, "slider": "speed"}, "baseline": value,
            "baseline_source": "controller", "range": [0, 2]}
    # These are game mapper fields; an absent XML element means use the game's default.
    fields = {"2": ("bmt-speed", [0.75, 1.0, 1.25]), "22": ("bmt-speed", [0.75, 1.0, 1.25]),
              "35": ("mass", [0.5, 1.0, 1.5])}
    for block in ET.parse(machine).findall("./Blocks/Block"):
        kind = block.attrib["id"]
        if kind not in fields:
            continue
        key, values = fields[kind]
        entry = block.find(f"./Data/Single[@key='{key}']")
        baseline = float(entry.text) if entry is not None else None
        guid = block.attrib["guid"]
        if guid.lower() in runtime_guids and key == "bmt-speed":
            continue
        parameters[f"design.{key.replace('-', '_')}_{guid.replace('-', '_')}"] = {
            "target": {"guid": guid, "type_id": kind, "mapper_key": key}, "baseline": baseline,
            "baseline_source": "saved_value" if entry is not None else "game_default",
            "suggested_values": list(dict.fromkeys(([baseline] if baseline is not None else []) + values))}
    for index, event in enumerate(controls["events"]):
        parameters[f"control.event_{index}_time"] = {
            "target": {"event_index": index, "field": "time", "block": event["block"], "channel": event["channel"]},
            "baseline": event["time"], "unit": "simulation_seconds",
            "constraint": "Preserve event order and the original controller's permitted time window."}
    return parameters


def export_handoff(summary_path):
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    root = summary_path.parent
    output = root / f"{summary_path.stem}_handoff.zip"
    with NamedTemporaryFile(dir=root, suffix=".zip", delete=False) as stream:
        temp = Path(stream.name)
    try:
        with ZipFile(temp, "w", compression=ZIP_DEFLATED) as archive:
            manifest = {"schema": "buildarena.group_handoff.v1", "experiment": root.name,
                        "evaluation": {k: summary.get(k) for k in
                                       ("scorer", "native_level_sha256", "recorder_hz", "duration", "post_completion_hold")},
                        "candidates": []}
            if "distance_target" in summary:
                manifest["evaluation"]["distance_target"] = summary["distance_target"]
            for row in summary["selected"]:
                cid = row["id"]
                machine = Path(row["bsg"])
                controller = Path(row["controller"])
                controls = controller.with_name("controls.json")
                files = {"machine.bsg": machine, "history.json": Path(row["history"]),
                         "controller.py": controller, "controls.json": controls}
                for name, source in files.items():
                    archive.write(source, f"{cid}/{name}")
                spec = parameter_manifest(machine, json.loads(controls.read_text(encoding="utf-8")),
                                          (row.get("boulder_support") or {}).get("speed_targets", {}))
                digest = hashlib.sha256(machine.read_bytes()).hexdigest()
                archive.writestr(f"{cid}/parameters.json", json.dumps(spec, indent=2))
                archive.writestr(f"{cid}/static_review.json", json.dumps({
                    "experiment": root.name, "candidate": cid, "machine_sha256": digest,
                    "status": "pending", "cause": "", "evidence": "", "requested_change": ""
                }, indent=2))
                manifest["candidates"].append({"id": cid, "revision": row.get("preferred_revision", "original"),
                    "directory": cid, "machine_sha256": digest, "median_distance": row.get("median_distance"),
                    "verification": [{k: trial.get(k) for k in ("status", "valid", "distance", "reason")}
                                     for trial in row.get("verification", [])]})
            archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        temp.replace(output)
    finally:
        temp.unlink(missing_ok=True)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, help="Completed search_summary.json or replay_summary.json")
    print(export_handoff(parser.parse_args().summary))
