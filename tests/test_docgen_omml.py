import io
import unittest
import zipfile
from xml.etree import ElementTree

from docx import Document

from src import docgen


def document_xml(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return package.read("word/document.xml").decode("utf-8")


def omml_elements(xml: str, local_name: str):
    namespace = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    return ElementTree.fromstring(xml).findall(f".//{{{namespace}}}{local_name}")


class DocxOmmlTests(unittest.TestCase):
    def test_inline_and_display_latex_become_native_omml(self):
        markdown = (
            "质能关系为 $E=mc^2$。\n"
            "$$\n"
            r"\frac{-b\pm\sqrt{b^2-4ac}}{2a}" "\n"
            "$$"
        )

        data = docgen.render_docx(markdown, lang="zh")
        xml = document_xml(data)

        self.assertEqual(len(omml_elements(xml, "oMath")), 2)
        self.assertEqual(len(omml_elements(xml, "oMathPara")), 1)
        self.assertIn("<m:f>", xml)
        self.assertIn("<m:rad>", xml)
        self.assertIn("<m:sSup>", xml)
        self.assertNotIn("$E=mc^2$", xml)
        self.assertNotIn(r"\frac", xml)
        Document(io.BytesIO(data))  # python-docx 仍能正常重开包

    def test_unicode_chemistry_scripts_remain_text_runs_beside_omml(self):
        data = docgen.render_docx(
            "CO₂ 的电流密度满足 $j=I/A$，单位为 mA cm⁻²。", lang="zh")
        xml = document_xml(data)
        doc = Document(io.BytesIO(data))
        runs = [run for paragraph in doc.paragraphs for run in paragraph.runs]

        self.assertEqual(len(omml_elements(xml, "oMath")), 1)
        self.assertTrue(any(run.text == "2" and run.font.subscript for run in runs))
        self.assertTrue(any(run.text == "-2" and run.font.superscript for run in runs))
        self.assertIn("CO", "".join(run.text for run in runs))
        self.assertIn("mA cm", "".join(run.text for run in runs))

    def test_inline_code_and_currency_are_not_misread_as_math(self):
        data = docgen.render_docx(
            "代码 `$x^2$` 保持原样；价格从 $100 到 $200。", lang="zh")
        xml = document_xml(data)

        self.assertEqual(len(omml_elements(xml, "oMath")), 0)
        self.assertIn("$x^2$", xml)
        self.assertIn("$100", xml)
        self.assertIn("$200", xml)

    def test_single_line_display_math_is_supported(self):
        data = docgen.render_docx(
            r"$$\sum_{i=1}^{n}x_i$$", lang="en")
        xml = document_xml(data)

        self.assertEqual(len(omml_elements(xml, "oMathPara")), 1)
        self.assertIn("<m:nary>", xml)

    def test_formulas_work_inside_heading_and_list_paragraphs(self):
        data = docgen.render_docx(
            "# 模型 $E=mc^2$\n" + r"- 约束 $x_i\geq 0$", lang="zh")
        xml = document_xml(data)

        self.assertEqual(len(omml_elements(xml, "oMath")), 2)
        self.assertIn("Heading1", xml)

    def test_symbol_table_variables_become_omml_without_touching_unicode_units(self):
        markdown = (
            "| 符号 | 含义 | 单位 |\n"
            "| --- | --- | --- |\n"
            "| $E$ | 电场强度 | V m⁻¹ |\n"
            r"| $\varepsilon_0$ | 真空介电常数 | F m⁻¹ |"
        )

        data = docgen.render_docx(markdown, lang="zh")
        xml = document_xml(data)
        doc = Document(io.BytesIO(data))
        runs = [run for paragraph in doc.paragraphs for run in paragraph.runs]

        self.assertEqual(len(omml_elements(xml, "oMath")), 2)
        self.assertNotIn("$E$", xml)
        self.assertNotIn(r"$\varepsilon_0$", xml)
        self.assertTrue(any(run.text == "-1" and run.font.superscript for run in runs))

    def test_unclosed_display_math_fails_instead_of_silently_degrading(self):
        with self.assertRaisesRegex(docgen.FormulaConversionError, "缺少闭合"):
            docgen.render_docx("$$\nx^2", lang="en")


if __name__ == "__main__":
    unittest.main()
