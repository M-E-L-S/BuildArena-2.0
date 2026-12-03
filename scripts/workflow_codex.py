"""Run the team workflow's role requests through the current Codex login."""

import asyncio
import base64
from itertools import count
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from scripts.check_dashscope import Completion


class CodexClient:
    def __init__(self, folder, effort):
        self.folder = folder / "codex"
        self.folder.mkdir(exist_ok=True)
        self.effort = effort
        self.calls = count(len(list(self.folder.glob("*.log"))) + 1)

    async def request(self, *, model, messages, max_tokens, tools=None, thinking=None):
        return await asyncio.to_thread(self.complete, model, messages, tools, max_tokens)

    def complete(self, model, messages, tools, max_tokens):
        label = f"{next(self.calls):04d}"
        log_path = self.folder / f"{label}.log"
        reply_path = self.folder / f"{label}.txt"
        packet = {"messages": messages, "approximate_reply_token_limit": max_tokens}
        prompt = (
            "Act as the requested role in this Besiege video game experiment. Use the supplied messages "
            "and attached images as the complete context. Do not call Codex tools. "
        )
        if tools:
            packet["tools"] = tools
            prompt += (
                'For game tool requests return only {"calls":[{"name":"...","arguments":{...}}]}. '
                'The harness executes those calls and sends back results. '
                'When the build is finished, return only {"content":"your build summary"}. '
            )
        else:
            prompt += "Output only the JSON object requested by the role. "
        command = ["codex.exe", "-a", "never", "exec", "--ephemeral", "--color", "never",
                   "-s", "read-only", "-m", model, "-c", f'model_reasoning_effort="{self.effort}"',
                   "-o", str(reply_path)]
        with TemporaryDirectory() as tmp:
            images = count(1)
            prepared = []
            for message in messages:
                content = message.get("content")
                if isinstance(content, list):
                    parts = []
                    for part in content:
                        if part["type"] == "image_url":
                            number = next(images)
                            path = Path(tmp) / f"{number}.png"
                            path.write_bytes(base64.b64decode(part["image_url"]["url"].split(",", 1)[1]))
                            command.extend(("-i", str(path)))
                            parts.append({"type": "text", "text": f"[Attached image {number}]"})
                        else:
                            parts.append(part)
                    message = {**message, "content": parts}
                prepared.append(message)
            packet["messages"] = prepared
            with log_path.open("wb") as log:
                try:
                    result = subprocess.run([*command, "-"], stdout=log, stderr=subprocess.STDOUT,
                                            input=(prompt + "\n" + json.dumps(packet, ensure_ascii=False)).encode("utf-8"),
                                            timeout=480, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError(f"Codex timed out for {model} {self.effort}. See {log_path}") from exc
        if result.returncode:
            raise RuntimeError(f"Codex exited with code {result.returncode} for {model}. See {log_path}")
        metadata = log_path.read_text(encoding="utf-8", errors="replace").split("\n--------\n", 2)[1:2]
        header = metadata[0].splitlines() if metadata else []
        if f"model: {model}" not in header or f"reasoning effort: {self.effort}" not in header:
            raise RuntimeError(f"Could not verify Codex model and reasoning effort. See {log_path}")
        content = reply_path.read_text(encoding="utf-8-sig").strip()
        if content.startswith("```") and content.endswith("```"):
            content = content.partition("\n")[2][:-3]
        if not tools:
            return Completion(model, {"role": "assistant", "content": content}, "stop")
        try:
            payload = json.loads(content)
            if set(payload) == {"content"} and isinstance(payload["content"], str):
                return Completion(model, {"role": "assistant", "content": payload["content"]}, "stop")
            if set(payload) != {"calls"} or not isinstance(payload["calls"], list) or not payload["calls"]:
                raise ValueError("Expected calls or a finished build summary")
            calls = []
            for i, call in enumerate(payload["calls"], 1):
                if not isinstance(call["name"], str) or not isinstance(call["arguments"], dict):
                    raise ValueError("Invalid game tool call")
                calls.append({"id": f"codex_{label}_{i}", "type": "function",
                              "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])}})
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f"Invalid Codex build response. See {reply_path}") from exc
        return Completion(model, {"role": "assistant", "tool_calls": calls}, "tool_calls")


async def request_codex(client, **kwargs):
    return await client.request(**kwargs)
