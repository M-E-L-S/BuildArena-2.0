"""Deterministic role replies for the offline workflow smoke test."""
from pathlib import Path


def answer(request, folder):
    role = request["role"]
    if role == "planner":
        slots = [{"brief": "Try a wheel spacing", "checks": []} for _ in range(request["explore"])]
        ranked = sorted(request["feedback"], key=lambda row: row.get("score", float("-inf")), reverse=True)
        for i in range(request["variants"]):
            slots.append({"brief": "Refine the drive pulse", "checks": [],
                          "parent": ranked[i % len(ranked)]["candidate"]})
        return {"slots": slots}
    if role in ("builder", "fixer"):
        from buildarena.search.workflow import read
        parent = request["slot"]["parent_feedback"]
        if parent and parent.get("best"):
            receipt = read(parent["best"])
            return {"template": receipt["identity"]["template"], "handoff": parent["best"],
                    "params": receipt["identity"]["params"]}
        if request["candidate"].endswith("002"):
            return {"template": str(Path(__file__).with_name("workflow_template.json")),
                    "params": {"design.hub_offset": 0.1}}
        return {"template": "control.examples.wheel_fixture.template:TEMPLATE"}
    if role == "improver":
        return {"vary": ["control.pulse_s"] if request["slot"].get("parent") else
                ["design.hub_offset", "control.pulse_s"]}
    raise ValueError(f"Unexpected role: {role}")
