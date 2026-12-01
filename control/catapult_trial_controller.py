"""Run a validated list of in-game control events on the shared trial clock."""

import os
from pathlib import Path

from controller_sdk import ControllerClient
from controller_sdk.protocol import atomic_write_json


def run(events: list[tuple[float, str, str, float]], duration: float, sliders=()) -> None:
    client = ControllerClient.from_environment(poll_interval=0.01)
    client_armed = bool(events or sliders)
    if client_armed:
        client.arm()
    try:
        if ready_path := os.environ.get("BUILDARENA_CONTROLLER_READY"):
            atomic_write_json(
                Path(ready_path), {"schema": "buildarena.controller_ready.v1", "run_id": client.run_id}, durable=False,
            )
        frame = client.wait_until_running(timeout=45)
        if events or sliders:
            first_event_deadline = events[0][0] + 0.15 if events else duration
            while frame.simulation_time <= first_event_deadline and not client.block_table_path.is_file():
                frame = client.next_sample(timeout=5)
            if frame.simulation_time > first_event_deadline:
                raise RuntimeError("The controller initialized after its first scheduled event.")
            client.load_block_table()
        cursor = 0
        active = {}
        speed_time = events[0][0] if events else 0.0
        while True:
            if sliders and frame.simulation_time >= speed_time:
                table = {(s.block_guid.lower(), s.name): s for s in client.sliders}
                applied = []
                for guid, name, value in sliders:
                    slider = table.get((guid.lower(), name))
                    if slider is None:
                        raise ValueError(f"Missing live slider {name} on {guid}")
                    applied.append((guid, name, slider.clip(value)))
                sequence = client.send_sliders(applied)
                client.wait_until_applied(sequence, timeout=5)
                if ready_path:
                    atomic_write_json(Path(ready_path).with_name("speed_commands.json"), {
                        "sequence": sequence, "sample_time_at_send": frame.simulation_time,
                        "requested": sliders, "sent": applied,
                    })
                sliders = ()
            changed = False
            while cursor < len(events) and events[cursor][0] <= frame.simulation_time:
                _, block, channel, value = events[cursor]
                active[block, channel] = value
                changed = True
                cursor += 1
            if changed:
                sequence = client.send_channels(channels=[(*key, value) for key, value in active.items()])
                client.wait_until_applied(sequence, timeout=5)
            if frame.simulation_time >= duration:
                return
            frame = client.next_sample(timeout=10)
    finally:
        if client_armed:
            client.close()
