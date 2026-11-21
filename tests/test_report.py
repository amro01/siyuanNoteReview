# -*- coding: utf-8 -*-
import unittest
from datetime import date, timedelta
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
    PracticeRecord,
    QuestionProfile,
    classify_document,
    compute_state,
)

TODAY = date(2026, 11, 21)
QUESTION_MD = """||录入与练习日期|对错|积分|总积分|错误类型|
| --- | --- | --- | --- | --- | --- |
|录入||-|-1|-1|思路|
|练习|2026年11月1日|1|-1|-1|正确|

# 题目

> 1 + 1 = ?

## 答案

> 2
"""


def make_config(**kwargs):
    opts = dict(report_enabled=True, report_doc_id="report-id",
                report_doc_title="错题进度追踪")
    opts.update(kwargs)
    cfg = config.Config(
        siyuan_url="http://127.0.0.1:6806",
        api_token="token",
        notebook_id="nb",
        siyuan_data_path="/tmp",
        target_folders=["DS0001"],
        **opts,
    )
    config.set_config(cfg)
    return cfg


def records(*results, start):
    out = []
    for i, result in enumerate(results):
        out.append(PracticeRecord(start + timedelta(days=i), result,
                                  "录入" if i == 0 else "练习"))
    return out


def make_profile(doc_id, title, recs):
    category = classify_document(title)
    state = compute_state(recs, category)
    return QuestionProfile(doc_id, title, category, tuple(recs), state)


class ReportMarkdownTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def test_markdown_contains_snapshot_due_distribution_and_red_list(self):
        profiles = [
            make_profile("p1", "01 基础 巩固中",
                         records(RESULT_THINKING, RESULT_READING,
                                 start=TODAY - timedelta(days=10))),
            make_profile("p2", "02 基础 已毕业",
                         records(RESULT_CALC, RESULT_CORRECT, RESULT_CORRECT,
                                 start=TODAY - timedelta(days=20))),
            make_profile("p3", "03 易错 顽固题",
                         records(RESULT_CONCEPT, RESULT_THINKING,
                                 start=TODAY - timedelta(days=30))),
        ]
        md = report.build_report_markdown(profiles, today=TODAY)
        self.assertIn("## 1. 题库状态快照", md)
        self.assertIn("| 基础 |", md)
        self.assertIn("已毕业", md)
        self.assertIn("## 2. 未来 7 天到期预测", md)
        self.assertIn("## 3. 错因构成与演变趋势", md)
        self.assertIn("读题错误：", md)
        self.assertIn("## 4. 顽固题红榜", md)
        self.assertIn("((p3))", md)
        self.assertIn("概念生疏 → 思路", md)


class ReportWriteTests(unittest.TestCase):
    def test_update_existing_document(self):
        cfg = make_config()
        profiles = [make_profile("p1", "01 基础 题",
                                 records(RESULT_CALC, RESULT_CORRECT,
                                         start=TODAY - timedelta(days=10)))]
        with patch("report.update_doc_markdown", return_value=True) as upd:
            ok, msg = report.write_report(profiles, cfg, today=TODAY)
        self.assertTrue(ok)
        self.assertIn("报表已全量更新", msg)
        upd.assert_called_once()
        self.assertEqual(upd.call_args.args[0], "report-id")
        self.assertIn("# 错题进度追踪", upd.call_args.args[1])

    def test_create_when_title_not_found(self):
        cfg = make_config(report_doc_id="", report_notebook_id="nb")
        profiles = [make_profile("p1", "01 基础 题",
                                 records(RESULT_CALC, RESULT_CORRECT,
                                         start=TODAY - timedelta(days=10)))]
        with patch("report.find_doc_by_title", return_value=None), \
                patch("report.create_doc_with_md", return_value="new-id") as create:
            ok, msg = report.write_report(profiles, cfg, today=TODAY)
        self.assertTrue(ok)
        self.assertIn("报表已创建", msg)
        create.assert_called_once()
        self.assertEqual(create.call_args.args[:2], ("nb", "错题进度追踪"))

    def test_write_exception_is_isolated(self):
        cfg = make_config()
        profiles = [make_profile("p1", "01 基础 题",
                                 records(RESULT_CALC, RESULT_CORRECT,
                                         start=TODAY - timedelta(days=10)))]
        with patch("report.update_doc_markdown", side_effect=RuntimeError("boom")):
            ok, msg = report.write_report(profiles, cfg, today=TODAY)
        self.assertFalse(ok)
        self.assertIn("已跳过，不影响出卷", msg)

    def test_unconfigured_report_is_skipped(self):
        cfg = make_config(report_doc_id="", report_notebook_id="")
        ok, msg = report.write_report([], cfg, today=TODAY)
        self.assertFalse(ok)
        self.assertIn("报表未配置目标", msg)

    def test_report_isolation_by_id_and_title(self):
        cfg = make_config(report_doc_id="report-id", report_doc_title="错题进度追踪")
        self.assertTrue(report.is_report_document(cfg, "report-id", "任意标题"))
        self.assertTrue(report.is_report_document(cfg, "other", "DS0001/错题进度追踪"))
        self.assertFalse(report.is_report_document(cfg, "other", "DS0001/01 基础 题"))


class MainFlowIsolationTests(unittest.TestCase):
    def test_report_failure_does_not_stop_pdf_generation(self):
        from parser import QuestionItem

        cfg = make_config()
        profile = make_profile("p1", "01 基础 题",
                               records(RESULT_CALC, RESULT_CORRECT,
                                       start=TODAY - timedelta(days=10)))
        item = QuestionItem("p1", "DS0001/01 基础 题", "基础", None,
                            "1 + 1 = ?", [], "## 答案\n\n> 2\n")
        with patch("main.config_module.load_config", return_value=cfg), \
                patch("main.config_module.set_config", return_value=cfg), \
                patch("main.reset_resolved_base"), \
                patch("main.collect_documents", return_value=[profile]), \
                patch("main.select_questions", return_value=[item]), \
                patch("main.write_report", return_value=(False, "报表写入异常")), \
                patch("main.compile_with_layout", return_value=(True, "ok")) as compile_mock:
            main_module.main()
        self.assertEqual(compile_mock.call_count, 2)


class ScanIsolationTests(unittest.TestCase):
    def test_collect_documents_never_returns_report_doc(self):
        cfg = make_config(report_doc_id="report-id", report_doc_title="错题进度追踪")
        with patch("main.resolve_siyuan_base", return_value="http://127.0.0.1:6806"), \
                patch("main.find_target_dirs",
                      return_value=[{"name": "DS0001", "id": "dir", "hpath": "/DS0001"}]), \
                patch("main.list_sy_files_in_dir", return_value=[
                    ("报表", "report-id", "20261101000000"),
                    ("错题进度追踪", "title-id", "20261101000000"),
                    ("第1题", "qid", "20261101000000"),
                ]), \
                patch("main.get_doc_title", side_effect=lambda doc_id: {
                    "report-id": "DS0001/报表",
                    "title-id": "DS0001/错题进度追踪",
                    "qid": "DS0001/01 基础 题",
                }[doc_id]), \
                patch("main.get_block_kramdown", return_value=QUESTION_MD):
            profiles = main_module.collect_documents(cfg, today=TODAY)
        self.assertEqual([p.doc_id for p in profiles], ["qid"])


if __name__ == "__main__":
    unittest.main()
