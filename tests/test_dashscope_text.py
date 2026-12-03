"""Exercise the DashScope text requests through the OpenAI SDK without network access."""

import importlib.util
from contextlib import redirect_stdout
from io import BytesIO, StringIO, TextIOWrapper
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock


@unittest.skipUnless(importlib.util.find_spec("openai"), "DashScope extra is required")
class DashScopeTextTests(unittest.IsolatedAsyncioTestCase):
    async def test_qwen_planner_correction_asks_for_final_json_without_thinking(self):
        from unittest.mock import patch
        import httpx
        from openai import AsyncOpenAI
        from scripts import workflow_roles

        plan = {"slots": [{"brief": "Independent wheel test", "parent": None, "checks": []}]}
        request = {"role": "planner", "task": {"model": "qwen4-max", "population": 1}, "feedback": [],
                   "explore": 1, "variants": 0, "invalid_plan": {}, "error": "Return exactly 1 slots."}

        def reply(http_request):
            body = json.loads(http_request.content)
            self.assertIs(body["enable_thinking"], False)
            self.assertTrue(body["stream"])
            instructions = body["messages"][0]["content"]
            self.assertIn("return only the slots object", instructions)
            self.assertNotIn('Return {"inspect":[...]}', instructions)
            chunk = {"id": "probe", "created": 1, "model": "qwen4-max", "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": {"content": json.dumps(plan)}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        client = AsyncOpenAI(api_key="offline", http_client=httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        with patch.dict(workflow_roles.os.environ, {workflow_roles.KEY_ENV: "offline"}), patch.object(
            workflow_roles, "AsyncOpenAI", return_value=client
        ), redirect_stdout(StringIO()):
            self.assertEqual(await workflow_roles.consult(request, None), plan)

    async def test_incomplete_qwen_stream_retries_once_with_fresh_content(self):
        from httpx import RemoteProtocolError
        from scripts.check_dashscope import request_text

        class Stream:
            def __init__(self, interrupted):
                self.interrupted = interrupted
                self.closed = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                self.closed = True

            async def __aiter__(self):
                text, finish = ('{"partial":', None) if self.interrupted else ('{"slots":[]}', "stop")
                delta = SimpleNamespace(content=text, tool_calls=[])
                yield SimpleNamespace(model="qwen4-max", choices=[SimpleNamespace(delta=delta, finish_reason=finish)])
                if self.interrupted:
                    raise RemoteProtocolError("incomplete chunked read")

        for fails_twice in (False, True):
            with self.subTest(fails_twice=fails_twice):
                first, second = Stream(True), Stream(fails_twice)
                create = AsyncMock(side_effect=[first, second])
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                with redirect_stdout(StringIO()) as output:
                    if fails_twice:
                        with self.assertRaises(RemoteProtocolError):
                            await request_text(client, model="qwen4-max", messages=[], max_tokens=32)
                    else:
                        result = await request_text(client, model="qwen4-max", messages=[], max_tokens=32)
                        self.assertEqual(json.loads(result.content), {"slots": []})
                self.assertEqual(create.await_count, 2)
                self.assertEqual(create.await_args_list[0], create.await_args_list[1])
                self.assertTrue(first.closed and second.closed)
                self.assertEqual(output.getvalue().count("Retrying this request once."), 1)

    async def test_qwen_stream_keeps_unicode_content_when_stdout_is_gbk(self):
        from scripts.check_dashscope import request_text

        class Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def __aiter__(self):
                delta = SimpleNamespace(reasoning_content="\u2713", content='{"brief":"A\u2194B"}', tool_calls=[])
                yield SimpleNamespace(model="qwen4-max",
                                      choices=[SimpleNamespace(delta=delta, finish_reason="stop")])

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=Stream()))))
        raw = BytesIO()
        with TextIOWrapper(raw, encoding="gbk", errors="strict") as output, redirect_stdout(output):
            result = await request_text(client, model="qwen4-max", messages=[], max_tokens=32)
            output.flush()
            display = raw.getvalue().decode("gbk")
        self.assertEqual(json.loads(result.content), {"brief": "A\u2194B"})
        self.assertIn(r"\u2713", display)
        self.assertIn(r"\u2194", display)

    async def test_qwen_truncated_tool_call_is_discarded_before_retry(self):
        from unittest.mock import patch
        from scripts.check_dashscope import Completion, QWEN_MODEL
        from scripts.design_once import design

        session = SimpleNamespace(call_tool=AsyncMock())
        report = {"api_requests": 0, "tool_calls": 0}
        replies = [Completion(QWEN_MODEL, {"tool_calls": [{"id": "incomplete"}]}, "length"),
                   Completion(QWEN_MODEL, {"content": "complete"}, "stop")]
        with patch("scripts.design_once.request_completion", new_callable=AsyncMock) as api:
            api.side_effect = replies
            self.assertEqual(await design(session, object(), [], "state", report, None, {}, model=QWEN_MODEL), "stop")
        self.assertEqual([c.kwargs["max_tokens"] for c in api.await_args_list], [8192, 16384])
        self.assertEqual(report["truncated_requests"], [1])
        session.call_tool.assert_not_awaited()

    async def test_kimi_override_uses_streaming_without_a_thinking_override(self):
        await self.check_streamed_control_plan("kimi-k3.1-pro", thinking=None)

    async def test_default_qwen_keeps_streaming_and_enables_thinking(self):
        await self.check_streamed_control_plan("qwen3.8-flash", thinking=True, use_default=True)

    async def check_streamed_control_plan(self, model, *, thinking, use_default=False):
        import httpx
        from openai import AsyncOpenAI

        from scripts.search_catapults import plan_controls

        def reply(request):
            body = json.loads(request.content)
            self.assertEqual(body["model"], model)
            self.assertTrue(body["stream"])
            if thinking is None:
                self.assertNotIn("enable_thinking", body)
                self.assertEqual(body["reasoning_effort"], "low")
            else:
                self.assertIs(body["enable_thinking"], thinking)
            deltas = [
                [],
                [{"index": 0, "delta": {"reasoning_content": "This is separate from the JSON."}}],
                [{"index": 0, "delta": {"content": '{"events":[{"time":1,'}}],
                [{"index": 0, "delta": {"content": '"block":2,"channel":"left","value":1}]}'},
                  "finish_reason": "stop"}],
            ]
            chunks = [
                {"id": "probe", "created": 1, "model": model, "object": "chat.completion.chunk", "choices": choices}
                for choices in deltas
            ]
            sse = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)

        channel = SimpleNamespace(local_index=2, block_name="Spinning Block", channel="left", mode="hold")
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        async with AsyncOpenAI(api_key="local-test-key", http_client=http_client) as client:
            with TemporaryDirectory() as directory:
                history = Path(directory) / "build.json"
                history.write_text("[]", encoding="utf-8")
                model_override = {} if use_default else {"model": model}
                with redirect_stdout(StringIO()) as output:
                    plan = await plan_controls(client, [channel], history, "", 8.0, **model_override)
                if use_default:
                    self.assertIn("思考过程====================\nThis is separate", output.getvalue())
                    self.assertIn('完整回复====================\n{"events"', output.getvalue())
        self.assertEqual(plan, {"events": [{"time": 1, "block": 2, "channel": "left", "value": 1}]})

    async def test_kimi_batches_tool_calls_and_returns_reasoning_to_the_next_turn(self):
        await self.check_tool_round_trip("kimi-k3.1-pro")

    async def test_qwen_batches_tool_calls_and_returns_reasoning_to_the_next_turn(self):
        for model in ("qwen3.8-flash", "qwen4-max"):
            with self.subTest(model=model):
                await self.check_tool_round_trip(model)

    async def check_tool_round_trip(self, model):
        import httpx
        from openai import AsyncOpenAI

        from scripts.design_once import design

        requests = []
        names = ["attach_block_to", "connect_blocks"]
        tools = [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}} for name in names]

        def reply(request):
            body = json.loads(request.content)
            requests.append(body)
            self.assertEqual(body["model"], model)
            if model in ("qwen3.8-flash", "qwen4-max"):
                self.assertTrue(body["enable_thinking"])
            else:
                self.assertEqual(body["reasoning_effort"], "low")
            self.assertNotIn("parallel_tool_calls", body)
            if len(requests) == 1:
                deltas = [
                    ({"reasoning_content": "first "}, None),
                    ({"reasoning_content": "second", "tool_calls": [
                        {"index": 0, "id": "attach", "type": "function",
                         "function": {"name": names[0], "arguments": '{"face":'}},
                    ]}, None),
                    ({"tool_calls": [
                        {"index": 0, "function": {"arguments": '"f2"}'}},
                        {"index": 1, "id": "connect", "type": "function",
                         "function": {"name": names[1], "arguments": "{}"}},
                    ]}, "tool_calls"),
                ]
            else:
                assistant, first, second = body["messages"][-3:]
                self.assertEqual(assistant["reasoning_content"], "first second")
                self.assertEqual([call["id"] for call in assistant["tool_calls"]], ["attach", "connect"])
                self.assertEqual([first["tool_call_id"], second["tool_call_id"]], ["attach", "connect"])
                deltas = [({"content": "done"}, "stop")]
            chunks = [
                {"id": "probe", "created": 1, "model": model, "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                for delta, reason in deltas
            ]
            sse = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)

        result = SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="accepted")])
        session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
        preview = SimpleNamespace(publish=AsyncMock())
        report = {"api_requests": 0, "tool_calls": 0}
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        async with AsyncOpenAI(api_key="local-test-key", http_client=http_client) as client:
            stop_reason = await design(session, client, tools, "state", report, preview, {}, model=model)

        self.assertEqual(stop_reason, "stop")
        self.assertEqual(report["summary"], "done")
        self.assertEqual([call.args[0] for call in session.call_tool.await_args_list], names)
        self.assertEqual(session.call_tool.await_args_list[0].kwargs["arguments"], {"face": "f2"})
        self.assertEqual(preview.publish.await_count, 1)

    async def test_deepseek_override_uses_nonstreaming_text(self):
        import httpx
        from openai import AsyncOpenAI

        from scripts.check_dashscope import TOOL_MODEL, request_text

        def reply(request):
            body = json.loads(request.content)
            self.assertEqual(body["model"], TOOL_MODEL)
            self.assertFalse(body["stream"])
            self.assertFalse(body["enable_thinking"])
            return httpx.Response(200, json={
                "id": "probe", "created": 1, "model": TOOL_MODEL, "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"}],
            })

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        async with AsyncOpenAI(api_key="local-test-key", http_client=http_client) as client:
            completion = await request_text(client, model=TOOL_MODEL, messages=[], max_tokens=64)
        self.assertEqual((completion.model, completion.content, completion.finish_reason), (TOOL_MODEL, "{}", "stop"))
