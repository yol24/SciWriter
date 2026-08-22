import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import tools


class GenerateFileOverwriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.registry_snapshot = list(tools.tool_registry)
        tools.tool_registry.clear()
        tools._register_builtin()
        tools.begin_request()
        self.generate_file = next(
            item["handler"] for item in tools.tool_registry
            if item["name"] == "generate_file"
        )

    def tearDown(self):
        tools.pop_produced_files()
        tools.tool_registry[:] = self.registry_snapshot

    @staticmethod
    def _fake_docx(markdown, lang="auto", template=None):
        del lang, template
        return markdown.encode("utf-8")

    async def test_second_create_is_rejected_without_changing_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(tools, "FILES_DIR", Path(tmpdir)), \
                patch.object(tools.DG, "render_docx", side_effect=self._fake_docx):
            first = await self.generate_file({
                "filename": "paper.docx",
                "markdown": "# Introduction\nfirst chunk",
                "mode": "create",
            })
            produced = tools._PRODUCED_FILES.get()
            disk_path = Path(tmpdir) / produced[0]["disk_name"]
            original_bytes = disk_path.read_bytes()

            second = await self.generate_file({
                "filename": "paper.docx",
                "markdown": "# Conference\nlast chunk",
                "mode": "create",
            })

            self.assertIn("拒绝覆盖", second)
            self.assertIn("mode=append", second)
            self.assertEqual(disk_path.read_bytes(), original_bytes)
            self.assertEqual(tools._DOCS.get()["paper.docx"]["md"],
                             "# Introduction\nfirst chunk")
            self.assertEqual(len(produced), 1)
            self.assertIn("已生成文件", first)

    async def test_omitted_mode_is_rejected_but_append_still_updates_file(self):
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(tools, "FILES_DIR", Path(tmpdir)), \
                patch.object(tools.DG, "render_docx", side_effect=self._fake_docx):
            await self.generate_file({
                "filename": "paper.docx",
                "markdown": "# Introduction\nfirst chunk",
                "mode": "create",
            })
            produced = tools._PRODUCED_FILES.get()
            disk_path = Path(tmpdir) / produced[0]["disk_name"]

            rejected = await self.generate_file({
                "filename": "paper.docx",
                "markdown": "# Conference\nlast chunk",
            })
            self.assertIn("拒绝覆盖", rejected)

            appended = await self.generate_file({
                "filename": "paper.docx",
                "markdown": "# Conference\nlast chunk",
                "mode": "append",
            })

            expected = (
                "# Introduction\nfirst chunk\n\n"
                "# Conference\nlast chunk"
            )
            self.assertEqual(disk_path.read_text(encoding="utf-8"), expected)
            self.assertEqual(tools._DOCS.get()["paper.docx"]["md"], expected)
            self.assertIn("本次追加", appended)
            self.assertEqual(len(produced), 1)


if __name__ == "__main__":
    unittest.main()
