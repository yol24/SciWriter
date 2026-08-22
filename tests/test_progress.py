import unittest

from src import progress


class GenerateFileProgressTests(unittest.TestCase):
    def test_generate_file_shows_received_mode(self):
        summary = progress.describe_call("generate_file", {
            "filename": "paper.docx",
            "mode": "append",
            "lang": "zh",
        })

        self.assertEqual(
            summary,
            '生成文档：paper.docx（实际 mode="append"，zh）',
        )

    def test_generate_file_preserves_smart_quotes_in_received_mode(self):
        summary = progress.describe_call("generate_file", {
            "filename": "paper.docx",
            "mode": "“append”",
        })

        self.assertIn('实际 mode="“append”"', summary)

    def test_generate_file_marks_omitted_mode(self):
        summary = progress.describe_call("generate_file", {
            "filename": "paper.docx",
        })

        self.assertIn("实际 mode=<未提供>", summary)


if __name__ == "__main__":
    unittest.main()
