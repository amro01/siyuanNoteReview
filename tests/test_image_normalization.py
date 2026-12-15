# -*- coding: utf-8 -*-
import os
import shutil
import tempfile
import unittest

from PIL import Image, ImageDraw

import config
import image_analysis
import parser
import renderer


def make_config(tmpdir, **kwargs):
    cfg = config.Config(
        siyuan_url="http://127.0.0.1:6806",
        api_token="token",
        notebook_id="nb",
        siyuan_data_path=tmpdir,
        target_folders=["DS0053"],
        **kwargs,
    )
    config.set_config(cfg)
    return cfg


def draw_blocks(draw, x0, y0, cols, rows, block_w, block_h, gap):
    for row in range(rows):
        for col in range(cols):
            x = x0 + col * (block_w + gap)
            y = y0 + row * (block_h + gap)
            draw.rectangle([x, y, x + block_w - 1, y + block_h - 1], fill="black")


class ImageNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="img_norm_")
        os.makedirs(os.path.join(self.tmpdir, "assets"), exist_ok=True)
        self.cache_dir = os.path.join(self.tmpdir, "render_cache", "crops")
        self._old_cache_dir = image_analysis.CROP_CACHE_DIR
        image_analysis.CROP_CACHE_DIR = self.cache_dir
        make_config(self.tmpdir)
        parser.clear_image_caches()

    def tearDown(self):
        image_analysis.CROP_CACHE_DIR = self._old_cache_dir
        parser.clear_image_caches()
        config.reset_config()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_block_image(self, name, block_w, block_h, cols, rows,
                          margins=(0, 0, 0, 0), gap=None):
        left, top, right, bottom = margins
        if gap is None:
            gap = max(8, block_h // 2)
        content_w = cols * block_w + (cols - 1) * gap
        content_h = rows * block_h + (rows - 1) * gap
        w = left + content_w + right
        h = top + content_h + bottom
        img = Image.new("RGB", (w, h), "white")
        draw = ImageDraw.Draw(img)
        draw_blocks(draw, left, top, cols, rows, block_w, block_h, gap)
        path = os.path.join(self.tmpdir, "assets", name)
        img.save(path)
        return f"/assets/{name}", (w, h)

    def test_high_and_low_dpi_text_converge_to_same_printed_height(self):
        # 2x 高分辨率大字图（40px 字高）与 1x 小字图（20px 字高）按比例缩放
        # 两者都应统一到 13pt 目标墨迹高度（约 14.21 CSS px）
        high_path, _ = self._make_block_image(
            "high.png", 24, 40, 16, 2, margins=(10, 10, 10, 10))
        low_path, _ = self._make_block_image(
            "low.png", 12, 20, 16, 2, margins=(5, 5, 5, 5))

        high = parser.get_image_metrics(high_path)
        low = parser.get_image_metrics(low_path)
        self.assertIsNotNone(high)
        self.assertIsNotNone(low)
        self.assertTrue(high.confident, high)
        self.assertTrue(low.confident, low)
        self.assertAlmostEqual(high.text_height_px, 40.0, delta=1.0)
        self.assertAlmostEqual(low.text_height_px, 20.0, delta=1.0)

        high_printed = high.text_height_px * high.scale_css_per_px
        low_printed = low.text_height_px * low.scale_css_per_px
        target_pt = config.DEFAULT_IMAGE_TARGET_TEXT_PT
        target = (target_pt * 96.0 / 72.0) * image_analysis.INK_HEIGHT_RATIO
        self.assertAlmostEqual(high_printed, low_printed, delta=0.3)
        self.assertAlmostEqual(high_printed, target, delta=0.1)
        # 目标墨迹高度约 3.6~3.8mm（13.5~14.3 CSS px）
        self.assertAlmostEqual(target * 25.4 / 96.0, 3.76, delta=0.2)
        self.assertLess(high.scale_factor, 0.8)
        self.assertGreater(low.scale_factor, 1.0)

    def test_low_dpi_small_text_uses_relaxed_upper_scale_bound(self):
        # 16px 小字图：按 13pt 目标需要 1.78x，但受 1.55x 温和放大上限保护。
        path, _ = self._make_block_image(
            "tiny.png", 8, 16, 14, 2, margins=(6, 6, 6, 6))
        metrics = parser.get_image_metrics(path)
        self.assertIsNotNone(metrics)
        self.assertTrue(metrics.confident, metrics)
        self.assertAlmostEqual(metrics.text_height_px, 16.0, delta=1.0)
        self.assertAlmostEqual(
            metrics.scale_factor, image_analysis.MAX_TEXT_SCALE_FACTOR, delta=0.01)

    def test_pure_geometry_falls_back_to_default_2x(self):
        # 只有 3 个几何对象，有效字符样本不足 → 低置信度回退 2x。
        img = Image.new("RGB", (400, 300), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle([40, 40, 100, 100], fill="black")
        draw.ellipse([160, 60, 240, 140], fill="black")
        draw.polygon([(280, 220), (350, 120), (370, 240)], fill="black")
        path = os.path.join(self.tmpdir, "assets", "geometry.png")
        img.save(path)

        metrics = parser.get_image_metrics("/assets/geometry.png")
        self.assertIsNotNone(metrics)
        self.assertFalse(metrics.confident)
        self.assertTrue(metrics.fallback)
        # 无充分文字样本 → 倍率回退 1.0（默认 2x）；外围白边裁切仍独立生效。
        self.assertEqual(metrics.scale_factor, 1.0)
        self.assertAlmostEqual(
            metrics.natural_width_px, metrics.cropped_size[0] * 0.5, delta=0.01)

    def test_normal_text_height_but_wide_image_becomes_full_width(self):
        wide_path, _ = self._make_block_image(
            "wide.png", 22, 24, 30, 2, margins=(8, 8, 8, 8))
        narrow_path, _ = self._make_block_image(
            "narrow.png", 22, 24, 8, 2, margins=(8, 8, 8, 8))

        wide_item = parser.QuestionItem(
            "doc-wide", "/DS0053 多位数/01 基础 宽图", "基础", None, "",
            [wide_path], "")
        narrow_item = parser.QuestionItem(
            "doc-narrow", "/DS0053 多位数/02 基础 窄图", "基础", None, "",
            [narrow_path], "")

        self.assertFalse(parser.is_compact_item(wide_item))
        self.assertTrue(parser.is_compact_item(narrow_item))

        state = renderer.LayoutState()
        html = renderer.generate_html_practice(
            [wide_item], "2026-12-15 10:00", "DS0053", state)
        self.assertIn("q-1", state.force_full)
        self.assertFalse(state.is_compact["q-1"])
        self.assertIn('<div class="full-width">', html)
        self.assertNotIn('class="compact-row"', html)

    def test_auto_crop_trims_white_margins_without_touching_original(self):
        path, original_size = self._make_block_image(
            "margins.png", 18, 26, 10, 2, margins=(25, 12, 60, 34))
        phys = os.path.join(self.tmpdir, "assets", "margins.png")
        with open(phys, "rb") as f:
            original_bytes = f.read()
        original_mtime = os.stat(phys).st_mtime_ns

        metrics = parser.get_image_metrics(path)
        self.assertIsNotNone(metrics)
        self.assertIsNotNone(metrics.crop_box)
        self.assertEqual(metrics.original_size, original_size)
        # 四边保留 3px 安全余量：x0=25-3, y0=12-3
        self.assertEqual(metrics.crop_box[0], 22)
        self.assertEqual(metrics.crop_box[1], 9)
        self.assertLess(metrics.cropped_size[0], original_size[0])
        self.assertLess(metrics.cropped_size[1], original_size[1])

        # 裁边图写入独立缓存目录，不修改原附件、不在原目录新增文件
        self.assertTrue(metrics.crop_path)
        self.assertTrue(metrics.crop_path.startswith(self.cache_dir))
        self.assertTrue(os.path.isfile(metrics.crop_path))
        with open(phys, "rb") as f:
            self.assertEqual(f.read(), original_bytes)
        self.assertEqual(os.stat(phys).st_mtime_ns, original_mtime)
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.tmpdir, "assets"))),
            ["margins.png"])

    def test_auto_crop_preserves_framed_question_border(self):
        img = Image.new("RGB", (320, 220), "white")
        draw = ImageDraw.Draw(img)
        # 带边框题目：外边框本身属于前景，裁边不得切掉边框
        draw.rectangle([40, 30, 270, 180], outline="black", width=5)
        draw_blocks(draw, 60, 50, 6, 2, 18, 24, 14)
        path = os.path.join(self.tmpdir, "assets", "framed.png")
        img.save(path)

        metrics = parser.get_image_metrics("/assets/framed.png")
        self.assertIsNotNone(metrics)
        # 外边框最左/最上像素为 40/30，安全余量 3px → 裁边 37/27
        self.assertEqual(metrics.crop_box[0], 37)
        self.assertEqual(metrics.crop_box[1], 27)
        # 裁边后图像仍完整包含边框像素
        with Image.open(metrics.crop_path) as cropped:
            self.assertEqual(cropped.convert("L").getpixel((3, 3)), 0)

    def test_disabled_normalization_keeps_original_size_and_2x_scale(self):
        path, size = self._make_block_image(
            "disabled.png", 20, 30, 12, 2, margins=(20, 10, 20, 10))
        make_config(self.tmpdir, image_text_normalization_enabled=False)
        parser.clear_image_caches()

        metrics = parser.get_image_metrics(path)
        self.assertIsNotNone(metrics)
        self.assertTrue(metrics.fallback)
        self.assertEqual(metrics.fallback_reason, "disabled")
        self.assertIsNone(metrics.crop_box)
        self.assertEqual(metrics.cropped_size, size)
        self.assertEqual(metrics.scale_factor, 1.0)
        self.assertAlmostEqual(metrics.natural_width_px, size[0] * 0.5, delta=0.01)


if __name__ == "__main__":
    unittest.main()
