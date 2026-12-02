import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from buildarena.search.workflow import read
from buildarena.search.history_template import from_history
from scripts import design_once, workflow_roles
from scripts.workflow_template import compile_template
from buildarena.search.history_template import bind


class WorkflowMcpBuildTests(unittest.TestCase):
    def test_events_are_wrapped_and_legacy_replies_can_resume(self):
        proposal = {"space":{"control.pulse":{"values":[0.5,1.0],"default":1.0,
                                              "ordered":True,"description":"Duration"}},
                    "events":[{"time":{"parameter":"pulse"},"block":1,"channel":"ForwardKey","value":0}]}
        timeline = compile_template([], proposal)["timeline"]
        self.assertEqual(timeline, {"schema":"buildarena.control_timeline.v2","events":proposal["events"]})
        self.assertEqual(bind(timeline, {"pulse":0.5})["events"][0]["time"], 0.5)
        for legacy in (timeline, {"events":proposal["events"]}):
            self.assertEqual(compile_template([], {"space":proposal["space"], "timeline":legacy})["timeline"], timeline)
        for bad in ({}, {"events":None}, {"events":[], "timeline":timeline},
                    {"timeline":{"schema":"unknown","events":[]}}):
            with self.assertRaises(ValueError):
                compile_template([], {"space":{}, **bad})

    def test_only_program_binds_the_original_numeric_field(self):
        history = [{"op":"twist_block", "params":{"block_id":"2", "angle":15.0, "note":"keep"}}]
        reply = {"bindings":{"1.angle":"design.pitch"},
                 "space":{"design.pitch":{"values":[15,30],"ordered":True,"description":"pitch"}},
                 "timeline":{"schema":"buildarena.control_timeline.v2","events":[]}}
        template = compile_template(history, reply)
        default = template["space"]["design.pitch"]["default"]
        self.assertIs(type(default), float)
        self.assertIs(type(template["space"]["design.pitch"]["values"][0]), float)
        self.assertEqual(bind(template["history"], {"pitch":default}), history)
        self.assertEqual(bind(template["history"], {"pitch":30})[0]["params"]["angle"], 30)
        with self.assertRaisesRegex(ValueError, "Invalid binding"):
            compile_template(history, {**reply, "bindings":{"1.note":"design.pitch"}})

    def test_builder_and_fixer_use_real_mcp_and_preserve_the_built_structure(self):
        task = read(Path(__file__).resolve().parents[1] / "control/tasks/catapult_workflow.json")
        request = {"candidate": "r001-001", "role": "builder", "task": task,
                   "slot": {"brief": "Exercise the editor", "parent_feedback": None}}
        def call(name, args):
            return SimpleNamespace(model="offline", content="", finish_reason="tool_calls", message={"role": "assistant",
                "tool_calls": [{"id": "call", "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]})
        stop = SimpleNamespace(model="offline", content="done", finish_reason="stop", message={})
        async def model(client, *, messages, **kwargs):
            if messages[-1]["role"] == "tool":
                self.assertIn("Log", messages[-1]["content"])
                return stop
            self.assertIn("Starting Block", messages[-1]["content"])
            if request["role"] == "fixer":
                self.assertIn("Log", messages[-1]["content"])
                return call("get_block_details", {"block_id": "2"})
            return call("attach_block_to", {"base_block": "1", "face": "f0", "new_block": "Log"})
        timeline = {"schema": "buildarena.control_timeline.v2", "events": []}
        with TemporaryDirectory() as tmp, patch.object(design_once, "request_completion", model), patch.object(
            workflow_roles, "request_text", new_callable=AsyncMock
        ) as finish, patch.object(workflow_roles, "AsyncOpenAI"), patch.dict(
            workflow_roles.os.environ, {workflow_roles.KEY_ENV: "offline", "BUILDARENA_WORKFLOW_PREVIEW": ""}
        ):
            root = Path(tmp)
            builder, fixer = root / "builder", root / "fixer"
            builder.mkdir()
            fixer.mkdir()
            valid = SimpleNamespace(content=json.dumps({"bindings": {}, "events": [], "space": {}}))
            invalid = SimpleNamespace(content=json.dumps({"history": [], "timeline": timeline, "space": {}}))
            finish.side_effect = [invalid, valid, valid]
            built = workflow_roles.answer(request, builder)
            history = read(built["template"])["history"]
            self.assertEqual(history[-1]["params"]["new_block"], "Log")
            self.assertTrue((builder / "packaging/0001/error.json").exists())
            self.assertEqual(len(list((builder / "mcp").iterdir())), 1)
            self.assertIn("machine saved as", (builder / "mcp/000001/mcp.log").read_text(encoding="utf-8"))
            self.assertTrue(from_history(built["template"], None).build({}, root).is_file())
            request.update(role="fixer", previous_failure={"design": built, "reason": "inspect existing block"})
            fixed = workflow_roles.answer(request, fixer)
            self.assertEqual(read(fixed["template"])["history"], history)
            # A packaging retry must use the saved MCP build and reject structural drift.
            with patch.object(design_once, "run_design", side_effect=AssertionError("rebuilt saved machine")):
                self.assertEqual(workflow_roles.answer(request, fixer), fixed)
                self.assertEqual(finish.await_count, 3)
