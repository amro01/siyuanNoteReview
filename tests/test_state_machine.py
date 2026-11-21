# -*- coding: utf-8 -*-
import unittest
from datetime import date, timedelta

import config
from parser import (
    RESULT_CALC,
    RESULT_CONCEPT,
    RESULT_CORRECT,
    RESULT_READING,
    RESULT_THINKING,
    PracticeRecord,
    compute_state,
)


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


def records(*results, start=date(2026, 1, 1)):
    out = []
    for i, result in enumerate(results):
        out.append(PracticeRecord(start + timedelta(days=i), result,
                                  "录入" if i == 0 else "练习"))
    return out


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        make_config()

    def test_concept_resets_to_stage0_and_cools_two_days(self):
        state = compute_state(records(RESULT_THINKING, RESULT_CORRECT, RESULT_CONCEPT), "困难")
        self.assertEqual(state.stage, 0)
        self.assertEqual(state.major_drops, 1)
        self.assertEqual(state.cooldown_days, 2)
        self.assertFalse(state.pure_slip)

    def test_thinking_resets_to_stage0_and_cools_one_day(self):
        state = compute_state(records(RESULT_CALC, RESULT_CORRECT, RESULT_THINKING), "基础")
        self.assertEqual(state.stage, 0)
        self.assertEqual(state.major_drops, 1)
        self.assertEqual(state.cooldown_days, 1)

    def test_initial_entry_is_stage0_without_drop_count(self):
        state = compute_state(records(RESULT_CONCEPT), "易错")
        self.assertEqual(state.stage, 0)
        self.assertEqual(state.major_drops, 0)
        self.assertEqual(state.initial_result, RESULT_CONCEPT)
        self.assertFalse(state.pure_slip)

    def test_pure_slip_fast_track_graduates_in_two_corrects(self):
        state = compute_state(records(RESULT_CALC, RESULT_CORRECT, RESULT_CORRECT), "困难")
        self.assertEqual(state.stage, 3)
        self.assertTrue(state.pure_slip)
        self.assertEqual(state.major_drops, 0)

    def test_soft_slip_freezes_stage_and_cools_three_days(self):
        state = compute_state(records(RESULT_THINKING, RESULT_CORRECT, RESULT_READING), "易错")
        self.assertEqual(state.stage, 1)
        self.assertEqual(state.cooldown_days, 3)
        self.assertEqual(state.consecutive_correct, 0)

    def test_two_consecutive_soft_slips_demote_one_stage(self):
        state = compute_state(
            records(RESULT_THINKING, RESULT_CORRECT, RESULT_READING, RESULT_READING),
            "易错",
        )
        self.assertEqual(state.stage, 0)
        self.assertEqual(state.soft_demotions, 1)
        self.assertEqual(state.cooldown_days, 3)

    def test_three_soft_slips_in_same_stage_demote_without_consecutive(self):
        state = compute_state(
            records(
                RESULT_THINKING,
                RESULT_CORRECT,   # Stage 1
                RESULT_CORRECT,   # Stage 2
                RESULT_READING,   # 同 Stage 第 1 次
                RESULT_CORRECT,
                RESULT_READING,   # 同 Stage 第 2 次
                RESULT_CORRECT,
                RESULT_READING,   # 同 Stage 第 3 次 → 降级
            ),
            "易错",
        )
        self.assertEqual(state.stage, 1)
        self.assertEqual(state.soft_demotions, 1)
        self.assertEqual(state.soft_slips, 3)

    def test_stage2_soft_slip_cannot_graduate(self):
        state = compute_state(
            records(RESULT_THINKING, RESULT_CORRECT, RESULT_CORRECT, RESULT_READING),
            "易错",
        )
        self.assertEqual(state.stage, 2)
        self.assertIsNone(state.graduation_date)

    def test_base_graduates_after_two_correct(self):
        state = compute_state(records(RESULT_THINKING, RESULT_CORRECT, RESULT_CORRECT), "基础")
        self.assertEqual(state.stage, 3)
        self.assertEqual(state.graduation_date, date(2026, 1, 3))

    def test_easy_and_hard_require_three_correct(self):
        for cat in ("易错", "困难"):
            state = compute_state(
                records(RESULT_THINKING, RESULT_CORRECT, RESULT_CORRECT), cat)
            self.assertEqual(state.stage, 2, cat)
            self.assertIsNone(state.graduation_date)

    def test_stage2_correct_cools_seven_days(self):
        state = compute_state(records(RESULT_THINKING, RESULT_CORRECT), "易错")
        self.assertEqual(state.stage, 1)
        self.assertEqual(state.cooldown_days, 4)
        state = compute_state(
            records(RESULT_THINKING, RESULT_CORRECT, RESULT_CORRECT), "困难")
        self.assertEqual(state.stage, 2)
        self.assertEqual(state.cooldown_days, 7)


if __name__ == "__main__":
    unittest.main()
