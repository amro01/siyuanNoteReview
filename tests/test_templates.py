# -*- coding: utf-8 -*-
import unittest
from datetime import date

import config
from parser import (
    RESULT_CALC,
    RESULT_CONCEPT,
    RESULT_CORRECT,
    RESULT_READING,
    RESULT_THINKING,
    clean_result_cell,
    normalize_result,
    format_question_title,
    parse_document_title,
    parse_latest_date,
    parse_practice_table,
    parse_practice_table_with_warnings,
)


OLD_TEMPLATE = """||录入与练习日期|对错|积分|总积分|
| ------| ----------------| ------| ------| --------|
|录入||-|-1|-1|
|练习|2026年4月10日|1|-1|-1|
|练习|2026年4月12日|0|0|0|
|练习|||||
"""

NEW_TEMPLATE = """||录入与练习日期|对错|积分|总积分|错误类型|
| ------| ----------------| ------| ------| --------| ----------|
|录入||-|-1|-1|\u200b<span data-type="tag">思路</span>\u200b|
|练习|2026年4月10日|1|-1|-1|\u200b<span data-type="tag">读题错误</span>\u200b|
|练习|2026年4月12日|1|-1|-1|\u200b<span data-type="tag">概念生疏</span>\u200b|
|练习||||||
"""


def make_config(**kwargs):
    cfg = config.Config(
        siyuan_url="http://127.0.0.1:6806",
        api_token="token",
        notebook_id="nb",
        siyuan_data_path="/tmp",
        target_folders=["DS0001"],
        **kwargs,
    )
    config.set_config(cfg)
    return cfg


class TitleParsingTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def test_new_title_without_trailing_score(self):
        parsed = parse_document_title("22 易错 空间站徽章")
        self.assertEqual(parsed.number, "22")
        self.assertEqual(parsed.category, "易错")
        self.assertEqual(parsed.description, "空间站徽章")

    def test_old_title_with_score_and_tag(self):
        parsed = parse_document_title("DS0048/07 易错 #价钱问题 1")
        self.assertEqual(parsed.number, "07")
        self.assertEqual(parsed.category, "易错")
        self.assertEqual(parsed.description, "#价钱问题")

    def test_title_category_fallback(self):
        self.assertEqual(parse_document_title("无编号 困难 图形").category, "困难")
        self.assertEqual(parse_document_title("纯描述").category, "基础")

    def test_display_title_keeps_parent_code_only_when_present(self):
        self.assertEqual(format_question_title("DS0048/22 易错 空间站徽章"), "DS0048: 22")
        self.assertEqual(format_question_title("22 易错 空间站徽章"), "22")


class ResultNormalizationTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def test_span_and_zero_width_are_stripped(self):
        raw = "\u200b<span data-type=\"tag\">思路</span>\u200b"
        self.assertEqual(clean_result_cell(raw), "思路")
        self.assertEqual(normalize_result(raw), RESULT_THINKING)

    def test_numeric_mapping(self):
        self.assertEqual(normalize_result("1"), RESULT_CORRECT)
        self.assertEqual(normalize_result("-1"), RESULT_THINKING)
        self.assertEqual(normalize_result("0"), RESULT_CALC)

    def test_multiple_tags_use_severity_priority(self):
        self.assertEqual(normalize_result("#读题错误# #概念生疏#"), RESULT_CONCEPT)
        self.assertEqual(normalize_result("#计算错误# #思路#"), RESULT_THINKING)

    def test_blank_placeholders(self):
        for blank in ("", None, "-", "—", "\u200b"):
            self.assertIsNone(normalize_result(blank))


class PracticeTableTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def test_old_five_column_template(self):
        records = parse_practice_table(OLD_TEMPLATE)
        self.assertEqual([r.result for r in records],
                         [RESULT_THINKING, RESULT_CORRECT, RESULT_CALC])
        self.assertEqual(records[0].kind, "录入")
        # 空白占位行被跳过
        self.assertEqual(len(records), 3)
        # 旧解析函数仍可用
        self.assertEqual(parse_latest_date(OLD_TEMPLATE).date(), date(2026, 4, 12))

    def test_new_six_column_template_and_sixth_priority(self):
        records = parse_practice_table(NEW_TEMPLATE)
        self.assertEqual([r.result for r in records],
                         [RESULT_THINKING, RESULT_READING, RESULT_CONCEPT])
        self.assertEqual(records[1].date, date(2026, 4, 10))

    def test_sixth_column_overrides_nonempty_third_column(self):
        md = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
|录入||-|-1|-1|思路|
|练习|2026年4月10日|1|-1|-1|计算错误|
"""
        records = parse_practice_table(md)
        self.assertEqual(records[1].result, RESULT_CALC)

    def test_empty_sixth_column_falls_back_to_third(self):
        md = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
|录入||-|-1|-1|思路|
|练习|2026年4月10日|0|-1|-1||
"""
        records = parse_practice_table(md)
        self.assertEqual(records[1].result, RESULT_CALC)

    def test_unrecognized_sixth_column_falls_back_to_valid_third(self):
        md = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
|录入||-|-1|-1|思路|
|练习|2026年4月10日|1|-1|-1|未分类|
"""
        records, warnings = parse_practice_table_with_warnings(md)
        # v3.1：非法标签告警 + 第 3 列合法数字回退，整行不丢失。
        self.assertEqual([r.result for r in records],
                         [RESULT_THINKING, RESULT_CORRECT])
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].counted)
        self.assertEqual(warnings[0].raw_text, "未分类")

    def test_entry_row_defaults_to_thinking_and_uses_created_date(self):
        md = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
|录入||-|-1|-1||
|练习|2026年4月10日|1|-1|-1|正确|
"""
        records = parse_practice_table(md, created_date="2026-04-01")
        self.assertEqual(records[0].result, RESULT_THINKING)
        self.assertEqual(records[0].date, date(2026, 4, 10))  # 最早练习日期优先

    def test_entry_blank_date_and_no_practice_uses_created(self):
        md = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
|录入||-|-1|-1||
"""
        records = parse_practice_table(md, created_date="20260401")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].date, date(2026, 4, 1))


if __name__ == "__main__":
    unittest.main()
