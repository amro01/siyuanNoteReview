# -*- coding: utf-8 -*-
import unittest
from datetime import date, timedelta

import config
from parser import (
    RESULT_CALC,
    RESULT_CONCEPT,
    RESULT_CORRECT,
    RESULT_THINKING,
    PracticeRecord,
    QuestionProfile,
    classify_document,
    compute_state,
    select_questions,
)

PRACTICE_MD = """# 题目

> 1 + 1 = ?

## 答案

> 2
"""

TODAY = date(2026, 11, 21)


def make_config(**kwargs):
    opts = dict(min_pages=1, max_pages=99)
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
    return QuestionProfile(doc_id, title, category, tuple(recs), state, md=PRACTICE_MD)


class SelectionTests(unittest.TestCase):
    def test_cooldown_skips_recent_practice(self):
        make_config()
        cooling = make_profile(
            "cool", "01 基础 冷却题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=3)),
        )
        due = make_profile(
            "due", "02 基础 到期题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        self.assertEqual(cooling.state.stage, 1)
        self.assertEqual(cooling.state.last_date, TODAY - timedelta(days=2))
        selected = select_questions([cooling, due], today=TODAY)
        self.assertEqual([it.doc_id for it in selected], ["due"])

    def test_higher_overdue_selects_first(self):
        make_config()
        older = make_profile(
            "older", "01 基础 旧题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=30)),
        )
        newer = make_profile(
            "newer", "02 基础 新题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        selected = select_questions([newer, older], today=TODAY)
        self.assertEqual([it.doc_id for it in selected], ["older", "newer"])

    def test_graduated_never_selected(self):
        make_config(graduate_base_correct=2)
        graduated = make_profile(
            "grad", "01 基础 已毕业",
            records(RESULT_THINKING, RESULT_CORRECT, RESULT_CORRECT,
                    start=TODAY - timedelta(days=30)),
        )
        self.assertEqual(graduated.state.stage, 3)
        self.assertEqual(select_questions([graduated], today=TODAY), [])

    def test_hard_pool_is_not_used_when_base_is_enough(self):
        make_config(min_pages=1)
        base = make_profile(
            "base", "01 基础 够页",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        hard = make_profile(
            "hard", "02 困难 兜底",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        selected = select_questions([base, hard], today=TODAY)
        self.assertEqual([it.doc_id for it in selected], ["base"])

    def test_hard_pool_fills_when_base_and_easy_exhausted(self):
        make_config(min_pages=1)
        hard = make_profile(
            "hard", "01 困难 兜底",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        selected = select_questions([hard], today=TODAY)
        self.assertEqual([it.doc_id for it in selected], ["hard"])

    def test_heavy_stage0_is_interleaved_with_consolidation(self):
        make_config(stage0_max_consecutive=2)
        heavy_titles = ["01 基础 重a", "02 基础 重b", "03 基础 重c"]
        profiles = []
        for idx, title in enumerate(heavy_titles):
            profiles.append(make_profile(
                f"heavy{idx}", title,
                records(RESULT_THINKING, RESULT_CONCEPT, start=TODAY - timedelta(days=20)),
            ))
        profiles.append(make_profile(
            "consolidate", "04 基础 巩固",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=20)),
        ))
        selected = select_questions(profiles, today=TODAY)
        ids = [it.doc_id for it in selected]
        # 前两道高跌落题之后插入 Stage 1 巩固题，再继续。
        self.assertEqual(ids[:3], ["heavy0", "heavy1", "consolidate"])
        self.assertEqual(ids[3], "heavy2")

    def test_pool_order_is_base_then_easy(self):
        make_config()
        easy = make_profile(
            "easy", "01 易错 易错题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        base = make_profile(
            "base", "02 基础 基础题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        selected = select_questions([easy, base], today=TODAY)
        self.assertEqual([it.doc_id for it in selected], ["base", "easy"])

    def test_report_document_is_excluded_from_selection(self):
        make_config(report_doc_title="错题进度追踪")
        report_profile = make_profile(
            "report", "错题进度追踪",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        base = make_profile(
            "base", "01 基础 正常题",
            records(RESULT_CALC, RESULT_CORRECT, start=TODAY - timedelta(days=10)),
        )
        selected = select_questions([report_profile, base], today=TODAY)
        self.assertEqual([it.doc_id for it in selected], ["base"])


if __name__ == "__main__":
    unittest.main()
