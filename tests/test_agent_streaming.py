import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src import tools
from src.app import Deadline, agent_loop, call_llm_streaming
from src.thinksplit import MARKER


class AgentStreamingTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not tools.tool_registry:
            tools._register_builtin()
            tools._register_skills()

    async def test_direct_answer_forwards_each_upstream_delta(self):
        deltas = []

        async def collect_delta(text):
            deltas.append(text)

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            await on_delta("简短计划")
            await on_delta(MARKER)
            await on_delta("你")
            await on_delta("好")
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": f"简短计划{MARKER}你好",
                    },
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }

        with patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, _ = await agent_loop(
                [{"role": "user", "content": "你好"}],
                profile=SimpleNamespace(model="fake"),
                deadline=Deadline(60),
                on_delta=collect_delta,
            )

        self.assertEqual(answer, "你好")
        self.assertEqual(deltas, ["你", "好"])

    async def test_loader_expands_tools_and_tool_round_text_stays_reasoning(self):
        deltas = []
        events = []
        sent_tool_names = []
        calls = 0

        async def on_delta(text):
            deltas.append(text)

        async def on_event(kind, payload):
            events.append((kind, payload))

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            nonlocal calls
            calls += 1
            sent_tool_names.append([spec["function"]["name"] for spec in tools_spec])
            if calls == 1:
                await on_reasoning_delta("原生思考")
                await on_tool_delta()
                await on_delta("正在准备文档工具")
                return {
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "正在准备文档工具",
                            "reasoning_content": "原生思考",
                            "tool_calls": [{
                                "id": "call-load",
                                "type": "function",
                                "function": {
                                    "name": tools.TOOL_LOADER_NAME,
                                    "arguments": json.dumps({"groups": ["documents"]}),
                                },
                            }],
                        },
                    }],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                }

            assistant_turn = next(
                message for message in messages
                if message.get("role") == "assistant" and message.get("tool_calls")
            )
            self.assertEqual(assistant_turn["reasoning_content"], "原生思考")
            await on_delta("整理完成")
            await on_delta(MARKER)
            await on_delta("最终")
            await on_delta("回答")
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": f"整理完成{MARKER}最终回答",
                    },
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
            }

        with patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, _ = await agent_loop(
                [{"role": "user", "content": "帮我处理一个任务"}],
                profile=SimpleNamespace(model="fake"),
                deadline=Deadline(60),
                on_delta=on_delta,
                on_event=on_event,
            )

        self.assertEqual(answer, "最终回答")
        self.assertEqual(deltas, ["最终", "回答"])
        self.assertTrue(any(kind == "reasoning_delta" for kind, _ in events))
        self.assertEqual(sent_tool_names[0], [tools.TOOL_LOADER_NAME])
        self.assertIn("generate_file", sent_tool_names[1])
        self.assertIn("write_file", sent_tool_names[1])

    async def test_streaming_preserves_native_reasoning_and_omits_tool_choice(self):
        captured_body = {}
        reasoning_deltas = []

        class FakeResponse:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def aiter_lines(self):
                chunks = [
                    {"choices": [{"delta": {"reasoning_content": "先分析"}}]},
                    {"choices": [{"delta": {"reasoning_content": "再决定"}}]},
                    {
                        "choices": [{
                            "delta": {"tool_calls": [{
                                "index": 0,
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "get_time",
                                    "arguments": "{}",
                                },
                            }]},
                            "finish_reason": "tool_calls",
                        }],
                    },
                ]
                for chunk in chunks:
                    yield "data: " + json.dumps(chunk, ensure_ascii=False)
                yield "data: [DONE]"

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def stream(self, method, url, headers=None, json=None):
                captured_body.update(json or {})
                return FakeResponse()

        async def collect_reasoning(text):
            reasoning_deltas.append(text)

        profile = SimpleNamespace(
            model="deepseek-v4-pro",
            base_url="https://api.deepseek.com",
            api_key="secret",
            request_overrides={"thinking": {"type": "enabled"}},
        )
        tools_spec = [{
            "type": "function",
            "function": {
                "name": "get_time",
                "description": "Get current time",
                "parameters": {"type": "object", "properties": {}},
            },
        }]

        with patch("src.app.httpx.AsyncClient", new=FakeClient):
            result = await call_llm_streaming(
                [{"role": "user", "content": "现在几点？"}],
                tools_spec,
                profile,
                deadline=Deadline(60),
                on_reasoning_delta=collect_reasoning,
            )

        message = result["choices"][0]["message"]
        self.assertEqual(reasoning_deltas, ["先分析", "再决定"])
        self.assertEqual(message["reasoning_content"], "先分析再决定")
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "get_time")
        self.assertEqual(captured_body["thinking"], {"type": "enabled"})
        self.assertNotIn("tool_choice", captured_body)


if __name__ == "__main__":
    unittest.main()
