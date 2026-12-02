"""DashScope role adapter for the repository's two-level search command."""
import asyncio
import base64
from copy import deepcopy
import inspect
import json
import os
from pathlib import Path

from buildarena.search.workflow import read, save
from scripts.check_dashscope import AsyncOpenAI, BASE_URL, KEY_ENV, MODEL, request_text


PROMPTS = {
    "planner": (
        'Return {"slots":[{"brief":"...", "checks":[], "parent":null}]}. Fill exactly explore '
        'new slots and variants slots with a parent candidate ID. Use the goal, evidence, gain and '
        'previous failures. Available checks are tipping, initial_intersections, first_obstruction '
        'and over_limit. Select only warnings that require repair for this design. For a parent '
        'needing repair set action to repair. Give concrete, distinct briefs.'
    ),
    "builder": (
        'Return a JSON object with history, timeline and space. history is an ordered array of '
        '{"op":"start","params":{}} then assembly operations. timeline uses schema '
        'buildarena.control_timeline.v2 and events with time, zero-based block, channel, value. '
        'Use the task block palette. space maps design.* and control.* names to objects with '
        'values, default, ordered and description. In history and timeline insert '
        '{"parameter":"short_name"} at the actual use site, without design./control. prefix. '
        'Build a design fulfilling the brief. You may return {"reuse_parent":true} to tune '
        'the unchanged measured parent. New structures need a new full specification.'
    ),
    "fixer": (
        'Return the same JSON format as Builder. Read the rejected design and diagnostic '
        'evidence, preserve the useful structure and fix the requested conditions.'
    ),
    "improver": (
        'Return {"vary":["design.example"]}. Select only ordered numeric parameters of the '
        'fixed design. Use the baseline evidence. Return an empty array to keep the baseline.'
    ),
}


async def consult(request):
    role = request["role"]
    instructions = PROMPTS[role]
    evidence = deepcopy(request)
    images = []
    if role in ("builder", "fixer"):
        from buildarena.build import Machine
        from buildarena.block_authoring import load_block_authoring
        from buildarena.block_identity import load_canonical_blocks
        from buildarena.search.history_template import ASSEMBLY
        blocks = load_canonical_blocks()
        authoring = load_block_authoring()
        evidence["palette"] = {i: {"name": blocks[str(i)].name, "description": authoring[i]["description"]}
                               for i in request["task"]["allowed_blocks"]}
        instructions += " " + (PROMPTS["builder"] if role == "fixer" else "")
        evidence["operations"] = {name: str(inspect.signature(getattr(Machine, name))) for name in ASSEMBLY}
        parent = request["slot"]["parent_feedback"] or {}
        source = (request.get("previous_failure") or {}).get("design") or parent.get("design", {})
        if not source and parent.get("best"):
            source = read(parent["best"])["identity"]
        if str(source.get("template", "")).endswith(".json"):
            evidence["source_design"] = read(source["template"])
        evidence["source_params"] = source.get("params")
    if role == "planner":
        for row in evidence["feedback"][-request["task"]["population"]:]:
            if row.get("static"):
                static = read(row["static"])
                row["static_evidence"] = {k: {field: report.get(field) for field in
                    ("limitations", "evaluated_until_s", "first_obstruction", "stability")}
                    for k, report in static["reports"].items()}
            record = row.get("metrics", {}).get("recording")
            if record and record.get("path"):
                manifest = Path(record["path"])
                for frame in read(manifest)["frames"]:
                    png = base64.b64encode((manifest.parent / frame["file"]).read_bytes()).decode()
                    images.extend([{"type": "text", "text": f"{row['candidate']} t={frame['time_s']}"},
                                   {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}}])
    model = request["task"].get("model", MODEL)
    async with AsyncOpenAI(api_key=os.environ[KEY_ENV], base_url=BASE_URL, timeout=120) as client:
        completion = await request_text(client, model=model, max_tokens=5000, messages=[
            {"role": "system", "content": instructions + " Output one JSON object."},
            {"role": "user", "content": [{"type": "text", "text": json.dumps(evidence, ensure_ascii=False)},
                                         *images]},
        ])
    content = completion.content.strip()
    if content.startswith("```") and content.endswith("```"):
        content = content.split("\n", 1)[1][:-3]
    return json.loads(content)


def answer(request, folder):
    response = asyncio.run(consult(request))
    if request["role"] not in ("builder", "fixer"):
        return response
    if response.get("reuse_parent"):
        parent = request["slot"]["parent_feedback"]
        receipt = read(parent["best"])
        return {"template": receipt["identity"]["template"], "params": receipt["identity"]["params"],
                "handoff": parent["best"]}
    path = Path(folder) / "template.json"
    save(path, response)
    return {"template": str(path)}
