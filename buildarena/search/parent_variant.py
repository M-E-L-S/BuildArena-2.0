"""Protect a measured parent and compare its exported configuration with a variant."""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import math
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
import xml.etree.ElementTree as ET

from . import BuildRejected
from .workflow import artifact, read, save


def snapshot_parent(folder, parent):
    directory = folder / "parent_snapshot"
    path = directory / "manifest.json"
    if path.exists():
        snapshot = read(path)
        if snapshot["candidate"] != parent["candidate"] or snapshot["source_receipt"] != parent["best"]:
            raise ValueError(f"Parent assignment changed after snapshot: {path}")
        for key in ("machine", "controller", "template"):
            if artifact(snapshot[key]["path"]) != snapshot[key]:
                raise ValueError(f"Parent snapshot {key} changed: {path}")
        return snapshot

    receipt = read(parent["best"])
    identity = receipt["identity"]
    prefix, _, template_hash = identity["key"].partition("/")
    if prefix != "history" or len(template_hash) != 64:
        raise ValueError("Variant verification requires the measured parent's saved JSON history")
    originals = {"machine": receipt["machine"], "controller": receipt["controller"],
                 "template": {"path": identity["template"], "sha256": template_hash}}
    directory.mkdir(parents=True, exist_ok=True)
    copies = {}
    for key, filename in (("machine", "machine.bsg"), ("controller", "timeline.json"), ("template", "template.json")):
        original = originals[key]
        data = Path(original["path"]).read_bytes()
        if sha256(data).hexdigest() != original["sha256"]:
            raise ValueError(f"Parent {parent['candidate']} {key} no longer matches the measured receipt")
        copy = directory / filename
        copy.write_bytes(data)
        copies[key] = artifact(copy)
    snapshot = {"candidate": parent["candidate"], "source_receipt": parent["best"], "score": receipt["score"],
                "originals": originals, **copies, "identity": {**identity, "template": copies["template"]["path"]}}
    save(path, snapshot)
    return snapshot


def valid_change_target(target):
    if not isinstance(target, dict):
        return False
    if target.get("kind") in ("machine", "control"):
        return set(target) == {"kind"}
    return (target.get("kind") == "relative_rotation" and set(target) == {"kind", "block_id", "reference_id"}
            and all(type(target[key]) is int and target[key] > 0 for key in ("block_id", "reference_id"))
            and target["block_id"] != target["reference_id"])


def xml_signature(node):
    """Compare exported game values independently of XML formatting and generated GUIDs."""
    if node is None:
        return None
    attrs = {key: value for key, value in node.attrib.items() if key != "guid"}
    if node.tag in ("Position", "Scale", "Rotation"):
        axes = tuple(sorted(attrs))
        values = [float(attrs[axis]) for axis in axes]
        if node.tag == "Rotation":
            norm = math.hypot(*values)
            sign = next((math.copysign(1., value) for value in values if abs(value) > 1e-9), 1.)
            if norm == 0:
                raise ValueError("Invalid zero quaternion in exported machine")
            values = [sign * value / norm for value in values]
        attrs = {axis: str(round(value, 9) or 0.) for axis, value in zip(axes, values)}
    attributes = tuple(sorted(attrs.items()))
    return (node.tag, attributes, (node.text or "").strip(),
            tuple(sorted(xml_signature(child) for child in node)))


@dataclass(frozen=True)
class MachineState:
    build_ids: list[int]
    blocks: dict[int, ET.Element]
    signatures: list[tuple]
    global_pose: tuple | None


def machine_state(path, identity):
    root = ET.parse(path).getroot()
    blocks = root.findall("./Blocks/Block")
    history = read(identity["template"])["history"]
    by_guid = {str(uuid5(NAMESPACE_URL, f"{identity['key']}/{i}")): i for i in range(1, len(history) + 1)}
    build_ids = [by_guid[b.attrib["guid"]] for b in blocks]
    by_id = dict(zip(build_ids, blocks))
    if len(by_id) != len(blocks):
        raise ValueError("Machine contains duplicate build IDs")
    signatures = [xml_signature(b) for b in blocks]
    return MachineState(build_ids, by_id, signatures, xml_signature(root.find("Global")))


def effective_controls(machine, path, state):
    from scripts.catapult_trial import infer_channels, parse_bsg, resolve_timeline_events
    from buildarena.paths import get_block_channel_catalog_path
    from besiege_cli.timeline import read_timeline_json
    from control.controller_sdk.protocol import TIMELINE_SCHEMA

    timeline = read(path)
    if (not isinstance(timeline, dict) or timeline.get("schema") != TIMELINE_SCHEMA
            or not isinstance(timeline.get("events"), list)):
        raise ValueError("Expected a v2 control timeline")
    if not timeline["events"]:
        return [], []
    catalog = get_block_channel_catalog_path()
    _, blocks, _ = parse_bsg(machine, catalog_path=catalog)
    events = resolve_timeline_events(read_timeline_json(path)["events"], infer_channels(blocks, catalog_path=catalog))
    details, actions = [], []
    for e in events:
        index = e["local_index"]
        details.append({"build_id": state.build_ids[index], "channel": e["channel"],
                        "time": e["time"], "value": e["value"]})
        actions.append((state.signatures[index], e["channel"], e["time"], e["value"]))
    return details, actions


def pose_change(before, after, target):
    from buildarena.offline_model import rotation

    ids = target["block_id"], target["reference_id"]
    if any(i not in state for state in (before, after) for i in ids):
        return {"matched": False, "reason": "Target or reference build ID is missing"}
    if any(before[i].get("id") != after[i].get("id") for i in ids):
        return {"matched": False, "reason": "Target or reference block type changed"}
    block_id, reference_id = ids
    poses = []
    for state in (before, after):
        block = rotation(state[block_id].find("./Transform/Rotation"))
        reference = rotation(state[reference_id].find("./Transform/Rotation"))
        poses.append(reference.T @ block)
    cos_angle = ((poses[0].T @ poses[1]).trace() - 1) / 2
    degrees = math.degrees(math.acos(max(-1., min(1., cos_angle))))
    return {"matched": degrees > 1e-4, "relative_angle_change_deg": degrees}


def compare_variant(parent, machine, controller, identity, target=None):
    old_machine, old_control = (Path(parent[k]["path"]) for k in ("machine", "controller"))
    before = machine_state(old_machine, parent["identity"])
    after = machine_state(machine, identity)
    # Generated GUIDs, block ordering and template notes do not define the game configuration.
    global_changed = before.global_pose != after.global_pose
    machine_changed = global_changed or Counter(before.signatures) != Counter(after.signatures)
    old_events, previous_actions = effective_controls(old_machine, old_control, before)
    new_events, current_actions = effective_controls(machine, controller, after)
    controls_changed = (old_events != new_events if machine_changed else previous_actions != current_actions)
    original, variant = before.blocks, after.blocks
    changes = []
    for i in sorted(original.keys() | variant.keys()):
        if i not in original or i not in variant:
            changes.append({"build_id": i, "change": "added" if i in variant else "removed",
                            "block_type": (variant if i in variant else original)[i].attrib["id"]})
        elif xml_signature(original[i]) != xml_signature(variant[i]):
            fields = [name for name, path in (
                ("position", "./Transform/Position"), ("rotation", "./Transform/Rotation"),
                ("scale", "./Transform/Scale"), ("settings_or_connector_endpoints", "Data"))
                if xml_signature(original[i].find(path)) != xml_signature(variant[i].find(path))]
            if original[i].attrib["id"] != variant[i].attrib["id"]:
                fields.append("block_type")
            changes.append({"build_id": i, "change": "modified", "fields": fields})
    matched = {"matched": machine_changed or controls_changed}
    if target is not None:
        kind = target["kind"]
        if kind == "relative_rotation":
            matched = pose_change(original, variant, target)
        elif kind == "machine":
            matched = {"matched": machine_changed}
        else:
            matched = {"matched": controls_changed and not machine_changed}
    return {"parent": parent["candidate"], "target": target, "target_result": matched,
            "machine_changed": machine_changed, "global_pose_changed": global_changed,
            "controls_changed": controls_changed, "block_changes": changes if machine_changed else [],
            "parent_events": old_events, "variant_events": new_events}


def verify_variant(parent, machine, controller, folder, identity, target):
    try:
        comparison = compare_variant(parent, machine, controller, identity, target)
    except (ValueError, TypeError, KeyError, IndexError, ET.ParseError) as exc:
        raise BuildRejected(f"Cannot verify parent variant: {exc}") from exc
    save(folder / "parent_diff.json", comparison)
    if not comparison["machine_changed"] and not comparison["controls_changed"]:
        raise BuildRejected(
            f"Variant has the same exported machine and controls as parent {parent['candidate']}. "
            f"Apply the intended change before simulation. See {folder / 'parent_diff.json'}."
        )
    if not comparison["target_result"]["matched"]:
        finding = comparison["target_result"]
        detail = ""
        if "relative_angle_change_deg" in finding:
            detail = f" Measured relative angle change: {finding['relative_angle_change_deg']:.6f} degrees."
        elif "reason" in finding:
            detail = f" {finding['reason']}."
        raise BuildRejected(f"Variant did not match change_target {target}.{detail} See {folder / 'parent_diff.json'}.")
