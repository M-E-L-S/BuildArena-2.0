"""Generate an in-game, trebuchet-proportioned fixed machine for small search.

The geometry borrows the visible proportions and energy path of a counterweight
trebuchet, but remains a Besiege simulation model.  It is not a construction
plan for a real launching device.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from buildarena.build import Machine

from .fixed_machine import _add, _brace


MACHINE_NAME = "fixed_trebuchet_high_arc"


def build_trebuchet(output_dir: str | Path, *, holder_face: str = "f12") -> dict[str, Any]:
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    machine = Machine(
        name=MACHINE_NAME, save_dir=str(output), do_collision=True,
        write_full_history=False,
    )
    machine.start(
        init_shift=[0.0, 0.0, 0.0],
        note="In-game high-arc trebuchet analogue for fixed-topology parameter search.",
    )

    # Wide cross-shaped footprint and an A-frame-like, two-log-high tower.
    east = _add(machine, 1, "f0", "Log", "East ground beam.")
    west = _add(machine, 1, "f1", "Log", "West ground beam.")
    north = _add(machine, 1, "f4", "Log", "North ground beam.")
    south = _add(machine, 1, "f5", "Log", "South ground beam.")
    tower_lower = _add(machine, 1, "f2", "Log", "Lower vertical tower.")
    tower_upper = _add(machine, tower_lower, "f13", "Log", "Raised axle tower.")
    for beam, side_face, lower_face, upper_face, label in (
        (east, "f13", "f9", "f9", "east"),
        (west, "f13", "f10", "f10", "west"),
        (north, "f13", "f12", "f12", "north"),
        (south, "f13", "f11", "f11", "south"),
    ):
        _brace(machine, beam, side_face, tower_lower, lower_face, f"Lower {label} tower brace.")
        _brace(machine, beam, side_face, tower_upper, upper_face, f"Upper {label} tower brace.")

    spinner = _add(machine, tower_upper, "f7", "Spinning Block", "Powered launch axle.")
    machine.flip_spin(block_id=spinner)

    # A rigid stop in the arm's rotation plane plays the role of the release
    # pin/beam stop that the allowed game-part set cannot model directly.  The
    # arm reaches it while still rising; the free boulder should continue along
    # the upward tangent instead of remaining in the cup past the apex.
    stop_cap = _add(machine, tower_upper, "f13", "Single Wooden Block", "Stop height spacer.")
    stop_block = _add(machine, stop_cap, "f2", "Single Wooden Block", "Rising-arm release stop.")

    # Two logs produce a visibly long throwing arm.  The ballast sits directly
    # on the opposite axle face, giving a much shorter counterweight lever.
    arm_inner = _add(machine, spinner, "f0", "Log", "Inner long arm.")
    arm_outer = _add(machine, arm_inner, "f13", "Log", "Outer long arm.")
    holder = _add(machine, arm_outer, holder_face, "Bomb Holder", "Projectile cup at arm tip.")
    projectile = _add(machine, holder, "f2", "Boulder", "Free stone projectile.")
    machine.do_collision = False
    machine.shift_block(block_id=projectile, shift_real=[0.0, 0.0, -0.5])
    machine.do_collision = True
    counterweight = _add(machine, spinner, "f1", "Ballast", "Short-arm counterweight.")

    frame_ballasts: dict[str, int] = {}
    ballast_faces = {
        "east": (east, ("f2", "f7", "f11")),
        "west": (west, ("f2", "f7", "f11")),
        "north": (north, ("f2", "f7", "f11")),
        "south": (south, ("f3", "f8", "f12")),
    }
    for side, (beam, faces) in ballast_faces.items():
        for position, face in enumerate(faces, start=1):
            key = f"{side}_{position}"
            lower_ballast = _add(
                machine, beam, face, "Ballast", f"{side.title()} frame ballast {position}.",
            )
            frame_ballasts[key] = lower_ballast
            frame_ballasts[f"{key}_upper"] = _add(
                machine, lower_ballast, "f4", "Ballast",
                f"{side.title()} upper frame ballast {position}.",
            )

    machine.configure_telemetry(target_block_id=[str(projectile), "1", str(holder), str(spinner)])
    machine.to_file(output_dir=output)

    guids = {str(block_id): block.guid.lower() for block_id, block in machine.blocks.items()}
    roles = {
        "starting_block": "1", "spinner": str(spinner),
        "counterweight": str(counterweight), "holder": str(holder),
        "projectile": str(projectile),
        "stop_block": str(stop_block),
        **{f"base_ballast_{key}": str(value) for key, value in frame_ballasts.items()},
    }
    manifest = {
        "schema": "buildarena.fixed_trebuchet.v1",
        "machine": f"{MACHINE_NAME}.bsg",
        "history": f"{MACHINE_NAME}.json",
        "roles": roles,
        "guids": {role: guids[block_id] for role, block_id in roles.items()},
        "block_count": len(machine.blocks),
        "holder_face": holder_face,
        "topology_note": "In-game long-arm/short-counterweight-arm high-arc search model.",
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    experiment = {
        "schema": "buildarena.catapult_search.v1",
        "machine": f"{MACHINE_NAME}.bsg",
        "projectile_guid": manifest["guids"]["projectile"],
        "holder_guid": manifest["guids"]["holder"],
        "base_guids": [manifest["guids"]["starting_block"]],
        # A 12-second controller caused the current native editor session to
        # reset before completion and produced two recorder sessions. Keep the
        # temporary test below that observed boundary so one candidate maps to
        # one recorder session and can be scored unambiguously.
        "duration": 8.0,
        "sandbox": "BARREN EXPANSE",
        "parameters": [
            {"name": "counterweight_mass", "min": 1.5, "max": 3.0},
            {"name": "base_mass", "min": 2.5, "max": 3.0},
        ],
        "plan": {
            "sliders": [
                {"block": manifest["guids"]["counterweight"], "name": "mass",
                 "value": {"parameter": "counterweight_mass"}},
                *[
                    {"block": manifest["guids"][f"base_ballast_{key}"], "name": "mass",
                     "value": {"parameter": "base_mass"}}
                    for key in frame_ballasts
                ],
            ],
            "events": [],
        },
        "scoring": {
            "forward_direction": [-1.0, 0.0],
            "ground_height": 0.0,
            "projectile_radius": 0.5,
            "holder_separation": 1.5,
            "minimum_clearance": 1.5,
            "minimum_apex_gain_after_release": 1.0,
            "minimum_release_elevation_deg": 10.0,
            "maximum_release_elevation_deg": 70.0,
            "minimum_flight_time": 0.5,
            "minimum_horizontal_range": 6.0,
            "maximum_base_displacement": 2.0,
            "maximum_landing_height": 2.0,
            "rest_landing_speed": 0.5,
            "rest_landing_samples": 3,
            "apex_gain_reward": 0.25,
            "lateral_penalty": 0.5,
            "base_penalty": 2.0,
            "not_landed_penalty": 10.0,
            "failure_score": -100.0,
        },
        "simulation": {
            "reload_sandbox": True, "batch_size": 1, "batch_spacing": 100,
            "batch_max_wait": 5, "telemetry_hz": 50, "recorder_hz": 50,
            "native_level": str(
                Path(__file__).resolve().parents[2]
                / "control" / "flat_level" / "BuildArenaSuperflat.blv"
            ),
            "feedback_tracks": {
                manifest["guids"]["starting_block"]: ["position", "direction"],
                manifest["guids"]["projectile"]: ["position", "velocity"],
                manifest["guids"]["holder"]: ["position"],
                manifest["guids"]["spinner"]: ["angular_velocity"],
            },
        },
    }
    experiment_path = output / "experiment.json"
    experiment_path.write_text(
        json.dumps(experiment, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    return {
        "machine": output / f"{MACHINE_NAME}.bsg",
        "history": output / f"{MACHINE_NAME}.json",
        "manifest": output / "manifest.json",
        "experiment": experiment_path,
        "block_count": len(machine.blocks),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("datacache/catapult/trebuchet_high_arc"))
    parser.add_argument(
        "--holder-face", choices=("f9", "f10", "f11", "f12"), default="f12",
        help="Outer-arm face used for the projectile cup; enables safe in-game release-orientation probes.",
    )
    args = parser.parse_args()
    result = build_trebuchet(args.output, holder_face=args.holder_face)
    print(json.dumps({key: str(value) for key, value in result.items()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
