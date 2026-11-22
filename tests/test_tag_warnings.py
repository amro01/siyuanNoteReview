# -*- coding: utf-8 -*-
import io
import unittest
from contextlib import redirect_stdout
from datetime import date
from unittest.mock import patch

import config
import main as main_module
import report
from parser import (
    RESULT_CALC,
    RESULT_CONCEPT,
    RESULT_CORRECT,
    RESULT_READING,
    RESULT_THINKING,
    build_question_profile,
    match_standard_result,
    parse_practice_table_with_warnings,
)

TODAY = date(2026, 11, 21)
HEADER = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
"""


def make_config(**kwargs):
    cfg = config.Config(
        siyuan_url="http://127.0.0.1:6806",
        api_token="token",
        notebook_id="nb",
        siyuan_data_path="/tmp",
        target_folders=["DS0001"],
        report_enabled=True,
        report_doc_id="report-id",
        report_doc_title="错题进度追踪",
        **kwargs,
    )
    config.set_config(cfg)
    return cfg


class StrictTagParsingTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def test_invalid_typos_are_not_silently_normalized(self):
        self.assertIsNone(match_standard_result("#粗心#"))
        self.assertIsNone(match_standard_result("#概念不清#"))
        self.assertEqual(match_standard_result("#概念生疏#"), RESULT_CONCEPT)
        self.assertEqual(match_standard_result("#读题错误# #计算错误#"), RESULT_READING)

    def test_illegal_tags_produce_structured_warnings_and_fallback(self):
        md = HEADER + (
            "|录入||-|-1|-1|思路|\n"
            "|练习|2026年11月1日|1|-1|-1|#粗心#|\n"
            "|练习|2026年11月2日|-1|-1|-1|#概念不清#|\n"
        )
        records, warnings = parse_practice_table_with_warnings(
            md, doc_id="doc1", doc_title="DS0001/01 基础 粗心题")

        self.assertEqual([r.result for r in records],
                         [RESULT_THINKING, RESULT_CORRECT, RESULT_THINKING])
        self.assertEqual(len(warnings), 2)

        first, second = warnings
        self.assertEqual(first.doc_id, "doc1")
        self.assertEqual(first.doc_title, "DS0001/01 基础 粗心题")
        self.assertEqual(first.line_no, 4)
        self.assertEqual(first.practice_date, date(2026, 11, 1))
        self.assertEqual(first.raw_text, "粗心")
        self.assertEqual(first.fallback_result, RESULT_CORRECT)
        self.assertTrue(first.counted)
        self.assertIn("[WARNING]", first.format_console())
        self.assertIn("((doc1))", first.format_console())
        self.assertIn("第 4 行", first.format_console())

        self.assertEqual(second.raw_text, "概念不清")
        self.assertEqual(second.fallback_result, RESULT_THINKING)
        self.assertTrue(second.counted)

    def test_line_number_is_absolute_in_document(self):
        md = "# 题目\n\n> 1 + 1 = ?\n\n" + HEADER + (
            "|录入||-|-1|-1|思路|\n"
            "|练习|2026年11月1日|1|-1|-1|#粗心#|\n"
        )
        _, warnings = parse_practice_table_with_warnings(md)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].line_no, 8)

    def test_zero_third_column_is_a_valid_legacy_fallback(self):
        md = HEADER + "|练习|2026年11月3日|0|-1|-1|#粗心#|\n"
        records, warnings = parse_practice_table_with_warnings(md)
        self.assertEqual([r.result for r in records], [RESULT_CALC])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].fallback_result, RESULT_CALC)
        self.assertTrue(warnings[0].counted)

    def test_invalid_tag_without_valid_third_column_skips_row_loudly(self):
        md = HEADER + (
            "|录入||-|-1|-1|思路|\n"
            "|练习|2026年11月4日|未知|-1|-1|#粗心#|\n"
            "|练习|2026年11月5日||-1|-1|#概念不清#|\n"
        )
        records, warnings = parse_practice_table_with_warnings(
            md, doc_id="doc2", doc_title="DS0001/02 基础 缺列题")

        # 录入行保留；两条非法标签且无合法第 3 列的行被跳过。
        self.assertEqual(len(records), 1)
        self.assertEqual(len(warnings), 2)
        for warning in warnings:
            self.assertFalse(warning.counted)
            self.assertIsNone(warning.fallback_result)
            self.assertIn("该行未计入状态机", warning.format_console())
        self.assertEqual([w.line_no for w in warnings], [4, 5])

    def test_invalid_entry_row_is_not_defaulted_to_thinking(self):
        md = HEADER + "|录入||-|-1|-1|#粗心#|\n"
        records, warnings = parse_practice_table_with_warnings(md)
        self.assertEqual(records, [])
        self.assertEqual(len(warnings), 1)
        self.assertFalse(warnings[0].counted)


class TagWarningReportTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def _profile(self):
        md = HEADER + (
            "|录入||-|-1|-1|思路|\n"
            "|练习|2026年11月1日|1|-1|-1|#粗心#|\n"
        )
        return build_question_profile(
            "doc1", "DS0001/01 基础 粗心题", md, today=TODAY)

    def test_report_has_top_warning_section_with_doc_link(self):
        profile = self._profile()
        self.assertEqual(len(profile.tag_warnings), 1)
        md = report.build_report_markdown([profile], today=TODAY)

        warning_pos = md.index("## 0. 异常标签待修正")
        section_one_pos = md.index("## 1. 题库状态快照")
        self.assertLess(warning_pos, section_one_pos)
        self.assertIn("((doc1))", md)
        self.assertIn("2026-11-01 / 第 4 行", md)
        self.assertIn("`粗心`", md)
        self.assertIn("已回退第 3 列 → 正确", md)

    def test_no_warning_section_when_all_tags_are_standard(self):
        md = HEADER + (
            "|录入||-|-1|-1|思路|\n"
            "|练习|2026年11月1日|1|-1|-1|#正确#|\n"
        )
        profile = build_question_profile(
            "doc2", "DS0001/02 基础 标准题", md, today=TODAY)
        self.assertEqual(profile.tag_warnings, ())
        report_md = report.build_report_markdown([profile], today=TODAY)
        self.assertNotIn("异常标签待修正", report_md)
        self.assertIn("## 1. 题库状态快照", report_md)


class MainWarningOutputTests(unittest.TestCase):
    def test_collect_documents_prints_warning_details(self):
        cfg = make_config()
        md = HEADER + (
            "|录入||-|-1|-1|思路|\n"
            "|练习|2026年11月1日|1|-1|-1|#粗心#|\n"
        )
        stdout = io.StringIO()
        with patch("main.resolve_siyuan_base", return_value="http://127.0.0.1:6806"), \
                patch("main.find_target_dirs",
                      return_value=[{"name": "DS0001", "id": "dir", "hpath": "/DS0001"}]), \
                patch("main.list_sy_files_in_dir",
                      return_value=[("第1题", "doc1", "20261101000000")]), \
                patch("main.get_doc_title", return_value="DS0001/01 基础 粗心题"), \
                patch("main.get_block_kramdown", return_value=md), \
                redirect_stdout(stdout):
            profiles = main_module.collect_documents(cfg, today=TODAY)

        self.assertEqual(len(profiles), 1)
        output = stdout.getvalue()
        self.assertIn("[WARNING]", output)
        self.assertIn("((doc1))", output)
        self.assertIn("粗心", output)
        self.assertIn("第 4 行", output)


if __name__ == "__main__":
    unittest.main()
