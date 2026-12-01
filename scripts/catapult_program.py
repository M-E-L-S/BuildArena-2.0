"""Execute model-generated Besiege build programs using the local BuildArena builder."""

import asyncio
from functools import lru_cache
from itertools import product
import json
from math import isfinite
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from buildarena.block_authoring import load_block_authoring
from buildarena.block_identity import load_canonical_blocks
from buildarena.build import Blocks, Machine
from scripts.catapult_trial import BOULDER_ID, HOLDER_CAGE_FACE, HOLDER_ID, validate_payload
from scripts.check_dashscope import request_text, uses_stream
from scripts.design_once import ALLOWED_BLOCK_IDS, CONNECTOR_IDS, MAX_TOOL_CALLS, STRUCTURE_TOOLS, LivePreview
from controller_sdk.protocol import atomic_write_json


@lru_cache(maxsize=1)
def block_catalog() -> dict:
    canonical = load_canonical_blocks()
    authoring = load_block_authoring()
    storage = Blocks()
    catalog = {}
    for block_id in ALLOWED_BLOCK_IDS:
        name = canonical[block_id].name
        entry = {"id": block_id, "description": authoring[int(block_id)]["description"]}
        if block_id in CONNECTOR_IDS:
            entry.update(type="connector", attachment_face_count=0)
        else:
            block = storage.get(name, "1")
            entry["attachment_face_count"] = sum(face.role != "joint" and face.sticky for face in block.faces.values())
        if block_id == "2" or block_id == "22":
            entry["rotation_axis"] = "the attachment face normal in game coordinates"
        catalog[name] = entry
    return catalog


PROGRAM_PROMPT = """你负责 Besiege 游戏内 BuildArena 的机器搭建。输出 JSON，基本格式为
{"operations":[{"op":"attach_block_to","id":"新方块名称","params":{"base_block":"已定义的名称","new_block":"方块类型"}}]}。
可选 summary 简述底盘、容器随动和所需游戏控制。
模型返回完整游戏建造代码，本地逐条执行。按依赖顺序写操作，不需要调用工具或生成 Python。
只使用提供的 blocks 中的精确名称。Spring（ID 9）是连接件，不能使用 Springs。
游戏坐标为 x,y,z，y 向上。需要限制安装方向时，给 attach_block_to 添加 direction，取 +x、-x、+y、-y、+z、-z 或 horizontal。
Starting Block 可引用为 "root"。只有创建新方块的 attach_block_to、connect_blocks 使用顶层 id，供后续操作引用。编辑已有方块时用 params.block_id。
名称只用字母、数字和下划线，必须先定义再引用。也兼容已存在的建造 ID，Starting Block 的建造 ID 是 1。
Brace 和 Spring 没有连接面，不能作为后续连接端点或容器的挂点。
请省略 face、face_a 和 face_b。程序会从当前已建成的方块上选面并检查碰撞。
优先完成支撑和容器随动的核心连接，再添加有明确用途的附加零件。
可执行的操作及参数如下：
- attach_block_to: base_block, new_block，可选 direction
- connect_blocks: block_a, block_b, connector
- remove_block: block_id
- twist_block: block_id, angle（度）
- shift_block: block_id, shift_real（三个数，每项在 -0.5 到 0.5）
- flip_spin: block_id
- set_mapper_speed: block_id, value。设置已安装的 Wheel（类型 2）或 Spinning Block（类型 22）的游戏速度倍率。
  block_id 引用具体方块的名称或建造 ID。value 填单精度浮点范围内的有限非负数，实际生效范围由游戏滑块决定。改变旋转方向用 flip_spin。
  例如，若之前把一个 Wheel 命名为 wheel，则可在 operations 中加入 {"op":"set_mapper_speed","params":{"block_id":"wheel","value":1.5}}。
底盘应稳定支撑机器。核对容器的建造连接是否随动力部件运动，
以及容器是否相对 Starting Block 在竖直平面内转动。水平转向不算。由你决定构型和游戏控制思路。
"""


def parse_program(content: str, *, repair: bool, prefix: list[dict] | None) -> dict:
    content = content.strip()
    if content.startswith(("```json\n", "```\n")) and content.endswith("```"):
        content = content.split("\n", 1)[1][:-3]
    program = json.loads(content)
    required = {"operations"} if repair else {"operations", "payload_mount"}
    allowed = required | {"summary"}
    if prefix is not None:
        allowed.add("keep_prefix")
    if not isinstance(program, dict) or not required <= program.keys():
        raise ValueError(f"Required program fields: {', '.join(sorted(required))}.")
    if unexpected := program.keys() - allowed:
        raise ValueError(f"Unexpected program fields: {', '.join(sorted(unexpected))}.")
    if not isinstance(program["operations"], list):
        raise ValueError("operations must be an array.")
    if not isinstance(program.setdefault("summary", ""), str):
        raise ValueError("summary must be a string when supplied.")
    if prefix is not None:
        keep = program.pop("keep_prefix", 0)
        if type(keep) is not int or not 0 <= keep <= len(prefix):
            raise ValueError(f"keep_prefix must be an integer from 0 to {len(prefix)}.")
        program["operations"] = [*prefix[:keep], *program["operations"]]
    if repair:
        if len(program["operations"]) != 1:
            raise ValueError("Repair must contain exactly one build operation.")
        return program
    if len(program["operations"]) > MAX_TOOL_CALLS - 2:
        raise ValueError(f"Expected up to {MAX_TOOL_CALLS - 2} framework operations.")
    mount = program["payload_mount"]
    if (not isinstance(mount, dict) or mount.keys() - {"base_block", "face", "direction"}
            or type(mount.get("base_block")) not in (str, int)):
        raise ValueError("payload_mount must name a base_block in the built framework.")
    return program


def attachment(base_block, face: str | list[str] | None, new_block: str, *, direction: str | None = None) -> dict:
    params = {"base_block": base_block, "new_block": new_block}
    if face is not None:
        params["face"] = face
    if direction is not None:
        params["direction"] = direction
    return {"op": "attach_block_to", "params": params}


def available_faces(machine: Machine) -> dict:
    return {
        block_id: {"name": block.name, "free_faces": [name for name, face in block.faces.items()
                                                       if face.role != "joint" and face.sticky]}
        for block_id, block in machine.blocks.items()
    }


def execute_operation(machine: Machine, item: dict, index: int, catalog: dict, *, framework: bool = False) -> None:
    try:
        if (not isinstance(item, dict) or set(item) != {"op", "params"}
                or not isinstance(item["op"], str) or item["op"] not in STRUCTURE_TOOLS
                or not isinstance(item["params"], dict)):
            raise ValueError("Use an allowed op and a params object.")
        name, params = item["op"], item["params"]
        for key, value in params.items():
            if key in {"block_id", "base_block", "block_a", "block_b"}:
                if type(value) not in (str, int) or str(value) not in machine.blocks:
                    raise ValueError(f"{key} must refer to an existing build ID.")
            if key in {"face", "face_a", "face_b", "connector", "new_block", "note"} and not isinstance(value, str):
                raise ValueError(f"{key} must be a string.")
        if name == "remove_block" and str(params.get("block_id")) == "1":
            raise ValueError("Starting Block must remain in the machine.")
        if name in {"attach_block_to", "connect_blocks"}:
            is_connector = name == "connect_blocks"
            block = params.get("connector" if is_connector else "new_block")
            if (not isinstance(block, str) or block not in catalog or block == "Starting Block"
                    or (catalog[block].get("type") == "connector") != is_connector):
                raise ValueError(f"{block!r} is not an allowed block for {name}.")
            if framework and catalog[block]["id"] in {HOLDER_ID, BOULDER_ID}:
                raise ValueError("Declare the holder mounting point in payload_mount. The builder installs both payload blocks.")
        if name == "shift_block":
            shift = params.get("shift_real")
            if not isinstance(shift, list) or len(shift) != 3 or any(
                type(value) not in (int, float) or not -0.5 <= value <= 0.5 for value in shift
            ):
                raise ValueError("shift_real needs three offsets in [-0.5, 0.5].")
        if name == "twist_block":
            angle = params.get("angle")
            if type(angle) not in (int, float) or not isfinite(angle):
                raise ValueError("angle must be a finite number.")
        previous = len(machine.operation_history)
        full_start = len(machine.operation_history_full)
        result = machine.operations[name](**params)
        if len(machine.operation_history) != previous + 1:
            detail = next((log["params"]["message"] for log in reversed(machine.operation_history_full[full_start:])
                           if log["op"] == "failed"), None)
            if not detail and isinstance(result, str):
                detail = result.split("\n\n", 1)[0]
            raise ValueError(detail or f"{name} made no successful structural change.")
    except (TypeError, ValueError, KeyError, OverflowError) as exc:
        raise ValueError(f"Operation {index}: {exc}") from exc


def resolve_operation(item: dict, aliases: dict[str, str], index: int) -> tuple[dict, str | None]:
    if (not isinstance(item, dict) or not {"op", "params"} <= item.keys()
            or item.keys() - {"op", "params", "id"} or not isinstance(item["params"], dict)):
        raise ValueError(f"Operation {index}: expected op, params and an optional id for a new block.")
    name = item["op"]
    alias = item.get("id")
    if "id" in item:
        if not isinstance(alias, str) or not alias.isascii() or not alias.isidentifier() or len(alias) > 32:
            raise ValueError(f"Operation {index}: id must be a name of at most 32 characters.")
        if name not in ("attach_block_to", "connect_blocks"):
            # An edit may carry a step label. It creates no block to bind that label to.
            alias = None
        elif alias in aliases:
            raise ValueError(f"Operation {index}: block name {alias!r} is already defined.")
    params = item["params"].copy()
    for key in ("block_id", "base_block", "block_a", "block_b"):
        reference = params.get(key)
        if isinstance(reference, str) and not reference.isdecimal():
            if reference not in aliases:
                raise ValueError(f"Operation {index}: {key} references unknown block name {reference!r}.")
            params[key] = aliases[reference]
    return {"op": name, "params": params}, alias


def face_labels(machine: Machine, block_id, preferred, index: int, *,
                direction: str | None = None, connector: bool = False, fallback: bool) -> list[str]:
    block = machine.blocks.get(str(block_id))
    if block is None:
        raise ValueError(f"Operation {index}: build ID {block_id!r} is not present.")
    if preferred is None or preferred == "auto":
        ordered = []
    elif isinstance(preferred, str):
        ordered = [preferred]
    elif isinstance(preferred, list) and len(preferred) <= 20 and all(isinstance(label, str) for label in preferred):
        ordered = preferred
    else:
        raise ValueError(f"Operation {index}: invalid face preference.")
    if direction is not None and direction not in ("+x", "-x", "+y", "-y", "+z", "-z", "horizontal"):
        raise ValueError(f"Operation {index}: invalid placement direction {direction!r}.")

    def alignment(face) -> float:
        if direction is None:
            return 1.0
        normal = face.normal.vec_abs.virtual
        if direction == "horizontal":
            return 1.0 - abs(float(normal[1]))
        sign = 1 if direction[0] == "+" else -1
        return sign * float(normal["xyz".index(direction[1])])

    eligible = [(label, alignment(face)) for label, face in block.faces.items()
                if connector or (face.sticky and face.role != "joint")]
    available = [label for label, score in sorted(eligible, key=lambda item: -item[1]) if score >= 0.75]
    priority = [*ordered, *available] if fallback or not ordered else ordered
    return [label for label in dict.fromkeys(priority) if label in available]


def attachment_options(machine: Machine, item: dict, index: int, *, fallback: bool) -> list[dict]:
    params = item["params"].copy()
    labels = face_labels(machine, params.get("base_block"), params.pop("face", None), index,
                         direction=params.pop("direction", None), fallback=fallback)
    return [{"op": item["op"], "params": {**params, "face": label}} for label in labels]


def place_connection(machine: Machine, item: dict, index: int, catalog: dict, *, framework: bool) -> dict:
    params = item["params"]
    labels_a = face_labels(machine, params.get("block_a"), params.get("face_a"), index, connector=True, fallback=framework)
    labels_b = face_labels(machine, params.get("block_b"), params.get("face_b"), index, connector=True, fallback=framework)
    same_block = str(params["block_a"]) == str(params["block_b"])
    options = ({"op": item["op"], "params": {**params, "face_a": a, "face_b": b}}
               for a, b in product(labels_a, labels_b) if not same_block or a != b)
    return first_legal_operation(machine, options, index, catalog, framework=framework)


def place_attachment(machine: Machine, item: dict, index: int, catalog: dict, *, framework: bool) -> dict:
    options = attachment_options(machine, item, index, fallback=framework)
    return first_legal_operation(machine, options, index, catalog, framework=framework)


def first_legal_operation(machine: Machine, options, index: int, catalog: dict, *, framework: bool) -> dict:
    failures = []
    for attempt in options:
        try:
            execute_operation(machine, attempt, index, catalog, framework=framework)
        except ValueError as exc:
            failures.append(str(exc))
        else:
            return attempt
    detail = "\n".join(dict.fromkeys(failures[:6]))
    raise ValueError(detail or f"Operation {index}: no eligible faces on the specified block(s).")


def install_payload(machine: Machine, holder: dict, index: int, catalog: dict) -> tuple[dict, dict]:
    framework_history = machine.operation_history.copy()
    boulder = attachment(machine.uid, HOLDER_CAGE_FACE, "Boulder")
    errors = []
    for option in attachment_options(machine, holder, index, fallback=True):
        try:
            execute_operation(machine, option, index, catalog)
            execute_operation(machine, boulder, index + 1, catalog)
            validate_payload(machine)
        except ValueError as exc:
            errors.append(f"{option['params']['face']}: {exc}")
            if len(machine.operation_history) > len(framework_history):
                machine.rebuild_from_history(framework_history)
        else:
            return option, boulder
    raise ValueError(f"Operation {index}: could not install the payload at the permitted faces. "
                     + ("\n".join(errors) or "No free faces."))


async def run_program(client, directory: Path, report: dict, *, model: str, brief: str,
                      live_preview: bool = False, source_history: Path | None = None, preview_level: Path | None = None) -> None:
    repair = source_history is not None
    attempts = 1 if repair else 2
    scope = "只返回一条结构操作，接在参考机器的既有历史之后。" if repair else (
        f"operations 只包含框架操作，最多 {MAX_TOOL_CALLS - 2} 条。"
        '顶层再加 "payload_mount":{"base_block":"已定义的活动方块名称"}，方向有要求时可加 direction。'
        "框架操作里省略 Bomb Holder 和 Boulder。本地在你指定的活动方块上一起试装这两块。"
        "参考记录里的容器和巨石操作仅供理解，首建程序统一用 payload_mount 表达装载。"
    )
    catalog = block_catalog()
    context = {"task": brief, "blocks": catalog}
    if repair:
        history = json.loads(source_history.read_text(encoding="utf-8"))
        context["next_build_id"] = 2 + sum(item["op"] in {"attach_block_to", "connect_blocks"} for item in history)
    preview = LivePreview(directory, preview_level) if live_preview else None
    report.update(build_mode="program", operations_executed=0)
    if preview is not None:
        report["preview_frames"] = 0
        try:
            await asyncio.to_thread(preview.prepare)
        except (OSError, RuntimeError, ValueError) as exc:
            # The first frame can still initialize the preview if startup was transient.
            print(f"Besiege preview setup deferred until the first frame: {exc}", flush=True)
    prefix = None
    for attempt in range(1, attempts + 1):
        report["api_requests"] = attempt
        instructions = PROGRAM_PROMPT + scope
        if prefix is not None:
            instructions += (
                "此次是纠错。需要接续时返回整数 keep_prefix，表示保留 successful_framework_prefix 的前几条。"
                "这时 operations 只写接续部分。不填 keep_prefix 或填 0 表示从 Starting Block 重新开始，须提供完整框架操作。"
            )
        print(f"Waiting for {model} · build program {attempt}/{attempts}", flush=True)
        started = perf_counter()
        reply = await request_text(
            client, model=model, messages=[{"role": "system", "content": instructions},
                                   {"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
            max_tokens=12288 if uses_stream(model) else 4096,
        )
        report.setdefault("model_request_seconds", []).append(round(perf_counter() - started, 3))
        report["response_model"] = reply.model
        content = reply.content
        diagnostic = {"response": content, "finish_reason": reply.finish_reason}
        diagnostic_path = directory / f"program_attempt_{attempt:02d}.json"
        machine = None
        completed = []
        resolved = []
        aliases = {"root": "1"}
        frames = []
        failed_operation = None
        try:
            if reply.finish_reason != "stop" or not content.strip():
                raise ValueError(f"The model did not return a complete build program (finish reason: {reply.finish_reason}).")
            program = parse_program(content, repair=repair, prefix=prefix)
            name = f"catapult_{uuid4().hex[:12]}"
            save_dir = directory / name
            machine = Machine(name=name, save_dir=str(save_dir), write_full_history=False)
            if source_history is None:
                machine.start()
            else:
                machine.from_file(source_history)

            def capture_frame() -> None:
                if preview is not None and "preview_error" not in report:
                    frames.append((machine.to_xml(), machine.operation_history.copy()))

            def execute(item: dict, index: int, *, framework: bool = False) -> None:
                nonlocal failed_operation
                failed_operation = item
                operation, alias = resolve_operation(item, aliases, index)
                next_id = str(machine.uid)
                if operation["op"] == "attach_block_to":
                    operation = place_attachment(machine, operation, index, catalog, framework=framework)
                elif operation["op"] == "connect_blocks":
                    operation = place_connection(machine, operation, index, catalog, framework=framework)
                else:
                    execute_operation(machine, operation, index, catalog, framework=framework)
                if alias is not None:
                    aliases[alias] = next_id
                resolved.append(operation)
                report["operations_executed"] += 1
                capture_frame()
                failed_operation = None

            for index, item in enumerate(program["operations"], 1):
                execute(item, index, framework=not repair)
                completed.append(item)
            if not repair:
                mount = program["payload_mount"]
                holder = attachment(mount["base_block"], mount.get("face"), "Bomb Holder", direction=mount.get("direction"))
                failed_operation = holder
                holder, _ = resolve_operation(holder, aliases, len(completed) + 1)
                holder, boulder = install_payload(machine, holder, len(completed) + 1, catalog)
                resolved.extend((holder, boulder))
                report["operations_executed"] += 2
                capture_frame()
                program["payload_mount"] = {key: holder["params"][key] for key in ("base_block", "face")}
            else:
                validate_payload(machine)
        except ValueError as exc:
            issue = str(exc)
            report.setdefault("program_validation_errors", []).append(issue)
            diagnostic.update(error=issue, failed_operation=failed_operation, successful_framework_prefix=completed)
            if machine is not None:
                diagnostic["available_faces_at_failure"] = available_faces(machine)
                diagnostic["next_build_id_at_failure"] = machine.uid
                diagnostic["block_names_at_failure"] = aliases
            atomic_write_json(diagnostic_path, diagnostic)
            if attempt == attempts:
                raise ValueError(f"Build program rejected after {attempt} request(s): {issue}") from exc
            print(f"Program attempt {attempt} failed after {len(completed)} completed framework operations: {issue}", flush=True)
            prefix = completed
            context.update(previous_program=content, previous_validation_error=issue,
                           failed_operation=failed_operation, successful_framework_prefix=prefix,
                           available_faces_at_failure=diagnostic.get("available_faces_at_failure"),
                           next_build_id_at_failure=diagnostic.get("next_build_id_at_failure"),
                           block_names_at_failure=diagnostic.get("block_names_at_failure"))
        else:
            atomic_write_json(diagnostic_path, diagnostic)
            machine.to_file(save_dir)
            machine.write_full_history = True
            machine.save_full_op_history()
            atomic_write_json(directory / "build_program.json", {**program, "operations": resolved})
            report.update(summary=program["summary"], stop_reason=reply.finish_reason, program="build_program.json")
            if preview is not None and frames:
                preview_path = directory / "preview" / name / f"{name}.bsg"
                preview_path.parent.mkdir(parents=True, exist_ok=True)
                for xml, history in frames:
                    preview_path.write_text(xml, encoding="utf-8")
                    atomic_write_json(preview_path.with_suffix(".json"), history)
                    await preview.show(preview_path, report)
                    if "preview_error" in report:
                        break
            return
