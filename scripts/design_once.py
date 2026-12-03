"""Let the configured DashScope model build one Besiege candidate through MCP."""

import argparse
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from time import perf_counter, sleep
from uuid import uuid4
import xml.etree.ElementTree as ET

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from openai import APIConnectionError, APIStatusError, AsyncOpenAI

from buildarena.block_authoring import load_block_authoring
from buildarena.block_identity import load_canonical_blocks
from buildarena.paths import PROJECT_ROOT, get_besiege_data_path, get_collider_dump_path
from scripts.check_dashscope import BASE_URL, QWEN_MODELS, TOOL_MODEL as MODEL, read_api_key, request_completion, uses_stream


ALLOWED_BLOCK_IDS = ("0", "1", "2", "5", "7", "9", "15", "16", "22", "30", "35", "36", "41", "63")
CONNECTOR_IDS = {"7", "9"}
STRUCTURE_TOOLS = {
    "attach_block_to", "connect_blocks", "remove_block", "twist_block", "shift_block", "flip_spin", "set_mapper_speed",
}
DESIGN_TOOLS = STRUCTURE_TOOLS | {
    "get_block_description", "get_block_details", "get_machine_summary",
}
MAX_REQUESTS = 32
MAX_TOOL_CALLS = 48
REPAIR_REQUESTS = 8
MAX_TOOL_TEXT = 8_000
PROMPT = """你是 Besiege 游戏内的 BuildArena 建造 agent。请在当前只有 Starting Block 的机器上，
用工具独立搭建本名额指定的游戏构型。只使用下方白名单中的游戏方块。
游戏里须恰好有一个 Bomb Holder 和一个 Boulder。把 Boulder 直接装在该容器的内部 f2 面，保持默认位置。
自行选择结构和游戏内控制方式。从刚返回的建造状态读取实际面号，仅在信息缺失时用 get_block_details 查询。
twist_block 可调整方块的初始装配角。set_mapper_speed 可设置 Wheel(2) 和 Spinning Block(22) 的游戏速度倍率。
装配角、关节的行程限位、实际转过的角度是三个不同量。行程限位仅在有对应游戏设置时使用。
同一回复可提交多个已知建造 ID 和可用面的独立操作，程序按顺序执行。需要依赖新操作结果时等工具返回。
Brace（ID 7）和 Spring（ID 9，单数）使用 connect_blocks，其余可新增方块使用 attach_block_to。
Spring 是项目允许的弹簧方块。名称为 Springs 的皮筋方块禁止使用。碰撞或操作失败后，自行判断怎样修改结构。
用工具实际完成搭建，再用中文简述已经搭建的结构、游戏内预期操作和本轮尚未验证的事项。此会话只做建造，不运行仿真。"""
REPAIR_PROMPT = """你正在修正一台已经在 Besiege 中试跑过的游戏机器。建造状态已经从该候选的历史恢复。
根据实测反馈选一个局部问题。可以查询方块和结构，最多执行一次结构工具调用。
保留唯一的 Bomb Holder 和直接装在其内部 f2 面的 Boulder。找到要改的地方后直接调用工具。"""


def design_tool_definitions(mcp_tools, palette: dict[str, str]) -> list[dict]:
    block_arguments = {
        "attach_block_to": ("new_block", [
            name for block_id, name in palette.items() if block_id not in CONNECTOR_IDS and block_id != "0"
        ]),
        "connect_blocks": ("connector", [name for block_id, name in palette.items() if block_id in CONNECTOR_IDS]),
        "get_block_description": ("module_name", list(palette.values())),
    }
    tools = []
    for tool in mcp_tools:
        if tool.name not in DESIGN_TOOLS:
            continue
        schema = deepcopy(tool.inputSchema)
        description = tool.description or ""
        if tool.name in block_arguments:
            parameter, names = block_arguments[tool.name]
            schema["properties"][parameter]["enum"] = names
            if tool.name == "get_block_description":
                description = "Get the in-game description of a block from this project's approved palette."
            elif tool.name == "connect_blocks":
                description = "Connect two faces with Brace or Spring. Use the exact singular name Spring."
        tools.append({"type": "function", "function": {
            "name": tool.name, "description": description, "parameters": schema,
        }})
    return tools


def tool_text(result) -> str:
    parts = [part.text for part in result.content if part.type == "text"]
    output = "\n".join(parts) or json.dumps(result.structuredContent, ensure_ascii=False)
    if result.isError:
        output = "BuildArena tool error: " + output
    if len(output) > MAX_TOOL_TEXT:
        output = output[:MAX_TOOL_TEXT - 1_000] + "\n[output shortened]\n" + output[-1_000:]
    return output


async def checked_call(session, name, arguments=None):
    result = await session.call_tool(name, arguments=arguments or {})
    if result.isError:
        raise RuntimeError(f"{name}: {tool_text(result)}")
    return tool_text(result)


def exported_bsg(run_dir: Path) -> Path:
    candidates = list(run_dir.glob("*/*.bsg"))
    if len(candidates) != 1:
        raise RuntimeError(f"Expected one exported BSG, found {len(candidates)}.")
    return candidates[0]


class LivePreview:
    def __init__(self, run_dir: Path, native_level: Path | None = None):
        self.run_dir = run_dir
        self.native_level = native_level
        self.installed_name = f"agent_preview_{uuid4().hex}.bsg"
        self.last_history = None
        self.orchestrator = None
        self.changed_scene = False

    def prepare(self) -> None:
        control_root = str(PROJECT_ROOT / "control")
        if control_root not in sys.path:
            sys.path.insert(0, control_root)
        from besiege_cli.orchestrator import BesiegeOrchestrator
        from besiege_cli.flat_level import load_flat_level
        from besiege_cli.native_level import NativeLevelSession
        from besiege_cli.paths import mod_data_dir
        from besiege_cli.session import DEFAULT_SANDBOX_LEVEL, ensure_game, ensure_sandbox

        besiege_data = get_besiege_data_path()
        orchestrator = BesiegeOrchestrator(mod_data_dir(besiege_data))
        ensure_game(orchestrator=orchestrator, besiege_data=besiege_data, timeout=120)
        state = orchestrator.read_state()
        if state.get("simulating"):
            raise RuntimeError("Stop the active Besiege simulation before starting a build preview.")
        if self.native_level is None:
            self.changed_scene = state.get("scene") != DEFAULT_SANDBOX_LEVEL
            ensure_sandbox(orchestrator=orchestrator, timeout=90)
        else:
            level = load_flat_level(self.native_level, native=True)
            session = NativeLevelSession(besiege_data, level, timeout=90)
            session.load(orchestrator, uuid4().hex, self.run_dir / "preview")
            self.changed_scene = True  # The bridge reloaded the level even when already in NATIVE_SCENE.
        self.orchestrator = orchestrator

    def load(self, bsg: Path) -> None:
        if self.orchestrator is None:
            self.prepare()
        from besiege_cli.orchestrator import OrchestratorCommandError
        from besiege_cli.native_level import NATIVE_SCENE
        from besiege_cli.session import DEFAULT_SANDBOX_LEVEL

        orchestrator = self.orchestrator
        scene = NATIVE_SCENE if self.native_level is not None else DEFAULT_SANDBOX_LEVEL
        name = orchestrator.install_machine(source_bsg=bsg, name=self.installed_name)
        # The scene name can change before Unity's build editor accepts the first machine.
        delays = (0, 1, 2, 4) if self.changed_scene and self.last_history is None else (0,)
        sequence = None
        for attempt, delay in enumerate(delays, 1):
            if delay:
                print(f"  Retrying first Besiege preview frame ({attempt}/{len(delays)}).", flush=True)
                sleep(delay)
            state = orchestrator.read_state()
            if state.get("scene") != scene or state.get("simulating") is not False:
                raise RuntimeError(f"Build preview requires scene {scene!r} with simulation stopped.")
            if delay and state.get("last_command_sequence") != sequence:
                raise RuntimeError("Another game command arrived before the preview retry.")
            sequence = orchestrator.send_command("load_machine", path=name)
            try:
                orchestrator.wait_for_command_result(sequence, timeout=30)
                return
            except OrchestratorCommandError as exc:
                if attempt == len(delays) or not str(exc).endswith("(load_machine) failed: load_machine_failed="):
                    raise

    async def publish(self, session, report: dict) -> None:
        if "preview_error" in report:
            return
        try:
            await checked_call(session, "save_machine")
            await self.show(exported_bsg(self.run_dir), report)
        except (McpError, OSError, RuntimeError, ValueError) as exc:
            self.report_error(exc, report)

    async def show(self, bsg: Path, report: dict) -> None:
        try:
            history = bsg.with_suffix(".json").read_bytes()
            if history == self.last_history:
                return
            await asyncio.to_thread(self.load, bsg)
            self.last_history = history
            report["preview_frames"] += 1
            print(f"  Besiege preview updated ({report['preview_frames']}).", flush=True)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report_error(exc, report)

    @staticmethod
    def report_error(exc: Exception, report: dict) -> None:
        report["preview_error"] = str(exc)
        print(f"Besiege preview stopped: {exc}", file=sys.stderr, flush=True)


async def dispatch(session, call: dict, allowed: dict, report: dict, *, repair: bool = False) -> tuple[str, bool]:
    name = call["function"]["name"]
    if name not in allowed:
        return f"Tool unavailable: {name}. Choose one of the supplied tools.", False
    try:
        arguments = json.loads(call["function"]["arguments"])
    except json.JSONDecodeError:
        return "Invalid JSON arguments. Retry with a JSON object.", False
    if not isinstance(arguments, dict):
        return "Invalid arguments. Supply a JSON object.", False
    for parameter, schema in allowed[name].items():
        options = schema.get("enum")
        if options is not None and arguments.get(parameter) not in options:
            report["palette_rejections"] += 1
            return f"{parameter} is outside the allowed palette for {name}. Choose: {', '.join(options)}.", False
    if repair and name in STRUCTURE_TOOLS:
        if "repair_operation" in report:
            return "The single structural edit has already been used.", False
        report["repair_operation"] = {"op": name, "params": arguments}
    result = await session.call_tool(name, arguments=arguments)
    return tool_text(result), name in STRUCTURE_TOOLS and not result.isError


async def design(session, client, tools, initial_state, report, preview, palette, brief="", *,
                 model=MODEL, repair=False, requester=None):
    allowed = {
        tool["function"]["name"]: tool["function"]["parameters"].get("properties", {})
        for tool in tools
    }
    authoring = load_block_authoring()
    palette_text = "\n".join(f"{block_id} {name} · {authoring[int(block_id)]['summary']}"
                             for block_id, name in palette.items())
    prompt = REPAIR_PROMPT if repair else PROMPT
    messages = [
        {"role": "system", "content": prompt + "\n\n允许的方块 ID 和名称\n" + palette_text},
        {"role": "user", "content": initial_state + "\n" + brief},
    ]
    request_limit = REPAIR_REQUESTS if repair else MAX_REQUESTS
    requester = requester or request_completion
    retry_truncated = False
    for turn in range(report.get("api_requests", 0) + 1, request_limit + 1):
        report["api_requests"] = turn
        print(f"Waiting for {model} · request {turn}/{request_limit}", flush=True)
        started = perf_counter()
        budget = 8192 if uses_stream(model) else 2048
        if retry_truncated:
            budget *= 2
        completion = await requester(
            client, model=model, messages=messages, tools=tools, max_tokens=budget,
        )
        seconds = perf_counter() - started
        report.setdefault("model_request_seconds", []).append(round(seconds, 3))
        report["response_model"] = completion.model
        calls = completion.message.get("tool_calls") or []
        report["last_response"] = {"request": turn, "finish_reason": completion.finish_reason,
                                   "max_tokens": budget, "content_chars": len(completion.content),
                                   "tool_calls": len(calls)}
        print(f"  Model returned in {seconds:.1f}s · {len(calls)} tool calls", flush=True)
        if completion.finish_reason == "length" and model in QWEN_MODELS and not retry_truncated and turn < request_limit:
            report.setdefault("truncated_requests", []).append(turn)
            print("  Output truncated; retrying this turn once with a larger output budget.", flush=True)
            retry_truncated = True
            continue
        retry_truncated = False
        if completion.finish_reason not in ("stop", "tool_calls"):
            raise ValueError(f"Build response ended before a complete turn ({completion.finish_reason}).")
        if not calls:
            report["summary"] = completion.content
            return completion.finish_reason
        if any(not call["id"] or not call["function"]["name"] for call in calls):
            raise ValueError("The model returned an incomplete tool call.")
        messages.append(completion.message)
        update_preview = False
        for call in calls:
            if report["tool_calls"] >= MAX_TOOL_CALLS:
                if preview is not None and update_preview:
                    await preview.publish(session, report)
                return "tool_budget_reached"
            report["tool_calls"] += 1
            print(f"  BuildArena tool {report['tool_calls']}: {call['function']['name']}", flush=True)
            output, structural = await dispatch(session, call, allowed, report, repair=repair)
            update_preview |= structural
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
            if repair and "repair_operation" in report:
                report["summary"] = completion.content or f"结构修正工具 {report['repair_operation']['op']}。"
                break
        if preview is not None and update_preview:
            await preview.publish(session, report)
        if repair and "repair_operation" in report:
            return "repair_edit_sent"
    return "request_budget_reached"


async def run_design(
    client, run_dir: Path, report: dict, *, live_preview: bool = False, brief: str = "",
    source_history: Path | None = None, model: str = MODEL, continuing_build: bool = False,
    preview_level: Path | None = None, requester=None,
) -> None:
    canonical_blocks = load_canonical_blocks()
    palette = {block_id: canonical_blocks[block_id].name for block_id in ALLOWED_BLOCK_IDS}
    report["build_mode"] = "interactive_mcp"
    report["palette_rejections"] = 0
    preview = LivePreview(run_dir, preview_level) if live_preview else None
    if preview is not None:
        report["preview_frames"] = 0
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "buildarena.mcp_server", "--save-dir", str(run_dir)],
        env={"PYTHONUTF8": "1"},
        cwd=PROJECT_ROOT,
    )
    with (run_dir / "mcp.log").open("w", encoding="utf-8") as mcp_log:
        async with stdio_client(server, errlog=mcp_log) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=45)) as session:
                await session.initialize()
                tools = design_tool_definitions((await session.list_tools()).tools, palette)
                if not {"attach_block_to", "get_block_details"}.issubset(
                    tool["function"]["name"] for tool in tools
                ):
                    raise RuntimeError("Required BuildArena creation tools are missing.")
                await checked_call(session, "create_machine_lifespan", {"machine_name": "catapult"})
                if source_history is None:
                    initial_state = "从当前状态开始建造。\n" + await checked_call(session, "start")
                else:
                    initial_state = await checked_call(
                        session, "load_machine_from_history", {"history_json": str(source_history.resolve())},
                    )
                try:
                    if preview is not None:
                        await preview.publish(session, report)
                    report["stop_reason"] = await design(
                        session, client, tools, initial_state, report, preview, palette, brief,
                        model=model, repair=source_history is not None and not continuing_build, requester=requester,
                    )
                except APIStatusError as exc:
                    report["error"] = f"DashScope returned HTTP {exc.status_code} ({type(exc).__name__})."
                except APIConnectionError as exc:
                    report["error"] = f"Could not reach DashScope ({type(exc).__name__})."
                except UnicodeEncodeError:
                    # A console failure is an interrupted session, not a failed build.
                    raise
                except ValueError as exc:
                    report["error"] = str(exc)
                finally:
                    await checked_call(session, "close_machine_lifespan")


def inspect_artifacts(run_dir: Path, report: dict) -> None:
    bsg = exported_bsg(run_dir)
    history = bsg.with_suffix(".json")
    full_history = bsg.with_name(f"{bsg.stem}_full.json")
    if not history.is_file() or not full_history.is_file():
        raise RuntimeError("BuildArena did not export both build histories.")

    block_ids = [block.get("id", "<missing>") for block in ET.parse(bsg).findall("./Blocks/Block")]
    report.update({
        "bsg": str(bsg.relative_to(run_dir)),
        "history": str(history.relative_to(run_dir)),
        "full_history": str(full_history.relative_to(run_dir)),
        "block_count": len(block_ids),
        "boulder_count": block_ids.count("36"),
    })
    disallowed_ids = sorted(set(block_ids).difference(ALLOWED_BLOCK_IDS))
    if disallowed_ids:
        report["status"] = "failed"
        report["disallowed_block_ids"] = disallowed_ids
        report["error"] = f"Export contains block IDs outside the allowed palette: {', '.join(disallowed_ids)}."
        return
    report["status"] = "completed" if (
        report.get("stop_reason") in {"stop", "repair_edit_sent"} and report["boulder_count"] and report["block_count"] > 2
    ) else "incomplete"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--run-dir", type=Path, help="New directory for this design run.")
    parser.add_argument("--live-preview", action="store_true", help="Show each accepted build change in Besiege.")
    args = parser.parse_args()
    default_dir = PROJECT_ROOT / "datacache" / "agent_designs" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    run_dir = (args.run_dir or default_dir).resolve()
    report = {"model": args.model, "status": "failed", "api_requests": 0, "tool_calls": 0}
    try:
        get_besiege_data_path()
        get_collider_dump_path()
        api_key = read_api_key()
        run_dir.mkdir(parents=True)
    except (EOFError, KeyboardInterrupt):
        return 1
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        async def run():
            timeout = 120 if uses_stream(args.model) else 60
            async with AsyncOpenAI(api_key=api_key, base_url=BASE_URL, timeout=timeout, max_retries=0) as client:
                await run_design(client, run_dir, report, model=args.model, live_preview=args.live_preview)

        asyncio.run(run())
        inspect_artifacts(run_dir, report)
        if "error" in report:
            report["status"] = "failed"
    except KeyboardInterrupt:
        report["error"] = "Design cancelled."
    except (OSError, ValueError, RuntimeError, ET.ParseError) as exc:
        report["error"] = str(exc)
    finally:
        (run_dir / "design-run.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if "error" in report:
        print(report["error"], file=sys.stderr)
    print(f"Design {report['status']}. Outputs: {run_dir}")
    if report.get("summary"):
        print(report["summary"])
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
