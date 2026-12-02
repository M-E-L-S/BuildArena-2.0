import argparse
import inspect
import re
import tomllib
from contextlib import asynccontextmanager, redirect_stdout
from datetime import datetime
from pathlib import Path
import sys
from collections.abc import Callable
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server import FastMCP
from mcp.server.fastmcp.utilities.types import Image

from buildarena.build import Machine
from buildarena.history_json import prepare_history_json
from buildarena.offline_physics import assess
from buildarena.paths import get_saved_machine_dir, resolve_project_path
from buildarena.rendering.structure import machine_from_history, structure_png
from buildarena.rendering.trajectory import trajectory_png
from buildarena.telemetry_tracks import extract_tracks

_state: dict[str, Machine] = {}
DEFAULT_TOOLS_CONFIG_PATH = Path(__file__).with_name("mcp_tools.toml")
_tool_config: dict = {}
_save_root: Path | None = None
_RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_MACHINE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$")


@asynccontextmanager
async def server_lifespan(_server):
    """Ensure an active machine state is persisted when the MCP server shuts down."""
    try:
        yield {}
    finally:
        machine = _state.get("specimen")
        if machine is None:
            return
        _save_machine_to_file(machine=machine)


mcp = FastMCP(name="buildarena-specimen", lifespan=server_lifespan)


def _get_specimen() -> Machine:
    machine = _state.get("specimen")
    if machine is None:
        raise RuntimeError("Machine lifespan is not active; call create_machine_lifespan first.")
    return machine


def _save_machine_to_file(*, machine: Machine, spawn_y: float | None = None) -> None:
    if not machine.started:
        raise RuntimeError("Cannot save machine before start() has created the Starting Block.")
    # MCP reserves stdout for JSON-RPC. The synchronous exporter prints a save receipt.
    with redirect_stdout(sys.stderr):
        machine.to_file(output_dir=machine.save_dir, spawn_y=spawn_y)


def _validate_machine_name(*, machine_name: str) -> str:
    if machine_name != machine_name.strip():
        raise ValueError("machine_name must not start or end with whitespace.")
    if machine_name in {".", ".."}:
        raise ValueError("machine_name must not be '.' or '..'.")
    if not _MACHINE_NAME_PATTERN.fullmatch(machine_name):
        raise ValueError(
            "machine_name must be 1-64 characters using only letters, numbers, spaces, '_', '-', or '.'."
        )
    stem = machine_name.split(".", maxsplit=1)[0].upper()
    if stem in _RESERVED_WINDOWS_NAMES:
        raise ValueError(f"machine_name uses a reserved Windows device name: {machine_name}")
    return machine_name


def _machine_name_with_timestamp(*, machine_name: str) -> str:
    validated_name = _validate_machine_name(machine_name=machine_name)
    timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
    return f"{validated_name}_{timestamp}"


def create_machine_lifespan(
    machine_name: str,
    note: str | None = None,
) -> str:
    """Create a new active machine lifespan using machine_name plus a short timestamp.

    Args:
        machine_name: Base name; a short timestamp is appended.
        note: Optional description of the machine.

    Returns:
        str: Created lifespan name and save directory.

    Example: create_machine_lifespan(machine_name="demo").
    After creating, either call start() to build from scratch, or
    load_machine_from_history to reconstruct a previous valid-only
    <name>.json build history and continue editing that machine.
    """
    if _state.get("specimen") is not None:
        raise RuntimeError("Machine lifespan is already active; close_machine_lifespan first.")

    name = _machine_name_with_timestamp(machine_name=machine_name)
    save_root = _save_root if _save_root is not None else get_saved_machine_dir()
    machine_save_dir = save_root / name
    if machine_save_dir.exists():
        raise FileExistsError(f"Machine save directory already exists: {machine_save_dir}")
    _state["specimen"] = Machine(
        name=name,
        save_dir=str(machine_save_dir),
        note=note,
    )
    return f"Created machine lifespan '{name}' at {machine_save_dir}"


def close_machine_lifespan(spawn_y: float | None = None) -> str:
    """Save the active machine to files and close its lifespan.

    Args:
        spawn_y: Export spawn height (game vertical axis, game length units). When omitted
            (the default), it is inferred from the machine's collision
            geometry so it lands on the ground instead of falling/bouncing
            from a fixed height.

    Returns:
        str: Saved machine name and output directory.

    Limits: saves authoring state; does not inspect runtime telemetry.
    Example: call with no arguments to infer spawn height.
    """
    machine = _get_specimen()
    _save_machine_to_file(machine=machine, spawn_y=spawn_y)
    del _state["specimen"]
    return f"Saved and closed machine lifespan '{machine.name}' at {machine.save_dir}"


def load_machine_from_history(history_json: str) -> str:
    """Replay a valid-only build-history JSON into the current new lifespan.

    Call this after create_machine_lifespan. The reconstructed machine lives
    only on that new lifespan: the source JSON is read, never overwritten.
    Replay re-executes the original operations (start, attach_block_to, ...),
    so the new machine's history is a copy of those operations — not a single
    load record that would break if the source file later moves.

    Args:
        history_json: Complete path to a valid-only <name>.json written by
            save_machine or close_machine_lifespan. Absolute paths or
            repository-relative paths are accepted; any directory is fine.
            Do not pass a .bsg, *_full.json, or full.json. Do not pass a
            machine name or folder.

    Returns:
        str: Rebuild status plus the reconstructed machine summary.

    Example: load_machine_from_history(history_json="saved/demo.json").
    """
    machine = _get_specimen()
    resolved = prepare_history_json(history_json=history_json, machine=machine)
    machine.from_file(resolved)
    machine.update_prompt(
        pre_msg=(
            f"Rebuilt machine '{machine.name}' from {resolved} "
            f"({len(machine.blocks)} blocks, {len(machine.operation_history)} operations)."
        ),
        complete=True,
        return_summary=True,
    )
    return machine.prompt


def save_machine(spawn_y: float | None = None) -> str:
    """Save the authoritative build history and its .bsg export.

    Args:
        spawn_y: Export spawn height (game vertical axis, game length units). When omitted
            (the default), it is inferred from the machine's collision
            geometry so it lands on the ground instead of falling/bouncing
            from a fixed height.

    Returns:
        str: Saved machine name and output directory.

    Limits: saves authoring state; does not inspect runtime telemetry.
    Example: call with no arguments to infer spawn height.
    """
    machine = _get_specimen()
    _save_machine_to_file(machine=machine, spawn_y=spawn_y)
    return f"Saved machine '{machine.name}' to {machine.save_dir}"


def _iter_machine_operation_groups() -> dict[str, list[Callable]]:
    groups: dict[str, list[Callable]] = {}
    for attr_name in dir(Machine):
        attr = getattr(Machine, attr_name)
        if callable(attr) and getattr(attr, "_is_operation", False):
            group_name = attr._group
            groups.setdefault(group_name, []).append(attr)
    return groups


def _load_tool_config(config_path: Path) -> dict:
    if not config_path.is_file():
        raise FileNotFoundError(f"MCP tools config not found: {config_path}")
    with config_path.open("rb") as config_file:
        return tomllib.load(config_file)


def _group_enabled(*, config: dict, group_name: str) -> bool:
    group_config = config.get("tool_groups", {})
    if group_name not in group_config:
        raise KeyError(f"MCP tool group '{group_name}' is missing from tool_groups config.")
    return bool(group_config[group_name])


def _tool_enabled(*, config: dict, tool_name: str) -> bool:
    return bool(config.get("tools", {}).get(tool_name, True))


def _gather_machine_operations(*, config: dict):
    """Return a deduplicated list of Machine operations preserving group order."""
    seen: set[str] = set()
    ordered_ops: list = []
    for group_name, funcs in _iter_machine_operation_groups().items():
        if not _group_enabled(config=config, group_name=group_name):
            continue
        for fn in funcs:
            name = fn.__name__
            if name in seen:
                continue
            if not _tool_enabled(config=config, tool_name=name):
                continue
            ordered_ops.append(fn)
            seen.add(name)
    return ordered_ops


def _machine_operation_proxy(*, operation_name: str, operation_fn: Callable) -> Callable:
    signature = inspect.signature(operation_fn)
    parameters = [
        parameter
        for name, parameter in signature.parameters.items()
        if name != "self"
    ]
    proxy_signature = inspect.Signature(
        parameters=parameters,
        return_annotation=signature.return_annotation,
    )

    def proxy(**kwargs):
        machine = _get_specimen()
        operation = getattr(machine, operation_name)
        return operation(**kwargs)

    proxy.__name__ = operation_name
    proxy.__doc__ = operation_fn.__doc__
    proxy.__signature__ = proxy_signature
    return proxy


def _register_tool(*, fn) -> None:
    description = (fn.__doc__ or "").strip() or f"Machine operation '{fn.__name__}'"
    mcp.add_tool(fn=fn, description=description)


def render_machine_structure(history_json: str | None = None) -> Image:
    """Return a PNG of the assembled machine. Omit history_json for the active build,
    or pass an absolute or repository-relative valid-only build history JSON path.
    Rendering a history does not change the active build. No game session is needed.
    """
    machine = (_get_specimen() if history_json is None else
               machine_from_history(resolve_project_path(path=Path(history_json))))
    return Image(data=structure_png(machine), format="png")


def render_trajectory_frame(trajectory_csv: str, sample_sequence: int | None = None,
                            time_s: float | None = None, machine_bsg: str | None = None) -> Image:
    """Return a PNG of recorded block poses at an exact sample_sequence or nearest recorded time_s.
    Supply exactly one selector. Pass the candidate's telemetry.csv; its sibling machine_prepared.bsg
    supplies the geometry unless machine_bsg is specified. Paths may be absolute or repository-relative.
    The image labels actual time and observed block count. Flexible parts use their rest shape.
    """
    data = trajectory_png(resolve_project_path(path=trajectory_csv), sample_sequence=sample_sequence,
                          time_s=time_s, machine_bsg=resolve_project_path(path=machine_bsg) if machine_bsg else None)
    return Image(data=data, format="png")


def extract_telemetry_tracks(trajectory_csv: str, tracks: dict[str, list[str]],
                             machine_bsg: str | None = None) -> dict[str, Any]:
    """Extract per-instance time series by exact authored block name or GUID.

    Example tracks: {"Starting Block":["direction","position"], "Wheel":["angular_velocity"]}.
    Quantities: position, direction (world direction of local +Z), rotation (xyzw),
    velocity, angular_velocity, or a numeric recorder column. Returns first/last samples,
    counts, available names, unmatched targets and a path to the full series JSON.
    A legacy CSV needs its matching prepared BSG alongside it or supplied explicitly.
    """
    return extract_tracks(resolve_project_path(path=trajectory_csv), tracks,
                          resolve_project_path(path=machine_bsg) if machine_bsg else None)


def _physics_source(machine: str | None):
    return _get_specimen() if machine is None else resolve_project_path(path=machine)


def assess_stability(machine: str | None = None, ground_y: float | None = None) -> dict:
    """Offline rest-pose center of mass, support polygon and signed tipping margin in Unity XYZ.
    Supply a BSG, valid build history, or omit machine for the active build.
    Default plane touches the lowest solid. Set ground_y to check the actual spawn pose.
    """
    return assess(_physics_source(machine), "stability", ground_y=ground_y)


def assess_collisions(machine: str | None = None, timeline: str | None = None,
                      duration_s: float | None = None, ground_y: float | None = None,
                      gravity: float = 32.8) -> dict:
    """Offline solid pairs, ground clearance and first sampled obstruction for a fixed-base motion.
    Free Boulder payloads are excluded from collision checks.
    Supply a BSG/history or omit for the active build. Optional v2 command timeline uses zero-based
    block indices or matching GUIDs. Set duration_s for automatic drives. Supports Wheel/SpinningBlock.
    BSG ground defaults to y=0, authored ground to the lowest solid.
    """
    return assess(_physics_source(machine), "collision", timeline, duration_s, ground_y, gravity)


def assess_structure(machine: str | None = None, timeline: str | None = None,
                     duration_s: float | None = None, ground_y: float | None = None,
                     gravity: float = 32.8) -> dict:
    """Offline fixed-root joint-load estimates, prefab threshold ratios and cut components.
    Same BSG/history, optional v2 timeline, ground and duration inputs as assess_collisions.
    joint_site identifies the owner's primary or secondary mount when known. Unresolved dual-ended
    mounts have null break_limits. Redundant paths have unknown load sharing.
    detached_slice indexes detached_slice_order [start,end).
    """
    return assess(_physics_source(machine), "structure", timeline, duration_s, ground_y, gravity)


def _register_lifecycle_tools(*, config: dict) -> None:
    for fn in (
        create_machine_lifespan,
        close_machine_lifespan,
        load_machine_from_history,
    ):
        _register_tool(fn=fn)
    if _group_enabled(config=config, group_name="save") and _tool_enabled(
        config=config, tool_name="save_machine"
    ):
        _register_tool(fn=save_machine)
    if _group_enabled(config=config, group_name="query"):
        for fn in (render_machine_structure, render_trajectory_frame, extract_telemetry_tracks,
                   assess_stability, assess_collisions, assess_structure):
            if _tool_enabled(config=config, tool_name=fn.__name__):
                _register_tool(fn=fn)


def _register_machine_operation_tools(*, config: dict) -> None:
    """Bulk-register Machine operation proxies onto the FastMCP server."""
    for fn in _gather_machine_operations(config=config):
        proxy = _machine_operation_proxy(operation_name=fn.__name__, operation_fn=fn)
        _register_tool(fn=proxy)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start BuildArena MCP server.")
    parser.add_argument(
        "--save-dir",
        type=Path,
        default=None,
        help="Override SAVED_MACHINE_DIR for machine lifespan output.",
    )
    parser.add_argument(
        "--tools-config",
        type=Path,
        default=DEFAULT_TOOLS_CONFIG_PATH,
        help="TOML file controlling which MCP tool groups and tools are registered.",
    )
    return parser.parse_args()


async def main():
    global _tool_config, _save_root
    args = _parse_args()
    _tool_config = _load_tool_config(args.tools_config)
    _save_root = args.save_dir.resolve() if args.save_dir is not None else get_saved_machine_dir()
    _register_lifecycle_tools(config=_tool_config)
    _register_machine_operation_tools(config=_tool_config)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
