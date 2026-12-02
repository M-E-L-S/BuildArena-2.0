"""Extract named physical quantities from a candidate's recorded telemetry."""

import csv
import argparse
import hashlib
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

from buildarena.block_identity import canonical_block_name


FIELDS = {
    "position": ("x", "y", "z"),
    "velocity": ("vx", "vy", "vz"),
    "angular_velocity": ("avx", "avy", "avz"),
    "rotation": ("qx", "qy", "qz", "qw"),
    "direction": ("qx", "qy", "qz", "qw"),
}
IDENTITY = {"block_name", "block_type_id", "block_guid", "sample_sequence", "simulation_time"}


def validate_spec(spec):
    if not isinstance(spec, dict) or not spec:
        raise ValueError("Expected a nonempty object mapping block names or GUIDs to lists of quantities.")
    for target, fields in spec.items():
        if not isinstance(target, str) or not target.strip() or not isinstance(fields, list) or not fields:
            raise ValueError("Each target needs a name or GUID and a nonempty list of quantities.")
        if any(not isinstance(f, str) or not f.isidentifier() or f in IDENTITY for f in fields):
            raise ValueError(f"Invalid physical quantity for {target!r}.")
    return spec


def _value(row, field):
    columns = FIELDS.get(field, (field,))
    family = field.split("_")[0]
    if not field.endswith("_valid") and row.get(f"{family}_valid") in ("0", "0.0"):
        return None
    if any(row.get(c) in ("", None) for c in columns):
        return None
    values = [float(row[c]) for c in columns]
    if not all(map(math.isfinite, values)):
        return None
    if field == "direction":
        norm = math.hypot(*values)
        if norm == 0:
            return None
        x, y, z, w = (v / norm for v in values)
        return [2*(x*z + w*y), 2*(y*z - w*x), 1 - 2*(x*x + y*y)]
    return values if field in FIELDS else values[0]


def extract_tracks(trajectory_csv: Path, tracks: dict, machine_bsg: Path | None = None, *,
                   output_dir: Path | None = None) -> dict:
    """Write selected samples separately and return a compact preview for the Agent."""
    validate_spec(tracks)
    path = trajectory_csv.resolve()
    if machine_bsg is None:
        candidates = list(path.parent.glob("*_prepared.bsg"))
        if len(candidates) == 1:
            machine_bsg = candidates[0]
    inventory = {}
    if machine_bsg is not None:
        for block in ET.parse(machine_bsg).findall("./Blocks/Block"):
            guid = block.attrib["guid"].lower()
            if guid in inventory:
                raise ValueError(f"Duplicate BSG GUID {guid}.")
            type_id = int(block.attrib["id"])
            inventory[guid] = (canonical_block_name(type_id), type_id)

    series = {}
    matched = set()

    def register(guid, name, type_id):
        fields = []
        for target, requested in tracks.items():
            if name == target or guid == target.lower():
                matched.add(target)
                fields.extend(requested)
        if fields:
            series[guid] = dict(block_guid=guid, block_name=name, block_type_id=type_id,
                                quantities=list(dict.fromkeys(fields)), samples=[])

    for guid, (name, type_id) in inventory.items():
        register(guid, name, type_id)
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        header = set(reader.fieldnames or ())
        if not {"sample_sequence", "simulation_time", "block_guid"} <= header:
            raise ValueError("Expected a per-block telemetry.csv with sample, time and GUID.")
        if machine_bsg is None and not {"block_name", "block_type_id"} <= header:
            raise ValueError("This CSV needs the matching machine_bsg to resolve block names.")
        quantities = set().union(*tracks.values())
        unknown = quantities - FIELDS.keys() - header
        if unknown:
            raise ValueError(f"Unknown quantities: {sorted(unknown)}. Available: {sorted(FIELDS.keys() | (header - IDENTITY))}")
        for row in reader:
            guid = row["block_guid"].lower()
            if guid not in inventory:
                if machine_bsg is not None:
                    raise ValueError(f"GUID {guid} is absent from {machine_bsg}. Use the matching candidate BSG.")
                identity = (row["block_name"], int(row["block_type_id"]) if row["block_type_id"] else None)
                inventory[guid] = identity
                register(guid, *identity)
            if guid in series:
                item = series[guid]
                item["samples"].append([int(row["sample_sequence"]), float(row["simulation_time"]),
                                        *(_value(row, f) for f in item["quantities"])])

    fingerprint = json.dumps([str(path), str(machine_bsg), tracks], sort_keys=True).encode()
    output = (output_dir or path.parent) / f"{path.stem}.tracks-{hashlib.sha256(fingerprint).hexdigest()[:16]}.json"
    result = dict(schema="buildarena.telemetry_tracks.v1", trajectory_file=str(path),
                  tracks=tracks, unmatched_targets=sorted(tracks.keys() - matched),
                  available_names=sorted({n for n, _ in inventory.values() if n}),
                  sample_prefix=["sample_sequence", "simulation_time"], series=list(series.values()))
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(result, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    previews = []
    for item in series.values():
        samples = item["samples"]
        previews.append({**item, "samples": samples[:1] + (samples[-1:] if len(samples) > 1 else []),
                         "sample_count": len(samples), "valid_counts": {
                             field: sum(row[i] is not None for row in samples)
                             for i, field in enumerate(item["quantities"], 2)}})
    return {**result, "series": previews, "tracks_file": str(output)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trajectory_csv", type=Path)
    parser.add_argument("--track-spec", type=Path, required=True)
    parser.add_argument("--machine-bsg", type=Path)
    args = parser.parse_args()
    spec = json.loads(args.track_spec.read_text(encoding="utf-8-sig"))
    print(json.dumps(extract_tracks(args.trajectory_csv, spec, args.machine_bsg), indent=2))
