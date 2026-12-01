"""Search a stationary Besiege launcher using the local Boulder scorer."""

import json
from pathlib import Path
import xml.etree.ElementTree as ET

from buildarena.build import Machine
from buildarena.search import BuildRejected, Parameter, Template
from buildarena.search.runner import simulate
from control.tasks.boulder_throw import score_controlled_run


def build(design: dict, folder: Path) -> Path:
    machine = Machine(name="catapult", save_dir=str(folder), write_full_history=False)
    machine.start()

    def attach(base, face, kind):
        count = machine.num_blocks
        result = machine.attach_block_to(base, face, kind)
        if machine.num_blocks != count + 1:
            raise BuildRejected(result)
        return str(machine.num_blocks)

    north = attach(1, "f4", "Log")
    south = attach(1, "f5", "Log")
    east = attach(1, "f0", "Log")
    west = attach(1, "f1", "Log")
    for rail, face in ((north, "f11"), (south, "f12"), (east, "f11"), (west, "f11")):
        ballast = attach(rail, face, "Ballast")
        machine.blocks[ballast].data += f'<Single key="mass">{design["ballast_mass"]}</Single>'
    upright = attach(1, "f2", "Double Wooden Block")
    for _ in range(design["mast_segments"] - 1):
        upright = attach(upright, "f9", "Double Wooden Block")
    for rail, mast_face, rail_face in ((north, "f8", "f7"), (south, "f7", "f8"),
                                      (east, "f0", "f7"), (west, "f6", "f7")):
        count = machine.num_blocks
        result = machine.connect_blocks(upright, mast_face, rail, rail_face, "Brace")
        if machine.num_blocks != count + 1:
            raise BuildRejected(result)
    rotor = attach(upright, "f5", "Wheel")
    machine.blocks[rotor].data += f'<Single key="speed">{design["wheel_speed"]}</Single>'
    if design["initial_angle"]:
        count = len(machine.operation_history)
        result = machine.twist_block(rotor, design["initial_angle"])
        if len(machine.operation_history) != count + 1:
            raise BuildRejected(result)
    hub = attach(rotor, "f0", "Single Wooden Block")
    axle = attach(hub, "f4", "Single Wooden Block")
    arm_end = attach(axle, "f2", "Log")
    for _ in range(design["arm_segments"] - 1):
        arm_end = attach(arm_end, "f13", "Log")
    cup = attach(arm_end, design["cup_face"], "Bomb Holder")
    attach(cup, "f2", "Boulder")
    machine.save_operation_history(folder / "machine.json")
    path = folder / "machine.bsg"
    path.write_text(machine.to_xml(), encoding="utf-8")
    return path


def control(params: dict, machine: Path, folder: Path) -> Path:
    rotor = ET.parse(machine).find("./Blocks/Block[@id='2']").attrib["guid"]
    start = params["start_s"]
    events = [
        {"time": time, "block_guid": rotor, "channel": params["direction"], "value": value}
        for time, value in ((start, 1.0), (start + params["pulse_s"], 0.0))
    ]
    path = folder / "timeline.json"
    path.write_text(json.dumps({"schema": "buildarena.control_timeline.v2", "events": events}, indent=2),
                    encoding="utf-8")
    return path


def evaluate(machine: Path, controller: Path, folder: Path, *, native_level: Path | None = None):
    options = ["--reload-sandbox", "--recorder-hz", "50", "--pre-controller-hold", "0",
               "--post-completion-hold", "10", "--batch-spacing", "150"]
    if native_level is not None:
        options.extend(["--native-level", str(native_level.resolve())])
    run = simulate(machine, controller, folder, sandbox="BARREN EXPANSE", options=options)
    first_input = json.loads(controller.read_text(encoding="utf-8"))["events"][0]["time"]
    return score_controlled_run(machine, run / "telemetry.csv", first_input)


TEMPLATE = Template(
    key="catapult_range/v7",
    space={
        "design.arm_segments": Parameter.grid(1, 3, 1, 1, "Number of game Log blocks in the arm"),
        "design.mast_segments": Parameter.grid(2, 4, 1, 2, "Number of Double Wooden Blocks in the mast"),
        "design.initial_angle": Parameter.grid(-40, 30, 5, -20, "Initial rotor twist in game degrees"),
        "design.cup_face": Parameter(("f6", "f10"), "f10", "Cup mounted on the middle or outer upper face"),
        "design.ballast_mass": Parameter.grid(0.5, 3.0, 0.5, 0.5, "Native mass setting of each ballast block"),
        "design.wheel_speed": Parameter.grid(0.75, 2.0, 0.25, 1.0, "Native speed setting of the powered wheel"),
        "control.direction": Parameter(("ForwardKey", "BackwardKey"), "ForwardKey", "Rotor control channel"),
        "control.start_s": Parameter.grid(0.08, 0.24, 0.02, 0.16, "First input time in simulation seconds"),
        "control.pulse_s": Parameter.grid(0.10, 1.20, 0.02, 0.24, "Rotor input duration in simulation seconds"),
    },
    build=build,
    control=control,
    evaluate=evaluate,
)
