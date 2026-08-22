import io
import unittest

from docx import Document
from docx.oxml.ns import qn

from src import docgen


def run_hint(run) -> str | None:
    rpr = run._element.rPr
    if rpr is None or rpr.rFonts is None:
        return None
    return rpr.rFonts.get(qn("w:hint"))


class DocxTypographyTests(unittest.TestCase):
    def test_possessive_apostrophe_is_correct_inside_chinese_line(self):
        text = "【麦克斯韦方程组（Maxwell's equations）】"

        self.assertEqual(
            docgen.normalize_quotes(text, "zh"),
            "【麦克斯韦方程组（Maxwell’s equations）】",
        )

    def test_existing_wrong_left_apostrophe_is_repaired(self):
        text = "【麦克斯韦方程组（Maxwell‘s equations）】"

        self.assertEqual(
            docgen.normalize_quotes(text, "zh"),
            "【麦克斯韦方程组（Maxwell’s equations）】",
        )

    def test_chinese_single_quotes_and_latin_apostrophe_coexist(self):
        text = "本文称其为'统一场'，并讨论 Faraday's law。"

        self.assertEqual(
            docgen.normalize_quotes(text, "zh"),
            "本文称其为‘统一场’，并讨论 Faraday’s law。",
        )

    def test_latin_apostrophe_uses_halfwidth_font_slot_inside_chinese_line(self):
        data = docgen.render_docx(
            "【麦克斯韦方程组（Maxwell's equations）】",
            lang="zh",
        )
        runs = Document(io.BytesIO(data)).paragraphs[0].runs
        latin_run = next(run for run in runs if "Maxwell’s equations" in run.text)

        self.assertIsNone(run_hint(latin_run))

    def test_english_quotes_are_halfwidth_but_chinese_quotes_remain_fullwidth(self):
        data = docgen.render_docx(
            "中文术语'统一场'与英文术语\"Maxwell's equations\"并列。",
            lang="zh",
        )
        runs = Document(io.BytesIO(data)).paragraphs[0].runs
        chinese_quote_run = next(run for run in runs if "‘统一场’" in run.text)
        english_quote_run = next(run for run in runs if "“Maxwell’s equations”" in run.text)

        self.assertEqual(run_hint(chinese_quote_run), "eastAsia")
        self.assertIsNone(run_hint(english_quote_run))

    def test_mixed_chinese_quote_pair_does_not_get_mismatched_widths(self):
        data = docgen.render_docx("术语'中文 Maxwell'保持中文引号。", lang="zh")
        runs = Document(io.BytesIO(data)).paragraphs[0].runs
        opening = next(run for run in runs if "‘中文" in run.text)
        closing = next(run for run in runs if "’" in run.text)

        self.assertEqual(run_hint(opening), "eastAsia")
        self.assertEqual(run_hint(closing), "eastAsia")

    def test_chinese_quotes_can_contain_an_english_apostrophe(self):
        data = docgen.render_docx(
            "术语'中文 Maxwell's equations'保持中文引号。",
            lang="zh",
        )
        runs = Document(io.BytesIO(data)).paragraphs[0].runs
        opening = next(run for run in runs if "‘" in run.text)
        right_marks = [run for run in runs if "’" in run.text]
        apostrophe = next(run for run in runs if "Maxwell’s equations" in run.text)
        closing = next(run for run in right_marks if run is not apostrophe)

        self.assertEqual(len(right_marks), 2)
        self.assertEqual(run_hint(opening), "eastAsia")
        self.assertEqual(run_hint(closing), "eastAsia")
        self.assertIsNone(run_hint(apostrophe))


if __name__ == "__main__":
    unittest.main()
