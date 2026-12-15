# -*- coding: utf-8 -*-
"""
截图题目「字号自适应归一化」图像分析层（仅依赖 Pillow）。

职责：
  1. 只读访问思源原始附件，自动裁掉截图外围近白空白（保留安全边距）；
     裁边结果按原图内容 hash 写入独立渲染缓存目录，绝不修改原附件；
  2. 二值化后用游程连通域（8 邻域）提取疑似字符块，过滤噪点、细线、
     超大几何对象与空心方框/表格边框；
  3. 用平滑直方图峰值聚类估计正文标准字高（px），样本不足或分布离散时
     返回低置信度，由调用方回退到固定 2x 折算；
  4. 结合目标印刷字号计算每张图的 CSS 缩放倍率与自然显示尺寸，结果按
     路径/文件签名/配置参数缓存，避免排版多轮迭代重复分析。

依赖方向：image_analysis → siyuan_api / config（不导入 parser / renderer）。
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import statistics
from collections import Counter
from dataclasses import dataclass
from typing import Optional, Tuple

try:
    from PIL import Image, ImageChops, ImageFilter
    _HAS_PIL = True
except ImportError:  # pragma: no cover - Pillow 为 requirements 必装依赖
    Image = None
    _HAS_PIL = False

import config as config_module
from siyuan_api import get_asset_bytes, map_image_path, _get_pil_image


# ============================================================
#  算法常量
# ============================================================
# 裁边：像素与纯白的任一通道差值 > 容差才视作前景。
CROP_WHITE_TOLERANCE = 12
CROP_SAFETY_MARGIN_PX = 3
CROP_ALGO_VERSION = "v1"

# 目标印刷字高：pt → CSS px 的汉字墨迹高度换算比例。
# 13.0pt × (96/72) × 0.82 ≈ 14.21 CSS px ≈ 3.76mm，符合常规小学卷面
# 10.5~13pt 字号的汉字印刷墨迹高度（约 3.6~3.8mm）。
INK_HEIGHT_RATIO = 0.82

# 相对默认 2x 折算的安全倍率边界：防止低分辨率图被放大糊掉，也防止异常图缩过头。
MAX_TEXT_SCALE_FACTOR = 1.55
MIN_TEXT_SCALE_FACTOR = 0.35

# 字符块过滤阈值
MIN_CANDIDATE_HEIGHT_PX = 5
MIN_CANDIDATE_WIDTH_PX = 2
# 膨胀仅用于分组同一字符内的分离笔画（MaxFilter(5) 向四周各扩 2px）；
# 字符高度最终映射回原始未膨胀二值墨迹的紧凑上下边界，不直接量膨胀外框。
DILATION_KERNEL = 5
# 空心大框（几何方框/表格单元格）中心 50% 区域几乎无墨迹
HOLLOW_CENTER_INK_THRESHOLD = 0.04
# 高度直方图聚类半径（px）
HEIGHT_CLUSTER_RADIUS_PX = 3

# 置信度门槛
MIN_VALID_SAMPLES = 8
MIN_CLUSTER_SAMPLES = 5
MIN_CLUSTER_RATIO = 0.30

# 独立渲染缓存目录（不触碰 SIYUAN_DATA_PATH 下的原始附件）
CROP_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".render_cache", "crops"
)

_METRICS_CACHE: dict = {}


@dataclass(frozen=True)
class ImageTextMetrics:
    """单张图片的分析结果（供 parser 版式判定、renderer 渲染与诊断输出）。"""

    api_path: str
    original_size: Tuple[int, int]
    cropped_size: Tuple[int, int]
    crop_box: Optional[Tuple[int, int, int, int]]
    crop_path: Optional[str]
    sample_count: int
    cluster_count: int
    text_height_px: Optional[float]
    confident: bool
    fallback: bool
    fallback_reason: str
    scale_factor: float          # 相对默认 2x 折算的倍率
    scale_css_per_px: float      # 图像像素 → CSS px
    natural_width_px: float
    natural_height_px: float
    expected_width_mm: float
    target_text_pt: float
    enabled: bool

    def diagnostic_row(self) -> dict:
        """供测试与真实数据诊断表使用的扁平字段。"""
        return {
            "原图尺寸": f"{self.original_size[0]}×{self.original_size[1]}",
            "裁边后尺寸": f"{self.cropped_size[0]}×{self.cropped_size[1]}",
            "有效字符样本数": self.sample_count,
            "测得字高(px)": (round(self.text_height_px, 1)
                             if self.text_height_px is not None else None),
            "是否回退默认": self.fallback,
            "回退原因": self.fallback_reason,
            "最终倍率": round(self.scale_factor, 3),
            "期望宽度mm": round(self.expected_width_mm, 1),
        }


def clear_cache() -> None:
    """清空内存测量缓存（测试或配置切换时使用）。"""
    _METRICS_CACHE.clear()


def _cfg_value(cfg, name, default):
    if cfg is None:
        cfg = getattr(config_module, "_CONFIG", None)
    if cfg is None:
        return default
    return getattr(cfg, name, default)


def _flatten_to_rgb(img: Image.Image) -> Image.Image:
    """把任意模式图片合成到白底 RGB，避免透明背景影响二值化与裁边。"""
    if (img.mode in ("RGBA", "LA")
            or (img.mode == "P" and "transparency" in img.info)):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        return bg.convert("RGB")
    return img.convert("RGB")


def _load_source(api_path: str):
    """返回 (physical_path, rgb_image, content_sha256)。失败返回 (phys, None, None)。"""
    phys = map_image_path(api_path)
    raw = None
    if phys is not None:
        try:
            with open(phys, "rb") as f:
                raw = f.read()
        except OSError:
            raw = None
    if raw is None:
        raw = get_asset_bytes(api_path)

    if raw:
        digest = hashlib.sha256(raw).hexdigest()
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
                rgb = _flatten_to_rgb(im)
        except Exception:
            return phys, None, None
        return phys, rgb, digest

    img = _get_pil_image(api_path)
    if img is None:
        return phys, None, None
    try:
        with img:
            img.load()
            rgb = _flatten_to_rgb(img)
    except Exception:
        return phys, None, None
    digest = hashlib.sha256(rgb.tobytes()).hexdigest()
    return phys, rgb, digest


def _compute_crop_box(rgb: Image.Image) -> Optional[Tuple[int, int, int, int]]:
    """检测近白背景包围盒；仅在确有可裁白边且保留安全余量时返回裁边框。"""
    w, h = rgb.size
    white = Image.new("RGB", (w, h), (255, 255, 255))
    diff = ImageChops.difference(rgb, white)
    r, g, b = diff.split()
    max_diff = ImageChops.lighter(ImageChops.lighter(r, g), b)
    mask = max_diff.point(lambda v: 255 if v > CROP_WHITE_TOLERANCE else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return None
    x0 = max(0, bbox[0] - CROP_SAFETY_MARGIN_PX)
    y0 = max(0, bbox[1] - CROP_SAFETY_MARGIN_PX)
    x1 = min(w, bbox[2] + CROP_SAFETY_MARGIN_PX)
    y1 = min(h, bbox[3] + CROP_SAFETY_MARGIN_PX)
    if (x0, y0, x1, y1) == (0, 0, w, h):
        return None
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return (x0, y0, x1, y1)


def _crop_cache_path(content_hash: str) -> str:
    key = hashlib.sha256(
        f"{content_hash}|{CROP_ALGO_VERSION}|tol={CROP_WHITE_TOLERANCE}"
        f"|margin={CROP_SAFETY_MARGIN_PX}".encode("ascii")
    ).hexdigest()[:24]
    return os.path.join(CROP_CACHE_DIR, f"{key}.png")


def _ensure_cropped_file(rgb: Image.Image, box, cache_path: str) -> bool:
    """把裁边图写入渲染缓存（原子替换）；成功返回 True。"""
    tmp = None
    try:
        if os.path.isfile(cache_path):
            return True
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        cropped = rgb.crop(box)
        tmp = f"{cache_path}.{os.getpid()}.tmp"
        cropped.save(tmp, format="PNG")
        os.replace(tmp, cache_path)
        return True
    except Exception:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def _otsu_threshold(gray: Image.Image) -> int:
    """Otsu 自适应阈值，限制在 [80, 200] 防止全白/全黑图产生极端阈值。"""
    hist = gray.histogram()
    total = sum(hist)
    if total <= 0:
        return 160
    sum_all = sum(i * count for i, count in enumerate(hist))
    sum_b = 0.0
    weight_b = 0
    best_var = -1.0
    threshold = 160
    for t in range(256):
        weight_b += hist[t]
        if weight_b == 0:
            continue
        weight_f = total - weight_b
        if weight_f == 0:
            break
        sum_b += t * hist[t]
        mean_b = sum_b / weight_b
        mean_f = (sum_all - sum_b) / weight_f
        var = weight_b * weight_f * (mean_b - mean_f) ** 2
        if var > best_var:
            best_var = var
            threshold = t
    return max(80, min(200, threshold))


def _connected_components_boxes(binary: Image.Image, orig_data: bytes = None):
    """
    游程 + 并查集的 8 邻域连通域。

    binary 是膨胀后的分组掩码；若传入 orig_data（膨胀前的原始二值墨迹），
    返回的边界框按膨胀分组归属映射回原始墨迹像素的紧凑真实上下左右边界，
    而不是膨胀外框（避免小字被多量 3~4px 导致缩放倍率偏小）。
    """
    w, h = binary.size
    data = binary.tobytes()
    parent = {}
    comp = {}
    prev_runs = []
    row_runs = [] if orig_data is not None else None
    next_label = 0

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for y in range(h):
        row = data[y * w:(y + 1) * w]
        runs = []
        pos = 0
        while True:
            start = row.find(b"\xff", pos)
            if start < 0:
                break
            end = row.find(b"\x00", start)
            if end < 0:
                end = w
            runs.append((start, end - 1))
            pos = end

        cur_runs = []
        for s, e in runs:
            roots = set()
            for ps, pe, plabel in prev_runs:
                if pe >= s - 1 and ps <= e + 1:
                    roots.add(find(plabel))
            if roots:
                root = min(roots)
                for other in roots:
                    if other == root:
                        continue
                    parent[other] = root
                    a = comp.pop(other)
                    b = comp[root]
                    b[0] = min(b[0], a[0])
                    b[1] = min(b[1], a[1])
                    b[2] = max(b[2], a[2])
                    b[3] = max(b[3], a[3])
                b = comp[root]
                b[0] = min(b[0], s)
                b[2] = max(b[2], e)
                b[3] = y
                label = root
            else:
                next_label += 1
                label = next_label
                parent[label] = label
                comp[label] = [s, y, e, y]
            cur_runs.append((s, e, label))
        if row_runs is not None:
            row_runs.append(cur_runs)
        prev_runs = cur_runs

    if orig_data is None:
        return [tuple(v) for v in comp.values()]

    # 把每个原始未膨胀前景游程归属到其膨胀分组，并收紧分组真实边界。
    tight = {}
    for y in range(h):
        orig_row = orig_data[y * w:(y + 1) * w]
        d_runs = row_runs[y]
        if not d_runs:
            continue
        pos = 0
        run_idx = 0
        while True:
            s = orig_row.find(b"\xff", pos)
            if s < 0:
                break
            e = orig_row.find(b"\x00", s)
            if e < 0:
                e = w
            e -= 1
            pos = e + 1
            while run_idx < len(d_runs) and d_runs[run_idx][1] < s:
                run_idx += 1
            if run_idx >= len(d_runs) or d_runs[run_idx][0] > s:
                continue
            label = find(d_runs[run_idx][2])
            b = tight.get(label)
            if b is None:
                tight[label] = [s, y, e, y]
            else:
                if s < b[0]:
                    b[0] = s
                if e > b[2]:
                    b[2] = e
                if y < b[1]:
                    b[1] = y
                if y > b[3]:
                    b[3] = y
    return [tuple(v) for v in tight.values()]


def _center_ink_ratio(orig_data: bytes, width: int,
                      box: Tuple[int, int, int, int]) -> float:
    x0, y0, x1, y1 = box
    bw = x1 - x0 + 1
    bh = y1 - y0 + 1
    if bw < 4 or bh < 4:
        return 1.0
    cx0 = x0 + bw // 4
    cx1 = x1 - bw // 4
    cy0 = y0 + bh // 4
    cy1 = y1 - bh // 4
    if cx1 < cx0 or cy1 < cy0:
        return 1.0
    ink = 0
    total = 0
    span = cx1 - cx0 + 1
    for y in range(cy0, cy1 + 1):
        row = orig_data[y * width + cx0:y * width + cx1 + 1]
        ink += row.count(b"\xff")
        total += span
    return ink / total if total else 1.0


def _detect_character_heights(rgb: Image.Image) -> Tuple[int, int, Optional[float], int]:
    """
    返回 (有效样本数, 峰值簇样本数, 估计字高px, 簇内中位数是否有效)。
    字高取膨胀前高度（膨胀后高度减去 4px）。
    """
    w, h = rgb.size
    if w <= 0 or h <= 0:
        return 0, 0, None, 0
    gray = rgb.convert("L")
    threshold = _otsu_threshold(gray)
    orig = gray.point(lambda v: 255 if v < threshold else 0)
    orig_data = orig.tobytes()
    dilated = orig.filter(ImageFilter.MaxFilter(DILATION_KERNEL))
    # 膨胀掩码只负责把同一字符内的分离笔画分组；边界框取回原始墨迹真实边界。
    boxes = _connected_components_boxes(dilated, orig_data)

    heights = []
    for box in boxes:
        x0, y0, x1, y1 = box
        # box 已映射回原始未膨胀墨迹的紧凑边界（见 _connected_components_boxes）
        cw = x1 - x0 + 1
        ch = y1 - y0 + 1
        if ch < MIN_CANDIDATE_HEIGHT_PX or cw < MIN_CANDIDATE_WIDTH_PX:
            continue
        # 超大对象：几乎占满整图/整高的几何图形或表格框
        if ch > 0.85 * h or cw > 0.90 * w:
            continue
        long_side = max(cw, ch)
        short_side = min(cw, ch)
        # 细长横竖线（含表格边框、长分数线）
        if short_side <= 5 and long_side > 5 * short_side:
            continue
        if short_side <= 8 and long_side > 8 * short_side:
            continue
        # 空心方框/大括号等中心大面积空白对象
        if _center_ink_ratio(orig_data, w, box) < HOLLOW_CENTER_INK_THRESHOLD:
            continue
        heights.append(ch)

    if not heights:
        return 0, 0, None, 0

    counts = Counter(heights)
    scores = {}
    for cand in counts:
        scores[cand] = sum(
            cnt for hgt, cnt in counts.items()
            if abs(hgt - cand) <= HEIGHT_CLUSTER_RADIUS_PX
        )
    best_score = max(scores.values())
    # 同分时优先较高者（标题字普遍高于正文碎片，但不改变主簇选择）
    best_h = max(h for h, score in scores.items() if score == best_score)
    cluster = [h for h in heights
               if abs(h - best_h) <= HEIGHT_CLUSTER_RADIUS_PX]
    est = float(statistics.median(cluster))
    return len(heights), len(cluster), est, len(cluster)


def analyze_image(api_image_path: str,
                  cfg=None,
                  screenshot_dpi: float = 192.0) -> Optional[ImageTextMetrics]:
    """
    分析单张图片并返回 ImageTextMetrics（带内存缓存）。

    cfg 为空时读取 config 单例；仅依赖其 image_text_normalization_enabled
    与 image_target_text_pt 字段。
    """
    if not api_image_path or not _HAS_PIL:
        return None

    enabled = bool(_cfg_value(cfg, "image_text_normalization_enabled", True))
    target_pt = float(_cfg_value(cfg, "image_target_text_pt", 13.0))

    phys = map_image_path(api_image_path)
    stat_sig = None
    if phys is not None:
        try:
            st = os.stat(phys)
            stat_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            stat_sig = None
    cache_key = (api_image_path, phys, stat_sig, enabled,
                 round(target_pt, 3), round(float(screenshot_dpi), 3))
    if cache_key in _METRICS_CACHE:
        return _METRICS_CACHE[cache_key]

    phys, rgb, content_hash = _load_source(api_image_path)
    if rgb is None:
        _METRICS_CACHE[cache_key] = None
        return None

    original_size = rgb.size
    crop_box = None
    crop_path = None
    cropped_size = original_size
    analysis_rgb = rgb

    if enabled:
        detected_box = _compute_crop_box(rgb)
        if detected_box is not None:
            cache_path = _crop_cache_path(content_hash)
            if _ensure_cropped_file(rgb, detected_box, cache_path):
                crop_box = detected_box
                crop_path = cache_path
                cropped_size = (detected_box[2] - detected_box[0],
                                detected_box[3] - detected_box[1])
                analysis_rgb = rgb.crop(detected_box)

    default_scale = 96.0 / float(screenshot_dpi)
    sample_count = 0
    cluster_count = 0
    text_height_px = None
    confident = False
    fallback_reason = ""

    if not enabled:
        fallback = True
        fallback_reason = "disabled"
    else:
        sample_count, cluster_count, text_height_px, _ = \
            _detect_character_heights(analysis_rgb)
        if sample_count < MIN_VALID_SAMPLES:
            fallback_reason = "insufficient_samples"
        elif cluster_count < MIN_CLUSTER_SAMPLES:
            fallback_reason = "insufficient_cluster"
        elif cluster_count / max(1, sample_count) < MIN_CLUSTER_RATIO:
            fallback_reason = "dispersed_distribution"
        elif text_height_px is None or text_height_px <= 0:
            fallback_reason = "invalid_height"
        else:
            confident = True
            fallback_reason = ""
        fallback = not confident

    if confident and text_height_px:
        target_ink_css_px = target_pt * (96.0 / 72.0) * INK_HEIGHT_RATIO
        raw_scale = target_ink_css_px / text_height_px
        raw_factor = raw_scale / default_scale if default_scale > 0 else 1.0
        scale_factor = max(MIN_TEXT_SCALE_FACTOR,
                           min(MAX_TEXT_SCALE_FACTOR, raw_factor))
    else:
        scale_factor = 1.0

    scale_css_per_px = default_scale * scale_factor
    natural_width_px = cropped_size[0] * scale_css_per_px
    natural_height_px = cropped_size[1] * scale_css_per_px
    expected_width_mm = natural_width_px * 25.4 / 96.0

    metrics = ImageTextMetrics(
        api_path=api_image_path,
        original_size=original_size,
        cropped_size=cropped_size,
        crop_box=crop_box,
        crop_path=crop_path,
        sample_count=sample_count,
        cluster_count=cluster_count,
        text_height_px=(round(text_height_px, 2)
                        if text_height_px is not None else None),
        confident=confident,
        fallback=fallback,
        fallback_reason=fallback_reason,
        scale_factor=round(scale_factor, 4),
        scale_css_per_px=scale_css_per_px,
        natural_width_px=natural_width_px,
        natural_height_px=natural_height_px,
        expected_width_mm=expected_width_mm,
        target_text_pt=target_pt,
        enabled=enabled,
    )
    _METRICS_CACHE[cache_key] = metrics
    return metrics
