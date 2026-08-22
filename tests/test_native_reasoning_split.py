"""DeepSeek 思考模式（reasoning_content 双通道）下的思考/正文分流。

⚠️ 这些用例保护的是**双通道特有**的性质，与单通道（标记流派）的用例互补：
单通道测「模型写了标记就切得对」，这里测「模型不写标记也不该被缓冲/复制」。

三条最关键的回归（都是把 ThinkSplitter 用在双通道上会出的问题）：

  1. 正文被扣住等一个永不到来的标记 → 逐字流失效，用户看到整段刷出
  2. 正文前 600 字被 think_preview 复制进思考区 → 同一段话读两遍
  3. content 里残留的标记字面量显示给用户

前两条在单通道下是**正确行为**（`_pre` 与预览的设计目的），所以不能靠改
ThinkSplitter 解决，只能整个换掉切分器——这正是 make_splitter 存在的理由。
"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src import thinksplit, tools
from src.app import Deadline, agent_loop, profile_thinking_enabled, resolve_system_prompt
from src.thinksplit import MARKER

# 带原生思考通道的 profile（对应 profiles.json 里的 deepseek）
NATIVE_PROFILE = SimpleNamespace(
    model="deepseek-v4-pro",
    request_overrides={"thinking": {"type": "enabled"}},
)
# 不带的（glm/qwen 等），走标记流派
MARKER_PROFILE = SimpleNamespace(model="glm-fake", request_overrides={})


class PassthroughSplitterTests(unittest.TestCase):
    def test_body_never_buffered(self):
        """每一片 content 都当场作为 body 放行——这是逐字流的前提。

        ⚠️ 与 ThinkSplitter 的对比才是重点：同样的输入，ThinkSplitter 会把
        全部内容扣进 `_pre` 等标记（feed 阶段一个 body 都不产出）。
        """
        sp = thinksplit.PassthroughSplitter()
        got = []
        for piece in ["第一", "段正", "文"]:
            got.extend(sp.feed(piece))
        self.assertEqual(got, [("body", "第一"), ("body", "段正"), ("body", "文")])
        self.assertEqual(sp.close(), [])

        # 反证：单通道切分器对同样的输入一个 body 都不发（全扣在 _pre）
        legacy = thinksplit.ThinkSplitter()
        legacy_body = [c for piece in ["第一", "段正", "文"]
                       for k, c in legacy.feed(piece) if k == "body"]
        self.assertEqual(legacy_body, [])

    def test_no_think_preview_emitted(self):
        """双通道下绝不产出 think_preview——它会把正文复制进思考区。"""
        sp = thinksplit.PassthroughSplitter()
        kinds = {k for k, _ in sp.feed("正文" * 500)} | {k for k, _ in sp.close()}
        self.assertEqual(kinds, {"body"})

    def test_marker_literal_stripped_even_when_split_across_deltas(self):
        """模型偶尔照抄标记进 content：删字面量，且不能因此丢正文。

        标记被上游拆碎是常态（按 token 切），所以逐字符喂一遍。
        """
        for chunks in (
            ["前文", MARKER, "后文"],
            list("前文" + MARKER + "后文"),          # 逐字符
            ["前文【以上为", "思考，以下为正文】后文"],  # 切在标记中间
        ):
            sp = thinksplit.PassthroughSplitter()
            out = []
            for c in chunks:
                out.extend(sp.feed(c))
            out.extend(sp.close())
            self.assertEqual("".join(t for k, t in out if k == "body"),
                             "前文后文", chunks)

    def test_lone_bracket_is_not_swallowed(self):
        """正文里的「【」不是标记开头时必须原样放行，close() 也不能丢。"""
        sp = thinksplit.PassthroughSplitter()
        out = sp.feed("见【图1】说明") + sp.close()
        self.assertEqual("".join(t for _, t in out), "见【图1】说明")

        sp2 = thinksplit.PassthroughSplitter()   # 以疑似前缀结尾 → 压住 → close 补出
        out2 = sp2.feed("结尾【以上") + sp2.close()
        self.assertEqual("".join(t for _, t in out2), "结尾【以上")

    def test_make_splitter_picks_by_native_flag(self):
        self.assertIsInstance(thinksplit.make_splitter(True),
                              thinksplit.PassthroughSplitter)
        self.assertIsInstance(thinksplit.make_splitter(False),
                              thinksplit.ThinkSplitter)


class SystemPromptTests(unittest.TestCase):
    def test_marker_rule_only_for_single_channel(self):
        """提示词与切分器的判据必须一致，否则推理会漏进正文。"""
        native = resolve_system_prompt(NATIVE_PROFILE)
        legacy = resolve_system_prompt(MARKER_PROFILE)
        self.assertNotIn("__THINK_RULE__", native)
        self.assertNotIn("__THINK_RULE__", legacy)
        # 单通道：要求模型写标记
        self.assertIn("另起一行原样写", legacy)
        # 双通道：明确禁止写标记（不能只是不提，历史里可能有残留示范）
        self.assertIn("不要", native)
        self.assertNotIn("另起一行原样写", native)

    def test_thinking_flag_matches_profile(self):
        self.assertTrue(profile_thinking_enabled(NATIVE_PROFILE))
        self.assertFalse(profile_thinking_enabled(MARKER_PROFILE))


class ReadinessInstructionTests(unittest.TestCase):
    """`check_readiness` 的 instruction 里不能出现「可被原样转述的判定句」。

    ⚠️ 2026-08-22 实测（deepseek 官方 API）：instruction 开头写着
    「闸门一通过（信息齐备）。」时，模型把这句抄进了**回复正文的第一句**——
    判定过程本属思考，却出现在给用户的成品里。改系统提示词压了两轮都没压住
    （只是从第 0 字符挪到第 18 字符），改掉这句话立刻就好了。

    这与 assumptions → assumptions_do_not_ask 是同一条经验：
    **提示词是背景，工具返回值是眼前的事实**，模型照着返回值的措辞写。
    所以 instruction 只讲「要做什么」，不给可以直接抄的判定陈述句。
    """

    # 判定类**陈述句**：模型抄进正文就是过程泄漏。
    #
    # ⚠️ 只列「宣告判定结果」的说法，不能把「闸门」二字整个拉黑：
    # `_OUTPUT_PLAN_INSTRUCTION` 里有「在闸门二连同大纲一起呈现给用户确认」，
    # 那是**描述何时做什么**的指令，不是可以抄进正文的判定句——实测带着它
    # 也照样通过。判据是「这句话能不能被原样转述给用户」，不是「有没有出现某个词」。
    _RELAYABLE = ("闸门一通过", "信息齐备")

    def _instruction(self, slots: dict) -> str:
        from src import readiness as RD
        return RD.check(discipline="co2rr", task_type="intro", slots=slots)["instruction"]

    def test_ready_branch_has_no_relayable_verdict(self):
        full = {
            "A1": "Cu2O 衍生铜", "A2": "乙烯", "A3a": "FE 62% @ -1.1 V vs RHE",
            "A3b": "300 mA cm-2", "A4": "flow cell", "A5": "晶界提升 C-C 偶联",
            "A6": "in-situ Raman, operando XAS", "B1": "有对照", "B2": "50 h",
            "B3": "英文期刊", "B4": "结构-性能", "B5": "en",
        }
        text = self._instruction(full)
        for phrase in self._RELAYABLE:
            self.assertNotIn(phrase, text,
                             f"instruction 含可转述判定句「{phrase}」，模型会抄进正文")
        # 仍要保留「正文不许写判定过程」这条约束本身
        self.assertIn("不要写进给用户的正文", text)

    def test_missing_branch_still_instructs_not_narrates(self):
        """信息不齐那一支同样不能给出可转述的判定陈述。"""
        text = self._instruction({"A1": "Cu2O 衍生铜"})
        self.assertNotIn("闸门一通过", text)
        self.assertNotIn("信息齐备", text)


class NativeAgentLoopTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not tools.tool_registry:
            tools._register_builtin()
            tools._register_skills()

    async def test_direct_answer_streams_without_marker(self):
        """双通道 + 无标记：正文必须逐字流，推理只进思考区。

        这是广场试聊最常见的路径（round=0 直接出最终文本）。用 ThinkSplitter
        时这些 content 会全被扣进 `_pre`、到 close() 才整段出来，且前 600 字
        已作为 think_preview 复制进了思考区。
        """
        deltas, events = [], []

        async def on_delta(text):
            deltas.append(text)

        async def on_event(kind, payload):
            events.append((kind, payload))

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            await on_reasoning_delta("用户要写引言，")
            await on_reasoning_delta("信息够了。")
            for piece in ["一、", "引言", "大纲"]:
                await on_delta(piece)
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "一、引言大纲",
                        "reasoning_content": "用户要写引言，信息够了。",
                    },
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                          "total_tokens": 13},
            }

        with patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, _ = await agent_loop(
                [{"role": "user", "content": "写引言"}],
                profile=NATIVE_PROFILE, deadline=Deadline(30),
                on_delta=on_delta, on_event=on_event,
            )

        self.assertEqual(answer, "一、引言大纲")
        # 逐字流：三片原样透出，没有被攒成一坨
        self.assertEqual(deltas, ["一、", "引言", "大纲"])
        # ⚠️ 核心回归：思考区**只有**原生推理，正文一个字都没漏进来。
        # 用全等而非「不含某片段」——推理文本里本来就可能自然出现正文里的词
        # （这里的「引言」就是），只有全等才是真正的判据。
        reasoning = "".join(p for k, p in events if k == "reasoning_delta")
        self.assertEqual(reasoning, "用户要写引言，信息够了。")

    async def test_long_body_not_duplicated_into_reasoning(self):
        """_PREVIEW_BUDGET 那条在双通道下会稳定复制正文开头，这里守住。"""
        events = []
        body = "正文内容。" * 300          # 远超 600 字预算

        async def on_delta(text):
            pass

        async def on_event(kind, payload):
            events.append((kind, payload))

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            await on_reasoning_delta("短推理")
            await on_delta(body)
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": body,
                                "reasoning_content": "短推理"},
                }],
                "usage": {},
            }

        with patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, _ = await agent_loop(
                [{"role": "user", "content": "写全文"}],
                profile=NATIVE_PROFILE, deadline=Deadline(30),
                on_delta=on_delta, on_event=on_event,
            )

        self.assertEqual(answer, body)
        reasoning = "".join(p for k, p in events if k == "reasoning_delta")
        self.assertEqual(reasoning, "短推理")
        self.assertNotIn("正文内容", reasoning)

    async def test_stray_marker_in_content_is_stripped_not_split(self):
        """模型照抄了标记：删掉它，但**标记之前的正文一个字都不能丢**。

        ⚠️ 这条专防「双通道下误用 split_text」——那会把标记之前的正文整段
        当推理丢弃，用户的回答直接少一截。
        """
        deltas = []

        async def on_delta(text):
            deltas.append(text)

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            for piece in ["开头正文", MARKER, "结尾正文"]:
                await on_delta(piece)
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"role": "assistant",
                                "content": f"开头正文{MARKER}结尾正文"},
                }],
                "usage": {},
            }

        with patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, _ = await agent_loop(
                [{"role": "user", "content": "写点东西"}],
                profile=NATIVE_PROFILE, deadline=Deadline(30), on_delta=on_delta,
            )

        self.assertEqual(answer, "开头正文结尾正文")
        self.assertNotIn(MARKER, "".join(deltas))
        self.assertEqual("".join(deltas), "开头正文结尾正文")

    async def test_reasoning_content_returned_to_upstream_with_tools(self):
        """带 tools 时 reasoning_content 必须原样回传，否则官方 API 返回 400。

        同时验中间轮的 content（过场话）走思考区、不进最终答案。
        """
        events = []
        seen_history = []

        async def on_delta(text):
            pass

        async def on_event(kind, payload):
            events.append((kind, payload))

        calls = 0

        async def fake_call(messages, tools_spec, profile, deadline, params=None,
                            on_delta=None, on_tool_delta=None,
                            on_reasoning_delta=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                await on_reasoning_delta("需要先加载文档工具")
                await on_tool_delta()
                return {
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant", "content": "",
                            "reasoning_content": "需要先加载文档工具",
                            "tool_calls": [{
                                "id": "call-1", "type": "function",
                                "function": {
                                    "name": tools.TOOL_LOADER_NAME,
                                    "arguments": json.dumps({"groups": ["documents"]}),
                                },
                            }],
                        },
                    }],
                    "usage": {},
                }
            seen_history.extend(messages)
            await on_delta("最终回答")
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "最终回答",
                                "reasoning_content": "工具已就绪"},
                }],
                "usage": {},
            }

        with patch("src.app.call_llm_streaming", new=fake_call):
            answer, _, _ = await agent_loop(
                [{"role": "user", "content": "帮我生成文档"}],
                profile=NATIVE_PROFILE, deadline=Deadline(30),
                on_delta=on_delta, on_event=on_event,
            )

        self.assertEqual(answer, "最终回答")
        assistant_turn = next(m for m in seen_history
                              if m.get("role") == "assistant" and m.get("tool_calls"))
        self.assertEqual(assistant_turn["reasoning_content"], "需要先加载文档工具")
        reasoning = "".join(p for k, p in events if k == "reasoning_delta")
        self.assertIn("需要先加载文档工具", reasoning)
        self.assertNotIn("最终回答", reasoning)


if __name__ == "__main__":
    unittest.main()
