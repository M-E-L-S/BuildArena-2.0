"""DashScope role adapter for the repository's two-level search command."""
import asyncio
import base64
from copy import deepcopy
import inspect
import json
import os
from pathlib import Path

from buildarena.search.workflow import PLANNER_REPAIR_GUIDANCE, read, save
from scripts.check_dashscope import AsyncOpenAI, BASE_URL, KEY_ENV, MODEL, read_api_key, request_text


PROMPTS = {
    "planner": (
        'Before assigning slots you can inspect any candidate in feedback. Return {"inspect":[...]} '
        'and wait for the results. Repeat as needed. Each call has candidate, optional trial '
        '("best", "baseline", or numeric search trial ID), and tool. "trials" lists trial IDs and failures; '
        '"inventory" lists recorded blocks, GUIDs, columns and sample/time bounds; "tracks" takes '
        'tracks mapping block names or GUIDs to quantities (position, velocity, angular_velocity, rotation, '
        'direction or a recorded scalar) and optional start_s/end_s; "frame" takes exactly one of '
        'time_s or sample_sequence. Narrow a time window or compare candidates to check a hypothesis. '
        'When evidence suffices, stop inspecting and assign slots. '
        'Return {"slots":[{"brief":"...", "checks":[], "parent":null}]}. Fill exactly explore '
        'new slots and variants slots. For a parent copy an exact candidate ID from allowed_parent_ids. '
        'All slots are dispatched together. Only earlier rounds can supply parents. An unscored '
        'parent can be assigned for repair using its failure evidence. Use the goal, evidence, gain and '
        'previous failures. Read each improver_report, its scope, effects and next_check. '
        'Reinspect the cited trial if its interpretation is uncertain. Available checks are tipping, initial_intersections, first_obstruction '
        'and over_limit. Select only warnings that require repair for this design. '
        'When shallow overlaps occur between attached pieces at their default mounts, inspect the specific pairs '
        'and use initial_intersections as an observation unless evidence shows the overlap blocks the intended motion or assembly. For a parent '
        'needing repair set action to repair. Give concrete, distinct briefs. '
        'Use earlier measured results to distinguish exploration of different motions or supports from a '
        'parent variant testing one comparable change. In its brief cite the relevant observation and '
        'name one expected observable difference. The target is 20 on the initial run and on each of '
        'two standalone retests; keep initial and retest evidence distinct. Distance is net world XZ '
        'displacement of the Boulder center from the first sample to first landing. Use Y rise, peak and '
        'landing time to diagnose; an unresolved endpoint is only the last observation. '
        'When evidence exists, compare expected direction to trajectory, base sliding or tipping during '
        'the run, and holder motion relative to the base before and after activation. Distinguish a '
        'spinning block from a moving holder, and rotation from separation of adjacent blocks. '
        'Use timestamps and instance IDs when available. Mapper settings do not measure angular speed; '
        'positions do not measure contact force. Compare sampled frames with trajectory and score when '
        'available; cite discrepancies and avoid inferring an exact release or break between frames. '
        'Treat missing release, breakage or motion evidence as unknown. ' + PLANNER_REPAIR_GUIDANCE
    ),
    "builder": (
        'Return a JSON object with history, timeline and space. history is an ordered array of '
        '{"op":"start","params":{}} then assembly operations. timeline uses schema '
        'buildarena.control_timeline.v2 and events with time, zero-based block, channel, value. '
        'Use the task block palette. space maps design.* and control.* names to objects with '
        'values, default, ordered and description. In history and timeline insert '
        '{"parameter":"short_name"} at the actual use site, without design./control. prefix. '
        'Use one-based numeric build IDs, f0/f1/etc. face IDs and exact palette names for new_block. '
        'Example space entry: "control.pulse":{"values":[0.5,1.0],"default":0.5,"ordered":true,'
        '"description":"Pulse time"}. Use {"parameter":"pulse"} as the value of a timeline time field. '
        'Return the full specification unless parent reuse is explicitly offered.'
    ),
    "fixer": (
        'Return the same JSON format as Builder. Read the rejected design and diagnostic '
        'evidence, preserve the useful structure and fix the requested conditions.'
    ),
    "improver": (
        'After each CMA generation inspect batch_trials, static reports and remaining_generations. '
        'Issue inspection calls as objects, for example {"inspect":[{"candidate":"r001-001",'
        '"trial":"best","tool":"static"}]}. Use the current candidate ID. You may include a reason. '
        'Send this in a separate reply from vary and report. '
        'Inspection tools for this candidate are trials, inventory, static, tracks '
        '(tracks mapping GUID/name to quantities and optional start_s/end_s), or frame '
        '(time_s or sample_sequence). Use global numeric trial IDs, best or baseline. '
        'Prefer an axis whose use site can test an observed issue, such as initial pose, mapper setting '
        'or input timing. Then return {"vary":["control.name"],"reason":"..."} to continue these ordered numeric axes or '
        'choose other axes. At zero budget or to stop, return {"vary":[],"report":{...}}. '
        'The report needs finding, next_check, evidence_quality (consistent/conflict/insufficient), '
        'evidence (IDs from evidence_ids or successful inspection evidence_id), and assessments (array). '
        'For each review_rules entry on best_trial, give trial (numeric ID), rule, observation '
        '(observed/not_observed/insufficient), effect (fault/intended/beneficial/unknown), finding and evidence. '
        'Compare measured motion with the static prediction for the same trial. Scope negative findings to the '
        'observed interval. Explain intended effects using the design brief; cite comparison evidence for benefits. '
        'A score alone cannot establish physical causation. For missing observations use insufficient/unknown. '
        'You can attach the same report to intermediate decisions. Give Planner concrete recommendations.'
    ),
}


async def consult(request, folder):
    role = request["role"]
    interactive = role in ("builder", "fixer") and request["task"].get("build_mode") == "interactive_mcp"
    saved_history_packaging = interactive and request["task"].get("template_packaging") == "bind_saved_history"
    instructions = PROMPTS[role]
    if role == "improver" and "remaining_generations" not in request:
        instructions = ('Return {"vary":["design.example"]} with ordered numeric axes that can test the baseline. '
                        'Return {"vary":[]} to keep the baseline.')
    evidence = deepcopy(request)
    evidence.pop("repair_guidance", None)  # Already in the Planner system message.
    images = []
    if role in ("builder", "fixer"):
        from buildarena.block_authoring import load_block_authoring
        from buildarena.block_identity import load_canonical_blocks
        blocks = load_canonical_blocks()
        authoring = load_block_authoring()
        evidence["palette"] = {i: {"name": blocks[str(i)].name, "description": authoring[i]["description"]}
                               for i in request["task"]["allowed_blocks"]}
        instructions += " " + (PROMPTS["builder"] if role == "fixer" else "")
        if not saved_history_packaging:
            from buildarena.build import Machine
            from buildarena.search.history_template import ASSEMBLY

            evidence["operations"] = {name: str(inspect.signature(getattr(Machine, name))) for name in ASSEMBLY}
        parent = request["slot"]["parent_feedback"] or {}
        if role == "builder" and parent.get("best"):
            instructions += ' You may return {"reuse_parent":true} to tune this measured parent.'
        source = (request.get("previous_failure") or {}).get("design") or parent.get("design", {})
        if not source and parent.get("best"):
            source = read(parent["best"])["identity"]
        if str(source.get("template", "")).endswith(".json"):
            evidence["source_design"] = read(source["template"])
        evidence["source_params"] = source.get("params")
    if role in ("planner", "improver"):
        for item in request.get("reviews", []):
            if image_path := item["result"].get("image"):
                png = base64.b64encode(Path(image_path).read_bytes()).decode()
                images.extend([{"type": "text", "text": json.dumps(item["call"])},
                               {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}}])
    if role == "planner":
        evidence["allowed_parent_ids"] = [row["candidate"] for row in request["feedback"]]
        explore, variants = request["explore"], request["variants"]
        instructions += (
            f" The final slots array must contain exactly {explore + variants} objects: "
            f"{explore} independent designs with parent set to JSON null, and "
            f"{variants} variants with parent set to an ID from allowed_parent_ids. "
            "Independent briefs start from a blank machine. Count both groups before returning the array."
        )
        if "invalid_plan" in request:
            instructions += (
                " The previous plan failed validation. Return a complete replacement slots array now. "
                f"For this correction, write the {explore} independent slots first, then the {variants} "
                "parent slots, with an explicit parent field in every object. Reassign excess parent slots "
                "and rewrite their briefs as independent designs. Keep briefs concise."
            )
        if "exploration_assignments" in request:
            from buildarena.block_identity import load_canonical_blocks
            blocks = load_canonical_blocks()
            evidence["palette"] = {i: blocks[str(i)].name for i in request["task"]["allowed_blocks"]}
            instructions += (" For slots with parent=null follow exploration_assignments in their supplied order. "
                             "Make each brief compatible with its assigned frame. Open leaves frame choice free. "
                             "Use exact names and IDs from palette.")
        for row in evidence["feedback"][-request["task"]["population"]:]:
            if row.get("static"):
                static = read(row["static"])
                row["static_evidence"] = {
                    k: report if report.get("status") == "inconclusive" else {
                        field: report.get(field) for field in
                        ("limitations", "evaluated_until_s", "first_obstruction", "stability")}
                    for k, report in static["reports"].items()
                }
            record = (row.get("metrics") or {}).get("recording")
            if record and record.get("path"):
                manifest = Path(record["path"])
                for frame in read(manifest)["frames"]:
                    png = base64.b64encode((manifest.parent / frame["file"]).read_bytes()).decode()
                    images.extend([{"type": "text", "text": f"{row['candidate']} t={frame['time_s']}"},
                                   {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}}])
    model = request["task"].get("model", MODEL)
    if not os.environ.get(KEY_ENV):
        os.environ[KEY_ENV] = read_api_key()
    async with AsyncOpenAI(api_key=os.environ[KEY_ENV], base_url=BASE_URL, timeout=120) as client:
        if interactive:
            from scripts.workflow_mcp_build import build, operations
            built = await build(request, folder, client, model)
            if "rejection" in built:
                return built
            history = operations(read(built["mcp_history"]))
            evidence["built_history"] = history
            if saved_history_packaging:
                from scripts.workflow_template import package
                return await package(history, evidence, built, folder, client, model, request_text)
            instructions += (
                " The MCP session has finished building. Use built_history as the authoritative history. "
                "Return the usual timeline and space. Omit history to use built_history literally, or "
                "copy it with parameter placeholders whose defaults reproduce it exactly. "
                "Do not select reuse_parent or propose another structure."
            )
        completion = await request_text(client, model=model, max_tokens=5000, messages=[
            {"role": "system", "content": instructions + " Output one JSON object."},
            {"role": "user", "content": [{"type": "text", "text": json.dumps(evidence, ensure_ascii=False)},
                                         *images]},
        ])
    content = completion.content.strip()
    if content.startswith("```") and content.endswith("```"):
        content = content.split("\n", 1)[1][:-3]
    try:
        response = json.loads(content)
    except json.JSONDecodeError as exc:
        response = {"rejection": f"Invalid JSON from {role} at line {exc.lineno}, column {exc.colno}: {exc.msg}",
                    "model_reply": content}
    if interactive:
        from buildarena.search.history_template import bind
        try:
            if not isinstance(response, dict) or response.get("reuse_parent"):
                raise ValueError("Expected a template for the completed MCP build.")
            if "rejection" not in response:
                response.setdefault("history", history)
                defaults = {k[7:]: p["default"] for k, p in response["space"].items() if k.startswith("design.")}
                if bind(response["history"], defaults) != history:
                    raise ValueError("Template defaults must reproduce the completed MCP operations.")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            response = {"rejection": str(exc)}
        if "rejection" in response:
            response["mcp_history"] = built["mcp_history"]
    return response


def answer(request, folder):
    response = asyncio.run(consult(request, folder))
    if request["role"] not in ("builder", "fixer"):
        return response
    return design_reply(request, folder, response)


def design_reply(request, folder, response):
    parent = request["slot"].get("parent_feedback") or {}
    if not isinstance(response, dict):
        return {"rejection": "Builder or Fixer must return a JSON object."}
    if isinstance(response.get("rejection"), str):
        return response
    if response.get("reuse_parent") is True and request["role"] == "builder" and parent.get("best"):
        receipt = read(parent["best"])
        return {"template": receipt["identity"]["template"], "params": receipt["identity"]["params"],
                "handoff": parent["best"]}
    if response.get("reuse_parent") and not {"history", "timeline", "space"} <= response.keys():
        return {"rejection": "This slot requires a full design with history, timeline and space. "
                             "Parent reuse requires a Builder slot with a measured parent."}
    path = Path(folder) / "template.json"
    save(path, response)
    design = {"template": str(path)}
    if request["task"].get("build_mode") == "interactive_mcp":
        design["mcp_history"] = read(folder / "mcp_build.json")["mcp_history"]
    return design
