"""Bind Builder-authored JSON histories and timelines to a native Template."""
from hashlib import sha256
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from control.controller_sdk.protocol import atomic_write_json
from . import BuildRejected, Parameter, Template

ASSEMBLY = ("start", "attach_block_to", "connect_blocks", "shift_block", "twist_block", "flip_spin", "set_mapper_speed", "remove_block")


def bind(value, params):
    if isinstance(value, list):
        return [bind(item, params) for item in value]
    if isinstance(value, dict):
        if set(value) == {"parameter"}:
            return params[value["parameter"]]
        return {k: bind(v, params) for k, v in value.items()}
    return value


def from_history(path, scorer, validate_machine=None):
    raw = Path(path).read_bytes()
    spec = json.loads(raw)
    key = "history/" + sha256(raw).hexdigest()
    try:
        if not isinstance(spec.get("history"), list) or not isinstance(spec.get("timeline"), dict):
            raise ValueError("Expected a history array and a timeline object")
        if not isinstance(spec.get("space"), dict):
            raise ValueError("Expected space to map parameter names to definitions")
        space = {name: Parameter(**fields) for name, fields in spec["space"].items()}
        if any(not name.startswith(("design.", "control.")) for name in space):
            raise ValueError("Expected design.* or control.* parameter names")
    except (KeyError, TypeError, ValueError) as exc:
        raise BuildRejected(f"Invalid declared parameters: {exc}") from exc

    def build(params, folder):
        from buildarena.build import Machine

        machine = Machine(name="candidate", save_dir=str(folder), write_full_history=False)
        try:
            history = bind(spec["history"], params)
            if not history or history[0]["op"] != "start" or any(op["op"] not in ASSEMBLY for op in history):
                raise BuildRejected("Expected a build history starting with start and containing assembly operations")
            machine.reset()
            for step, operation in enumerate(history, 1):
                machine.operations[operation["op"]](**operation["params"])
                if len(machine.operation_history) != step:
                    raise BuildRejected(f"Assembly step {step} ({operation['op']}) failed: {machine.prompt}")
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            raise BuildRejected(f"Invalid assembly operation: {exc}") from exc
        if len(history) != len(machine.operation_history) or not machine.num_blocks:
            raise BuildRejected(f"Assembly rejected a history operation: {machine.prompt}")
        if validate_machine is not None:
            validate_machine(machine)
        for build_id, block in machine.blocks.items():
            block.guid = str(uuid5(NAMESPACE_URL, f"{key}/{build_id}"))
        bsg = folder / "machine.bsg"
        bsg.write_text(machine.to_xml(), encoding="utf-8")
        return bsg

    def control(params, machine, folder):
        try:
            timeline = bind(spec["timeline"], params)
        except KeyError as exc:
            raise BuildRejected(f"Unknown timeline parameter: {exc}") from exc
        if timeline.get("schema") != "buildarena.control_timeline.v2" or not isinstance(timeline.get("events"), list):
            raise BuildRejected("Expected a v2 control timeline")
        path = folder / "timeline.json"
        atomic_write_json(path, timeline)
        return path

    return Template(key, space, build, control, scorer)
