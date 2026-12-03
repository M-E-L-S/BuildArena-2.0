"""Check the team's DashScope model connection with a single text request."""

import argparse
import asyncio
import os
import sys
import warnings
from dataclasses import dataclass
from getpass import GetPassWarning, getpass

from httpx import ReadError, ReadTimeout, RemoteProtocolError
from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI


BASE_URL = "https://llm-jni1m59eduqz4pxy.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
KIMI_MODEL = "kimi-k3.1-pro"
KIMI_REASONING_EFFORT = "low"
QWEN_MODEL = "qwen3.8-flash"
QWEN_MODELS = {QWEN_MODEL, "qwen4-max"}
MODEL = QWEN_MODEL
TOOL_MODEL = "deepseek-v4.1-flash-1017"
KEY_ENV = "DASHSCOPE_API_KEY"


@dataclass(frozen=True)
class Completion:
    model: str
    message: dict
    finish_reason: str | None

    @property
    def content(self) -> str:
        return self.message.get("content") or ""


def uses_stream(model: str) -> bool:
    return model == KIMI_MODEL or model in QWEN_MODELS


def thinking_override(model: str) -> bool | None:
    return None if model == KIMI_MODEL else model in QWEN_MODELS


def display_text(text: str, *, end: str = "\n") -> None:
    # Console encoding must not change the model response used by the workflow.
    if encoding := getattr(sys.stdout, "encoding", None):
        text = text.encode(encoding, errors="backslashreplace").decode(encoding)
    print(text, end=end, flush=True)


async def request_text(
    client, *, model: str, messages: list[dict], max_tokens: int, thinking: bool | None = None,
) -> Completion:
    return await request_completion(client, model=model, messages=messages, max_tokens=max_tokens, thinking=thinking)


async def request_completion(
    client, *, model: str, messages: list[dict], max_tokens: int, tools: list[dict] | None = None,
    thinking: bool | None = None,
) -> Completion:
    stream = uses_stream(model)
    thinking = thinking_override(model) if thinking is None else thinking
    options = {
        "model": model, "messages": messages, "max_tokens": max_tokens, "stream": stream,
        "extra_body": None if thinking is None else {"enable_thinking": thinking},
    }
    if tools:
        options.update(tools=tools, tool_choice="auto")
    if model == KIMI_MODEL:
        options["reasoning_effort"] = KIMI_REASONING_EFFORT
    if not stream:
        reply = await client.chat.completions.create(**options)
        choice = reply.choices[0] if reply.choices else None
        if choice is None:
            return Completion(reply.model or model, {}, None)
        message = choice.message.model_dump(exclude_none=True, include={"role", "content", "tool_calls", "reasoning_content"})
        return Completion(reply.model or model, message, choice.finish_reason)

    for attempt in range(2):
        reply = await client.chat.completions.create(**options)
        try:
            return await read_stream(reply, model=model, with_tools=bool(tools))
        except (RemoteProtocolError, ReadError, ReadTimeout):
            if attempt:
                raise
            display_text("\nDashScope stream interrupted while reading the reply. Retrying this request once.")


async def read_stream(reply, *, model: str, with_tools: bool) -> Completion:
    content = []
    reasoning = []
    calls = {}
    response_model = model
    finish_reason = None
    display_stream = model in QWEN_MODELS
    display_phase = None
    async with reply:
        async for chunk in reply:
            if chunk.model:
                response_model = chunk.model
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            part = getattr(delta, "reasoning_content", None)
            if display_stream and part and display_phase != "answer":
                if display_phase is None:
                    display_text("\n====================思考过程====================")
                    display_phase = "thinking"
                display_text(part, end="")
            if delta.content:
                content.append(delta.content)
                if display_stream:
                    if display_phase != "answer":
                        display_text("\n====================完整回复====================")
                        display_phase = "answer"
                    display_text(delta.content, end="")
            if with_tools and part:
                reasoning.append(part)
            for call in delta.tool_calls or []:
                entry = calls.setdefault(call.index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if call.id:
                    entry["id"] = call.id
                if call.function is not None:
                    entry["function"]["name"] += call.function.name or ""
                    entry["function"]["arguments"] += call.function.arguments or ""
            if choice.finish_reason is not None:
                finish_reason = choice.finish_reason
    if display_phase:
        print(flush=True)
    message = {"role": "assistant", "content": "".join(content) or None}
    if calls:
        message["tool_calls"] = [calls[index] for index in sorted(calls)]
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    return Completion(response_model, message, finish_reason)


def read_api_key() -> str:
    api_key = os.environ.get(KEY_ENV, "").strip()
    if api_key:
        return api_key
    if not sys.stdin.isatty():
        raise RuntimeError(f"Set {KEY_ENV} or run the check in an interactive terminal.")

    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            api_key = getpass(f"Enter {KEY_ENV} (hidden): ").strip()
        except GetPassWarning as exc:
            raise RuntimeError(f"Hidden input is unavailable. Set {KEY_ENV} first.") from exc
    if not api_key:
        raise RuntimeError("No API key was entered.")
    return api_key


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    try:
        api_key = read_api_key()

        async def probe():
            async with AsyncOpenAI(api_key=api_key, base_url=BASE_URL, timeout=120, max_retries=0) as client:
                return await request_text(client, model=args.model, max_tokens=2048, messages=[
                    {"role": "user", "content": '请只输出 JSON：{"ok":true}'},
                ])

        completion = asyncio.run(probe())
        if completion.finish_reason != "stop" or not completion.content.strip():
            raise RuntimeError(f"DashScope returned no complete answer (finish reason: {completion.finish_reason}).")
        print(f"DashScope OK: {completion.model} returned a complete answer.")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("DashScope check cancelled.", file=sys.stderr)
        return 1
    except APIStatusError as exc:
        print(f"DashScope returned HTTP {exc.status_code} ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except APIConnectionError as exc:
        print(f"Could not reach DashScope ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except APIError as exc:
        print(f"DashScope request failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
