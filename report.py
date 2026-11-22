# -*- coding: utf-8 -*-
"""
错题拼卷机 —— 思源进度报表

职责：
  1. 从 QuestionProfile 列表生成纯 Markdown 汇总；
  2. 以「全量覆盖」方式写入思源专用报表文档；
  3. 任何写入/配置错误只返回失败信息，绝不向上抛异常中断 PDF 主流程。

依赖方向：main → report → parser / siyuan_api → config
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

import config as config_module
from parser import (
    MAJOR_RESULTS,
    SOFT_RESULTS,
    STANDARD_RESULTS,
    QuestionProfile,
    _coerce_date,
    is_report_document,
    shorten_title,
)
from siyuan_api import (
    create_doc_with_md,
    find_doc_by_title,
    update_doc_markdown,
)

STAGE_LABELS = ("Stage 0", "Stage 1", "Stage 2", "已毕业")
CATEGORIES = ("基础", "易错", "困难")


def _cfg():
    return config_module.get_config()


def _md_cell(text) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _stage_label(profile: QuestionProfile) -> str:
    return STAGE_LABELS[min(3, max(0, profile.state.stage))]


def _collect_tag_warnings(profiles: Sequence[QuestionProfile]) -> List:
    """汇总本次扫描到的非法标签告警（保留扫描顺序）。"""
    warnings = []
    for p in profiles:
        warnings.extend(getattr(p, "tag_warnings", ()) or ())
    return warnings


def _tag_warning_lines(warnings: Sequence) -> List[str]:
    """报表最顶部的「异常标签待修正」区块；无告警时返回空列表。"""
    if not warnings:
        return []
    lines = [
        "## 0. 异常标签待修正",
        "",
        f"> ⚠️ 检测到 **{len(warnings)} 条**第 6 列「错误类型」标签无法识别（拼写必须精确匹配 5 个标准值）。"
        "请点击下方文档进入思源，按「日期 / 行号」定位修正。",
        "",
        "| 文档 | 日期 / 行号 | 写错的标签 | 本次处理 |",
        "| --- | --- | --- | --- |",
    ]
    for w in warnings:
        title = _md_cell(shorten_title(w.doc_title)) if w.doc_title else w.doc_id
        when = f"{w.date_label} / 第 {w.line_no} 行"
        if w.counted:
            handling = f"已回退第 3 列 → {w.fallback_result}"
        else:
            handling = "未计入状态机" + (f"（{w.reason}）" if w.reason else "")
        lines.append(
            f"| [[{title}]] (({w.doc_id})) | {when} | `{_md_cell(w.raw_text)}` | {handling} |"
        )
    return lines


def _result_distribution(profiles: Sequence[QuestionProfile], since: Optional[date]) -> Counter:
    counts: Counter = Counter()
    for p in profiles:
        for rec in p.history:
            if since is not None and rec.date < since:
                continue
            counts[rec.result] += 1
    return counts


def _window_counts(profiles: Sequence[QuestionProfile], since: Optional[date]) -> Dict[str, int]:
    stats = {"practice": 0, "entries": 0, "graduates": 0}
    for p in profiles:
        for rec in p.history:
            if since is not None and rec.date < since:
                continue
            if rec.kind == "录入":
                stats["entries"] += 1
            else:
                stats["practice"] += 1
        if p.state.graduation_date is not None:
            if since is None or p.state.graduation_date >= since:
                stats["graduates"] += 1
    return stats


def _distribution_lines(counts: Counter, total: int) -> List[str]:
    lines = []
    for result in STANDARD_RESULTS:
        n = counts.get(result, 0)
        pct = (n / total * 100.0) if total else 0.0
        lines.append(f"- {result}：{n} 次（{pct:.1f}%）")
    return lines


def _conversion_stats(profiles: Sequence[QuestionProfile]) -> Dict[str, float]:
    cohort = [p for p in profiles if p.state.initial_result in MAJOR_RESULTS]
    total = len(cohort)
    graduated = 0
    pure_soft = 0
    for p in cohort:
        post = p.history[1:]
        if p.state.graduated:
            graduated += 1
        if post and all(r.result in SOFT_RESULTS for r in post):
            pure_soft += 1
    converted = sum(
        1 for p in cohort
        if p.state.graduated
        or (len(p.history) > 1 and all(r.result in SOFT_RESULTS for r in p.history[1:]))
    )
    return {
        "total": total,
        "graduated": graduated,
        "pure_soft": pure_soft,
        "converted": converted,
        "converted_ratio": (converted / total * 100.0) if total else 0.0,
    }


def build_report_markdown(profiles: Sequence[QuestionProfile], cfg=None,
                          today=None) -> str:
    """生成报表 Markdown（纯文本，全量覆盖写入思源专用文档）。"""
    cfg = cfg or _cfg()
    today = _coerce_date(today) or date.today()
    profiles = list(profiles or [])

    lines: List[str] = []
    lines.append("# 错题进度追踪")
    lines.append("")
    lines.append(f"> 自动生成于 {today.isoformat()}；每次运行全量覆盖，请勿手工编辑。")
    lines.append("")

    tag_warnings = _collect_tag_warnings(profiles)
    warning_lines = _tag_warning_lines(tag_warnings)
    if warning_lines:
        lines.extend(warning_lines)
        lines.append("")

    # ---- 1. 状态快照 ----
    lines.append("## 1. 题库状态快照")
    lines.append("")
    lines.append("| 难度 | Stage 0 | Stage 1 | Stage 2 | 已毕业 | 合计 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for cat in CATEGORIES:
        bucket = [p for p in profiles if p.category == cat]
        counts = [sum(1 for p in bucket if p.state.stage == i) for i in range(4)]
        lines.append(
            f"| {cat} | {counts[0]} | {counts[1]} | {counts[2]} | {counts[3]} | {len(bucket)} |"
        )
    all_counts = [sum(1 for p in profiles if p.state.stage == i) for i in range(4)]
    lines.append(
        f"| **合计** | **{all_counts[0]}** | **{all_counts[1]}** | "
        f"**{all_counts[2]}** | **{all_counts[3]}** | **{len(profiles)}** |"
    )
    lines.append("")

    # ---- 2. 未来到期预测 ----
    lines.append(f"## 2. 未来 {cfg.report_future_days} 天到期预测")
    lines.append("")
    lines.append("| 日期 | 星期 | 恢复可抽题数 |")
    lines.append("| --- | --- | ---: |")
    weekdays = "一二三四五六日"
    for offset in range(cfg.report_future_days + 1):
        day = today + timedelta(days=offset)
        due_count = 0
        for p in profiles:
            if p.state.graduated:
                continue
            if p.state.last_date is None:
                due_date = today
            else:
                due_date = p.state.last_date + timedelta(days=max(0, p.state.cooldown_days))
            if due_date < today:
                due_date = today
            if due_date == day:
                due_count += 1
        label = "今天" if offset == 0 else f"+{offset}"
        lines.append(f"| {day.isoformat()}（{label}） | 周{weekdays[day.weekday()]} | {due_count} |")
    lines.append("")

    # ---- 3. 错因构成与演变 ----
    recent_since = today - timedelta(days=max(0, cfg.report_recent_days - 1))
    recent_counts = _result_distribution(profiles, recent_since)
    all_counts_res = _result_distribution(profiles, None)
    recent_stats = _window_counts(profiles, recent_since)
    all_stats = _window_counts(profiles, None)
    recent_total = sum(recent_counts.values())
    all_total = sum(all_counts_res.values())

    lines.append("## 3. 错因构成与演变趋势")
    lines.append("")
    lines.append(f"### 近 {cfg.report_recent_days} 天")
    lines.append("")
    lines.append(f"- 练习记录：{recent_stats['practice']} 次")
    lines.append(f"- 新录入：{recent_stats['entries']} 道")
    lines.append(f"- 新毕业：{recent_stats['graduates']} 道")
    lines.append(f"- 结果分布（含录入，共 {recent_total} 条）：")
    lines.extend(_distribution_lines(recent_counts, recent_total))
    lines.append("")
    lines.append("### 全量历史")
    lines.append("")
    lines.append(f"- 练习记录：{all_stats['practice']} 次")
    lines.append(f"- 录入记录：{all_stats['entries']} 道")
    lines.append(f"- 已毕业：{all_stats['graduates']} 道")
    lines.append(f"- 结果分布（含录入，共 {all_total} 条）：")
    lines.extend(_distribution_lines(all_counts_res, all_total))
    lines.append("")
    conv = _conversion_stats(profiles)
    lines.append("### 初始错因转化")
    lines.append("")
    lines.append(f"- 最初因「概念生疏 / 思路」录入：{conv['total']} 道")
    lines.append(f"- 其中后续仅出现「读题错误 / 计算错误」：{conv['pure_soft']} 道")
    lines.append(f"- 其中已毕业：{conv['graduated']} 道")
    lines.append(f"- 转化为纯软失误或已毕业：{conv['converted']} 道"
                 f"（{conv['converted_ratio']:.1f}%）")
    lines.append("")

    # ---- 4. 顽固题红榜 ----
    def stubborn_key(p: QuestionProfile):
        state = p.state
        days_in_stage0 = 0
        if state.stage == 0 and state.stage0_since is not None:
            days_in_stage0 = max(0, (today - state.stage0_since).days)
        severity = state.major_drops + (1 if state.initial_major else 0)
        return (severity, days_in_stage0)

    ranked = sorted(
        [p for p in profiles if not p.state.graduated],
        key=stubborn_key,
        reverse=True,
    )[:max(0, cfg.report_top_n)]
    lines.append(f"## 4. 顽固题红榜（Top {max(0, cfg.report_top_n)}）")
    lines.append("")
    if not ranked:
        lines.append("_暂无题目。_")
    else:
        lines.append("| 排名 | 题目 | 难度 | Stage | Stage 0 停留 | 跌落 | 最近轨迹 |")
        lines.append("| ---: | --- | --- | --- | ---: | ---: | --- |")
        for rank, p in enumerate(ranked, 1):
            state = p.state
            days_in_stage0 = 0
            if state.stage == 0 and state.stage0_since is not None:
                days_in_stage0 = max(0, (today - state.stage0_since).days)
            severity = state.major_drops + (1 if state.initial_major else 0)
            title = _md_cell(shorten_title(p.title))
            trajectory = _md_cell(state.trajectory(5) or "无记录")
            lines.append(
                f"| {rank} | [[{title}]] (({p.doc_id})) | {p.category} | "
                f"{_stage_label(p)} | {days_in_stage0} 天 | {severity} 次 | {trajectory} |"
            )
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("_由错题拼卷机自动生成；如无需报表，将 config.json 的 REPORT_ENABLED 设为 false。_")
    return "\n".join(lines) + "\n"


def write_report(profiles: Sequence[QuestionProfile], cfg=None,
                 today=None) -> Tuple[bool, str]:
    """
    生成并全量覆盖写入报表文档。

    返回 (success, message)；未启用/未配置/网络失败均返回 False 且不抛异常，
    由 main 记录警告后继续 PDF 流程。
    """
    cfg = cfg or _cfg()
    if not cfg.report_enabled:
        return False, "报表未启用（REPORT_ENABLED=false）"

    try:
        markdown = build_report_markdown(profiles, cfg, today)
        doc_id = cfg.report_doc_id

        if not doc_id:
            if not cfg.report_notebook_id:
                return False, ("报表未配置目标：请填写 REPORT_DOC_ID，"
                               "或同时填写 REPORT_NOTEBOOK_ID + REPORT_DOC_TITLE")
            doc_id = find_doc_by_title(cfg.report_doc_title, cfg.report_notebook_id)
            if not doc_id:
                new_id = create_doc_with_md(
                    cfg.report_notebook_id, cfg.report_doc_title, markdown)
                if not new_id:
                    return False, f"报表文档创建失败：{cfg.report_doc_title}"
                return True, f"✅ 报表已创建并写入：{cfg.report_doc_title}（{new_id}）"

        if update_doc_markdown(doc_id, markdown):
            return True, f"✅ 报表已全量更新：{cfg.report_doc_title}（{doc_id}）"
        return False, f"报表写入失败（文档 ID: {doc_id}）"
    except Exception as e:  # 故障隔离：报表失败绝不阻断 PDF 主流程
        return False, f"报表写入异常（已跳过，不影响出卷）：{e}"
