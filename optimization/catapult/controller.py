"""Generic open-loop controller driven by a rendered catapult candidate plan."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from controller_sdk import ControllerClient
from controller_sdk.protocol import ENV_RUN_DIR

ENV_PLAN = "BUILDARENA_CATAPULT_PLAN"


def _load_plan() -> dict:
    path = os.environ.get(ENV_PLAN, "")
    if not path:
        raise RuntimeError(f"{ENV_PLAN} is not set.")
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    if plan.get("schema") != "buildarena.catapult_plan.v1":
        raise ValueError("Unsupported catapult plan schema.")
    duration = float(plan["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Plan duration must be positive and finite.")
    return plan


def main() -> int:
    plan = _load_plan()
    events = sorted(plan.get("events", ()), key=lambda event: float(event["time"]))
    if any(float(event["time"]) < 0 for event in events):
        raise ValueError("Event times must be nonnegative.")
    sliders = [
        (str(item["block"]), str(item["name"]), float(item["value"]))
        for item in plan.get("sliders", ())
    ]
    client = ControllerClient.from_environment()
    client.arm()
    applied_events = 0
    channel_state: dict[tuple[str, str], float] = {}
    try:
        frame = client.wait_until_running(timeout=60)
        client.load_block_table()
        if sliders:
            client.send_sliders(sliders=sliders)
        start = float(frame.simulation_time)
        while True:
            elapsed = float(frame.simulation_time) - start
            changed = False
            while applied_events < len(events) and float(events[applied_events]["time"]) <= elapsed + 1e-6:
                event = events[applied_events]
                channel_state[(str(event["block"]), str(event["channel"]))] = float(event.get("value", 1.0))
                applied_events += 1
                changed = True
            if changed:
                client.send_channels(
                    channels=[(block, channel, value) for (block, channel), value in channel_state.items()]
                )
            if elapsed >= float(plan["duration"]):
                break
            frame = client.next_sample(timeout=5)
        if channel_state:
            client.send_channels(
                channels=[(block, channel, 0.0) for block, channel in channel_state]
            )
        run_dir = Path(os.environ[ENV_RUN_DIR])
        (run_dir / "catapult_controller_result.json").write_text(
            json.dumps({"duration": float(plan["duration"]), "events_applied": applied_events}, indent=2) + "\n",
            encoding="utf-8",
        )
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
