# -*- coding: utf-8 -*-
"""
思源笔记 —— 解析与规则层（步骤3 抽取）

职责：
  1. 数据模型：QuestionDoc / QuestionItem（NamedTuple，保持元组下标契约）；
  2. Kramdown 清洗：IAL 剥离、标题识别、块文本/图片提取；
  3. 内容解析：题目 / 答案 / 练习时序表（模板 6.1 与 04 双模）/ 旧积分表 / 日期；
  4. 分类与标题：基础/易错/困难归类、无积分新标题与旧标题兼容；
  5. 状态机：Stage 0/1/2/3、动态冷却、实质跌落与软失误降级、毕业判定；
  6. 版式估算：页数、紧凑题判定（按图片自然宽度占比）、半栏配对高度；
  7. 选题引擎：冷却过滤 → 分池 → 逾期/顽固度排序 → 限额入选 → 困难兜底。

设计约束：
  - 依赖方向严格为 parser → siyuan_api → config，不反向依赖 siyuan_client；
  - 配置经 config.get_config() 读取，不再使用模块全局变量；
  - QuestionItem / QuestionDoc 采用 NamedTuple，**完整保留元组下标契约**
    （item[4] / item[5] / d[:4] / 解包，均与旧元组行为一致）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

import config as config_module
import image_analysis
from siyuan_api import get_block_kramdown, _get_pil_image, _HAS_PIL


def _cfg():
    """获取配置单例（显式触发加载，非导入期副作用）。"""
    return config_module.get_config()


# ============================================================
#  数据模型（NamedTuple：字段具名 + 元组完全兼容）
# ============================================================
class QuestionDoc(NamedTuple):
    """候选文档元数据（等价于旧元组 (doc_id, title, cat, score)）。"""
    doc_id: str
    title: str
    category: str
    score: Optional[int]


class QuestionItem(NamedTuple):
    """
    入选题目（等价于旧元组
    (doc_id, title, cat, score, text, images, answer_md)）。

    下标契约：item[0]=doc_id … item[4]=text、item[5]=images、item[6]=answer_md，
    因此 `len(item) > 4` / `item[4]` / `item[5]` / 7 元解包等旧写法全部继续可用。
    """
    doc_id: str
    title: str
    category: str
    score: Optional[int]
    text: str
    images: List[str]
    answer_md: str


# ============================================================
#  练习日期解析
# ============================================================
def parse_latest_date(md_source):
    """
    从文档正文的 Markdown 表格中提取最新练习/录入日期。
    查找包含"录入与练习日期"列的表，从最后一行向上遍历，
    提取对应列的日期文本并解析为 datetime 对象。

    支持的日期格式：2026年4月12日、2026-04-12、2026/4/12 等。

    返回 datetime 对象，如果未找到任何日期则返回 None。
    """
    if not md_source:
        return None

    # 1) 找出包含"录入与练习日期"文本的表格块
    table_blocks = re.findall(r'^(?:\|.*\n?)+', md_source, re.MULTILINE)

    target_block = None
    for block in table_blocks:
        if "录入与练习日期" in block:
            target_block = block
            break

    if target_block is None:
        return None

    # 2) 按行分割并找出表头行
    lines = [l.strip() for l in target_block.split("\n") if l.strip()]

    # 找到表头行（包含"录入与练习日期"的行）
    date_col_idx = 2  # 默认索引 2
    for line in lines:
        if "录入与练习日期" in line:
            # 通过 | 分割找出"录入与练习日期"所在的列索引
            parts = [p.strip() for p in line.split("|")]
            for j, p in enumerate(parts):
                if "录入与练习日期" in p:
                    date_col_idx = j
                    break
            break

    # 3) 从该表格的最后一行向上遍历数据行
    for line in reversed(lines):
        # 跳过分隔行
        if re.match(r'^[\s\|:\-]+$', line) and "---" in line:
            continue
        # 跳过表头行
        if "录入与练习日期" in line:
            continue

        parts = [p.strip() for p in line.split("|")]
        if date_col_idx >= len(parts):
            continue

        cell_text = parts[date_col_idx]
        # 清理 {:...} 属性
        cell_text = re.sub(r'\{:\s*[^}]*\}', '', cell_text).strip()

        if not cell_text:
            continue

        # 4) 使用正则匹配日期：兼容 2026年4月12日、2026-04-12、2026/4/12 等
        m = re.search(r'(\d{4})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})', cell_text)
        if m:
            year = int(m.group(1))
            month = int(m.group(2))
            day = int(m.group(3))
            try:
                return datetime(year, month, day)
            except ValueError:
                continue

    # 5) 整个表格没有解析到任何日期，返回 None
    return None


# ============================================================
#  结果枚举 / 标题解析
# ============================================================
RESULT_CORRECT = "正确"
RESULT_CONCEPT = "概念生疏"
RESULT_THINKING = "思路"
RESULT_READING = "读题错误"
RESULT_CALC = "计算错误"

STANDARD_RESULTS = (
    RESULT_CORRECT,
    RESULT_CONCEPT,
    RESULT_THINKING,
    RESULT_READING,
    RESULT_CALC,
)
# 严重程度：多标签同格时取最严重者。
RESULT_PRIORITY = {
    RESULT_CONCEPT: 5,
    RESULT_THINKING: 4,
    RESULT_READING: 3,
    RESULT_CALC: 2,
    RESULT_CORRECT: 1,
}
MAJOR_RESULTS = frozenset((RESULT_CONCEPT, RESULT_THINKING))
SOFT_RESULTS = frozenset((RESULT_READING, RESULT_CALC))
ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\ufeff"


class DocumentTitle(NamedTuple):
    """解析后的文档标题：题号 / 难度分类 / 题面描述。"""
    number: str
    category: str
    description: str
    raw: str


def _clean_title_segment(text: str) -> str:
    return re.sub(r'\s+', ' ', _strip_ial(text or '')).strip()


def parse_document_title(full_title: str) -> DocumentTitle:
    """
    解析文档标题，兼容两类命名：

      - 数学模板 6.1：22 易错 空间站徽章      （无末尾总积分 / 无 # 标签）
      - 数学练习模板 04：07 易错 #价钱问题 1  （末尾数字为旧总积分）

    返回 (number, category, description, raw)；无法识别的纯数字/空标题也会
    安全降级（number 为空串、category 默认基础）。
    """
    raw = full_title or ""
    last = _clean_title_segment(raw.split("/")[-1] if raw else "")

    m = re.match(r'^\s*(\d+)[\s\.\-、:：]*(.*)$', last)
    if m:
        number = m.group(1)
        rest = m.group(2).strip()
    else:
        number = ""
        rest = last

    cat_match = re.search(r'(困难|易错|基础)', rest)
    if cat_match:
        category = cat_match.group(1)
        description = (rest[:cat_match.start()] + " " + rest[cat_match.end():]).strip()
    else:
        category = ""
        description = rest

    # 旧模板标题末尾的总积分（如 "... #价钱问题 1"）不属于题面描述。
    description = re.sub(r'\s+\d+\s*$', '', description).strip()
    description = re.sub(r'\s+', ' ', description).strip()

    if not category:
        if "困难" in raw:
            category = "困难"
        elif "易错" in raw:
            category = "易错"
        else:
            category = "基础"

    return DocumentTitle(number, category, description, raw)


def classify_document(title):
    return parse_document_title(title).category


def extract_parent_ds(title):
    parts = title.lstrip("/").split("/")
    if len(parts) >= 2:
        first = parts[0]
        m = re.search(r'([A-Z]+\d+)', first)
        if m:
            return m.group(1)
        # 如果找不到 [A-Z]+\d+ 模式，检查是否包含 TARGET_FOLDERS 中的关键词
        for target in _cfg().target_folders:
            if target in first:
                return target
        return first.split("#")[0].strip()
    # 单段标题（没有父目录路径）不应把标题本身当成 DS 编号。
    if parts:
        m = re.fullmatch(r'([A-Z]+\d+)', parts[0].strip())
        if m:
            return m.group(1)
    return ""


def format_question_title(full_title):
    parent_ds = extract_parent_ds(full_title)
    parsed = parse_document_title(full_title)
    doc_num = parsed.number

    if parent_ds and doc_num:
        return f"{parent_ds}: {doc_num}"
    elif parent_ds:
        return parent_ds
    elif doc_num:
        return doc_num
    else:
        last = full_title.split("/")[-1] if full_title else ""
        clean = re.sub(r'\s+\d+\s*$', '', last.split("#")[0]).strip()
        return clean


def shorten_title(title):
    """控制台展示用短标题：去掉父路径与旧模板末尾总积分，保留 # 标签。"""
    parsed = parse_document_title(title)
    if parsed.number:
        parts = [parsed.number, parsed.category, parsed.description]
        return " ".join(p for p in parts if p).strip()
    if parsed.description:
        return parsed.description
    return _clean_title_segment(title.split("/")[-1] if title else "")


# ============================================================
#  积分表解析（重写版）
# ============================================================
def parse_score_table(md_source):
    """
    解析文档中第一个包含"总积分"字样的 Markdown 表格。
    特征：表格固定 5 列，行可能以 | 或 || 开头。
    逻辑：
      - 用 re.findall 抓取表格块（| 开头到空行之间的段落）
      - 找到包含"总积分"的表格
      - 按行分割，从最后一行向上遍历
      - 对每一行按 | 分割，检查倒数第二个元素（parts[-2]，因为表格通常以 | 结尾）
      - 跳过空单元格行（如 |练习|||||），继续向上找
      - 找到包含数字（含负数）的行后，提取数字返回
    返回 int，无表格返回 None。
    """
    if not md_source:
        return None

    # 1) 用 re.findall 抓取所有表格块
    table_blocks = re.findall(r'^(?:\|.*\n?)+', md_source, re.MULTILINE)

    # 2) 找到包含"总积分"的表格
    target_block = None
    for block in table_blocks:
        if "总积分" in block:
            target_block = block
            break

    if target_block is None:
        return None

    # 3) 按行分割
    lines = [l.strip() for l in target_block.split("\n") if l.strip()]

    # 4) 从最后一行向上遍历，寻找倒数第二列包含数字的数据行
    for line in reversed(lines):
        # 跳过分隔行
        if re.match(r'^[\s\|:\-]+$', line) and "---" in line:
            continue
        if line.count("|") < 2:
            continue

        # 按 | 分割，取倒数第二个元素（表格通常以 | 结尾，content 在 parts[-2]）
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            continue
        target_cell = parts[-2]

        # 清理 {:...} 属性
        target_cell_clean = re.sub(r'\{:\s*[^}]*\}', '', target_cell).strip()

        print(f"  [DEBUG] 检查行: {line}")
        print(f"  [DEBUG] 倒数第二列内容: {target_cell_clean!r}")

        # 如果单元格为空，继续向上找
        if not target_cell_clean:
            continue

        # 提取数字（支持负数）
        m = re.search(r'(-?\d+(?:\.\d+)?)', target_cell_clean)
        if m:
            value = int(float(m.group(1)))
            print(f"  [DEBUG] 提取到积分值: {value}")
            return value

    # 所有数据行都遍历完仍未找到数字
    return None


# ============================================================
#  练习记录表解析（数学模板 6.1 / 数学练习模板 04 双模）
# ============================================================
class PracticeRecord(NamedTuple):
    """一次录入/练习记录：日期 + 归一化结果 + 行类型（录入/练习）。"""
    date: date
    result: str
    kind: str


@dataclass(frozen=True)
class InvalidTagWarning:
    """第 6 列「错误类型」出现无法识别标签时的结构化告警。"""

    doc_id: str
    doc_title: str
    line_no: int                       # 文档内 1-based 行号
    practice_date: Optional[date]      # 该行解析出的练习日期（缺失为 None）
    raw_text: str                      # 清洗后的非法标签原文
    fallback_result: Optional[str] = None  # 第 3 列合法 1/-1/0 的映射结果
    counted: bool = False              # 是否最终计入状态机
    reason: str = ""                   # 未计入时的原因（缺日期等）

    @property
    def date_label(self) -> str:
        return self.practice_date.isoformat() if self.practice_date else "无日期"

    def format_console(self) -> str:
        title = shorten_title(self.doc_title) if self.doc_title else self.doc_id
        if self.counted:
            handling = (f"已回退第 3 列「对错」→ {self.fallback_result}，"
                        f"本行按该结果计入状态机")
        else:
            reason = self.reason or "第 3 列也无合法 1 / -1 / 0"
            handling = f"{reason}，该行未计入状态机"
        return (f"[WARNING] 非法错误类型标签：{title} (({self.doc_id}))"
                f"（{self.date_label} / 第 {self.line_no} 行）"
                f"原文本「{self.raw_text}」未匹配标准值；{handling}。"
                f"请在思源中打开该文档第 {self.line_no} 行修正为："
                f"{' / '.join(STANDARD_RESULTS)}")


def clean_result_cell(value) -> str:
    """
    清洗表格结果单元格：剥离 IAL、HTML <span>、零宽空格、# 号与多余空白。

    思源导出的标签实际形如 ``\u200b<span data-type="tag">思路</span>\u200b``，
    因此不能直接对原始文本做枚举比较。
    """
    if value is None:
        return ""
    s = str(value)
    s = re.sub(r'\{:\s*[^}]*\}', '', s)
    s = re.sub(r'<[^>]*>', '', s)
    s = (s.replace('&nbsp;', ' ')
          .replace('&amp;', '&')
          .replace('&lt;', '<')
          .replace('&gt;', '>'))
    s = "".join(ch for ch in s if ch not in ZERO_WIDTH_CHARS)
    s = s.replace('#', ' ')
    return re.sub(r'\s+', ' ', s).strip()


def _is_blank_result_text(text: str) -> bool:
    return (not text) or text.strip() in ("-", "—", "–", "无", "/")


def normalize_result(value) -> Optional[str]:
    """
    将单元格文本归一化为 5 个标准结果之一，无法识别返回 None。

    - 旧模板数字：1 → 正确，-1 → 思路，0 → 计算错误；
    - 同一单元格多个标签：按严重程度 概念生疏 > 思路 > 读题错误 > 计算错误 > 正确 取主结果。
    """
    text = clean_result_cell(value)
    if _is_blank_result_text(text):
        return None

    if text in ("1", "+1"):
        return RESULT_CORRECT
    if text in ("-1", "−1", "－1"):
        return RESULT_THINKING
    if text in ("0", "0.0"):
        return RESULT_CALC

    for result in sorted(STANDARD_RESULTS, key=lambda r: RESULT_PRIORITY[r], reverse=True):
        if result in text:
            return result

    # 常见简写 / 同义文本。
    if "概念" in text or "生疏" in text:
        return RESULT_CONCEPT
    if "思路" in text:
        return RESULT_THINKING
    if "读题" in text:
        return RESULT_READING
    if "计算" in text:
        return RESULT_CALC
    if text in ("对", "√", "✓") or "正确" in text:
        return RESULT_CORRECT
    return None


def match_standard_result(value) -> Optional[str]:
    """
    第 6 列「错误类型」的严格匹配：清洗后必须恰好是 5 个标准标签之一。

    多个标签用空白分隔时，要求**每个 token 都是标准值**，再按严重程度取主结果；
    任何拼写偏差（如「概念不清」「粗心」「概念生疏 粗心」）都返回 None，
    由调用方产生 InvalidTagWarning，绝不静默降级为同义词。
    """
    text = clean_result_cell(value)
    if _is_blank_result_text(text):
        return None
    tokens = text.split()
    if tokens and all(token in STANDARD_RESULTS for token in tokens):
        return max(tokens, key=lambda r: RESULT_PRIORITY[r])
    return None


_LEGACY_NUMERIC_RESULTS = {
    "1": RESULT_CORRECT,
    "+1": RESULT_CORRECT,
    "-1": RESULT_THINKING,
    "−1": RESULT_THINKING,   # U+2212
    "－1": RESULT_THINKING,  # 全角减号
    "0": RESULT_CALC,
    "0.0": RESULT_CALC,
}


def _legacy_numeric_result(value) -> Optional[str]:
    """第 3 列「对错」仅接受旧模板合法数字 1 / -1 / 0（含全角/正号写法）。"""
    return _LEGACY_NUMERIC_RESULTS.get(clean_result_cell(value))


def _coerce_date(value) -> Optional[date]:
    """把 datetime / date / 思源时间戳（20261121160830 或毫秒整数）转为 date。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        try:
            ts = float(value)
            if ts > 1e11:   # 毫秒
                ts /= 1000.0
            return datetime.fromtimestamp(ts).date()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    m = re.search(r'(\d{4})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})', text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r'^(\d{4})(\d{2})(\d{2})', text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _table_blocks(md_source: str) -> List[Tuple[int, List[str]]]:
    """按表格块切分，返回 (首行行号, 行列表)，行号为 1-based 文档行号。"""
    blocks: List[Tuple[int, List[str]]] = []
    current: List[str] = []
    start_line = 1
    for line_no, line in enumerate((md_source or "").splitlines(), 1):
        if line.strip().startswith("|"):
            if not current:
                start_line = line_no
            current.append(line)
        elif current:
            blocks.append((start_line, current))
            current = []
    if current:
        blocks.append((start_line, current))
    return blocks


def _is_separator_row(line: str) -> bool:
    return bool(re.fullmatch(r'[\s|:\-]+', line or "")) and "-" in (line or "")


def parse_practice_table_with_warnings(md_source, created_date=None, today=None,
                                       doc_id="", doc_title=""
                                       ) -> Tuple[List[PracticeRecord], List[InvalidTagWarning]]:
    """
    解析练习时序表，并返回 (records, warnings)。

    第 6 列「错误类型」采用**严格匹配**：清洗后必须是 5 个标准标签之一。
    非空但无法识别时：
      - 记录一条 InvalidTagWarning（文档 / 行号 / 日期 / 清洗后的原文）；
      - 若第 3 列「对错」是合法 1 / -1 / 0，回退按该列参与状态计算；
      - 第 3 列也无效（或练习行缺日期）时跳过该行，告警标记未计入状态机。
    """
    if not md_source:
        return [], []

    target_lines = None
    block_start = 1
    for start_line, block in _table_blocks(md_source):
        for line in block:
            if "录入与练习日期" in line and "总积分" in line:
                target_lines = block
                block_start = start_line
                break
        if target_lines is not None:
            break
    if target_lines is None:
        return [], []

    header_idx = next(
        (i for i, line in enumerate(target_lines)
         if "录入与练习日期" in line and "总积分" in line),
        0,
    )
    header_parts = target_lines[header_idx].split("|")

    def find_col(*names):
        for idx, cell in enumerate(header_parts):
            cleaned = clean_result_cell(cell)
            if any(name in cleaned for name in names):
                return idx
        return None

    date_idx = find_col("录入与练习日期")
    result_idx = find_col("对错")
    error_idx = find_col("错误类型")
    if date_idx is None:
        return [], []

    rows = []
    data_start = header_idx + 1
    for offset, line in enumerate(target_lines[data_start:]):
        line_no = block_start + data_start + offset
        if _is_separator_row(line):
            continue
        parts = line.split("|")
        if len(parts) <= date_idx:
            continue
        cells = [p.strip() for p in parts]

        kind = ""
        for cell in cells:
            cleaned = clean_result_cell(cell)
            if cleaned in ("录入", "练习"):
                kind = cleaned
                break

        row_date = _coerce_date(cells[date_idx]) if date_idx < len(cells) else None
        error_raw = cells[error_idx] if error_idx is not None and error_idx < len(cells) else ""
        old_raw = cells[result_idx] if result_idx is not None and result_idx < len(cells) else ""

        # 预置空白占位行：既没有日期，也没有任何结果。
        if not kind and row_date is None and _is_blank_result_text(clean_result_cell(error_raw)) \
                and _is_blank_result_text(clean_result_cell(old_raw)):
            continue
        if kind == "练习" and row_date is None and _is_blank_result_text(clean_result_cell(error_raw)) \
                and _is_blank_result_text(clean_result_cell(old_raw)):
            continue
        if kind not in ("录入", "练习") and row_date is None \
                and _is_blank_result_text(clean_result_cell(error_raw)):
            # 完全空白且无行类型的占位行才丢弃；非空标签（哪怕拼错）留给告警环节。
            continue

        rows.append({
            "kind": kind or "练习",
            "date": row_date,
            "error_raw": error_raw,
            "old_raw": old_raw,
            "line_no": line_no,
        })

    practice_dates = [r["date"] for r in rows if r["kind"] == "练习" and r["date"] is not None]
    earliest_practice = min(practice_dates) if practice_dates else None
    fallback_today = _coerce_date(today) or date.today()
    fallback_created = _coerce_date(created_date)

    records: List[PracticeRecord] = []
    warnings: List[InvalidTagWarning] = []
    for row in rows:
        error_clean = clean_result_cell(row["error_raw"])
        warning: Optional[InvalidTagWarning] = None
        if not _is_blank_result_text(error_clean):
            result = match_standard_result(error_clean)
            if result is None:
                fallback = _legacy_numeric_result(row["old_raw"])
                warning = InvalidTagWarning(
                    doc_id=doc_id,
                    doc_title=doc_title,
                    line_no=row["line_no"],
                    practice_date=row["date"],
                    raw_text=error_clean,
                    fallback_result=fallback,
                )
                result = fallback
        else:
            result = normalize_result(row["old_raw"])

        if result is None:
            if warning is not None:
                # 非法标签且第 3 列无合法 1/-1/0：跳过本行（录入行也不再默认按思路）。
                warnings.append(warning)
                continue
            # 第 6 列为空且旧模板第 3 列也无结果：沿用旧行为。
            if row["kind"] != "录入":
                continue

        if row["kind"] == "录入":
            if result is None:
                result = RESULT_THINKING
            rec_date = row["date"] or earliest_practice or fallback_created or fallback_today
        else:
            rec_date = row["date"]
            if rec_date is None:
                if warning is not None:
                    warnings.append(replace(warning, reason="缺少练习日期"))
                continue
        records.append(PracticeRecord(rec_date, result, row["kind"]))
        if warning is not None:
            warnings.append(replace(warning, counted=True))

    # 稳定排序：日期升序；同日时“录入”始终在“练习”之前。
    records.sort(key=lambda r: (r.date, 0 if r.kind == "录入" else 1))
    return records, warnings


def parse_practice_table(md_source, created_date=None, today=None,
                         doc_id="", doc_title="", warnings=None) -> List[PracticeRecord]:
    """
    兼容入口：只返回 PracticeRecord 列表。

    需要结构化告警时用 parse_practice_table_with_warnings()；也可以传入
    `warnings` 列表，本函数会把 InvalidTagWarning 追加进去。
    """
    records, found = parse_practice_table_with_warnings(
        md_source, created_date=created_date, today=today,
        doc_id=doc_id, doc_title=doc_title,
    )
    if warnings is not None:
        warnings.extend(found)
    return records


# ============================================================
#  间隔状态机（Stage 0/1/2/3 + 动态冷却）
# ============================================================
@dataclass
class PracticeState:
    """一道题在当前时点的推导状态（每次运行从历史记录实时重算，不落库）。"""

    stage: int = 0
    last_date: Optional[date] = None
    last_result: Optional[str] = None
    cooldown_days: int = 0
    consecutive_correct: int = 0
    major_drops: int = 0          # 录入之后的 概念生疏/思路 实质跌落次数
    soft_slips: int = 0           # 读题/计算 软失误累计
    soft_demotions: int = 0       # 软失误触发的降级次数
    soft_streak: int = 0          # 连续软失误
    stage_soft_count: int = 0     # 当前 Stage 内累计软失误
    initial_result: Optional[str] = None
    initial_date: Optional[date] = None
    graduation_date: Optional[date] = None
    stage0_since: Optional[date] = None
    pure_slip: bool = True        # 从录入至今从未出现概念生疏/思路
    history: Tuple[PracticeRecord, ...] = ()

    @property
    def graduated(self) -> bool:
        return self.stage >= 3

    @property
    def initial_major(self) -> bool:
        return self.initial_result in MAJOR_RESULTS

    def days_since_last(self, today: Optional[date] = None) -> Optional[int]:
        if self.last_date is None:
            return None
        today = _coerce_date(today) or date.today()
        return max(0, (today - self.last_date).days)

    def overdue_ratio(self, today: Optional[date] = None) -> float:
        """逾期度 = 距上次练习天数 / 当前目标冷却天数；无历史视为极高优先。"""
        days = self.days_since_last(today)
        if days is None:
            return 999.0
        return days / max(1, self.cooldown_days)

    def stubborn_weight(self, cfg=None) -> float:
        cfg = cfg or _cfg()
        # 录入即概念/思路也视为一次严重错因，参与池内优先级（但不计入“跌落次数”展示）。
        major_events = self.major_drops + (1 if self.initial_major else 0)
        return (major_events * cfg.stubborn_major_weight
                + self.soft_slips * cfg.stubborn_soft_weight)

    def trajectory(self, limit: int = 5) -> str:
        results = [r.result for r in self.history[-limit:]]
        return " → ".join(results)


def _graduation_threshold(category: str, pure_slip: bool, cfg) -> int:
    if pure_slip:
        return max(1, cfg.graduate_pure_slip_correct)
    if category == "困难":
        return max(1, cfg.graduate_hard_correct)
    if category == "易错":
        return max(1, cfg.graduate_easy_correct)
    return max(1, cfg.graduate_base_correct)


def compute_state(records: Sequence[PracticeRecord], category: str, cfg=None) -> PracticeState:
    """
    按 [日期, 归一化结果] 时序实时推算 Stage / 冷却 / 跌落次数。

    规则要点：
      - 录入行只建立 Stage 0 基线，不视为一次“跌落”；
      - 概念生疏 / 思路 → Stage 0，实质跌落 +1；
      - 读题 / 计算 → 冻结 Stage；连续 2 次或同 Stage 累计 3 次 → 降 1 级；
      - 正确 → Stage 0→1→2，达到毕业条件（基础 2 / 易错困难 3 / 纯失误 2）→ Stage 3；
      - “有效间隔”按不夹带失误的连续正确记录计数；是否到冷却时间由选卷层过滤。
    """
    cfg = cfg or _cfg()
    history = tuple(records or ())
    state = PracticeState(history=history)

    for index, rec in enumerate(history):
        if index == 0:
            state.initial_result = rec.result
            state.initial_date = rec.date
            state.stage0_since = rec.date
            state.last_date = rec.date
            state.last_result = rec.result
            state.pure_slip = rec.result not in MAJOR_RESULTS
            state.cooldown_days = 0
            continue

        if state.stage >= 3:
            # 已毕业题不再参与状态演进，但保留完整历史供报表溯源。
            state.last_date = rec.date
            state.last_result = rec.result
            continue

        if rec.result == RESULT_CORRECT:
            state.consecutive_correct += 1
            state.soft_streak = 0
            threshold = _graduation_threshold(category, state.pure_slip, cfg)
            if state.consecutive_correct >= threshold:
                state.stage = 3
                state.graduation_date = rec.date
                state.cooldown_days = 0
            else:
                old_stage = state.stage
                if state.stage == 0:
                    state.stage = 1
                    state.cooldown_days = max(0, cfg.cooldown_stage0_to_1)
                elif state.stage == 1:
                    state.stage = 2
                    state.cooldown_days = max(0, cfg.cooldown_stage1_to_2)
                else:
                    state.stage = 2
                    state.cooldown_days = max(0, cfg.cooldown_stage2)
                if old_stage != state.stage:
                    state.stage_soft_count = 0
                    if state.stage == 0:
                        state.stage0_since = rec.date

        elif rec.result in MAJOR_RESULTS:
            state.stage = 0
            state.major_drops += 1
            state.consecutive_correct = 0
            state.soft_streak = 0
            state.stage_soft_count = 0
            state.stage0_since = rec.date
            state.pure_slip = False
            state.cooldown_days = max(
                0,
                cfg.cooldown_concept if rec.result == RESULT_CONCEPT
                else cfg.cooldown_thinking,
            )

        elif rec.result in SOFT_RESULTS:
            state.soft_slips += 1
            state.consecutive_correct = 0
            state.soft_streak += 1
            state.stage_soft_count += 1
            old_stage = state.stage
            if (state.soft_streak >= max(1, cfg.soft_slip_consecutive_demote)
                    or state.stage_soft_count >= max(1, cfg.soft_slip_stage_demote)):
                state.stage = max(0, state.stage - 1)
                state.soft_demotions += 1
                state.soft_streak = 0
                state.stage_soft_count = 0
                if state.stage == 0 and old_stage != 0:
                    state.stage0_since = rec.date
            state.cooldown_days = max(0, cfg.cooldown_soft)

        state.last_date = rec.date
        state.last_result = rec.result

    return state


@dataclass
class QuestionProfile:
    """扫描阶段得到的题目画像：元数据 + 历史记录 + 推导状态 + 原始 Kramdown。"""

    doc_id: str
    title: str
    category: str
    history: Tuple[PracticeRecord, ...]
    state: PracticeState
    md: str = ""
    created_date: Optional[date] = None
    tag_warnings: Tuple[InvalidTagWarning, ...] = ()

    def short_title(self) -> str:
        return shorten_title(self.title)


def build_question_profile(doc_id: str, title: str, md: str,
                           created_date=None, today=None) -> QuestionProfile:
    category = classify_document(title)
    records, warnings = parse_practice_table_with_warnings(
        md, created_date=created_date, today=today,
        doc_id=doc_id, doc_title=title,
    )
    history = tuple(records)
    state = compute_state(history, category)
    return QuestionProfile(
        doc_id=doc_id,
        title=title,
        category=category,
        history=history,
        state=state,
        md=md or "",
        created_date=_coerce_date(created_date),
        tag_warnings=tuple(warnings),
    )


# ============================================================
#  Kramdown 清洗工具（兼容思源新版 IAL 格式）
# ============================================================
# 思源新版会在块的正文/标题行后附加 IAL 属性块，例如：
#   # 题目 {: id="..." updated="..."}
#   > 正文
#   > {: id="..." updated="..."}
#   >
#   {: id="..." updated="..."}
# 因此这里先统一清洗 IAL，再做标题匹配与正文提取。
_IAL_RE = re.compile(r'\{:\s*[^}]*\}')


def _strip_ial(text):
    """移除行内 Kramdown IAL 属性块 {: ... }（兼容行内与独立成行两种写法）。"""
    return _IAL_RE.sub('', text or '')


def _heading_text(line):
    """
    若该行是 Markdown 标题，返回去掉 # 前缀与 IAL 后的标题文本；否则返回 None。
    兼容：'# 题目'、'## 答案'、'## 答案 {: id="..."}'、'## 💡 答案'、'#题目' 等。
    """
    m = re.match(r'^\s*(#{1,6})\s*(.*)$', line or '')
    if not m:
        return None
    return _strip_ial(m.group(2)).strip()


def _is_question_heading(heading_text):
    """判断是否为题目区标题（# 题目 / ## 题目），排除“扩展题目XX”。"""
    if not heading_text:
        return False
    core = heading_text.strip('* \t　')
    return core.startswith('题目')


def _is_answer_heading(heading_text):
    """
    判断是否为主答案区标题（## 答案 / ## 💡 答案），
    排除“扩展题目01 答案”这类带前缀的标题。
    """
    if not heading_text:
        return False
    core = heading_text.strip('* \t　').lstrip('💡✅☑✔️').strip()
    return core.startswith('答案')


def _clean_md_line(line):
    """
    清洗单行 Kramdown 正文：
      1. 去除 IAL 属性块 {: ... }
      2. 去除引用标记 >
      3. 去除图片语法与 [图片] 占位符
    返回清洗后的文本（可能为空字符串）。
    """
    s = _strip_ial(line).strip()
    s = re.sub(r'^>\s*', '', s)
    s = re.sub(r'!\[.*?\]\([^)]+\)', '', s)
    s = re.sub(r'\s*\[图片\]\s*', '', s)
    return s.strip()


def _extract_block(content_lines):
    """
    从一组正文行中提取文字与图片路径。
    注意：图片路径必须在清洗 IAL / 引用标记之前提取。
    返回 {"text": "...", "images": [...]}，若均无内容则返回 None。
    """
    # 1) 先提取图片路径（在清理 {:...} 与 > 之前）
    image_paths = []
    for line in content_lines:
        # 图片文件名可能包含空格（例如「屏幕截图 2026-10-14 193932-....png」），
        # 因此路径字符类只排除右括号 / 右尖括号，不再排除空白，避免文件名被截断。
        for m in re.finditer(r'!\[.*?\]\(\s*<?(/?)assets/([^)>]+)', line):
            prefix = "/" if m.group(1) else ""
            full = f"{prefix}assets/{m.group(2).strip()}"
            if full not in image_paths:
                image_paths.append(full)

    # 2) 再清洗文本
    text_parts = []
    for line in content_lines:
        s = _clean_md_line(line)
        if s:
            text_parts.append(s)

    text = "\n".join(text_parts).strip()
    text = re.sub(r'\s*\[图片\]\s*', '', text)
    # 去除 Kramdown 转义符：\任何字符 → 字符本身
    text = re.sub(r'\\(.)', r'\1', text)

    if not text and not image_paths:
        return None
    return {"text": text, "images": image_paths}


# ============================================================
#  精准题目解析（练习卷用）— 重写版 v2.4
# ============================================================
def parse_question(md_source):
    """
    从源码中提取题目内容。
    匹配：以 # 题目 / ## 题目 为标题的行（兼容行尾附带 IAL 属性）。
    结束：遇到主答案标题（## 答案 / ## 💡 答案 / # 答案 等）。
    提取图片路径时需在清理 {:...} 之前执行。
    返回 {"text": "...", "images": [...]}，没有则返回 None。
    """
    if not md_source:
        return None

    raw_lines = md_source.split("\n")

    # 1) 定位题目标题（兼容行尾 IAL）
    start_idx = -1
    for i, line in enumerate(raw_lines):
        if _is_question_heading(_heading_text(line)):
            start_idx = i
            break

    if start_idx == -1:
        return None

    # 2) 截取到主答案标题为止（# 答案 / ## 答案 / ## 💡 答案 及其带 IAL 的写法）
    content_lines = []
    for line in raw_lines[start_idx + 1:]:
        if _is_answer_heading(_heading_text(line)):
            break
        content_lines.append(line)

    return _extract_block(content_lines)


# ============================================================
#  答案解析（答案卷用）— 重写版 v2.4
# ============================================================
def parse_answer(md_source):
    """
    从源码中提取答案内容。
    匹配：主答案标题（## 答案 / ## 💡 答案 及其带 IAL 的写法）。
    结束：遇到下一个非答案标题（例如 ## 扩展题目01）或文档结尾。
    提取图片路径时需在清理 {:...} 之前执行。
    返回 {"text": "...", "images": [...]}，没有则返回 None。
    """
    if not md_source:
        return None

    raw_lines = md_source.split("\n")

    # 1) 定位主答案标题（兼容行尾 IAL）
    start_idx = -1
    for i, line in enumerate(raw_lines):
        if _is_answer_heading(_heading_text(line)):
            start_idx = i
            break

    if start_idx == -1:
        return None

    # 2) 取到下一个非答案标题为止（自动跳过“扩展题目”等后续区块）
    content_lines = []
    for line in raw_lines[start_idx + 1:]:
        ht = _heading_text(line)
        if ht is not None and not _is_answer_heading(ht):
            break
        content_lines.append(line)

    return _extract_block(content_lines)


# ============================================================
#  页数估算
# ============================================================
def estimate_lines(item):
    text = item[4] if len(item) > 4 else ""
    images = item[5] if len(item) > 5 else []
    title_lines = 1
    text_lines = max(1, math.ceil(len(text) / 50))
    image_lines = len(images) * 12
    blank_lines = 1
    return title_lines + text_lines + image_lines + blank_lines


def estimate_total_pages(items):
    if not items:
        return 0
    total_lines = sum(estimate_lines(it) for it in items)
    lines_per_page = 50
    return max(1, math.ceil(total_lines / lines_per_page))


# ============================================================
#  紧凑题目判断（按「图片自然宽度占页宽比例」判定）
# ============================================================
# 页面几何：renderer 从这里导入，@page margin 与本常量同源。
A4_WIDTH_MM = 210
A4_HEIGHT_MM = 297
PAGE_MARGIN_MM = 10
PAGE_CONTENT_WIDTH_MM = A4_WIDTH_MM - 2 * PAGE_MARGIN_MM       # 190mm
GRID_GUTTER_MM = 6                                             # 双栏单元格间距

# 截图采集倍率：错题截图按 2x（HiDPI）采集，一个图像像素 ≈ 0.5 CSS px。
# 实测本库截图正文墨迹高 ≈23px，对应 16px 字号 @2x，故取 192。
SCREENSHOT_DPI = 192.0

# 宽度阈值（占 A4 内容区宽度）：≤60% 一律半栏；>65% 才给通栏；60~65% 保守按半栏。
# 仅在字号归一化功能关闭时沿用旧判定；开启时按「目标字高期望宽度」动态判定。
COMPACT_MAX_WIDTH_RATIO = 0.60
FULL_WIDTH_MIN_RATIO = 0.65
# 无图片时的文本行数上限（纯文字题才看行数）
COMPACT_MAX_TEXT_LINES = 4

# 题卡与双栏几何（与 renderer CSS 保持同源）：
# 半栏列宽 = (内容区宽 - 栏间距) / 2；图片可用宽度还需扣除题卡左右 padding 与边框。
CARD_PADDING_X_MM = 3.0
CARD_BORDER_PX = 1.0
HALF_COLUMN_WIDTH_MM = (PAGE_CONTENT_WIDTH_MM - GRID_GUTTER_MM) / 2
HALF_IMAGE_MAX_WIDTH_MM = (
    HALF_COLUMN_WIDTH_MM
    - 2 * CARD_PADDING_X_MM
    - 2 * CARD_BORDER_PX * 25.4 / 96.0
)   # ≈ 85.47mm
# 半栏内允许的图片宽度压缩容忍度：超过该比例就把题升为通栏，
# 避免为了塞进双栏把目标字号压成蚂蚁。
HALF_WIDTH_SHRINK_TOLERANCE = 0.12
HALF_FORCE_FULL_WIDTH_MM = HALF_IMAGE_MAX_WIDTH_MM / (
    1.0 - HALF_WIDTH_SHRINK_TOLERANCE
)   # ≈ 97.13mm

_IMAGE_SIZE_CACHE: dict = {}


def get_image_size(api_image_path):
    """
    返回图片像素尺寸 (w, h)，取不到返回 None。

    结果按资源路径缓存：一次出卷内排版适配会重建 HTML 最多 11 轮，
    不做缓存则每轮都重新解码同一批 PNG。
    """
    if api_image_path in _IMAGE_SIZE_CACHE:
        return _IMAGE_SIZE_CACHE[api_image_path]
    size = None
    if _HAS_PIL:
        img = _get_pil_image(api_image_path)
        if img is not None:
            try:
                with img:
                    w_px, h_px = img.size
                size = (w_px, h_px)
            except Exception:
                size = None
    _IMAGE_SIZE_CACHE[api_image_path] = size
    return size


def get_image_metrics(api_image_path):
    """返回图片字号归一化分析结果（带缓存）；失败返回 None。"""
    cfg = _cfg()
    return image_analysis.analyze_image(
        api_image_path,
        cfg=cfg,
        screenshot_dpi=SCREENSHOT_DPI,
    )


def clear_image_caches():
    """清空图片尺寸与字号分析内存缓存（测试/配置重载使用）。"""
    _IMAGE_SIZE_CACHE.clear()
    image_analysis.clear_cache()


def image_natural_width_px(api_image_path):
    """
    图片在 CSS 中的自然显示宽度（px）。

    开启字号归一化时，宽度 = 裁边后像素宽 × 目标字高折算倍率；
    低置信度/功能关闭时回退到默认 SCREENSHOT_DPI 折算，并保持「只缩不放」。
    """
    metrics = get_image_metrics(api_image_path)
    if metrics is None:
        return None
    return metrics.natural_width_px


def image_expected_width_mm(api_image_path):
    """图片按目标字高折算后的期望印刷宽度（mm）；取不到返回 None。"""
    metrics = get_image_metrics(api_image_path)
    if metrics is None:
        return None
    return metrics.expected_width_mm


def image_width_ratio(api_image_path):
    """图片自然宽度占 A4 内容区宽度的比例；取不到尺寸返回 None。"""
    natural_px = image_natural_width_px(api_image_path)
    if natural_px is None:
        return None
    return (natural_px * 25.4 / 96.0) / PAGE_CONTENT_WIDTH_MM


def is_compact_item(item):
    """
    判断题目是否放入半栏（可与另一道题并排）。

    规则（宽度优先）：
      - 开启字号归一化（默认）：
        按目标字号算出每张图的期望印刷宽度；若放入半栏会被容器压缩超过
        HALF_WIDTH_SHRINK_TOLERANCE（12%），即期望宽度 > HALF_FORCE_FULL_WIDTH_MM
        （≈97.1mm），则升为通栏；否则半栏。
      - 关闭归一化（兼容旧行为）：沿用 60%/65% 页宽阈值。
      - 无图片：非空文本行数 ≤ COMPACT_MAX_TEXT_LINES → 半栏，否则通栏。
      - 图片尺寸取不到 / Pillow 缺失 → 通栏（保守，避免宽图塞进半栏）。
    """
    text = item[4] if len(item) > 4 else ""
    images = item[5] if len(item) > 5 else []

    if not images:
        text_lines = len([l for l in text.split("\n") if l.strip()]) if text else 0
        return text_lines <= COMPACT_MAX_TEXT_LINES

    cfg = _cfg()
    normalization_enabled = bool(getattr(
        cfg, "image_text_normalization_enabled", True))
    if normalization_enabled:
        for img_path in images:
            expected_mm = image_expected_width_mm(img_path)
            if expected_mm is None:
                return False
            if expected_mm > HALF_FORCE_FULL_WIDTH_MM:
                return False
        return True

    max_ratio = 0.0
    for img_path in images:
        ratio = image_width_ratio(img_path)
        if ratio is None:
            return False
        if ratio > max_ratio:
            max_ratio = ratio
    return max_ratio <= FULL_WIDTH_MIN_RATIO


def estimate_compact_height(item):
    """
    估算题目在半栏容器中的渲染高度（CSS px），用于把高度接近的题目配对到同一行，
    减少页底留白。

    仅用于配对排序，允许近似：文本按 20 字/行、图片按半栏可用宽度等比缩放。
    """
    text = item[4] if len(item) > 4 else ""
    images = item[5] if len(item) > 5 else []

    half_width_px = HALF_IMAGE_MAX_WIDTH_MM * 96 / 25.4   # ≈ 323
    # 卡片内边距 + 标题（12pt 粗体 + 2mm 下边距）
    h = 8.0 + 26.0

    text_lines = 0
    if text:
        text_lines = sum(math.ceil(len(p) / 20) for p in text.split("\n") if p.strip())
    # 11pt / 1.6 行高 ≈ 23.5px
    h += text_lines * 23.5
    if not images:
        h += max(4, math.ceil(text_lines * 0.8) + 2) * 30

    for img_path in images:
        metrics = get_image_metrics(img_path)
        if metrics is None:
            h += 200.0
            continue
        natural_w = metrics.natural_width_px
        natural_h = metrics.natural_height_px
        scale = min(1.0, half_width_px / natural_w) if natural_w > 0 else 1.0
        h += natural_h * scale + 8.0   # 图片上下 margin 各 4px
    return h


# ============================================================
#  选题引擎 (Selection Engine) — 状态机 + 冷却 + 优先级
# ============================================================
def is_report_document(cfg, doc_id: str, title: str) -> bool:
    """报表文档硬隔离：按文档 ID 与标题双重过滤。"""
    if cfg.report_doc_id and doc_id == cfg.report_doc_id:
        return True
    if cfg.report_doc_title:
        last = (title or "").strip().rstrip("/").split("/")[-1].strip()
        if last == cfg.report_doc_title:
            return True
    return False


def _coerce_profile(entry, today=None) -> QuestionProfile:
    if isinstance(entry, QuestionProfile):
        return entry
    doc_id, title = entry[0], entry[1]
    md = entry[6] if len(entry) > 6 and isinstance(entry[6], str) else ""
    if not md:
        md = get_block_kramdown(doc_id) or ""
    return build_question_profile(doc_id, title, md, today=today)


def _is_candidate_due(profile: QuestionProfile, today: date, cfg) -> bool:
    state = profile.state
    if state.graduated:
        return False
    if state.last_date is None:
        return True
    if state.last_date > today:
        return True
    return (today - state.last_date).days >= max(0, state.cooldown_days)


def _is_heavy_stage0(profile: QuestionProfile, cfg) -> bool:
    state = profile.state
    if state.stage != 0:
        return False
    drops = state.major_drops + (1 if state.initial_major else 0)
    return drops >= max(1, cfg.stage0_heavy_drop_threshold)


def _interleave_heavy_stage0(profiles: List[QuestionProfile], cfg) -> List[QuestionProfile]:
    """
    池内已按逾期度/顽固度降序；当高跌落 Stage 0 连续堆积超过上限时，
    与后面最近的 Stage 1/2 巩固题交换位置，避免整卷都是“硬骨头”。
    """
    limit = cfg.stage0_max_consecutive
    if limit <= 0:
        return profiles
    arr = list(profiles)
    run = 0
    for i in range(len(arr)):
        if _is_heavy_stage0(arr[i], cfg):
            run += 1
            if run > limit:
                j = next((k for k in range(i + 1, len(arr))
                          if not _is_heavy_stage0(arr[k], cfg)), None)
                if j is not None:
                    arr[i], arr[j] = arr[j], arr[i]
                    run = 0
                else:
                    run = 0
        else:
            run = 0
    return arr


def _pool_priority_key(profile: QuestionProfile, today: date, cfg):
    state = profile.state
    return (-round(state.overdue_ratio(today), 6),
            -round(state.stubborn_weight(cfg), 6),
            profile.doc_id)


def _profile_to_item(profile: QuestionProfile, today: date):
    md = profile.md or get_block_kramdown(profile.doc_id) or ""
    profile.md = md
    parsed = parse_question(md) if md else None
    if not parsed:
        return None
    state = profile.state
    print(f"   ✅ [{profile.category}] {profile.short_title()} | "
          f"Stage {state.stage} | 最近 {state.last_result or '无'} | "
          f"逾期 {state.overdue_ratio(today):.2f}x | 跌落 {state.major_drops} 次")
    return QuestionItem(profile.doc_id, profile.title, profile.category, None,
                        parsed["text"], parsed["images"], md)


def select_questions(entries, today=None):
    """
    entries: QuestionProfile 列表（也兼容旧的 [(doc_id, title, cat, score), ...]）。

    返回最终入选的 QuestionItem 列表。选卷规则：
      1. 已毕业（Stage 3）不入选；
      2. 距上次练习天数 < 当前目标冷却天数 → 跳过；
      3. 池间顺序：基础 → 易错 → 困难（困难仅在前两池用尽仍不足 MIN_PAGES 时兜底）；
      4. 池内按「逾期度、顽固度」降序，并对高跌落 Stage 0 做适度穿插；
      5. 每加一题前检查 MAX_PAGES。
    """
    cfg = _cfg()
    today = _coerce_date(today) or date.today()

    profiles: List[QuestionProfile] = []
    for entry in entries or []:
        profile = _coerce_profile(entry, today)
        if is_report_document(cfg, profile.doc_id, profile.title):
            print(f"   ⏭️  跳过报表文档：{profile.short_title()}")
            continue
        profiles.append(profile)

    pools: Dict[str, List[QuestionProfile]] = {"基础": [], "易错": [], "困难": []}
    skipped_cooling = 0
    skipped_graduated = 0
    for p in profiles:
        if p.state.graduated:
            skipped_graduated += 1
            continue
        if not _is_candidate_due(p, today, cfg):
            skipped_cooling += 1
            continue
        pools.setdefault(p.category, []).append(p)

    for name in pools:
        pools[name].sort(key=lambda p: _pool_priority_key(p, today, cfg))
        pools[name] = _interleave_heavy_stage0(pools[name], cfg)

    print(f"🎯 候选池: 基础 {len(pools['基础'])} / 易错 {len(pools['易错'])} / "
          f"困难 {len(pools['困难'])}（冷却中 {skipped_cooling}，已毕业 {skipped_graduated}）")

    selected: List[QuestionItem] = []
    page_cap_hit = False

    def try_add(profile: QuestionProfile) -> bool:
        if estimate_total_pages(selected) >= cfg.max_pages:
            return False
        item = _profile_to_item(profile, today)
        if item:
            selected.append(item)
        return True

    # 1) 基础 → 易错（严格保持池间顺序）
    for cat in ("基础", "易错"):
        for profile in pools.get(cat, []):
            if estimate_total_pages(selected) >= cfg.max_pages:
                print(f"   ⏹️  已达最大页数限制 {cfg.max_pages} 页，停止添加{cat}题")
                page_cap_hit = True
                break
            try_add(profile)
        if page_cap_hit:
            break

    current_pages = estimate_total_pages(selected)
    print(f"📊 当前已选题数: {len(selected)}，估算页数: ~{current_pages} 页")

    # 2) 困难池仅在前两池用尽且仍不足 MIN_PAGES 时兜底
    if not page_cap_hit and current_pages < cfg.min_pages and pools["困难"]:
        print(f"📌 页数不足 {cfg.min_pages} 页，从困难池兜底补充"
              f"（共 {len(pools['困难'])} 道候选题）……")
        for profile in pools["困难"]:
            if estimate_total_pages(selected) >= cfg.min_pages:
                break
            if estimate_total_pages(selected) >= cfg.max_pages:
                print(f"   ⏹️  已达最大页数限制 {cfg.max_pages} 页，停止补充困难题")
                break
            if try_add(profile):
                print(f"   ➕ 补充困难题: {profile.short_title()}")
    elif current_pages < cfg.min_pages:
        yellow = "\033[93m"
        reset = "\033[0m"
        print(f"\n{yellow}{'⚠️ ' * 10}")
        print(f"  ⚠️  警告：当前仅 ~{current_pages} 页，不足 {cfg.min_pages} 页，")
        print('       且无"困难"题可补充。请考虑增加 TARGET_FOLDERS 范围')
        print(f"       或调整冷却/毕业参数。")
        print(f"{'⚠️ ' * 10}{reset}\n")

    final_pages = estimate_total_pages(selected)
    print(f"📊 最终选题数: {len(selected)}，估算页数: ~{final_pages} 页")
    return selected
