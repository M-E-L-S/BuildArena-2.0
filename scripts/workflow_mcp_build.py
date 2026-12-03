"""Build the structure of a workflow candidate through an isolated MCP session."""
from contextlib import nullcontext
import json
import os
from pathlib import Path

from mcp.shared.exceptions import McpError

from buildarena.paths import PROJECT_ROOT, get_besiege_data_path
from buildarena.search.history_template import bind
from buildarena.search.workflow import read, save
from scripts import design_once


def operations(history):
    return [{"op": row["op"], "params": row["params"]} for row in history]


def starting_history(request, folder):
    previous = (request.get("previous_failure") or {}).get("design", {})
    if previous.get("mcp_history"):
        return Path(previous["mcp_history"])
    parent = request["slot"].get("parent_feedback") or {}
    source = previous or parent.get("design", {})
    if request.get("parent_snapshot") and (not previous or not source.get("template")):
        source = request["parent_snapshot"]["identity"]
    elif not previous and parent.get("best"):
        source = read(parent["best"])["identity"]
    if not source.get("template"):
        return None
    template = read(source["template"])
    params = {name: p["default"] for name, p in template["space"].items()}
    params.update(source.get("params", {}))
    path = folder / "source.json"
    save(path, bind(template["history"], {k[7:]: v for k, v in params.items() if k.startswith("design.")}))
    return path


async def build(request, folder, client, model, requester=None):
    record = folder / "mcp_build.json"
    if record.is_file():
        return read(record)
    source = starting_history(request, folder)
    # Keep partial exports from interrupted sessions separate from the new export.
    attempts = folder / "mcp"
    attempts.mkdir(exist_ok=True)
    existing = sorted(attempts.iterdir())
    if existing:
        for machine in existing[-1].glob("*/*.bsg"):
            if machine.with_suffix(".json").is_file():
                source = machine.with_suffix(".json")
                break
    directory = attempts / f"{len(existing) + 1:06d}"
    directory.mkdir()
    report = {"model": model, "tool_calls": 0, "api_requests": 0}
    failure = request.get("previous_failure") or {}
    brief = request["slot"]["brief"] + "\n" + request["task"]["goal"] + (
        "\n游戏坐标 Y 向上，XZ 为水平面。保持名额指定的框架，用当前 MCP 状态核对底座、活动部件和容器的实际连接。"
        "根据动作选择游戏部件：Wheel(2) 可按键启停或换向，Spinning Block(22) 在仿真开始后自动转动，"
        "Spring(9) 用于弹性连接。允许组合或采用被动方案。Brace 和 Spring 不能作为后续挂点。"
        "推荐使用 Wheel（动力轮）或 Spinning Block（旋转方块）带动动力臂投出巨石，注意反冲作用，在反冲方向采取更强的加固与支撑。"
        "说明什么会先动、由什么触发、哪个方块带动容器或巨石。被动方案指出哪个部件能自行下落或回弹。"
        "优先完成核心连接，再添加有明确用途的部件。shift_block 后核对相邻件的位置和 Wheel 输出面的贴合；"
        "先完成 Bomb Holder 的偏移和角度调整，再把 Boulder 装在内侧 f2 默认座位。若装好巨石后需要移动容器，"
        "先拆下巨石，再调整容器，最后把巨石装回 f2 默认位置。"
        "结合实际关节位置、初始装配角和活动空间判断容器能否按预期相对底座运动。"
        "总结时引用关键方块的实际建造 ID，注明自动运行或需要的游戏输入，给出一项可在仿真中验证的现象。"
        "预计运动方向能判断时用世界 X/Z 表示，并核对前后支撑和底座可能滑移或倾斜的方向；未知可写未知。"
    )
    if source:
        brief += "\n当前候选的历史已恢复。根据工具返回的实际状态继续搭建、修正或保留结构。"
    if request.get("parent_snapshot"):
        brief += "\n这是有分父代的变体。保留无关的框架、动力件与控制方式，只实施本名额的改动。"
        if target := request["slot"].get("change_target"):
            brief += "\n程序会核对实际改动目标 " + json.dumps(target, ensure_ascii=False)
        brief += "\n交付前说明实际改动的方块 ID 或控制事件。程序会在仿真前核对导出的结构与控制。"
    if failure:
        brief += "\n针对退回证据选择一项可核对的局部修正，保留已满足的座位、连接和框架要求。"
        brief += "\n上一修订的反馈：" + json.dumps({k: failure[k] for k in ("reason", "metrics") if k in failure},
                                                 ensure_ascii=False)
    preview = os.environ.get("BUILDARENA_WORKFLOW_PREVIEW")
    visible = preview == "all" or (preview == "first" and request["candidate"].endswith("-001"))
    lock = nullcontext()
    if visible:
        from scripts.run_machine_batch import standalone_game_lock
        lock = standalone_game_lock(get_besiege_data_path())
    with lock:
        try:
            await design_once.run_design(client, directory, report, brief=brief, model=model, source_history=source,
                                         continuing_build=True, live_preview=visible,
                                         preview_level=PROJECT_ROOT / "control/flat_level/BuildArenaSuperflat.blv",
                                         requester=requester)
        except (McpError, ExceptionGroup) as exc:
            log = directory / "mcp.log"
            detail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]) if log.is_file() else ""
            raise RuntimeError(f"MCP build session failed. Log: {log}\n{detail}") from exc
    error = report.get("error")
    if error and error.startswith(("DashScope returned HTTP", "Could not reach DashScope")):
        raise RuntimeError(error)
    design_once.inspect_artifacts(directory, report)
    result = {"mcp_history": str(directory / report["history"]), "report": report}
    if error or report.get("disallowed_block_ids"):
        result["rejection"] = error or report["error"]
    save(record, result)
    return result
