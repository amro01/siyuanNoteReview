# -*- coding: utf-8 -*-
import os
import shutil
import tempfile
import unittest

import config
import renderer
from parser import QuestionItem, _IMAGE_SIZE_CACHE

try:
    from PIL import Image
    _HAS_TEST_PIL = True
except ImportError:
    _HAS_TEST_PIL = False


def make_item(doc_id, title, text="", images=None):
    return QuestionItem(doc_id, title, "基础", None, text, images or [], "")


@unittest.skipUnless(renderer._HAS_WEASYPRINT and _HAS_TEST_PIL,
                     "需要 WeasyPrint 与 Pillow")
class RendererLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="review_render_")
        os.makedirs(os.path.join(self.tmpdir, "assets"), exist_ok=True)
        cfg = config.Config(
            siyuan_url="http://127.0.0.1:6806",
            api_token="token",
            notebook_id="nb",
            siyuan_data_path=self.tmpdir,
            target_folders=["DS0053"],
        )
        config.set_config(cfg)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        _IMAGE_SIZE_CACHE.clear()

    def _make_image(self, name, width, height):
        path = os.path.join(self.tmpdir, "assets", name)
        Image.new("RGB", (width, height), "white").save(path)
        return f"/assets/{name}"

    def _fit_practice(self, items):
        captured = {}

        def build(state):
            captured["state"] = state
            return renderer.generate_html_practice(
                items, "2026-12-15 10:00", "DS0053", state)

        doc, state = renderer.fit_document(build)
        points = renderer._collect_anchor_points(doc)
        return doc, state, points, build(state)

    def _assert_intact_on_one_page(self, state, points, key):
        start = points.get(key)
        end = points.get(state.end_keys[key])
        self.assertIsNotNone(start)
        self.assertIsNotNone(end)
        self.assertEqual(start[0], end[0])
        slop = state.bottom_slop.get(key, 0.0) + state.pads.get(key, 0.0)
        self.assertLessEqual(
            end[1] + slop, renderer.PAGE_CONTENT_BOTTOM_PX + 1.0)

    def test_layout_error_contains_unit_identity_and_measurements(self):
        state = renderer.LayoutState()
        item = make_item(
            "doc-q17", "/DS0053 多位数/17 基础 读数", "题干")
        state.units["q-1"] = renderer._unit_info(1, "q-1", item)
        state.measured_heights["q-1"] = 1280.4

        message = renderer._format_layout_error(state, ["q-1"])
        self.assertNotIn("未知题目", message)
        self.assertIn("第 1 题", message)
        self.assertIn("DS0053: 17", message)
        self.assertIn("/DS0053 多位数/17 基础 读数", message)
        self.assertIn("doc-q17", message)
        self.assertIn("1280.4px", message)
        self.assertIn(f"{renderer.PAGE_CONTENT_HEIGHT_PX:.1f}px", message)

        # 即使调用方没传 key，也必须回退到已记录题目而不是“未知题目”。
        fallback = renderer._format_layout_error(state, [])
        self.assertIn("第 1 题", fallback)
        self.assertNotIn("未知题目", fallback)

    def test_compact_row_pads_converge_and_equalize_bottoms(self):
        tall = make_item(
            "doc-tall", "/DS0053 多位数/01 基础 高图", "",
            [self._make_image("tall.png", 400, 500)])
        short = make_item(
            "doc-short", "/DS0053 多位数/02 基础 矮图", "",
            [self._make_image("short.png", 400, 200)])

        doc, state, points, html = self._fit_practice([tall, short])

        self.assertEqual(len(state.rows), 1)
        left, right = state.rows[0]
        self.assertIsNotNone(right)
        self.assertTrue(any(pad > 0 for pad in state.pads.values()))
        self.assertEqual(state.allow_split, set())
        self.assertEqual(len(doc.pages), 1)
        self.assertIn('class="compact-row"', html)

        left_bottom = points[f"{left}-end"][1] + state.pads.get(left, 0.0)
        right_bottom = points[f"{right}-end"][1] + state.pads.get(right, 0.0)
        self.assertAlmostEqual(left_bottom, right_bottom, delta=1.0)
        self._assert_intact_on_one_page(state, points, left)
        self._assert_intact_on_one_page(state, points, right)

    def test_long_compact_text_degrades_to_full_width(self):
        # 仅 4 个非空行 → is_compact_item 判为半栏；但半栏下换行后极高。
        text = "\n".join(["甲乙丙丁" * 30] * 4)
        item = make_item("doc-long", "/DS0053 多位数/03 基础 长文本", text)

        _doc, state, points, html = self._fit_practice([item])

        self.assertIn("q-1", state.force_full)
        self.assertFalse(state.is_compact["q-1"])
        self.assertNotIn("q-1", state.allow_split)
        self.assertIn('<div class="full-width">', html)
        self.assertNotIn('class="compact-row"', html)
        self._assert_intact_on_one_page(state, points, "q-1")

    def test_large_answer_spacer_is_compressed_to_fit(self):
        # 6 行长段落（通栏）在满额作答留白下超过一页，压缩 spacer 后应完整落单页。
        text = "\n".join(["甲乙丙丁" * 50] * 6)
        item = make_item("doc-spacer", "/DS0053 多位数/04 基础 大留白", text)

        _doc, state, points, _html = self._fit_practice([item])

        self.assertLess(state.spacer_scales.get("q-1", 1.0), 1.0)
        self.assertNotIn("q-1", state.allow_split)
        self._assert_intact_on_one_page(state, points, "q-1")

    def test_ultra_tall_image_shrinks_without_enlarging_and_fits(self):
        tall_image = self._make_image("vertical.png", 800, 4000)
        text = "\n".join(["题目说明" * 10] * 8)
        item = make_item("doc-img", "/DS0053 多位数/05 基础 超高竖图",
                         text, [tall_image])

        _doc, state, points, html = self._fit_practice([item])

        self.assertIn("q-1", state.force_full)
        self.assertLess(
            state.image_caps["q-1"], renderer.INITIAL_IMAGE_MAX_HEIGHT_PX)
        self.assertGreaterEqual(
            state.image_caps["q-1"], renderer.MIN_IMAGE_MAX_HEIGHT_PX)
        self.assertNotIn("q-1", state.allow_split)
        # 自然宽度 800px @192dpi = 400 CSS px，只缩不放。
        self.assertIn("min(100%, 400px)", html)
        self.assertIn("height: auto", html)
        self._assert_intact_on_one_page(state, points, "q-1")

    def test_extreme_tall_question_allows_split_but_normal_card_stays_intact(self):
        huge_text = "\n".join(["超长题干内容" * 60] * 120)
        extreme = make_item(
            "doc-extreme", "/DS0053 多位数/06 基础 极端题", huge_text)
        normal = make_item(
            "doc-normal", "/DS0053 多位数/07 基础 正常题", "1 + 1 = ?")
        items = [extreme, normal]
        captured = {}

        def build(state):
            captured["state"] = state
            return renderer.generate_html_practice(
                items, "2026-12-15 10:00", "DS0053", state)

        pdf_path = os.path.join(self.tmpdir, "practice.pdf")
        ok, message = renderer.compile_with_layout(build, pdf_path)
        state = captured["state"]

        self.assertTrue(ok, message)
        self.assertTrue(os.path.isfile(pdf_path))
        self.assertIn("✅ PDF 生成成功", message)
        self.assertIn("⚠️", message)
        self.assertIn("跨页拆分", message)
        self.assertIn("DS0053: 06", message)
        self.assertIn("doc-extreme", message)

        extreme_key = next(
            key for key, info in state.units.items()
            if info.doc_id == "doc-extreme")
        normal_key = next(
            key for key, info in state.units.items()
            if info.doc_id == "doc-normal")
        self.assertIn(extreme_key, state.allow_split)
        self.assertIn(extreme_key, state.dense)
        self.assertEqual(state.spacer_scales.get(extreme_key), 0.0)
        self.assertNotIn(normal_key, state.allow_split)
        self.assertEqual(len(state.warnings), 1)
        self.assertIn("卡片高度", state.warnings[0])
        self.assertIn("单页可用高度", state.warnings[0])

        final_html = build(state)
        self.assertIn('question-card dense allow-split', final_html)
        self.assertIn(".question-card.allow-split", final_html)

        # 常规题在兜底题之后仍完整落在单页内。
        doc = renderer.HTML(string=final_html).render()
        points = renderer._collect_anchor_points(doc)
        self._assert_intact_on_one_page(state, points, normal_key)


if __name__ == "__main__":
    unittest.main()
