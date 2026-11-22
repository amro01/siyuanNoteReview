# -*- coding: utf-8 -*-
"""
思源笔记 —— 错题拼卷机 · 顶层编排入口

职责：把「扫描 → 状态推算 → 选题 → 出卷 → 报表 → 统计」串成单一流程，
      自身不承载任何解析 / 网络 / 渲染细节。

依赖方向（严格单向）：
    main → renderer → parser → siyuan_api → config
    main → report   → parser / siyuan_api → config
"""

from __future__ import annotations

import os
import sys
from datetime import datetime

import config as config_module

from siyuan_api import (
    # 地址解析与连通性
    reset_resolved_base,
    _split_siyuan_url,
    _candidate_hosts,
    resolve_siyuan_base,
    # 思源仓储
    find_target_dirs,
    explain_unmatched_targets,
    list_sy_files_in_dir,
    get_doc_title,
    get_block_kramdown,
    # 运行态计数器（共享可变对象，main 读取时拿到的即最新值）
    _ASSET_FETCH_FAILED,
)
from parser import (
    # 状态推算
    build_question_profile,
    # 分类 / 标题
    classify_document,
    shorten_title,
    # 版式估算
    estimate_total_pages,
    # 选题引擎
    select_questions,
)
from renderer import (
    generate_html_practice,
    generate_html_answer,
    compile_with_layout,
)
from report import is_report_document, write_report


def collect_documents(cfg, today=None):
    """
    连通性预检 + 扫描目标目录 + 解析每道题的练习时序 → QuestionProfile 列表。

    报表文档在扫描阶段即按「文档 ID + 报表标题」双重过滤，绝不允许进入错题池。
    """
    # 0) 连通性预检（fail-fast）
    if resolve_siyuan_base() is None:
        _scheme, _host, _port = _split_siyuan_url(cfg.siyuan_url)
        _probed = ", ".join(f"{h}:{_port}" for h in _candidate_hosts(_host))
        print("❌ 无法连接到思源笔记 API，已提前终止。")
        print(f"   配置地址: {cfg.siyuan_url}（SIYUAN_HOST_MODE={cfg.siyuan_host_mode}）")
        print(f"   已探测候选: {_probed}")
        print()
        print("   排查清单：")
        print("     1) 思源是否开启网络伺服（设置 → 关于 → 网络伺服），监听地址建议改为 0.0.0.0")
        print("     2) Windows 防火墙入站放行 6806/TCP，且使用 -Profile Any")
        print("        PowerShell(管理员): New-NetFirewallRule -DisplayName 'SiYuan 6806 (WSL)' "
              "-Direction Inbound -Protocol TCP -LocalPort 6806 -Action Allow -Profile Any")
        print("     3) 如需彻底摆脱网关漂移：在 %USERPROFILE%\\.wslconfig 增加 [wsl2] "
              "networkingMode=mirrored，再执行 wsl --shutdown")
        print("     4) 休眠/唤醒后 NAT 端点可能失效：Windows 侧执行 wsl --shutdown 后重开 WSL")
        print("     注意：ping 不通宿主机是 WSL2 正常现象，判断链路请用 TCP 探测。")
        sys.exit(1)

    print(f"🔗 链路已就绪，超时配置: 建连 {cfg.connect_timeout}s / 读取 {cfg.read_timeout}s，"
          f"建连重试 {cfg.connect_retries} 次\n")

    # 1) 查找目录
    target_dirs = find_target_dirs()
    matched_names = {d["name"] for d in target_dirs}
    unmatched = [str(t).strip() for t in cfg.target_folders
                 if str(t).strip() not in matched_names]

    if unmatched or not target_dirs:
        explain_unmatched_targets(unmatched, partial=bool(target_dirs))
    if not target_dirs:
        return []

    print(f"📁 正在针对以下目录扫描：")
    for d in target_dirs:
        print(f"   📂 {d['name']}  (hpath: {d['hpath']}, id: {d['id']})")

    # 2) 收集文档与时序
    profiles = []
    _debug_kramdown = os.environ.get("DEBUG_KRAMDOWN", "") == "1"
    _debug_kramdown_written = False
    for td in target_dirs:
        sy_files = list_sy_files_in_dir(td)
        print(f"\n📂 [{td['name']}] 找到 {len(sy_files)} 个文档")

        for entry in sy_files:
            name, doc_id = entry[0], entry[1]
            created = entry[2] if len(entry) > 2 else None
            title = get_doc_title(doc_id)
            if title is None:
                print(f"   ⚠️  {name} → 获取标题失败")
                continue

            if is_report_document(cfg, doc_id, title):
                print(f"   ⏭️  跳过报表文档（防误扫隔离）: {shorten_title(title)}")
                continue

            cat = classify_document(title)
            short = shorten_title(title)
            md = get_block_kramdown(doc_id)

            # [DEBUG] 将第一个成功获取到的文档原始 Kramdown 写入 debug_kramdown.txt
            if _debug_kramdown and not _debug_kramdown_written and md:
                try:
                    with open("debug_kramdown.txt", "w", encoding="utf-8") as _df:
                        _df.write(f"# doc_name: {name}\n")
                        _df.write(f"# doc_id: {doc_id}\n")
                        _df.write(f"# title: {title}\n")
                        _df.write("# ---- raw kramdown begin ----\n")
                        _df.write(md)
                        _df.write("\n# ---- raw kramdown end ----\n")
                    print(f"   🐞 [DEBUG] 已将首个文档原始 Kramdown 写入 debug_kramdown.txt（{len(md)} 字符）")
                except Exception as _e:
                    print(f"   ⚠️  [DEBUG] 写入 debug_kramdown.txt 失败: {_e}")
                _debug_kramdown_written = True

            profile = build_question_profile(doc_id, title, md or "",
                                             created_date=created, today=today)
            profiles.append(profile)
            for warning in profile.tag_warnings:
                print(f"\033[93m   {warning.format_console()}\033[0m")
            state = profile.state
            last = state.last_result or "无"
            print(f"   📄 {name} → {short}  [{cat}]  "
                  f"Stage {state.stage} | 最近 {last} | 跌落 {state.major_drops}")

    if not profiles:
        print("\n❌ 未找到任何文档。")
        print("   可能原因：目标目录下没有子文档（填的是叶子文档而非章节目录）。")
        print("   请检查 TARGET_FOLDERS 配置。")
        return []

    return profiles


def main():
    cfg = config_module.load_config()
    config_module.set_config(cfg)
    reset_resolved_base()

    now = datetime.now()
    today = now.date()
    current_time_str = now.strftime('%Y-%m-%d %H:%M')
    file_time_str = now.strftime('%Y%m%d_%H%M')

    practice_pdf = f"今日练习_{file_time_str}.pdf"
    answer_pdf = f"今日练习_答案_{file_time_str}.pdf"

    target_folders_str = ", ".join(cfg.target_folders)

    print("=" * 60)
    print("📋 思源笔记 —— 错题拼卷机 (HTML + WeasyPrint 版)")
    print("=" * 60)

    print(f"\n🎯 当前选题范围: {cfg.target_folders}")
    print(f"   目标页数: {cfg.min_pages} ~ {cfg.max_pages} 页")
    print(f"   冷却: 概念 {cfg.cooldown_concept}d / 思路 {cfg.cooldown_thinking}d / "
          f"软失误 {cfg.cooldown_soft}d / Stage0→1 {cfg.cooldown_stage0_to_1}d / "
          f"Stage1→2 {cfg.cooldown_stage1_to_2}d")
    print(f"   毕业: 基础 {cfg.graduate_base_correct} / 易错 {cfg.graduate_easy_correct} / "
          f"困难 {cfg.graduate_hard_correct} / 纯失误 {cfg.graduate_pure_slip_correct} 次正确")
    print(f"   报表: {'开启 → ' + cfg.report_doc_title if cfg.report_enabled else '关闭'}")
    print()

    # 0~2) 连通性预检 + 扫描 + 时序解析
    profiles = collect_documents(cfg, today=today)
    if not profiles:
        return

    # 3) 状态机选卷
    print(f"\n{'=' * 60}")
    print("🎯 选题引擎启动（间隔状态机 + 动态冷却）")
    print(f"{'=' * 60}")

    selected = select_questions(profiles, today=today)

    # 3.5) 报表：失败只告警，绝不阻断 PDF 主流程
    print(f"\n{'=' * 60}")
    print("📝 错题进度追踪报表")
    print(f"{'=' * 60}")
    report_ok, report_msg = write_report(profiles, cfg, today=today)
    print(f"   {report_msg}")
    if cfg.report_enabled and not report_ok:
        print("   ⚠️  报表写入失败已隔离，继续生成 PDF。")

    if not selected:
        print("\n❌ 没有符合选题条件的题目。")
        return

    # 4) 生成练习卷 HTML → PDF
    print(f"\n{'=' * 60}")
    print(f"📦 正在生成练习卷 HTML ({len(selected)} 道大题)……")
    success, msg = compile_with_layout(
        lambda state: generate_html_practice(
            selected, current_time_str, target_folders_str, state
        ),
        practice_pdf,
    )
    print(f"   {msg}")

    # 5) 生成答案卷 HTML → PDF
    print(f"\n📦 正在生成答案卷 HTML ({len(selected)} 道)……")
    success2, msg2 = compile_with_layout(
        lambda state: generate_html_answer(
            selected, current_time_str, target_folders_str, state
        ),
        answer_pdf,
    )
    print(f"   {msg2}")

    # 6) 统计
    print(f"\n{'=' * 60}")
    print(f"📊 统计")
    print(f"   共 {len(selected)} 道大题")
    print(f"   练习卷: {practice_pdf}")
    print(f"   答案卷: {answer_pdf}")
    print(f"   估算 ~{estimate_total_pages(selected)} 页 (A4)")
    if _ASSET_FETCH_FAILED:
        print(f"   ⚠️  有 {_ASSET_FETCH_FAILED} 处图片未能获取（详见上方告警；"
              f"请检查 SIYUAN_DATA_PATH 与网络连通性）")
    if not success or not success2:
        print(f"\n⚠️  部分 PDF 文件编译失败，请检查上述错误信息。")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
