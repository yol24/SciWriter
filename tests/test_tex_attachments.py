import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src import tools
from src.app import Deadline, _build_attachments, agent_loop

_B = "｜｜DSML｜｜"


def response(content: str, tool_calls=None, finish_reason="stop"):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"finish_reason": finish_reason, "message": message}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


class TexAttachmentTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not tools.tool_registry:
            tools._register_builtin()
            tools._register_skills()

    async def test_false_success_triggers_write_file_recovery(self):
        calls = 0
        deltas = []

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                await on_delta("main.tex 已生成，请查收附件。")
                return response("main.tex 已生成，请查收附件。")
            if calls == 2:
                self.assertIn("write_file", [s["function"]["name"] for s in tools_spec])
                await on_tool_delta()
                return response("", [{
                    "id": "call-write-tex",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps({
                            "filename": "main.tex",
                            "content": (
                                "\\documentclass{article}\n"
                                "\\begin{document}OK\\end{document}"
                            ),
                        }),
                    },
                }], finish_reason="tool_calls")
            await on_delta("附件已经实际生成。")
            return response("附件已经实际生成。")

        async def collect_delta(text):
            deltas.append(text)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(tools, "FILES_DIR", Path(tmp)), \
                patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, files = await agent_loop(
                [{"role": "user", "content": "请生成可下载的 main.tex 文件"}],
                profile=SimpleNamespace(model="fake", request_overrides={}),
                deadline=Deadline(60),
                on_delta=collect_delta,
            )
            disk_path = Path(tmp) / files[0]["disk_name"]
            self.assertTrue(disk_path.exists())
            self.assertIn(r"\documentclass{article}", disk_path.read_text(encoding="utf-8"))
            request = SimpleNamespace(
                headers={"host": "agent.example", "x-forwarded-proto": "https"},
                url=SimpleNamespace(scheme="https"),
            )
            attachment = _build_attachments(files, request)[0]
            self.assertTrue(attachment["fileUrl"].endswith("/files/" + files[0]["disk_name"]))
            self.assertEqual(attachment["fileType"], "text")

        self.assertEqual(calls, 3)
        self.assertEqual(answer, "附件已经实际生成。")
        self.assertEqual(files[0]["fileName"], "main.tex")
        self.assertEqual(files[0]["mimeType"], "text/x-tex")
        self.assertNotIn("main.tex 已生成，请查收附件。", "".join(deltas))

    async def test_final_pseudo_write_file_is_executed(self):
        source = r"\documentclass{article}\begin{document}Recovered\end{document}"
        pseudo = (
            "LaTeX 文件已生成，请查收附件。"
            f"<{_B}tool_calls><{_B}invoke name=“write_file”>"
            f"<{_B}parameter name=“filename”>recovered.tex</{_B}parameter>"
            f"<{_B}parameter name=“content”>{source}</{_B}parameter>"
            f"</{_B}invoke></{_B}tool_calls>"
        )

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            await on_delta(pseudo)
            return response(pseudo)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(tools, "FILES_DIR", Path(tmp)), \
                patch("src.app.MAX_TOOL_ROUNDS", 0), \
                patch("src.app.call_llm_streaming", new=fake_call):
            _, _, files = await agent_loop(
                [{"role": "user", "content": "请生成 recovered.tex 文件作为附件"}],
                profile=SimpleNamespace(model="fake", request_overrides={}),
                deadline=Deadline(60),
                on_delta=lambda text: _noop(text),
            )
            disk_path = Path(tmp) / files[0]["disk_name"]
            self.assertEqual(disk_path.read_text(encoding="utf-8"), source)

        self.assertEqual(files[0]["fileName"], "recovered.tex")

    async def test_no_attachment_cannot_report_success(self):
        deltas = []

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            await on_delta("main.tex 已生成，请查收附件。")
            return response("main.tex 已生成，请查收附件。")

        async def collect_delta(text):
            deltas.append(text)

        with patch("src.app.MAX_TOOL_ROUNDS", 1), \
                patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, files = await agent_loop(
                [{"role": "user", "content": "请生成 main.tex 文件"}],
                profile=SimpleNamespace(model="fake", request_overrides={}),
                deadline=Deadline(60),
                on_delta=collect_delta,
            )

        self.assertEqual(files, [])
        self.assertIn("未检测到实际生成的 .tex 附件", answer)
        self.assertNotIn("已生成，请查收", "".join(deltas))


async def _noop(_text):
    return None


if __name__ == "__main__":
    unittest.main()
