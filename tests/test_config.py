# -*- coding: utf-8 -*-
import contextlib
import dataclasses
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import config as config_module
import siyuan_api
from config import CONFIG_KEY_TO_FIELD, Config, load_config

EXAMPLE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config.json.example",
)


def write_config(payload):
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


BASE = {
    "SIYUAN_URL": "http://127.0.0.1:6806",
    "API_TOKEN": "token",
    "NOTEBOOK_ID": "nb",
    "SIYUAN_DATA_PATH": "/tmp",
    "TARGET_FOLDERS": ["DS0001"],
}


class ConfigLoadTests(unittest.TestCase):
    def tearDown(self):
        for path in getattr(self, "_paths", []):
            try:
                os.unlink(path)
            except OSError:
                pass

    def _load(self, payload):
        path = write_config(payload)
        self._paths = getattr(self, "_paths", []) + [path]
        return load_config(path)

    def test_new_state_and_report_keys_are_loaded(self):
        cfg = self._load(dict(
            BASE,
            MIN_PAGES=2,
            MAX_PAGES=5,
            COOLDOWN_CONCEPT=9,
            COOLDOWN_THINKING=8,
            COOLDOWN_SOFT=7,
            COOLDOWN_STAGE0_TO_1=6,
            COOLDOWN_STAGE1_TO_2=5,
            SOFT_SLIP_CONSECUTIVE_DEMOTE=4,
            SOFT_SLIP_STAGE_DEMOTE=3,
            GRADUATE_BASE_CORRECT=2,
            GRADUATE_EASY_CORRECT=4,
            GRADUATE_HARD_CORRECT=5,
            GRADUATE_PURE_SLIP_CORRECT=1,
            STUBBORN_MAJOR_WEIGHT=2.5,
            STUBBORN_SOFT_WEIGHT=0.5,
            STAGE0_HEAVY_DROP_THRESHOLD=1,
            STAGE0_MAX_CONSECUTIVE=3,
            REPORT_ENABLED="true",
            REPORT_DOC_ID="rid",
            REPORT_NOTEBOOK_ID="nb",
            REPORT_DOC_TITLE="进度",
            REPORT_RECENT_DAYS=10,
            REPORT_TOP_N=5,
            REPORT_FUTURE_DAYS=3,
        ))
        self.assertEqual((cfg.min_pages, cfg.max_pages), (2, 5))
        self.assertEqual(cfg.cooldown_concept, 9)
        self.assertEqual(cfg.cooldown_thinking, 8)
        self.assertEqual(cfg.cooldown_soft, 7)
        self.assertEqual(cfg.cooldown_stage0_to_1, 6)
        self.assertEqual(cfg.cooldown_stage1_to_2, 5)
        self.assertEqual(cfg.soft_slip_consecutive_demote, 4)
        self.assertEqual(cfg.soft_slip_stage_demote, 3)
        self.assertEqual(cfg.graduate_easy_correct, 4)
        self.assertEqual(cfg.graduate_hard_correct, 5)
        self.assertEqual(cfg.graduate_pure_slip_correct, 1)
        self.assertAlmostEqual(cfg.stubborn_major_weight, 2.5)
        self.assertAlmostEqual(cfg.stubborn_soft_weight, 0.5)
        self.assertEqual(cfg.stage0_heavy_drop_threshold, 1)
        self.assertEqual(cfg.stage0_max_consecutive, 3)
        self.assertTrue(cfg.report_enabled)
        self.assertEqual((cfg.report_doc_id, cfg.report_doc_title), ("rid", "进度"))
        self.assertEqual((cfg.report_recent_days, cfg.report_top_n,
                          cfg.report_future_days), (10, 5, 3))

    def test_old_config_is_still_accepted_without_new_keys(self):
        cfg = self._load(dict(
            BASE,
            SCORE_THRESHOLD=3,
            EXCLUDE_RECENT_DAYS=1,
        ))
        self.assertEqual(cfg.score_threshold, 3)
        self.assertEqual(cfg.exclude_recent_days, 1)
        self.assertEqual(cfg.cooldown_concept, 2)
        self.assertFalse(cfg.report_enabled)

    def test_config_key_map_covers_every_config_field(self):
        self.assertEqual(
            set(CONFIG_KEY_TO_FIELD.values()),
            {field.name for field in dataclasses.fields(Config)},
        )

    def test_example_keys_and_values_reach_config(self):
        """config.json.example 的每个键都必须落到 Config 字段，不能静默丢失。"""
        with open(EXAMPLE_PATH, encoding="utf-8") as f:
            payload = json.load(f)

        self.assertLessEqual(set(payload), set(CONFIG_KEY_TO_FIELD))

        # 改成与默认值不同的哨兵值，否则“键被忽略、回退默认值”也能通过。
        for index, key in enumerate(payload):
            original = payload[key]
            if key == "SIYUAN_HOST_MODE":
                payload[key] = "fixed"
            elif isinstance(original, bool):
                payload[key] = not original
            elif isinstance(original, list):
                payload[key] = ["ZZ9999"]
            elif isinstance(original, float):
                payload[key] = 7.25 + index
            elif isinstance(original, int):
                payload[key] = 100 + index
            else:
                payload[key] = f"x_{key.lower()}"

        cfg = self._load(payload)
        for key, field in CONFIG_KEY_TO_FIELD.items():
            if key not in payload:
                continue
            expected = payload[key]
            if isinstance(expected, float):
                expected = float(expected)
            elif isinstance(expected, int) and not isinstance(expected, bool):
                expected = int(expected)
            actual = getattr(cfg, field)
            self.assertEqual(actual, expected, msg=f"{key} 未读取到 {field}")

    def test_placeholder_and_legacy_token_keys_fail_before_network(self):
        cases = {
            "占位符 API_TOKEN": dict(BASE, API_TOKEN="YOUR_API_TOKEN"),
            "空 API_TOKEN": dict(BASE, API_TOKEN="   "),
            "旧键 TOKEN": {k: v for k, v in BASE.items() if k != "API_TOKEN"} | {
                "TOKEN": "siyuan_token_2026",
            },
        }
        for name, payload in cases.items():
            with self.subTest(name), contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(SystemExit):
                self._load(payload)

    def test_example_token_reaches_authorization_header(self):
        """经 config → siyuan_api 发出的请求头必须携带 example 的 API_TOKEN。"""
        token = "wire_token_123"
        with open(EXAMPLE_PATH, encoding="utf-8") as f:
            payload = json.load(f)
        payload["API_TOKEN"] = f"  {token}  "
        cfg = self._load(payload)

        class FakeResponse:
            status_code = 200
            text = '{"code": 0, "data": {}}'

            def json(self):
                return {"code": 0, "data": {}}

        config_module.set_config(cfg)
        try:
            with mock.patch.object(
                    siyuan_api, "get_siyuan_base", return_value="http://127.0.0.1:6806"
            ), mock.patch.object(
                    siyuan_api.SESSION, "post", return_value=FakeResponse()
            ) as post:
                result = siyuan_api.call_api("/api/notebook/lsNotebooks")
        finally:
            config_module.reset_config()

        self.assertEqual(result.get("code"), 0)
        sent_headers = post.call_args.kwargs["headers"]
        self.assertEqual(sent_headers["Authorization"], f"Token {token}")


if __name__ == "__main__":
    unittest.main()
