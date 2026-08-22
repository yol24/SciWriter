"""收尾轮里「写成正文的工具调用」必须被拦掉（回归）。

背景见 CLAUDE.md「收尾轮不带 tools，伪工具调用是死文本」。
线上日志 e1b1a79c804e：round 11 之后进收尾，模型继续按分章节奏「调用」
generate_file，整段 Methods 连同 `｜｜DSML｜｜` 外壳原样进了正文区，
而 docx 里一个字都没多——因为收尾调用传的是 `tools=[]`，没有任何东西
会执行它。

⚠️ 用例里的外壳取自**真实日志**，包括全角竖线 U+FF5C 和弯引号——
模型吐的是 `name=“filename”` 而不是 `name="filename"`。用 ASCII 引号
自造的样例测不出这个（正则若只认 `"` 会全部漏过）。
"""

import unittest

from src.thinksplit import (
    PseudoCallGate,
    extract_pseudo_write_files,
    strip_pseudo_tool_calls,
)

# 真实外壳：全角竖线，不是 ASCII 竖线
_B = "｜｜DSML｜｜"

REAL_LEAK = (
    "开始撰写并分章生成 Word 文档。先建立文档，写入标题与摘要。"
    f"<{_B}tool_calls>\n"
    f"<{_B}invoke name=“generate_file”>\n"
    f"<{_B}parameter name=“filename” string=“true”>Ag1_OD-Cu.docx</{_B}parameter>\n"
    f"<{_B}parameter name=“mode” string=“true”>append</{_B}parameter>\n"
    f"<{_B}parameter name=“lang” string=“true”>en</{_B}parameter>\n"
    f"<{_B}parameter name=“markdown” string=“true”>## Methods\n\n"
    f"Catalyst synthesis. Porous oxide-derived Cu was prepared.</{_B}parameter>\n"
    f"</{_B}invoke>\n"
    f"</{_B}tool_calls>"
)

REAL_TEX_LEAK = (
    "LaTeX 文件已生成，请查收附件。"
    f"<{_B}tool_calls>\n"
    f"<{_B}invoke name=“write_file”>\n"
    f"<{_B}parameter name=“filename” string=“true”>main.tex</{_B}parameter>\n"
    f"<{_B}parameter name=“content” string=“true”>"
    r"\documentclass{article}" "\n"
    r"\begin{document}Hello\end{document}"
    f"</{_B}parameter>\n"
    f"</{_B}invoke>\n"
    f"</{_B}tool_calls>"
)


class StripPseudoToolCallsTests(unittest.TestCase):
    """非流式路径。"""

    def test_shell_removed_markdown_kept(self):
        out = strip_pseudo_tool_calls(REAL_LEAK)
        self.assertNotIn("DSML", out)
        self.assertNotIn("tool_calls", out)
        self.assertNotIn("invoke name", out)
        # 外层 `</…tool_calls>` 曾因非贪婪匹配漏在正文里
        self.assertNotIn(">", out.replace("-", ""))
        # 正文要保住
        self.assertIn("## Methods", out)
        self.assertIn("Catalyst synthesis", out)
        self.assertTrue(out.startswith("开始撰写"))

    def test_non_content_params_dropped(self):
        """只捞 markdown，filename/mode/lang 这些不该出现在正文里。"""
        out = strip_pseudo_tool_calls(REAL_LEAK)
        for noise in ("Ag1_OD-Cu.docx", "append", "string=", "lang"):
            self.assertNotIn(noise, out)

    def test_plain_prose_untouched(self):
        """普通正文一个字都不能改——含裸 `<`、`>` 的也一样。"""
        for txt in (
            "Hello world.",
            "若 a<b 且 c>d 则成立。",
            "Use the <code> element.",
            "## Results\n\nFE reached 68.3% at -1.05 V vs. RHE.",
            "",
        ):
            self.assertEqual(strip_pseudo_tool_calls(txt), txt)

    def test_never_raises(self):
        """纯展示/清洗路径，任何输入都不许抛。"""
        for junk in ("<", "<<<>>>", "<invoke name=", "<tool_calls>" * 50):
            strip_pseudo_tool_calls(junk)

    def test_complete_pseudo_write_file_can_be_recovered(self):
        calls = extract_pseudo_write_files(REAL_TEX_LEAK)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["filename"], "main.tex")
        self.assertIn(r"\documentclass{article}", calls[0]["content"])

    def test_truncated_pseudo_write_file_is_not_recovered(self):
        truncated = REAL_TEX_LEAK[:REAL_TEX_LEAK.index(r"\end{document}")]

        self.assertEqual(extract_pseudo_write_files(truncated), [])


class PseudoCallGateTests(unittest.TestCase):
    """流式路径：逐字喂，结果必须与非流式一致。"""

    @staticmethod
    def _run(text):
        g = PseudoCallGate()
        return "".join(g.feed(c) for c in text) + g.close()

    def test_streaming_matches_non_streaming(self):
        got = self._run(REAL_LEAK)
        self.assertNotIn("DSML", got)
        self.assertIn("## Methods", got)
        self.assertTrue(got.startswith("开始撰写"))

    def test_prose_streams_verbatim(self):
        """正常正文必须原样直通，否则逐字流就被这道闸门毁了。"""
        for txt in ("Hello world.", "5 < 6 and 7 > 2", "见 <b> 标签"):
            self.assertEqual(self._run(txt), txt)

    def test_truncated_block_salvages_body(self):
        """流在块中间断掉：外壳不能漏，已写出的正文要捞回来。"""
        cut = REAL_LEAK[:REAL_LEAK.index("Catalyst") + 20]
        got = self._run(cut)
        self.assertNotIn("DSML", got)
        self.assertIn("Catalyst", got)

    def test_prefix_prose_never_lost(self):
        """块之前的正文一个字都不能丢，哪怕块永远不闭合。

        底线与 ThinkSplitter「没标记就当全是正文」一致：
        宁可漏一次拦截，不可吞一段回答。
        """
        got = self._run("重要结论在此。<tool_calls> 然后再也没有闭合")
        self.assertIn("重要结论在此。", got)


if __name__ == "__main__":
    unittest.main()
