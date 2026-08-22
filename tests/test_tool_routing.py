import json
import unittest

from src import tools


class ToolRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tools.tool_registry.clear()
        tools._register_builtin()
        tools._register_skills()

    def test_every_builtin_and_skill_tool_has_a_group(self):
        unmapped = [name for name in tools.get_tool_names() if tools._tool_group(name) is None]
        self.assertEqual(unmapped, [])

    def test_daily_chat_only_gets_loader(self):
        messages = [{"role": "user", "content": "你好，请简单介绍一下自己"}]
        groups = tools.infer_initial_tool_groups(messages)
        self.assertEqual(groups, set())
        specs = tools.build_tool_specs(
            tools.tool_names_for_groups(groups), include_loader=True)
        self.assertEqual([s["function"]["name"] for s in specs], [tools.TOOL_LOADER_NAME])

    def test_writing_gets_skill_and_readiness_tools(self):
        messages = [{"role": "user", "content": "请润色这段论文引言"}]
        groups = tools.infer_initial_tool_groups(messages)
        self.assertTrue({"skills", "readiness"} <= groups)
        names = tools.tool_names_for_groups(groups)
        self.assertIn("use_skill", names)
        self.assertIn("check_readiness", names)

    def test_research_gets_compact_search_not_all_tools(self):
        messages = [{"role": "user", "content": "请检索2024年以来的代表性论文"}]
        groups = tools.infer_initial_tool_groups(messages)
        self.assertIn("literature_search", groups)
        names = tools.tool_names_for_groups(groups)
        self.assertIn("search_paper_smart", names)
        self.assertNotIn("generate_file", names)

    def test_document_request_gets_output_tools(self):
        messages = [{"role": "user", "content": "请把论文导出为docx文件"}]
        groups = tools.infer_initial_tool_groups(messages)
        self.assertTrue({"skills", "readiness", "documents"} <= groups)
        names = tools.tool_names_for_groups(groups)
        self.assertTrue({"write_file", "generate_file"} <= names)

    def test_tex_output_request_gets_write_file_tool(self):
        messages = [{"role": "user", "content": "请生成一个可下载的 main.tex 文件"}]

        groups = tools.infer_initial_tool_groups(messages)
        names = tools.tool_names_for_groups(groups)

        self.assertIn("documents", groups)
        self.assertIn("write_file", names)
        self.assertTrue(tools.request_wants_tex_output(messages))

    def test_reading_an_uploaded_tex_does_not_imply_output(self):
        messages = [{"role": "user", "content": "请分析我上传的 .tex 文件"}]

        self.assertFalse(tools.request_wants_tex_output(messages))

    def test_tex_failure_report_does_not_imply_a_new_output_request(self):
        messages = [{
            "role": "user",
            "content": "清小搭有时说 tex 文件已生成，但并没有实际附件",
        }]

        self.assertFalse(tools.request_wants_tex_output(messages))

    def test_only_latest_user_turn_controls_tex_output_requirement(self):
        messages = [
            {"role": "user", "content": "请生成 main.tex 文件"},
            {"role": "assistant", "content": "已经处理。"},
            {"role": "user", "content": "解释一下第二节的思路"},
        ]

        self.assertFalse(tools.request_wants_tex_output(messages))

    def test_tex_output_requirement_survives_plan_confirmation(self):
        messages = [
            {"role": "user", "content": "请把论文生成 main.tex 文件"},
            {"role": "assistant", "content": "产出计划：LaTeX。是否按此执行？"},
            {"role": "user", "content": "确认，按此执行"},
        ]

        self.assertTrue(tools.request_wants_tex_output(messages))

    def test_generate_file_requires_explicit_mode(self):
        spec = next(
            item["spec"] for item in tools.tool_registry
            if item["name"] == "generate_file"
        )
        parameters = spec["function"]["parameters"]

        self.assertIn("mode", parameters["required"])
        self.assertEqual(
            parameters["properties"]["mode"]["enum"],
            ["create", "append"],
        )

    def test_generate_file_teaches_omml_without_replacing_unicode_chemistry(self):
        spec = next(
            item["spec"] for item in tools.tool_registry
            if item["name"] == "generate_file"
        )
        description = spec["function"]["parameters"]["properties"]["markdown"]["description"]

        self.assertIn("Word 原生公式", description)
        self.assertIn("$...$", description)
        self.assertIn("符号说明", description)
        self.assertIn("每个数学变量", description)
        self.assertIn("CO₂", description)
        self.assertIn("Unicode 上下标", description)

    def test_write_file_explicitly_supports_latex_sources(self):
        spec = next(
            item["spec"] for item in tools.tool_registry
            if item["name"] == "write_file"
        )
        description = spec["function"]["description"]

        self.assertIn("tex/bib", description)
        self.assertIn("必须用本工具实际写盘", description)

    def test_loader_all_preserves_every_registered_handler(self):
        active = set()
        result = tools.describe_loaded_tool_groups(["all"], active)
        self.assertEqual(active, set(tools.get_tool_names()))
        self.assertIn("已加载", result)

    def test_progressive_schema_is_smaller_and_excludes_skill_body(self):
        all_specs = tools.build_tool_specs()
        initial_specs = tools.build_tool_specs(set(), include_loader=True)
        all_json = json.dumps(all_specs, ensure_ascii=False)
        initial_json = json.dumps(initial_specs, ensure_ascii=False)
        self.assertLess(len(initial_json), len(all_json))
        self.assertNotIn("动笔前必须确认的四件事", all_json)


if __name__ == "__main__":
    unittest.main()
