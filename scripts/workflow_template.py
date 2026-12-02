"""Package a finished MCP history without asking the model to transcribe it."""
from copy import deepcopy
import json
from itertools import count
import math
from pathlib import Path

from buildarena.search.history_template import bind
from buildarena.search.sampling import Parameter
from buildarena.search.workflow import read, save
from control.controller_sdk.protocol import TIMELINE_SCHEMA

MAX_NEW_PACKAGING_ATTEMPTS = 3


def design_sites(history):
    fields = {"start": ("init_shift", "init_rotation"), "shift_block": ("shift_real",),
              "twist_block": ("angle",), "set_mapper_speed": ("value",)}
    sites = {}
    for step, op in enumerate(history, 1):
        for field in fields.get(op["op"], ()):
            value = op["params"].get(field)
            values = enumerate(value) if isinstance(value, list) else [(None, value)]
            for index, v in values:
                if type(v) in (int, float) and math.isfinite(v):
                    site = f"{step}.{field}" + (f".{index}" if index is not None else "")
                    sites[site] = (step - 1, field, index, v)
    return sites


def compile_template(history, proposal):
    if not isinstance(proposal, dict) or set(proposal) - {"bindings", "space", "events", "timeline"}:
        raise ValueError("Return bindings, space and events only. History is already saved.")
    bindings = proposal.get("bindings", {})
    space = deepcopy(proposal["space"])
    if "timeline" in proposal:
        # Resume earlier packaging attempts from their saved replies.
        legacy = proposal["timeline"]
        if "events" in proposal or not isinstance(legacy, dict) or legacy.get("schema", TIMELINE_SCHEMA) != TIMELINE_SCHEMA:
            raise ValueError("Return a single events array for the v2 controller")
        timeline = {**legacy, "schema": TIMELINE_SCHEMA}
    else:
        timeline = {"schema": TIMELINE_SCHEMA, "events": proposal.get("events")}
    if not isinstance(bindings, dict) or not isinstance(space, dict):
        raise ValueError("bindings and space must be objects")
    if not isinstance(timeline.get("events"), list):
        raise ValueError("events must be an array; use [] for passive operation")
    template_history = deepcopy(history)
    sites = design_sites(history)
    for site, name in bindings.items():
        if site not in sites:
            raise ValueError(f"Invalid binding site {site!r}; select an exact key from design_sites")
        if not isinstance(name, str) or not name.startswith("design.") or name not in space:
            raise ValueError(f"Invalid binding at {site!r}: space must contain a design parameter object keyed by {name!r}")
        step, field, index, default = sites[site]
        spec = space[name]
        if not isinstance(spec, dict):
            raise ValueError(f"{name}: expected a parameter object")
        if "default" in spec and spec["default"] != default:
            raise ValueError(f"{site}: {name} must use the MCP value {default!r}")
        spec["default"] = default
        if isinstance(spec.get("values"), list):
            spec["values"] = [default if type(v) in (int, float) and v == default else v
                              for v in spec["values"]]
        marker = {"parameter": name[7:]}
        params = template_history[step]["params"]
        if index is None:
            params[field] = marker
        else:
            params[field][index] = marker
    controls = {}
    for name, spec in space.items():
        if not name.startswith(("design.", "control.")) or not name.split(".", 1)[1].isidentifier():
            raise ValueError(f"Invalid parameter name: {name!r}")
        if name.startswith("design.") and name not in bindings.values():
            raise ValueError(f"{name} has no MCP site binding")
        try:
            param = Parameter(**spec)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
        if name.startswith("control."):
            controls[name[8:]] = param.default
    try:
        bind(timeline, controls)
    except KeyError as exc:
        raise ValueError(f"Timeline references undeclared control parameter {exc}") from exc
    return {"history": template_history, "timeline": timeline, "space": space}


async def package(history, evidence, built, folder, client, model, request_text):
    from buildarena.paths import get_block_channel_catalog_path
    from scripts.catapult_trial import infer_channels, parse_bsg, resolve_timeline_events
    from besiege_cli.timeline import read_timeline_json
    evidence = dict(evidence, design_sites={k: v[-1] for k, v in design_sites(history).items()})
    if summary := built.get("report", {}).get("summary"):
        evidence["builder_summary"] = summary
    instructions = (
        "The MCP machine is final. Return JSON with exactly three top-level fields: bindings, space, events. "
        "The program supplies the timeline wrapper and schema. Never output history. "
        "bindings maps exact design_sites keys to design.* names. Select useful sites; their default is "
        "taken from the site by the program. Include that exact numeric value in values. "
        "space is keyed by full parameter names. Each name has its own definition object. "
        "Omit default for design parameters; provide it for control parameters. "
        "For a v2 control timeline, use short parameter names inside {parameter: name} and declare "
        "control.name in space. Use the listed control channels and zero-based block indices. "
        "Use builder_summary as intended behavior and check it against the exported machine. "
        "If the intended motion needs input, activate the matching block/channel pair at the intended simulation time. "
        "For keys, 1 presses and 0 releases; the key stays pressed until released or the run ends. "
        "An automatic or passive mechanism may move without input even when other blocks expose keys. "
        "Prefer parameters with an observable effect on the intended motion. "
        "An empty events array is valid for passive operation. Complete format example "
        "(replace the illustrative site, value type, block and channel with ones from this request): "
        '{"bindings":{"3.angle":"design.pitch"},"space":{'
        '"design.pitch":{"values":[10,15,20],"ordered":true,"description":"Initial angle; MCP value is 15"},'
        '"control.pulse":{"values":[0.5,1.0,1.5],"default":1.0,"ordered":true,"description":"Drive duration"}},'
        '"events":[{"time":0,"block":1,"channel":"ForwardKey","value":1},'
        '{"time":{"parameter":"pulse"},"block":1,"channel":"ForwardKey","value":0}]}. '
        "For passive operation return events: [] and omit unused control parameters."
    )
    catalog = get_block_channel_catalog_path()
    _, blocks, _ = parse_bsg(Path(built["mcp_history"]).with_suffix(".bsg"), catalog_path=catalog)
    channels = infer_channels(blocks, catalog_path=catalog)
    evidence["control_channels"] = [{"block": c.local_index, "block_name": c.block_name,
                                     "channel": c.channel, "mode": c.mode} for c in channels
                                    if c.keylist_index >= 0 or c.semantic_member_kind]
    new_attempts = 0
    for number in count(1):
        attempt = folder / "packaging" / f"{number:04d}"
        raw = attempt / "reply.json"
        if not raw.exists():
            if new_attempts >= MAX_NEW_PACKAGING_ATTEMPTS:
                return {"rejection": f"Template packaging failed: {evidence['previous_error']}",
                        "mcp_history": built["mcp_history"]}
            print(f"[{evidence['candidate']}] Packaging saved MCP history, attempt {number}", flush=True)
            completion = await request_text(client, model=model, max_tokens=5000, messages=[
                {"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(evidence, ensure_ascii=False)}])
            save(raw, {"content": completion.content})
            new_attempts += 1
        content = read(raw)["content"].strip()
        if content.startswith("```") and content.endswith("```"):
            content = content.partition("\n")[2][:-3]
        try:
            template = compile_template(history, json.loads(content))
            controls = {k[8:]: p["default"] for k, p in template["space"].items() if k.startswith("control.")}
            timeline = bind(template["timeline"], controls)
            if timeline["events"]:
                path = attempt / "timeline.json"
                save(path, timeline)
                events = read_timeline_json(path)["events"]
                for e in events:
                    if not math.isfinite(float(e["time"])) or float(e["time"]) < 0 or not math.isfinite(float(e["value"])):
                        raise ValueError("Expected finite control times and values, with time >= 0")
                resolve_timeline_events(events, channels)
            return template
        except (KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
            evidence["previous_error"] = str(exc)
            evidence["previous_reply"] = content
            save(attempt / "error.json", {"reason": str(exc)})
