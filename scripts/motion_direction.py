"""Blind, qualitative motion forecasts in the Besiege world's horizontal X/Z view."""

import json
import math
from pathlib import Path

from openai import APIError
from PIL import Image, ImageDraw

from control.controller_sdk.protocol import atomic_write_json
from scripts.check_dashscope import request_text


DIRECTIONS = ("+X", "-X", "+Z", "-Z", "diagonal", "still", "unknown")


async def forecast_batch(client, model, candidates, prior_checks):
    pending = {}
    evidence = {}
    for row in candidates:
        if not row.get("forecast_pending") or "initial" in row or client is None:
            continue
        folder = Path(row["controller"]).parent
        path = folder / "motion_forecast.json"
        if path.is_file():
            row["motion_forecast"] = json.loads(path.read_text(encoding="utf-8"))
            continue
        try:
            history = json.loads(Path(row["history"]).read_text(encoding="utf-8"))
            evidence[row["id"]] = {
                "operations": [{"op": h["op"], "params": {k: v for k, v in h["params"].items() if k != "note"}}
                               for h in history],
                "controls": json.loads((folder / "controls.json").read_text(encoding="utf-8")),
                "control_index_to_build_id": row.get("control_blocks", {}),
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row["motion_forecast"] = {"status": "unavailable", "model": model, "error": str(exc)}
            atomic_write_json(path, row["motion_forecast"])
            continue
        pending[row["id"]] = row, path
    if not pending:
        return
    try:
        response = await request_text(client, model=model, messages=[
            {"role": "system", "content": (
                "在仿真前做 Besiege 游戏运动方向盲测。根据建造记录与控制计划，辨认游戏部件的旋转方向。"
                "预测 Boulder 从首帧到首次落地的水平净位移主方向。世界坐标为 X/Z，Y 向上。"
                "水平位移小于 0.1 游戏单位填 still，两轴绝对分量相差不超过较大值的 10% 填 diagonal。"
                "旋转方向本身不足以确定运动时填 unknown。上轮对照仅供校正看图和方向判断。"
                "若有上轮 block_motion，对照控制计划与各实例实测；空控制计划不能推出水平静止。"
                "仅返回按候选 ID 索引的 JSON，每项含 direction（+X、-X、+Z、-Z、diagonal、still、unknown）"
                "和 basis（一句建造记录支持的判断或不确定原因）。"
            )},
            {"role": "user", "content": json.dumps({"builds": evidence, "prior_checks": prior_checks}, ensure_ascii=False)},
        ], max_tokens=max(2048, 384 * len(pending)))
        response_path = next(iter(pending.values()))[1].parent / "forecast_batch_response.json"
        atomic_write_json(response_path, {"candidates": list(pending), "finish_reason": response.finish_reason,
                                          "content": response.content})
        predictions = json.loads(response.content.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
        if response.finish_reason != "stop" or not isinstance(predictions, dict):
            raise ValueError("Incomplete prediction response.")
        error = None
    except (APIError, RuntimeError, ValueError, AttributeError) as exc:
        predictions, error = {}, f"{type(exc).__name__}: {exc}" if isinstance(exc, ValueError) else type(exc).__name__
    for key, (row, path) in pending.items():
        item = predictions.get(key)
        forecast = {"status": "unavailable", "model": model, "error": error or "Invalid prediction"}
        if (isinstance(item, dict) and item.get("direction") in DIRECTIONS
                and isinstance(item.get("basis"), str) and item["basis"].strip()):
            forecast = {"status": "predicted", "model": model, "direction": item["direction"], "basis": item["basis"]}
        atomic_write_json(path, forecast)
        row["motion_forecast"] = forecast
        atomic_write_json(Path(row["record_path"]), row)


def classify_direction(dx, dz):
    if math.hypot(dx, dz) < 0.1:
        return "still"
    if min(abs(dx), abs(dz)) >= 0.9 * max(abs(dx), abs(dz)):
        return "diagonal"
    if abs(dx) > abs(dz):
        return "+X" if dx > 0 else "-X"
    return "+Z" if dz > 0 else "-Z"


def spatial_motion(metrics, folder):
    """Use the scorer's observed prefix, including its apex and any estimated first contact."""
    points = [p for p in (metrics.get("origin"), *metrics.get("path_samples", ()),
                          metrics.get("apex"), metrics.get("landing")) if p is not None]
    if not points:
        return {}
    track = sorted({tuple(p) for p in points}, key=lambda p: p[0])
    if any(len(p) != 4 or not all(map(math.isfinite, p)) for p in track):
        raise ValueError("Expected finite [time_s, X, Y, Z] trajectory points.")
    apex = max(track, key=lambda p: p[2])
    first, last = track[0], track[-1]
    end_label = "first contact" if metrics.get("landing") is not None else "last observation"
    image = Image.new("RGB", (720, 510), "white")
    draw = ImageDraw.Draw(image)
    draw.text((14, 8), f"Boulder center in game coordinates   |   {metrics.get('outcome', 'observed')}", fill="black")
    panels = (("Top", "X", 1, "Z", 3), ("Side", "X", 1, "Y", 2),
              ("Side", "Z", 3, "Y", 2), ("Height over time", "t (s)", 0, "Y", 2))
    for i, (name, xlabel, a, ylabel, b) in enumerate(panels):
        left, top = 52 + i % 2 * 355, 48 + i // 2 * 218
        width, height = 265, 152
        xs, ys = [p[a] for p in track], [p[b] for p in track]
        mid_x, mid_y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        ux = max(max(xs) - min(xs), 0.1) * 1.15 / width
        uy = max(max(ys) - min(ys), 0.1) * 1.15 / height
        if a != 0:
            ux = uy = max(ux, uy)  # Equal game-unit scales in the spatial projections.
        def pixel(p):
            return (left + width / 2 + (p[a] - mid_x) / ux, top + height / 2 - (p[b] - mid_y) / uy)
        draw.text((left, top - 18), f"{name}   {ylabel} vs {xlabel}", fill="black")
        draw.rectangle((left, top, left + width, top + height), outline="silver")
        for f in (0, 0.5, 1):
            x, y = left + f * width, top + f * height
            draw.text((x, top + height + 4), f"{mid_x + (f - 0.5) * width * ux:.2f}", anchor="mt", fill="#374151")
            draw.text((left - 5, y), f"{mid_y + (0.5 - f) * height * uy:.2f}", anchor="rm", fill="#374151")
        pixels = [pixel(p) for p in track]
        if len(pixels) > 1:
            draw.line(pixels, fill="#305a94", width=2)
        for p in pixels:
            x, y = p
            draw.ellipse((x-1.5, y-1.5, x+1.5, y+1.5), fill="#305a94")
        for point, color, radius in ((first, "#18804b", 5), (apex, "#ce790d", 3.5), (last, "#b52d40", 2.5)):
            x, y = pixel(point)
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=color)
    draw.text((14, 475), f"Green: first   Orange: highest observed Y   Red: {end_label}", fill="black")
    draw.text((14, 490), "Dots: scorer samples and landmarks. Lines connect adjacent points.", fill="#374151")
    path = folder / "trajectory" / "spatial_motion.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return {"spatial_plot": str(path), "spatial_samples": [list(p) for p in track],
            "vertical_observation": {"start_y": first[2], "peak_y": apex[2], "peak_time_s": apex[0],
                                     "end_y": last[2], "end_time_s": last[0], "end_label": end_label}}


def compare_motion(forecast, score, folder):
    metrics = score.get("metrics") or {}
    check = {"predicted": forecast.get("direction"), "comparison": "unobserved", **spatial_motion(metrics, folder)}
    if score.get("status") != "scored" or metrics.get("outcome") not in ("landed", "no_airborne_sample"):
        return check
    if metrics["outcome"] != "landed":
        return {**check, "comparison": "no_landing"}
    origin, landing = metrics["origin"], metrics["landing"]
    actual = classify_direction(landing[1] - origin[1], landing[3] - origin[3])
    pred = check["predicted"]
    verdict = "abstained" if pred == "unknown" else ("match" if pred == actual else "mismatch")
    path = folder / "trajectory" / "direction.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (360, 360), "white")
    draw = ImageDraw.Draw(image)
    track = [(p[1] - origin[1], p[3] - origin[3]) for p in [origin, *metrics["path_samples"], landing]]
    scale = 132 / max(0.1, *(max(abs(x), abs(z)) for x, z in track))
    pixels = [(180 + x * scale, 175 - z * scale) for x, z in track]
    draw.line((24, 175, 336, 175), fill="silver")
    draw.line((180, 25, 180, 321), fill="silver")
    draw.text((332, 158), "+X", fill="black")
    draw.text((185, 18), "+Z", fill="black")
    draw.line(pixels, fill="navy", width=3)
    for (x, y), color in [(pixels[0], "green"), (pixels[-1], "red")]:
        draw.ellipse((x-4, y-4, x+4, y+4), fill=color)
    draw.text((8, 335), f"Start (green) to landing (red) | observed: {actual}", fill="black")
    image.save(path)
    return {**check, "actual": actual, "comparison": verdict if pred else "no_forecast", "plot": str(path)}
