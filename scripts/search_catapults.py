"""Run a fixed-budget Best-Shot search on the native Besiege Superflat level."""

from __future__ import annotations

import argparse
import asyncio
from copy import copy
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median
import sys
import xml.etree.ElementTree as ET

from openai import APIError, APIStatusError, AsyncOpenAI

from buildarena.paths import PROJECT_ROOT, get_besiege_data_path, get_block_channel_catalog_path
from buildarena.search import RunFailed
from control.tasks.boulder_throw import score_controlled_run
from scripts import design_once
from scripts.catapult_program import run_program
from scripts.analyze_trial_recording import analyze_recording
from scripts.block_motion_feedback import add_block_motion
from scripts.export_search_handoff import export_handoff
from scripts.motion_direction import compare_motion, forecast_batch
from scripts.review_round_recordings import FRAME_CHECKS, review_round_recordings
from scripts.catapult_trial import (
    ELEVATED_FRAME_HEIGHT, MAX_EVENTS, MIN_EVENT_TIME, boulder_collider, inspect_trial_machine, score_trial, write_controller,
)
from scripts.catapult_frames import ELEVATED_JOINT_HEIGHT, FRAME_BRIEFS, FRAME_CYCLE
from scripts.check_dashscope import (
    BASE_URL, KIMI_MODEL, KIMI_REASONING_EFFORT, MODEL, read_api_key, request_text, thinking_override, uses_stream,
)
from scripts.run_machine_batch import DEFAULT_SANDBOX_LEVEL, NATIVE_SCENE, run_machine_batch
from controller_sdk.protocol import FLAT_LEVEL_RECEIPT_FILE, TELEMETRY_SAMPLE_RATE_HZ, atomic_write_json


CONTROL_PLAN_ATTEMPTS = 2
BUILD_MODES = ("program", "interactive_mcp")
DEFAULT_MCP_BUILD_WORKERS = 5
SUPERFLAT = PROJECT_ROOT / "control/flat_level/BuildArenaSuperflat.blv"
SUPERFLAT_SCORER = "control.tasks.boulder_throw.score_controlled_run"
TARGET_DISTANCE = 20.0
EVALUATED = {"scored", "unscored"}
CONSTRUCTION_CHECKS = (
    "核对 Wheel 输出面与直接安装的方块是否仍贴合。shift_block 后即使建造历史仍列为相连，也要核对实际几何位置。"
    "按本名额的设计意图选择游戏部件：需要按键控制启停或换向时可选 Wheel（ID 2），"
    "需要仿真开始后自动旋转时可选 Spinning Block（ID 22），需要弹性连接时可用 connect_blocks 选择 Spring（ID 9，单数）。"
    "可单独使用或组合使用。在建造总结中说明所选部件的实际作用，并给出一项可由仿真核对的预期现象。"
    "本次 Besiege 仿真的设计目标是让 Boulder 稳定投远。成绩取巨石球心从首帧到首次触地时在世界 X/Z 平面上的净位移长度。"
    "争取初测至少达到 20 个游戏单位，并在两次单机复测中各自达到 20 个游戏单位或以上。"
    "有实测轨迹时，用世界高度 Y 的变化、最高点及首次触地时刻解释水平距离表现；高度仅作诊断。"
    "尚未确认触地时，将轨迹末点称为最后观测点。"
    "试测时优先观察动力轮与原先直接相邻的方块是否提前分离。区分轮体自转、整机倾倒和两块相对远离；"
    "对照分离迹象与巨石离开容器的先后，缺少离开时刻或断裂事件时注明未知。"
    "检查底盘能否稳定支撑机器。沿动力部件到 Bomb Holder 检查建造连接。"
    "有实测相对转角时，区分容器竖直平面转动不足、首条指令前提前转动，以及容器转动后 Boulder 仍未上升。"
    "针对观测结果提出一项可在下一次游戏仿真中观察到的结构变化。"
    "结合关节位置、游戏装配角和容器的可见活动空间考虑预摆。比较固定框架相对起始块的位移与整机倾斜；"
    "这些位置数据没有测量接触力。查询可用面和已设置的速度倍率，记录需由仿真验证的假设。"
    "当你设计完后，请你思考巨石的大概抛出路线并判断能否可行，同时思考支架能不能承受巨石投掷带来的反冲作，也就是说投石方向的后方结构需要重点支撑与加固。"
    "在建造总结里写明预计的巨石水平运动方向，以相反方向为后方。重点比较后方与前方的支撑情况，"
    "说明游戏里最值得观察的稳定性现象，例如底座滑移、整机倾斜或框架局部位移。方向无法判断时写明未知。"
)


def preferred_revision(candidate: dict) -> dict:
    return candidate["repair"] if candidate.get("preferred_revision") == "repair" else candidate


def meets_distance_target(trial: dict) -> bool:
    distance = trial.get("distance")
    return trial.get("status") == "scored" and trial.get("valid") and distance is not None and distance >= TARGET_DISTANCE


def trial_rank(score: dict) -> tuple:
    if score["valid"]:
        return False, -score["distance"], 0.0
    rotation = score.get("observations", {}).get("support_rotation", {})
    return True, -score.get("rise", 0.0), -(rotation.get("vertical_plane_before_large_drift_deg") or 0.0)


def rank(candidate: dict) -> tuple:
    revision = preferred_revision(candidate)
    return (*trial_rank(revision["initial"]), revision["generation"]["block_count"], candidate["id"])


def structure_key(record: dict) -> tuple:
    frame = (record.get("boulder_support") or {}).get("frame_shape", {})
    height = frame.get("height")
    joint = frame.get("joint_origin_above_base")
    return (record["topology"], round(height * 2) if height is not None else None,
            frame.get("low_components"), round(joint * 2) if joint is not None else None)


def frame_coverage(candidates: list[dict]) -> dict:
    coverage = {}
    for candidate in candidates:
        if candidate["mode"] not in ("new_topology", "independent"):
            continue
        target = candidate.get("frame_target", "open")
        row = coverage.setdefault(target, {"assigned": 0, "measured": 0, "matched": 0, "matched_and_valid": 0})
        row["assigned"] += 1
        revision = preferred_revision(candidate)
        shape = (revision.get("boulder_support") or {}).get("frame_shape")
        if target == "h_frame":
            row["assessment"] = "requires_visual_review"
            continue
        if shape is None:
            continue
        row["measured"] += 1
        high = shape["height"] >= ELEVATED_FRAME_HEIGHT
        if "joint_origin_above_base" in shape:
            high = high and (shape["joint_origin_above_base"] or 0) >= ELEVATED_JOINT_HEIGHT
        multi = shape["low_components"] >= 2
        if {"open": True, "elevated": high, "multi_base": multi, "elevated_multi_base": high and multi}[target]:
            row["matched"] += 1
            row["matched_and_valid"] += int(revision.get("initial", {}).get("valid", False))
    return coverage


def ranked_candidates(candidates: list[dict], *, distinct: bool, include_shape: bool = False) -> list[dict]:
    ranked = sorted((c for c in candidates if c.get("initial", {}).get("status") == "scored"), key=rank)
    if not distinct:
        return ranked
    representatives = {}
    for candidate in ranked:
        revision = preferred_revision(candidate)
        representatives.setdefault(structure_key(revision) if include_shape else revision["topology"], candidate)
    return list(representatives.values())


def round_slots(strategy: str, population: int, previous: list[dict]) -> list[tuple[str, list[dict]]]:
    if strategy == "independent" or not previous:
        return [("independent", [])] * population
    if strategy == "topk":
        examples = ranked_candidates(previous, distinct=False)[:3]
        return [("best_shot", examples)] * population if examples else [("independent", [])] * population
    ranked = ranked_candidates(previous, distinct=True, include_shape=True)
    parents = ranked[:population // 2]
    return [("new_topology", ranked[:3])] * (population - len(parents)) + [
        ("variant", [parent]) for parent in parents
    ]


def build_brief(mode: str, examples: list[dict], frame_target: str = "open") -> str:
    frame_brief = FRAME_BRIEFS[frame_target] if mode in ("independent", "new_topology") else ""
    if mode == "independent":
        return "从起始方块开始，用 BuildArena 工具逐步搭建。" + frame_brief + CONSTRUCTION_CHECKS
    instruction = {
        "best_shot": "根据以下游戏构型及其测量结果归纳建造思路，再独立建造一个候选。",
        "variant": "以下是程序指定的参考。根据测量选择一项可比较的游戏连接、装配角或速度倍率变化，再从起始方块重建。",
        "new_topology": "以下是已经探索过的示例。设计一个采用不同动作或支撑方式的新构型。",
        "repair": "当前是同一台机器的修正。在底盘稳定性和活动部件是否带动承托方块与 Boulder 中选一项有实测依据的问题。",
    }[mode]
    records = []
    for example in examples:
        example = preferred_revision(example)
        score = example["initial"]
        support = example.get("boulder_support") or {}
        observations = dict(score.get("observations", {}))
        ground = observations.get("first_near_ground")
        if ground is not None:
            timing = ground.get("before_planned_activation")
            phase = "早于首条计划激活" if timing else "处于首条计划激活时刻或之后"
            observations["first_near_ground"] = {
                "time": ground["time"], "horizontal_displacement": ground["horizontal_displacement"],
                "phase": phase if timing is not None else None,
            }
        records.append({
            "id": example["id"],
            "observed_outcome": {"reason": score["reason"], "valid": score["valid"], "distance": score.get("distance"),
                                 "landing_time": score.get("landing_time"), "rise": score.get("rise"),
                                 **observations},
            "trial_reflection": score.get("reflection"),
            "mapper_speeds": support.get("mapper_speeds", {}),
            "mount_twists_deg": support.get("mount_twists_deg", {}),
            "attachment_chain_to_base": support.get("attachment_chain", []),
            "frame_shape": support.get("frame_shape"),
        })
        if not frame_brief:
            history = json.loads(Path(example["history"]).read_text(encoding="utf-8"))
            records[-1]["actions"] = [
                {"op": item["op"], "params": {key: value for key, value in item["params"].items() if key != "note"}}
                for item in history
            ]
    return instruction + frame_brief + CONSTRUCTION_CHECKS + "\n游戏示例\n" + json.dumps(records, ensure_ascii=False)


async def reflect_trials(client, trials, model, *, stage):
    """One provider call per batch, one evidence-linked observation per scored trial."""
    if client is None:
        return
    pending = {}
    evidence = {}
    for revision, score in trials:
        if score.get("status") != "scored" or "reflection" in score:
            continue
        path = Path(score["run_dir"]) / "reflection.json"
        if path.is_file():
            score["reflection"] = json.loads(path.read_text(encoding="utf-8"))
            continue
        key = revision["id"]
        support = revision.get("boulder_support") or {}
        data = {k: score.get(k) for k in ("valid", "reason", "distance", "rise", "landing_time", "observations")}
        motion = score.get("motion_check") or {}
        data["trajectory"] = {k: motion[k] for k in ("predicted", "actual", "comparison", "vertical_observation",
                                                       "spatial_samples") if k in motion}
        if revision.get("controller"):
            try:
                data["control_plan"] = json.loads(Path(revision["controller"]).with_name("controls.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data["control_plan"] = None
        data.update(frame_shape=support.get("frame_shape"), mapper_speeds=support.get("mapper_speeds"),
                    mount_twists_deg=support.get("mount_twists_deg"), frame_target=revision.get("frame_target"))
        if stage != "initial" and revision.get("initial") is not score:
            previous = revision.get("initial") or {}
            data["prior_trial"] = {k: previous.get(k) for k in ("valid", "reason", "distance", "rise", "reflection")}
        pending[key] = score, path
        evidence[key] = data
    if not pending:
        return
    try:
        reply = await request_text(client, model=model, messages=[
            {"role": "system", "content": (
                "你是 Besiege 游戏测评员。对每个候选返回一条中文实验记录。仅凭所给游戏数据，"
                "区分观测与假设；可计算两次测量之差。区分容器原点高度和无碰撞活动空间，"
                "固定框架相对位移与整机倾斜、游戏速度倍率与实测角速度。缺测须注明。"
                "先读 observations.block_motion.blocks，按方块名称和 GUID 区分实例。在 finding 中依次简述三项核对："
                "① Starting Block：结合 starting_block_motion 的最大水平位移和最大倾角判断中途滑移或倾倒，避免只看末帧。"
                "② Boulder：用 trajectory 中的球心代表点 [仿真秒,X,Y,Z] 和高度记录核对事前水平方向预测、是否上升及首次触地；"
                "未确认触地时称为最后观测点。③ Wheel 或 Spinning Block：结合 control_plan 对照驱动轮实例的实测角速度及时间。"
                "有多个轮时写明所引用的 GUID；无法确定哪个轮带动臂时说明未知。仅有峰值时只报告峰值和峰值时刻。"
                "游戏倍率不能直接换算实测角速度；世界角速度可能包含整机转动，控制事件为空也可能发生运动。"
                "哪项缺测就写哪项无法判断。指出与事前设想偏差最大且有证据的一项，引用数值或时刻，并用 next_check 给出下轮核对问题。"
                "为成功和失败的试次各自选择下一次游戏内单变量对照与预期观测，保留既定名额。"
                "只返回 JSON 对象，以输入候选 ID 为键。每个值应有 metric、finding、hypothesis、next_check 四个短字符串；"
                "metric 须为 evidence 对应候选中实际存在的数值字段路径，如 observations.holder_origin_height.initial_y。"
            )},
            {"role": "user", "content": json.dumps({"stage": stage, "evidence": evidence}, ensure_ascii=False)},
        ], max_tokens=4096)
        body = reply.content.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
        reviews = json.loads(body)
        if reply.finish_reason != "stop" or not isinstance(reviews, dict):
            raise ValueError("Incomplete review JSON")
    except (APIError, ValueError, RuntimeError) as exc:
        reviews = {}
        print(f"Trial reflections unavailable ({type(exc).__name__}); scores retained.", flush=True)
    for key, (score, path) in pending.items():
        item = reviews.get(key)
        fields = ("metric", "finding", "hypothesis", "next_check")
        if isinstance(item, dict) and all(isinstance(item.get(f), str) and item[f].strip() for f in fields):
            value = evidence[key]
            for part in item["metric"].split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if type(value) in (float, int) and math.isfinite(value):
                result = {f: item[f] for f in fields}
                result.update(metric_value=value, model=model, stage=stage)
                atomic_write_json(path, result)
                score["reflection"] = result
                score.pop("reflection_status", None)
                continue
        score["reflection_status"] = "unavailable"


async def plan_controls(
    client, channels: list, history: Path, summary: str, duration: float, *, model: str = MODEL,
    feedback: str | None = None, speed_targets=None,
) -> dict:
    if not channels and not speed_targets:
        return {"events": []}
    options = [
        {"block": item.local_index, "type": item.block_name, "channel": item.channel, "mode": item.mode}
        for item in channels
    ]
    actions = json.loads(history.read_text(encoding="utf-8"))
    brief = {
        "controls": options,
        "speed_targets": speed_targets or {},
        "build": [{"op": item["op"], "params": item["params"]} for item in actions],
        "summary": summary,
    }
    if feedback is not None:
        brief["previous_validation_error"] = feedback
    reply = await request_text(
        client, model=model,
        messages=[
            {"role": "system", "content": (
                "为这台 Besiege 游戏机器输出 JSON 控制计划，events 数组记录按键。"
                "按设计为 speed_targets 中每个建造 ID 选择一个本场固定速度倍率，放入 speeds 对象（ID字符串到 0 至 2 数值）。"
                "有按键时在首次按键时设置，无按键时在运行开始并取得通道表后设置。"
                f"每项只含 time, block, channel, value，最多 {MAX_EVENTS} 项。"
                f"time 是仿真秒，范围 [{MIN_EVENT_TIME}, {duration - 0.1})。"
                "block 和 channel 必须取自 controls 的同一项，value 是数字 0 或 1。"
                "有按键通道时至少要有一条 value=1 的激活事件，无按键通道时 events 填空数组。"
                "按下后该通道保持当前值，直至后续事件改为 0 或仿真结束。自行选择通道和时序。只输出 JSON。"
            )},
            {"role": "user", "content": json.dumps(brief, ensure_ascii=False)},
        ],
        max_tokens=4096 if uses_stream(model) else 1024,
    )
    content = reply.content.strip()
    if reply.finish_reason != "stop" or not content:
        raise ValueError(f"The model returned no complete control plan (finish reason: {reply.finish_reason}).")
    if content.startswith(("```json\n", "```\n")) and content.endswith("```"):
        content = content.split("\n", 1)[1][:-3]
    plan = json.loads(content)
    if not isinstance(plan, dict):
        raise ValueError("The control plan must be a JSON object.")
    return plan


async def prepare_controls(
    client, controller: Path, channels: list, history: Path, duration: float, report: dict, speed_targets=None
) -> dict:
    feedback = None
    for attempt in range(1, CONTROL_PLAN_ATTEMPTS + 1):
        report["control_requests"] = attempt if channels or speed_targets else 0
        try:
            plan = await plan_controls(
                client, channels, history, report.get("summary", ""), duration,
                model=report.get("model", MODEL), feedback=feedback, speed_targets=speed_targets,
            )
            write_controller(controller, plan, channels, duration, speed_targets)
        except ValueError as exc:
            feedback = str(exc)
            report.setdefault("control_validation_errors", []).append(feedback)
            if attempt == CONTROL_PLAN_ATTEMPTS:
                raise ValueError(f"Control plan rejected after {attempt} requests: {feedback}") from exc
        else:
            return plan


def reuse_control_plan(source: dict, control_blocks: dict[str, str]) -> dict:
    previous = json.loads(Path(source["controller"]).with_name("controls.json").read_text(encoding="utf-8"))
    new_indices = {build_id: int(index) for index, build_id in control_blocks.items()}
    return {**previous, "events": [
        {**event, "block": new_indices[source["control_blocks"][str(event["block"])]]}
        for event in previous["events"]
    ]}


def check_repair_history(original: Path, revised: Path) -> None:
    def operations(path: Path) -> list[tuple]:
        return [(item["op"], item["params"]) for item in json.loads(path.read_text(encoding="utf-8"))]

    before = operations(original)
    after = operations(revised)
    if len(after) != len(before) + 1 or after[:-1] != before or after[-1][0] not in design_once.STRUCTURE_TOOLS:
        raise ValueError("Repair must append one successful structural operation to the original build history.")


async def generate_candidate(
    client, directory: Path, mode: str, examples: list[dict], known: set[tuple], options, *, source: dict | None = None,
    frame_target: str = "open",
) -> dict:
    model = getattr(options, "model", MODEL)
    report = {"model": model, "build_mode": options.build_mode, "status": "failed", "api_requests": 0, "tool_calls": 0}
    candidate_id = source["id"] if source else directory.name
    record = {"id": candidate_id, "mode": mode, "references": [ex["id"] for ex in examples], "generation": report}
    record["frame_target"] = source.get("frame_target", "open") if source else frame_target
    record_path = directory / "candidate.json"
    record["record_path"] = str(record_path)
    source_history = Path(source["history"]) if source else None
    continuing_build = False
    previous = {}
    if getattr(options, "resume", None) and directory.exists():
        if record_path.is_file():
            previous = json.loads(record_path.read_text(encoding="utf-8"))
            provider_failure = previous.get("error", "").startswith(("DashScope returned HTTP", "Could not reach DashScope"))
            if previous.get("status") in ("prepared", "rejected") and not provider_failure:
                return previous
        old_dir = Path(previous.get("generation_dir", directory))
        directory = directory / ("retry_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        directory.mkdir(parents=True)
        if previous:
            atomic_write_json(directory / "previous_candidate.json", previous)
        exports = list(old_dir.glob("*/*.bsg"))
        if (options.build_mode == "interactive_mcp" and not source and not previous.get("history")
                and len(exports) == 1 and exports[0].with_suffix(".json").is_file()):
            source_history = exports[0].with_suffix(".json")
            continuing_build = True
            record["resumed_history"] = str(source_history)
            for key in ("api_requests", "tool_calls", "model_request_seconds"):
                if key in previous.get("generation", {}):
                    report[key] = previous["generation"][key]
            print(f"[{candidate_id}] Restoring saved build: {source_history.name}", flush=True)
    else:
        directory.mkdir(parents=True)
    record["generation_dir"] = str(directory)
    try:
        if previous.get("history") and previous.get("bsg"):
            history, bsg = Path(previous["history"]), Path(previous["bsg"])
            report.update(previous["generation"])
            report.pop("error", None)
        else:
            brief = build_brief(mode, examples, frame_target)
            if mode == "new_topology" and getattr(options, "last_round_notes", None):
                brief += "\n上一轮各名额的游戏试测记录\n" + json.dumps(options.last_round_notes, ensure_ascii=False)
            if getattr(options, "visual_evidence", None):
                brief += ("\n上一轮评分与轨迹图的交叉核对。解释历史分数时标明证据不足或疑有矛盾的试次：\n"
                          + json.dumps(options.visual_evidence, ensure_ascii=False))
            if continuing_build:
                brief += "\n中断前的方块已恢复，请从当前游戏建造状态继续完成此候选。"
            build_args = dict(model=model, live_preview=options.live_preview, brief=brief, source_history=source_history,
                              preview_level=SUPERFLAT if getattr(options, "level_hash", None) else None)
            if options.build_mode == "program":
                await run_program(client, directory, report, **build_args)
            else:
                await design_once.run_design(client, directory, report, **build_args, continuing_build=continuing_build)
            if "error" in report:
                raise RuntimeError(report["error"])
            design_once.inspect_artifacts(directory, report)
            bsg = directory / report["bsg"]
            history = directory / report["history"]
        if report.get("disallowed_block_ids") or report["block_count"] < 3 or report["boulder_count"] != 1:
            raise ValueError("A candidate needs the approved palette, a framework, and one Boulder.")
        if source is not None:
            check_repair_history(source_history, history)
        topology, channels, support, control_blocks = inspect_trial_machine(bsg, options.catalog, require_payload=True)
        record.update(bsg=str(bsg), history=str(history), topology=topology, boulder_support=support,
                      control_blocks=control_blocks)
        if support is None or not support["connected_to_start"]:
            raise ValueError("The Bomb Holder must have an authored connection to the Starting Block.")
        if mode == "new_topology" and structure_key(record) in known:
            raise ValueError("The proposed topology and frame shape have already been built.")
        if mode == "variant" and structure_key(record) == structure_key(preferred_revision(examples[0])):
            prior = preferred_revision(examples[0]).get("boulder_support") or {}
            if all(support.get(k, {}) == prior.get(k, {}) for k in ("mapper_speeds", "mount_twists_deg")):
                raise ValueError("The variant kept its reference's topology, frame shape and settings.")
        controller = directory / "controller.py"
        plan = None
        if source is not None:
            try:
                mapped = reuse_control_plan(source, control_blocks)
                write_controller(controller, mapped, channels, options.duration, support.get("speed_targets"))
            except (KeyError, ValueError) as exc:
                record["control_reuse_error"] = str(exc)
            else:
                plan = mapped
                report["control_requests"] = 0
        record["control_strategy"] = "reused" if plan is not None else "generated"
        if plan is None:
            plan = await prepare_controls(client, controller, channels, history, options.duration, report, support.get("speed_targets"))
        atomic_write_json(directory / "controls.json", plan)
        first_activation = min((event["time"] for event in plan["events"] if event["value"] == 1), default=None)
        record.update(controller=str(controller), status="prepared", forecast_pending=bool(getattr(options, "level_hash", None)),
                      first_planned_activation=first_activation,
                      first_control_input=min((event["time"] for event in plan["events"]), default=0.0 if plan.get("speeds") else None))
    except (OSError, ValueError, RuntimeError, ET.ParseError) as exc:
        record.update(status="rejected", error=str(exc))
        if str(exc).startswith(("DashScope returned HTTP", "Could not reach DashScope")):
            raise
    except APIError as exc:
        record.update(status="provider_error", error=type(exc).__name__)
        message = f"HTTP {exc.status_code}" if isinstance(exc, APIStatusError) else type(exc).__name__
        raise RuntimeError(f"DashScope request failed ({message}).") from None
    finally:
        atomic_write_json(record_path, record)
    return record


def score_superflat(candidate, output, level_hash):
    receipt = json.loads((output / FLAT_LEVEL_RECEIPT_FILE).read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or receipt.get("mode") != "native" or receipt.get("source_sha256") != level_hash:
        raise ValueError("The game receipt does not match the requested native Superflat level.")
    result = score_controlled_run(Path(candidate["bsg"]), output / "telemetry.csv", candidate["first_control_input"])
    metrics = result.metrics
    landing = metrics["landing"]
    return {"status": "scored", "score": result.score, "distance": result.score, "reason": metrics["outcome"],
            "valid": metrics["outcome"] == "landed", "landing_time": landing[0] if landing else None,
            "rise": metrics["apex"][2] - metrics["origin"][2], "metrics": metrics}


def evaluate(candidates: list[dict], directory: Path, options) -> list[dict]:
    if not candidates:
        return []
    if getattr(options, "resume", None) and directory.exists():
        directory = directory.with_name(f"{directory.name}_retry_{datetime.now():%Y%m%d_%H%M%S_%f}")
    inputs = [(Path(candidate["bsg"]), Path(candidate["controller"])) for candidate in candidates]
    recorder_hz = options.recorder_hz
    trial = run_machine_batch(
        inputs, directory, sandbox=DEFAULT_SANDBOX_LEVEL, spacing=options.spacing, holds=0,
        controller_prestart=True, reload_sandbox=True, recorder_hz=recorder_hz,
        native_level=SUPERFLAT if options.level_hash else None, post_completion_hold=10 if options.level_hash else 0,
    )
    scores = []
    for candidate, result in zip(candidates, trial["machines"], strict=True):
        output = Path(result["run_dir"])
        score = None
        try:
            if result["exit_code"]:
                score = {"status": "simulation_error"}
            elif options.level_hash:
                score = score_superflat(candidate, output, options.level_hash)
            if not result["exit_code"]:
                diagnostics = score_trial(
                    Path(candidate["bsg"]), output / "telemetry.csv", options.duration,
                    first_activation=candidate.get("first_planned_activation"), support=candidate.get("boulder_support"),
                    require_holder_tilt=True,
                )
                if options.level_hash:
                    score["observations"] = diagnostics["observations"]
                else:
                    score = diagnostics
        except RunFailed as exc:
            status = "unscored" if (exc.metrics or {}).get("outcome") else "telemetry_error"
            score = {"status": status, "error": str(exc), "reason": str(exc), "metrics": exc.metrics}
        except (OSError, KeyError, ValueError, ET.ParseError) as exc:
            if score is not None:
                score["diagnostics_error"] = str(exc)
            else:
                score = {"status": "telemetry_error", "error": str(exc)}
        if not result["exit_code"]:
            add_block_motion(score, candidate, output)
        recording = {"report": str(output / "trajectory" / "analysis.json")}
        try:
            report = analyze_recording(output, machine_bsg=Path(candidate["bsg"]), requested_hz=recorder_hz,
                                       extra_frames=getattr(options, "extra_frames", ()), motion_metrics=score.get("metrics"))
            recording["status"] = report["status"]
            if "error" in report:
                recording["error"] = report["error"]
        except (OSError, RuntimeError) as exc:
            recording.update(status="incomplete", error=str(exc))
        if not result["exit_code"] and (candidate.get("motion_forecast") or (score.get("metrics") or {}).get("path_samples")):
            try:
                score["motion_check"] = compare_motion(candidate.get("motion_forecast") or {}, score, output)
            except (OSError, TypeError, KeyError, IndexError, ValueError) as exc:
                score["motion_check"] = {"comparison": "unavailable", "error": str(exc)}
        scores.append({**score, "run_dir": str(output), "recording": recording})
    return scores


async def repair_failed_round(client, current: list[dict], batch_dir: Path, known: set[tuple], options) -> None:
    ready = []
    for candidate in current:
        score = candidate.get("initial", {})
        if score.get("status") != "scored" or score["valid"]:
            continue
        saved = candidate.get("repair", {})
        if saved.get("status") == "rejected" or "initial" in saved:
            if "topology" in saved:
                known.add(structure_key(saved))
            continue
        print(f"[{candidate['id']}] Repairing the scored candidate", flush=True)
        repair_dir = Path(candidate["record_path"]).parent / "repair"
        repair = await generate_candidate(client, repair_dir, "repair", [candidate], known, options, source=candidate)
        candidate["repair"] = repair
        candidate["preferred_revision"] = "original"
        atomic_write_json(Path(candidate["record_path"]), candidate)
        if repair["status"] == "prepared":
            known.add(structure_key(repair))
            if "initial" in repair:
                if repair["initial"]["status"] == "scored" and trial_rank(repair["initial"]) < trial_rank(score):
                    candidate["preferred_revision"] = "repair"
                atomic_write_json(Path(candidate["record_path"]), candidate)
            else:
                ready.append(candidate)

    repairs = [candidate["repair"] for candidate in ready]
    await forecast_batch(client, getattr(options, "model", MODEL), repairs, getattr(options, "prior_motion_checks", {}))
    outcomes = evaluate(repairs, batch_dir, options)
    await reflect_trials(client, [({**row["repair"], "initial": row["initial"]}, score)
                                  for row, score in zip(ready, outcomes, strict=True)],
                         getattr(options, "model", MODEL), stage="repair")
    for candidate, outcome in zip(ready, outcomes, strict=True):
        repair = candidate["repair"]
        repair["initial"] = outcome
        if outcome["status"] == "scored" and trial_rank(outcome) < trial_rank(candidate["initial"]):
            candidate["preferred_revision"] = "repair"
        atomic_write_json(Path(repair["record_path"]), repair)
        atomic_write_json(Path(candidate["record_path"]), candidate)


async def build_round(client, root, jobs, known, options, workers):
    records = []
    for start in range(0, len(jobs), workers):
        wave = jobs[start:start + workers]
        calls = []
        for index, (candidate_id, mode, examples, target) in enumerate(wave):
            local = copy(options)
            local.live_preview = getattr(options, "live_preview", False) and index == 0
            print(f"[{candidate_id}] Building {mode} ({target})", flush=True)
            calls.append(generate_candidate(client, root / candidate_id, mode, examples, known, local,
                                            frame_target=target))
        # Each interactive builder owns its MCP subprocess and output directory.
        # Let peers finish checkpointing if one request fails.
        results = await asyncio.gather(*calls, return_exceptions=True)
        for record in results:
            if isinstance(record, BaseException):
                raise record
            if "topology" in record:
                key = structure_key(record)
                if record["mode"] == "new_topology" and record["status"] == "prepared" and key in known:
                    record.update(status="rejected", error="Duplicate topology and frame shape in this search.")
                    atomic_write_json(Path(record["record_path"]), record)
                known.add(key)
            records.append(record)
            if record["status"] != "prepared":
                print(f"[{record['id']}] {record['status']}: {record.get('error', '')}", flush=True)
    return records


async def run_search(client, root: Path, options) -> dict:
    candidates = []
    known = set()
    model = getattr(options, "model", MODEL)
    options.recorder_hz = getattr(options, "recorder_hz", 50)
    config = {"strategy": options.strategy, "rounds": options.rounds, "population": options.population,
              "spacing": options.spacing, "duration": options.duration, "model": model, "recorder_hz": options.recorder_hz,
              "stream": uses_stream(model),
              "sandbox": NATIVE_SCENE, "catalog": str(options.catalog),
              "allowed_block_ids": list(design_once.ALLOWED_BLOCK_IDS), "max_repairs_per_candidate": 1,
              "build_mode": getattr(options, "build_mode", None) or "interactive_mcp", "scorer": SUPERFLAT_SCORER}
    if model == KIMI_MODEL:
        config["reasoning_effort"] = KIMI_REASONING_EFFORT
    if options.strategy == "diverse":
        config["exploration_frame_cycle"] = list(FRAME_CYCLE)
        config["elevated_frame_height"] = ELEVATED_FRAME_HEIGHT
        config["elevated_joint_height"] = ELEVATED_JOINT_HEIGHT
    thinking = thinking_override(model)
    if thinking is not None:
        config["enable_thinking"] = thinking
    resuming = getattr(options, "resume", None)
    if resuming:
        config = json.loads((root / "search_config.json").read_text(encoding="utf-8"))
        saved_mode = config.get("build_mode", "interactive_mcp")
        if saved_mode not in BUILD_MODES:
            raise ValueError(f"Unsupported build mode in the saved experiment: {saved_mode}")
        if getattr(options, "build_mode", None) not in (None, saved_mode):
            raise ValueError(f"This experiment uses {saved_mode}. Start a new search to change --build-mode.")
        options.recorder_hz = config.get("recorder_hz", int(TELEMETRY_SAMPLE_RATE_HZ))
    else:
        config.update(native_level=SUPERFLAT.relative_to(PROJECT_ROOT).as_posix(),
                      native_level_sha256=sha256(SUPERFLAT.read_bytes()).hexdigest(), post_completion_hold=10)
        atomic_write_json(root / "search_config.json", config)
    options.level_hash = search_level_hash(config)
    options.build_mode = config.get("build_mode", "interactive_mcp")
    default_workers = DEFAULT_MCP_BUILD_WORKERS if options.build_mode == "interactive_mcp" else 1
    workers = getattr(options, "build_workers", None) or config.get("build_workers", default_workers)
    if workers < 1 or (workers > 1 and options.build_mode != "interactive_mcp"):
        raise ValueError("Parallel builds require interactive_mcp and a positive worker count.")
    if config.get("build_workers") != workers:
        config["build_workers"] = workers
        atomic_write_json(root / "search_config.json", config)
    print(f"Build mode: {options.build_mode}", flush=True)
    print(f"Build workers: {workers}", flush=True)
    map_name = SUPERFLAT.stem if options.level_hash else DEFAULT_SANDBOX_LEVEL
    print(f"Evaluation: {map_name} | {config.get('scorer', 'scripts.catapult_trial.score_trial')} | "
          f"{options.recorder_hz} Hz | post-controller hold {config.get('post_completion_hold', 0)}s", flush=True)
    checkpoint = root / "candidates.json"
    saved_rows = json.loads(checkpoint.read_text(encoding="utf-8")) if resuming and checkpoint.is_file() else []
    exploration_index = 0
    review = {}
    for number in range(1, options.rounds + 1):
        options.extra_frames = FRAME_CHECKS.get(review.get("next_check"), ())
        options.visual_evidence = {key: {"sequence": item["sequence"], "evidence_quality": item["evidence_quality"]}
                                   for key, item in review.get("reviews", {}).items()}
        options.prior_motion_checks = {}
        for row in candidates[-options.population:]:
            score = preferred_revision(row).get("initial", {})
            if check := score.get("motion_check"):
                prior = {k: check.get(k) for k in ("predicted", "actual", "comparison")}
                if motion := (score.get("observations") or {}).get("block_motion"):
                    prior["block_motion"] = motion
                if "vertical_observation" in check:
                    prior["vertical_observation"] = check["vertical_observation"]
                visual = review.get("reviews", {}).get(row["id"], {})
                if visual.get("finding"):
                    prior["visual_finding"] = visual["finding"]
                options.prior_motion_checks[row["id"]] = prior
        options.last_round_notes = []
        for row in candidates[-options.population:]:
            for revision in (row, row.get("repair", {})):
                previous = revision.get("initial", {})
                if reflection := previous.get("reflection"):
                    options.last_round_notes.append({"id": row["id"], "stage": reflection["stage"],
                                                     "valid": previous["valid"], "metric": reflection["metric"],
                                                     "value": reflection["metric_value"], "next_check": reflection["next_check"]})
        saved_round = [row for row in saved_rows if row["id"].startswith(f"r{number:02d}_")]
        if len(saved_round) == options.population and all(
            row["status"] != "prepared" or row.get("initial", {}).get("status") == "unscored" or (
                row.get("initial", {}).get("status") == "scored" and
                (row["initial"]["valid"] or row.get("repair", {}).get("status") == "rejected" or "initial" in row.get("repair", {}))
            ) for row in saved_round
        ):
            for row in saved_round:
                for revision in (row, row.get("repair") or {}):
                    recorded = revision.get("initial") or {}
                    if recorded.get("run_dir") and recorded.get("status") in ("scored", "unscored"):
                        add_block_motion(recorded, revision, Path(recorded["run_dir"]))
            candidates.extend(saved_round)
            exploration_index += sum(row["mode"] in ("new_topology", "independent") for row in saved_round)
            for row in saved_round:
                for revision in (row, row.get("repair", {})):
                    if "topology" in revision:
                        known.add(structure_key(revision))
            print(f"Round {number}: restored {len(saved_round)} candidates from checkpoint.", flush=True)
            review = await review_round_recordings(client, model, root, number, saved_round)
            continue
        jobs = []
        for slot, (mode, examples) in enumerate(round_slots(options.strategy, options.population, candidates), 1):
            candidate_id = f"r{number:02d}_{slot:02d}"
            frame_target = "open"
            cycle = config.get("exploration_frame_cycle", [])
            if cycle and mode in ("independent", "new_topology"):
                frame_target = cycle[exploration_index % len(cycle)]
                exploration_index += 1
            jobs.append((candidate_id, mode, examples, frame_target))
        current = await build_round(client, root, jobs, known, options, workers)

        ready = [candidate for candidate in current if candidate["status"] == "prepared"]
        pending = [candidate for candidate in ready if candidate.get("initial", {}).get("status") not in EVALUATED]
        await forecast_batch(client, model, pending, options.prior_motion_checks)
        for candidate, score in zip(pending, evaluate(pending, root / f"round_{number:02d}", options), strict=True):
            candidate["initial"] = score
            atomic_write_json(Path(candidate["record_path"]), candidate)
        await reflect_trials(client, [(row, row["initial"]) for row in ready], model, stage="initial")
        for row in ready:
            atomic_write_json(Path(row["record_path"]), row)
        scores = [candidate["initial"] for candidate in ready]
        candidates.extend(current)
        atomic_write_json(root / "candidates.json", candidates)
        scored = sum(score["status"] == "scored" for score in scores)
        valid = sum(score.get("valid", False) for score in scores)
        print(f"Round {number}: {len(ready)}/{len(current)} prepared, {scored} scored, {valid} valid.", flush=True)
        if scores and all(score["status"] not in EVALUATED for score in scores):
            await review_round_recordings(client, model, root, number, current)
            raise RuntimeError(f"Round {number} produced no scorable simulations. See {root / f'round_{number:02d}'}.")
        await repair_failed_round(client, current, root / f"round_{number:02d}_repair", known, options)
        atomic_write_json(root / "candidates.json", candidates)
        review = await review_round_recordings(client, model, root, number, current)

    return await finish_search(root, options, config, candidates, client=client)


async def finish_search(root, options, config, candidates, *, verification_root=None, recovery=False, client=None):
    archive = ranked_candidates(candidates, distinct=True)
    shape_search = "exploration_frame_cycle" in config
    shortlist = ranked_candidates(candidates, distinct=True, include_shape=True) if shape_search else archive
    finalists = []
    for candidate in [item for item in shortlist if preferred_revision(item)["initial"]["valid"]][:4]:
        revision = preferred_revision(candidate)
        saved = candidate.get("verification", []) if recovery or getattr(options, "resume", None) else []
        repeats = list(saved)
        for index in range(2):
            if index < len(saved) and saved[index]["status"] in EVALUATED:
                continue
            destination = (verification_root or root) / f"verify_{candidate['id']}_{index + 1}"
            result = evaluate([revision], destination, options)[0]
            await reflect_trials(client, [(revision, result)], config.get("model", MODEL), stage=f"verify_{index + 1}")
            repeats[index:index + 1] = [result]
            if recovery:
                candidate["verification"] = repeats
                atomic_write_json(root / "candidates.json", candidates)
        candidate["verification"] = repeats
        if all(trial["status"] == "scored" for trial in repeats) and any(trial["valid"] for trial in repeats):
            distances = [trial["distance"] for trial in repeats if trial["valid"]]
            candidate["valid_rate"] = len(distances) / len(repeats)
            candidate["median_distance"] = median(distances)
            finalists.append(candidate)
        atomic_write_json(Path(candidate["record_path"]), candidate)
    finalists.sort(key=lambda item: (-item["valid_rate"], -item["median_distance"], *rank(item)[3:]))
    atomic_write_json(root / "candidates.json", candidates)
    scored = len(ranked_candidates(candidates, distinct=False))
    selected = []
    for candidate in finalists[:3]:
        revision = preferred_revision(candidate)
        row = dict(candidate)
        if revision is not candidate:
            row["before_repair"] = {key: candidate[key] for key in ("bsg", "history", "controller", "initial")}
            for key in ("bsg", "history", "controller", "initial", "topology", "generation", "boulder_support",
                        "control_blocks", "first_planned_activation", "control_strategy"):
                row[key] = revision[key]
            if "first_control_input" in revision:
                row["first_control_input"] = revision["first_control_input"]
            if "motion_forecast" in revision:
                row["motion_forecast"] = revision["motion_forecast"]
        selected.append(row)
    summary = {
        **config, "status": "completed" if scored else "no_scorable_candidates",
        "attempted": len(candidates), "scored": scored, "distinct_topologies": len(archive),
        "valid_topologies": sum(preferred_revision(item)["initial"]["valid"] for item in archive), "selected": selected,
        "repair_attempts": sum("repair" in item for item in candidates),
        "repairs_preferred": sum(item.get("preferred_revision") == "repair" for item in candidates),
    }
    if config.get("scorer") == SUPERFLAT_SCORER:
        summary["distance_target"] = {
            "distance": TARGET_DISTANCE,
            "initial_candidate_ids": [item["id"] for item in candidates
                                      if meets_distance_target(preferred_revision(item).get("initial", {}))],
            "both_verifications_candidate_ids": [item["id"] for item in finalists
                                                 if len(item["verification"]) == 2
                                                 and all(meets_distance_target(trial) for trial in item["verification"])],
        }
    if shape_search:
        summary["distinct_structures"] = len(shortlist)
        summary["exploration_frame_coverage"] = frame_coverage(candidates)
    if recovery:
        summary["recovery"] = "Replayed saved designs; no new model-assisted repairs."
        summary["verification_errors"] = sum(t["status"] not in EVALUATED for c in shortlist for t in c.get("verification", []))
        if summary["verification_errors"]:
            summary["status"] = "incomplete_verification"
    atomic_write_json(root / ("replay_summary.json" if recovery else "search_summary.json"), summary)
    return summary


def search_level_hash(config):
    if "scorer" not in config:
        return None  # Historical runs used the sandbox and score_trial.
    if config["scorer"] != SUPERFLAT_SCORER or config.get("native_level_sha256") != sha256(SUPERFLAT.read_bytes()).hexdigest():
        raise ValueError("The saved scorer or Superflat level differs from the current checkout.")
    return config["native_level_sha256"]


def replay_final_round(root: Path) -> dict:
    config = json.loads((root / "search_config.json").read_text(encoding="utf-8"))
    options = argparse.Namespace(**config)
    options.recorder_hz = config.get("recorder_hz", int(TELEMETRY_SAMPLE_RATE_HZ))
    options.level_hash = search_level_hash(config)
    candidates_path = root / "candidates.json"
    candidates = json.loads(candidates_path.read_text(encoding="utf-8"))
    prefix = f"r{options.rounds:02d}_"
    final = [row for row in candidates if row["id"].startswith(prefix)]
    if len(final) != options.population:
        raise ValueError("The final round has not finished building its candidates.")
    if (root / "search_summary.json").exists():
        raise ValueError("This search already has a final summary.")
    replay_summary = root / "replay_summary.json"
    if replay_summary.exists():
        previous = json.loads(replay_summary.read_text(encoding="utf-8"))
        if previous.get("verification_errors") == 0:
            return previous
    pending = [row for row in final if row["status"] == "prepared" and row.get("initial", {}).get("status") not in EVALUATED]
    attempt = root / ("replay_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    for row in pending:
        for key in ("bsg", "controller"):
            if not Path(row[key]).is_file():
                raise ValueError(f"Missing saved {key} for {row['id']}.")
    for row, score in zip(pending, evaluate(pending, attempt / "batch", options), strict=True):
        if "initial" in row:
            row.setdefault("prior_trials", []).append(row["initial"])
        row["initial"] = score
        atomic_write_json(Path(row["record_path"]), row)
    atomic_write_json(candidates_path, candidates)
    if any(row["initial"]["status"] not in EVALUATED for row in pending):
        raise RuntimeError(f"Replay still has unscored machines. See {attempt}.")
    return asyncio.run(finish_search(root, options, config, candidates, verification_root=attempt, recovery=True))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", choices=("diverse", "independent", "topk"), default="diverse")
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--population", type=int, default=10)
    parser.add_argument("--build-mode", choices=BUILD_MODES,
                        help="Builder used by new searches (default: interactive_mcp). Resume uses the saved mode.")
    parser.add_argument("--build-workers", type=int, help=f"Concurrent MCP builders (default: {DEFAULT_MCP_BUILD_WORKERS}; program: 1).")
    parser.add_argument("--spacing", type=float, default=100.0)
    parser.add_argument("--recorder-hz", type=int, choices=(10, 25, 50, 100), default=50,
                        help="Offline full-machine CSV sampling rate for a new search (default: 50).")
    parser.add_argument("--duration", type=float, default=8.0, help="Trial window in simulation seconds.")
    parser.add_argument("--model", default=MODEL, help=f"DashScope model (default: {MODEL}).")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--run-dir", type=Path)
    destination.add_argument("--resume", type=Path, metavar="EXISTING_RUN",
                             help="Continue a network-interrupted search using its saved configuration and candidates.")
    destination.add_argument("--replay-final-round", type=Path, metavar="EXISTING_RUN",
                        help="Score missing final-round trials from saved machines, then verify finalists without model calls.")
    parser.add_argument("--live-preview", action="store_true", help="Show build changes in Besiege after each tool batch.")
    args = parser.parse_args()
    if args.replay_final_round:
        root = args.replay_final_round.resolve()
        try:
            summary = replay_final_round(root)
            if summary["selected"]:
                print(f"Handoff: {export_handoff(root / 'replay_summary.json')}")
        except (OSError, ValueError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Replay: {summary['scored']} scored, {len(summary['selected'])} verified finalists. See {root / 'replay_summary.json'}")
        return int(bool(summary["verification_errors"]))
    if args.build_workers is not None and args.build_workers < 1:
        parser.error("--build-workers must be positive.")
    if args.rounds < 1 or args.population < 1 or not math.isfinite(args.spacing) or args.spacing <= 0:
        parser.error("Rounds, population and spacing must be positive.")
    if not math.isfinite(args.duration) or args.duration <= MIN_EVENT_TIME + 0.2:
        parser.error(f"Duration must be greater than {MIN_EVENT_TIME + 0.2} simulation seconds.")

    default_dir = PROJECT_ROOT / "datacache" / "catapult_search" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    root = (args.resume or args.run_dir or default_dir).resolve()
    try:
        if args.resume:
            saved = json.loads((root / "search_config.json").read_text(encoding="utf-8"))
            if (root / "search_summary.json").exists():
                print(f"Already completed: {root / 'search_summary.json'}")
                return 0
            for name in ("rounds", "population", "strategy", "duration", "spacing", "model"):
                setattr(args, name, saved[name])
        get_besiege_data_path()
        boulder_collider()
        args.catalog = get_block_channel_catalog_path()
        key = read_api_key()
        if not args.resume:
            root.mkdir(parents=True)

        async def run():
            timeout = 120 if uses_stream(args.model) else 60
            async with AsyncOpenAI(api_key=key, base_url=BASE_URL, timeout=timeout, max_retries=0) as client:
                return await run_search(client, root, args)

        summary = asyncio.run(run())
        if summary["selected"]:
            print(f"Handoff: {export_handoff(root / 'search_summary.json')}")
    except (EOFError, KeyboardInterrupt):
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not summary["scored"]:
        print(f"Search produced no scorable candidates. Outputs: {root}", file=sys.stderr)
        return 1
    print(f"Search completed: {len(summary['selected'])} frameworks passed verification. Outputs: {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
