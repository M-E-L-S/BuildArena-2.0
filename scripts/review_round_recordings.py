"""Review simulation evidence once per round and choose the next recording checkpoints."""

import base64
from io import BytesIO
import json
from pathlib import Path

from openai import APIError
from PIL import Image, ImageDraw

from control.controller_sdk.protocol import atomic_write_json
from scripts.check_dashscope import QWEN_MODELS, request_text


FRAME_CHECKS = {"standard": (), "inspect_start": (0.1,), "inspect_end": (0.9,), "inspect_both": (0.1, 0.9)}


def frame_strip(directory, frames):
    sheet = Image.new("RGB", (320 * len(frames), 272), "white")
    draw = ImageDraw.Draw(sheet)
    for index, frame in enumerate(frames):
        with Image.open(directory / frame["file"]) as image:
            image.thumbnail((320, 248), Image.Resampling.LANCZOS)
            sheet.paste(image, (index * 320, 0))
        draw.text((index * 320 + 5, 249), f"#{frame['sequence']}   t={frame['time_s']:.3f}s", fill="black")
    stream = BytesIO()
    sheet.save(stream, format="JPEG", quality=85)
    data = base64.b64encode(stream.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + data}}


def validate_observation(key, item, frames, motion):
    if not isinstance(item, dict):
        return f"reviews[{key!r}] missing or not an object"
    seq = item.get("sequence")
    if frames:
        if isinstance(seq, str) and seq.strip().isascii() and seq.strip().isdecimal() and len(seq.strip()) <= 12:
            seq = int(seq.strip())
        if type(seq) is not int or seq not in frames:
            return f"sequence={item.get('sequence')!r}, expected one of {frames}"
        item["sequence"] = seq
    else:
        times = [p[0] for p in motion["spatial_samples"]]
        t = item.get("time_s")
        if "sequence" not in item or seq is not None or type(t) not in (int, float) or not any(abs(t-v) <= 0.0005 for v in times):
            return f"expected sequence=null and time_s from {times}"
    if item.get("evidence_quality") not in ("consistent", "insufficient", "conflict"):
        return f"invalid evidence_quality={item.get('evidence_quality')!r}"
    if not isinstance(item.get("finding"), str) or not item["finding"].strip():
        return "finding must be a nonempty string"


async def review_round_recordings(client, model, root: Path, number: int, candidates, *, output=None):
    if client is None:
        return {}
    path = output or root / f"round_{number:02d}_visual_review.json"
    inputs = {}
    for row in candidates:
        revision = row["repair"] if row.get("preferred_revision") == "repair" else row
        score = revision.get("initial", {})
        inputs[row["id"]] = {key: score.get(key) for key in ("status", "valid", "reason", "distance", "run_dir")}
        inputs[row["id"]]["report"] = (score.get("recording") or {}).get("report")
        inputs[row["id"]]["revision"] = row.get("preferred_revision", "original")
        observations = score.get("observations") or {}
        stability = {k: observations[k] for k in ("starting_block_motion", "fixed_frame_motion", "block_motion") if k in observations}
        if stability:
            inputs[row["id"]]["stability"] = stability
        if score.get("motion_check"):
            inputs[row["id"]]["motion_check"] = score["motion_check"]
            inputs[row["id"]]["motion_forecast"] = revision.get("motion_forecast")
    if path.is_file():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("status") == "complete" and saved.get("inputs") == inputs and saved.get("model") == model:
            return saved
    report = {"round": number, "model": model, "inputs": inputs, "submitted_frames": {}, "unavailable": {}}
    content = []
    for key, item in inputs.items():
        analysis, frames, strip = {}, [], None
        evidence = {k: item[k] for k in ("status", "valid", "reason", "distance")}
        if "stability" in item:
            evidence["stability"] = item["stability"]
        try:
            if not item["report"]:
                raise ValueError("No recording report")
            manifest = Path(item["report"])
            analysis = json.loads(manifest.read_text(encoding="utf-8"))
            frames = analysis["frames"]
            if not frames:
                raise ValueError(analysis.get("error", "No rendered frames"))
            strip = frame_strip(manifest.parent, frames)
        except (OSError, ValueError, KeyError) as exc:
            evidence["frame_error"] = str(exc)
            frames = []
        evidence.update({k: analysis.get(k) for k in ("requested_hz", "observed_hz", "max_interval_s", "missing_sequences")})
        plot = None
        if check := item.get("motion_check"):
            evidence["motion_forecast"] = item["motion_forecast"]
            evidence["motion_check"] = {k: v for k, v in check.items() if k not in ("plot", "spatial_plot")}
            if "spatial_samples" in check:
                evidence["spatial_sample_columns"] = ["time_s", "world_X", "world_Y_up", "world_Z"]
            plot_path = check.get("spatial_plot") or check.get("plot")
            if plot_path:
                try:
                    plot = base64.b64encode(Path(plot_path).read_bytes()).decode("ascii")
                except OSError as exc:
                    evidence["plot_error"] = str(exc)
        if strip is None and not (plot and check.get("spatial_samples")):
            report["unavailable"][key] = evidence.get("frame_error", "No usable trajectory images")
            continue
        evidence["available_frames"] = [{k: frame[k] for k in ("sequence", "time_s")} for frame in frames]
        content.append({"type": "text", "text": f"{key} {json.dumps(evidence, ensure_ascii=False)}"})
        if strip is not None:
            content.append(strip)
        if plot:
            content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + plot}})
        report["submitted_frames"][key] = [frame["sequence"] for frame in frames]
    if not content:
        report["status"] = "no_images"
    else:
        try:
            reply = await request_text(client, model=model, messages=[
                {"role": "system", "content": (
                    "你是游戏测评记录审核员。逐台对照评分结果、采样质量和图中标注的序号。"
                    "指出图像是否支持评分结论、观测缺口及其依据；离散截图无法证明的事件须注明。"
                    "有空间轨迹时，结合侧视图和高度时间图说明实际观察到的上升、下降或高度变化不明显，"
                    "与俯视位移区分；引用一个 Y 值或时刻。最后观测点仅在标记为首次触地时才是落地点。"
                    "有事前方向预测时，通过同一候选的俯视实测轨迹图核对，在 finding 中说明预测与观察的差异，"
                    "或下一次读图应修正的坐标/证据误判。缺图时注明；不能由平面图推断旋转原因。"
                    "有 stability 数据时核对底座滑移、倾角或固定框架相对位移。位移幅值不含方向，不能单凭幅值判定向后滑动或推算反冲力。"
                    "仅改进下一轮的采样和观测。返回 JSON：reviews 为按输入候选 ID 索引的对象，"
                    "每项含 sequence（引用本候选的一个图中帧号；只有轨迹图时填 null，另填 time_s 引用一个所给采样时刻）、finding（一句中文观察）和"
                    "evidence_quality（可见证据与评分一致填 consistent，证据不足填 insufficient，疑有矛盾填 conflict）；"
                    "next_check 取 standard、inspect_start、inspect_end、inspect_both 之一，"
                    "分别代表常规取帧、增看开头、增看结尾、两端都增看；reason 说明选择依据。"
                    "逐字复制输入的候选 ID 作为 reviews 的键。帧号取该候选 available_frames 的 sequence 整数。"
                    "reviews 的每个键都必须是候选 ID；evidence_quality 和 finding 放在同一候选对象内。"
                    "输出形状示意（占位符须替换）："
                    '{"reviews":{"候选ID":{"sequence":123,"finding":"具体观察","evidence_quality":"insufficient"}},'
                    '"next_check":"standard","reason":"具体取帧理由"}'
                )},
                {"role": "user", "content": content},
            ], max_tokens=max(8192 if model in QWEN_MODELS else 1536, 320 * len(report["submitted_frames"])))
            report["response"] = {"finish_reason": reply.finish_reason, "content": reply.content}
            if reply.finish_reason != "stop":
                raise ValueError(f"Incomplete visual review (finish_reason={reply.finish_reason}).")
            review = json.loads(reply.content.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
            if not isinstance(review, dict):
                raise ValueError("Expected a visual review JSON object.")
            checks = review.get("reviews")
            if not isinstance(checks, dict):
                raise ValueError("Missing visual observations.")
            accepted = {}
            for key in report["submitted_frames"]:
                item = checks.get(key)
                if (len(report["submitted_frames"]) == 1 and set(checks) == {key, "evidence_quality"}
                        and isinstance(item, dict) and "evidence_quality" not in item
                        and checks["evidence_quality"] in ("consistent", "insufficient", "conflict")):
                    item = {**item, "evidence_quality": checks["evidence_quality"]}
                    report["normalizations"] = {key: "Moved sibling evidence_quality into sole candidate."}
                frames = report["submitted_frames"][key]
                issue = validate_observation(key, item, frames, inputs[key].get("motion_check"))
                if issue:
                    report["unavailable"][key] = issue
                else:
                    accepted[key] = item
            if not accepted:
                raise ValueError("No accepted observations; see unavailable for each candidate.")
            report["reviews"] = accepted
            if (review.get("next_check") not in FRAME_CHECKS
                    or not isinstance(review.get("reason"), str) or not review["reason"].strip()):
                report.update(status="partial", error="Missing recording decision or reason.")
            else:
                report.update(status="complete" if len(accepted) == len(report["submitted_frames"]) else "partial",
                              next_check=review["next_check"], reason=review["reason"])
        except APIError as exc:
            report.update(status="unavailable", error=f"{type(exc).__name__} (HTTP {getattr(exc, 'status_code', None)})")
        except (ValueError, TypeError, AttributeError, RuntimeError) as exc:
            report.update(status="unavailable", error=str(exc))
    atomic_write_json(path, report)
    print(f"Round {number} visual review: {report['status']}. See {path}", flush=True)
    return report


if __name__ == "__main__":
    import argparse
    import asyncio
    from openai import AsyncOpenAI
    from buildarena.paths import load_project_env
    from scripts.check_dashscope import BASE_URL, read_api_key

    parser = argparse.ArgumentParser(description="Review saved images only, without starting Besiege.")
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    rows = json.loads((args.run_dir / "candidates.json").read_text(encoding="utf-8"))
    selected = [row for row in rows if row["id"] == args.candidate]
    if not selected:
        parser.error("Candidate not found in candidates.json")
    number = int(args.candidate.split("_")[0][1:])
    model = json.loads((args.run_dir / "search_config.json").read_text(encoding="utf-8"))["model"]
    async def audit():
        load_project_env()
        async with AsyncOpenAI(api_key=read_api_key(), base_url=BASE_URL, max_retries=0, timeout=120) as client:
            return await review_round_recordings(client, model, args.run_dir, number, selected,
                output=args.run_dir / f"{args.candidate}_visual_audit.json")
    result = asyncio.run(audit())
    raise SystemExit(0 if result.get("reviews") else 1)
