"""Build a small, fixed-topology catapult for local optimizer development.

This is deliberately a baseline machine, not the eventual outer-search result.
It gives the parameter-search code a reproducible machine to exercise while the
topology-search interface is still being developed by the other team members.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from buildarena.build import Machine


MACHINE_NAME = "fixed_catapult_compact"


def _add(machine: Machine, base: int, face: str, name: str, note: str) -> int:
    """Attach one block and fail loudly if authoring rejected the operation."""

    expected_id = machine.uid
    machine.attach_block_to(base_block=base, face=face, new_block=name, note=note)
    if machine.uid != expected_id + 1:
        raise RuntimeError(
            f"Could not attach {name!r} to block {base} face {face}: {machine.prompt}"
        )
    return expected_id


def _brace(machine: Machine, a: int, face_a: str, b: int, face_b: str, note: str) -> int:
    expected_id = machine.uid
    machine.connect_blocks(
        block_a=a,
        face_a=face_a,
        block_b=b,
        face_b=face_b,
        connector="Brace",
        note=note,
    )
    if machine.uid != expected_id + 1:
        raise RuntimeError(
            f"Could not brace blocks {a}/{b}: {machine.prompt}"
        )
    return expected_id


def build_fixed_catapult(output_dir: str | Path, *, flip_spinner: bool = False) -> dict[str, Any]:
    """Build and save the local fixed catapult plus an optimizer experiment."""

    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    machine = Machine(
        name=MACHINE_NAME,
        save_dir=str(output),
        do_collision=True,
        write_full_history=False,
    )
    machine.start(
        init_shift=[0.0, 0.0, 0.0],
        note=(
            "Local fixed-topology powered catapult for small-search development. "
            "The topology is temporary until the outer-search interface is available."
        ),
    )

    # Four long ground beams form a symmetric footprint around the root.
    base_east = _add(machine, 1, "f0", "Log", "East ground beam.")
    base_west = _add(machine, 1, "f1", "Log", "West ground beam.")
    base_north = _add(machine, 1, "f4", "Log", "North ground beam.")
    base_south = _add(machine, 1, "f5", "Log", "South ground beam.")

    # A compact three-unit tower keeps the reaction moment manageable.
    tower = _add(machine, 1, "f2", "Log", "Compact vertical tower.")

    # Triangulate the tower in all four horizontal directions.
    _brace(machine, base_east, "f13", tower, "f9", "East tower brace.")
    _brace(machine, base_west, "f13", tower, "f10", "West tower brace.")
    _brace(machine, base_north, "f13", tower, "f12", "North tower brace.")
    _brace(machine, base_south, "f13", tower, "f11", "South tower brace.")

    # The powered axle starts immediately with the simulation. We generate both
    # spin directions during development and keep only a direction that lifts
    # the cup before the free boulder can fall out.
    spinner = _add(
        machine,
        tower,
        "f7",
        "Spinning Block",
        "Powered north-south launch axle.",
    )
    if flip_spinner:
        machine.flip_spin(block_id=spinner)
    throwing_arm = _add(machine, spinner, "f0", "Log", "Compact throwing arm.")
    holder = _add(
        machine,
        throwing_arm,
        "f12",
        "Bomb Holder",
        "Upward-facing launch cup near the arm tip.",
    )
    projectile = _add(machine, holder, "f2", "Boulder", "Free projectile in launch cup.")
    # A normal free-payload attachment places the sphere tangent to the cage's
    # outer rim. Move it to the authored cage center so it starts seated instead
    # of dropping past the cup during the first physics frames.
    machine.do_collision = False
    machine.shift_block(block_id=projectile, shift_real=[0.0, 0.0, -0.5])
    machine.do_collision = True
    counterweight = _add(machine, spinner, "f1", "Ballast", "Tunable counterweight.")
    base_ballasts: dict[str, int] = {}
    ballast_faces = {
        "east": (base_east, ("f2", "f7", "f11")),
        "west": (base_west, ("f2", "f7", "f11")),
        "north": (base_north, ("f2", "f7", "f11")),
        "south": (base_south, ("f3", "f8", "f12")),
    }
    for side, (beam, faces) in ballast_faces.items():
        for position, face in enumerate(faces, start=1):
            key = f"{side}_{position}"
            base_ballasts[key] = _add(
                machine, beam, face, "Ballast", f"{side.title()} frame ballast {position}."
            )

    # The run command also injects telemetry targets into a prepared copy, but
    # recording them here makes the standalone BSG useful for manual inspection.
    machine.configure_telemetry(
        target_block_id=[str(projectile), "1", str(holder), str(spinner)]
    )
    machine.to_file(output_dir=output)

    guids = {str(block_id): block.guid.lower() for block_id, block in machine.blocks.items()}
    roles = {
        "starting_block": "1",
        "spinner": str(spinner),
        "counterweight": str(counterweight),
        **{f"base_ballast_{name}": str(block_id) for name, block_id in base_ballasts.items()},
        "holder": str(holder),
        "projectile": str(projectile),
    }
    manifest = {
        "schema": "buildarena.fixed_catapult.v1",
        "machine": f"{MACHINE_NAME}.bsg",
        "history": f"{MACHINE_NAME}.json",
        "roles": roles,
        "guids": {role: guids[block_id] for role, block_id in roles.items()},
        "block_count": len(machine.blocks),
        "spin_flipped": flip_spinner,
        "topology_note": "Temporary powered-cup baseline; replace through the future outer-search adapter.",
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    experiment = {
        "schema": "buildarena.catapult_search.v1",
        "machine": f"{MACHINE_NAME}.bsg",
        "projectile_guid": manifest["guids"]["projectile"],
        "holder_guid": manifest["guids"]["holder"],
        "base_guids": [manifest["guids"]["starting_block"]],
        "duration": 10.0,
        "sandbox": "BARREN EXPANSE",
        "parameters": [
            {"name": "counterweight_mass", "min": 2.0, "max": 3.0},
            {"name": "base_mass", "min": 2.5, "max": 3.0},
        ],
        "plan": {
            "sliders": [
                {
                    "block": manifest["guids"]["counterweight"],
                    "name": "mass",
                    "value": {"parameter": "counterweight_mass"},
                },
                *[
                    {
                        "block": manifest["guids"][f"base_ballast_{name}"],
                        "name": "mass",
                        "value": {"parameter": "base_mass"},
                    }
                    for name in base_ballasts
                ],
            ],
            "events": [],
        },
        "scoring": {
            "forward_direction": [-1.0, 0.0],
            "ground_height": 0.0,
            "projectile_radius": 0.5,
            "holder_separation": 1.5,
            "minimum_clearance": 1.0,
            "minimum_flight_time": 0.15,
            "minimum_horizontal_range": 2.0,
            "maximum_base_displacement": 2.0,
            "lateral_penalty": 0.5,
            "base_penalty": 2.0,
            "not_landed_penalty": 10.0,
            "failure_score": -100.0,
        },
        "simulation": {
            "reload_sandbox": True,
            "batch_size": 4,
            "batch_spacing": 100,
            "batch_max_wait": 5,
            "telemetry_hz": 25,
            "recorder_hz": 25,
        },
    }
    experiment_path = output / "experiment.json"
    experiment_path.write_text(
        json.dumps(experiment, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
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
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("datacache/catapult/fixed_compact"),
        help="Output directory (default: datacache/catapult/fixed_compact).",
    )
    parser.add_argument(
        "--flip-spinner",
        action="store_true",
        help="Reverse the powered axle direction for mechanism testing.",
    )
    args = parser.parse_args()
    result = build_fixed_catapult(args.output, flip_spinner=args.flip_spinner)
    print(json.dumps({key: str(value) for key, value in result.items()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
