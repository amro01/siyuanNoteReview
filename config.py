# -*- coding: utf-8 -*-
"""
错题拼卷机 —— 配置模块

职责：
  1. 定义 Config 数据类，集中承载所有运行期配置项；
  2. 从 config.json 读取并校验，返回 Config 实例；
  3. 以单例方式提供配置，替代原先散落在 siyuan_client.py 中的模块级全局变量。

设计约束（重要）：
  - 本模块在 import 时**不读文件、不访问网络、不产生任何副作用**；
  - 配置的加载由调用方显式触发（当前为 main() 中的 load_config()）。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional

# ============================================================
#  非 config.json 驱动的固定默认常量
# ============================================================
DEFAULT_SIYUAN_HOST_MODE = "auto"
DEFAULT_CONNECT_TIMEOUT = 3.0     # TCP 建连超时（秒）
DEFAULT_READ_TIMEOUT = 30.0       # 响应读取超时（秒）
DEFAULT_CONNECT_RETRIES = 2       # 建连失败后的额外重试次数
DEFAULT_RETRY_BACKOFF = 0.5       # 重试退避基数（秒）：等待 = 基数 * 2^attempt
DEFAULT_PROBE_TIMEOUT = 1.5       # 单候选地址 TCP 预检超时（秒）
DEFAULT_MAX_PAGES = 10
# 旧算法遗留项：仍被读取以兼容旧 config.json，但新选题引擎不再使用。
DEFAULT_SCORE_THRESHOLD = None
DEFAULT_EXCLUDE_RECENT_DAYS = 2

# ---- 间隔状态机默认值（全部可通过 config.json 覆盖） ----
DEFAULT_COOLDOWN_CONCEPT = 2          # 概念生疏：重置 Stage 0，冷却 2 天
DEFAULT_COOLDOWN_THINKING = 1         # 思路：重置 Stage 0，冷却 1 天
DEFAULT_COOLDOWN_SOFT = 3             # 读题/计算错误：冻结当前 Stage，冷却 3 天
DEFAULT_COOLDOWN_STAGE0_TO_1 = 4      # Stage 0 → 1 后冷却 4 天
DEFAULT_COOLDOWN_STAGE1_TO_2 = 7      # Stage 1 → 2 后冷却 7 天
DEFAULT_COOLDOWN_STAGE2 = 7           # Stage 2 内未毕业时继续冷却 7 天
DEFAULT_SOFT_SLIP_CONSECUTIVE_DEMOTE = 2   # 连续 2 次软失误 → 降 1 级
DEFAULT_SOFT_SLIP_STAGE_DEMOTE = 3         # 同阶段累计 3 次软失误 → 降 1 级
DEFAULT_GRADUATE_BASE_CORRECT = 2     # 基础题连续正确次数
DEFAULT_GRADUATE_EASY_CORRECT = 3     # 易错题连续正确次数
DEFAULT_GRADUATE_HARD_CORRECT = 3     # 困难题连续正确次数
DEFAULT_GRADUATE_PURE_SLIP_CORRECT = 2     # 全程仅软失误时的快速通道
DEFAULT_STUBBORN_MAJOR_WEIGHT = 3.0   # 排序：概念/思路跌落权重
DEFAULT_STUBBORN_SOFT_WEIGHT = 1.0    # 排序：软失误累计权重
DEFAULT_STAGE0_HEAVY_DROP_THRESHOLD = 2    # 被视作“高跌落 Stage 0”的门槛
DEFAULT_STAGE0_MAX_CONSECUTIVE = 2    # 同一卷面最多连续堆积的高跌落 Stage 0 题数

# ---- 报表默认值 ----
DEFAULT_REPORT_ENABLED = False
DEFAULT_REPORT_DOC_TITLE = "错题进度追踪"
DEFAULT_REPORT_RECENT_DAYS = 14
DEFAULT_REPORT_TOP_N = 10
DEFAULT_REPORT_FUTURE_DAYS = 7

# ---- 截图字号自适应归一化默认值 ----
DEFAULT_IMAGE_TEXT_NORMALIZATION_ENABLED = True
DEFAULT_IMAGE_TARGET_TEXT_PT = 13.0

# ============================================================
#  config.json 键名 ↔ Config 字段（唯一权威映射）
# ============================================================
# load_config 只允许读取这里列出的键；tests/test_config.py 逐键校验
# config.json.example 中的每个键都能落到对应 Config 字段，避免“配置写了但被静默丢弃”。
CONFIG_KEY_TO_FIELD = {
    "SIYUAN_URL": "siyuan_url",
    "SIYUAN_HOST_MODE": "siyuan_host_mode",
    "API_TOKEN": "api_token",
    "NOTEBOOK_ID": "notebook_id",
    "SIYUAN_DATA_PATH": "siyuan_data_path",
    "TARGET_FOLDERS": "target_folders",
    # 旧算法遗留项：继续接受，避免旧 config.json 报错；新选题引擎不再使用。
    "SCORE_THRESHOLD": "score_threshold",
    "MIN_PAGES": "min_pages",
    "MAX_PAGES": "max_pages",
    "EXCLUDE_RECENT_DAYS": "exclude_recent_days",
    "CONNECT_TIMEOUT": "connect_timeout",
    "READ_TIMEOUT": "read_timeout",
    "CONNECT_RETRIES": "connect_retries",
    "RETRY_BACKOFF": "retry_backoff",
    "PROBE_TIMEOUT": "probe_timeout",
    "COOLDOWN_CONCEPT": "cooldown_concept",
    "COOLDOWN_THINKING": "cooldown_thinking",
    "COOLDOWN_SOFT": "cooldown_soft",
    "COOLDOWN_STAGE0_TO_1": "cooldown_stage0_to_1",
    "COOLDOWN_STAGE1_TO_2": "cooldown_stage1_to_2",
    "COOLDOWN_STAGE2": "cooldown_stage2",
    "SOFT_SLIP_CONSECUTIVE_DEMOTE": "soft_slip_consecutive_demote",
    "SOFT_SLIP_STAGE_DEMOTE": "soft_slip_stage_demote",
    "GRADUATE_BASE_CORRECT": "graduate_base_correct",
    "GRADUATE_EASY_CORRECT": "graduate_easy_correct",
    "GRADUATE_HARD_CORRECT": "graduate_hard_correct",
    "GRADUATE_PURE_SLIP_CORRECT": "graduate_pure_slip_correct",
    "STUBBORN_MAJOR_WEIGHT": "stubborn_major_weight",
    "STUBBORN_SOFT_WEIGHT": "stubborn_soft_weight",
    "STAGE0_HEAVY_DROP_THRESHOLD": "stage0_heavy_drop_threshold",
    "STAGE0_MAX_CONSECUTIVE": "stage0_max_consecutive",
    "REPORT_ENABLED": "report_enabled",
    "REPORT_DOC_ID": "report_doc_id",
    "REPORT_NOTEBOOK_ID": "report_notebook_id",
    "REPORT_DOC_TITLE": "report_doc_title",
    "REPORT_RECENT_DAYS": "report_recent_days",
    "REPORT_TOP_N": "report_top_n",
    "REPORT_FUTURE_DAYS": "report_future_days",
    # 截图字号自适应归一化
    "IMAGE_TEXT_NORMALIZATION_ENABLED": "image_text_normalization_enabled",
    "IMAGE_TARGET_TEXT_PT": "image_target_text_pt",
}

REQUIRED_CONFIG_KEYS = (
    "SIYUAN_URL",
    "API_TOKEN",
    "NOTEBOOK_ID",
    "SIYUAN_DATA_PATH",
    "TARGET_FOLDERS",
)

# 旧键名 → 现行键名。命中时必须报错而不是继续执行：
# 用空/错误 Token 反复请求思源会触发 429「认证失败次数过多」并临时锁定。
CONFIG_KEY_ALIASES = {
    "TOKEN": "API_TOKEN",
    "SIYUAN_TOKEN": "API_TOKEN",
    "API_KEY": "API_TOKEN",
    "NOTEBOOK": "NOTEBOOK_ID",
}

# config.json.example 中的占位符。绝不允许拿它们发起真实请求。
_TOKEN_PLACEHOLDERS = {
    "",
    "YOUR_API_TOKEN",
    "YOUR_TOKEN",
    "CHANGE_ME",
    "REPLACE_ME",
}


@dataclass
class Config:
    """错题拼卷机的全部运行期配置。"""

    siyuan_url: str
    api_token: str
    notebook_id: str
    siyuan_data_path: str
    target_folders: List[str]
    # 旧算法遗留项：仅用于兼容旧配置，不再参与选题。
    # 字段顺序保持旧版位置契约（score_threshold, min_pages, max_pages, exclude_recent_days）。
    score_threshold: Optional[int] = DEFAULT_SCORE_THRESHOLD
    min_pages: int = 1
    max_pages: int = DEFAULT_MAX_PAGES
    exclude_recent_days: int = DEFAULT_EXCLUDE_RECENT_DAYS
    siyuan_host_mode: str = DEFAULT_SIYUAN_HOST_MODE
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = DEFAULT_READ_TIMEOUT
    connect_retries: int = DEFAULT_CONNECT_RETRIES
    retry_backoff: float = DEFAULT_RETRY_BACKOFF
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT

    # 间隔状态机
    cooldown_concept: int = DEFAULT_COOLDOWN_CONCEPT
    cooldown_thinking: int = DEFAULT_COOLDOWN_THINKING
    cooldown_soft: int = DEFAULT_COOLDOWN_SOFT
    cooldown_stage0_to_1: int = DEFAULT_COOLDOWN_STAGE0_TO_1
    cooldown_stage1_to_2: int = DEFAULT_COOLDOWN_STAGE1_TO_2
    cooldown_stage2: int = DEFAULT_COOLDOWN_STAGE2
    soft_slip_consecutive_demote: int = DEFAULT_SOFT_SLIP_CONSECUTIVE_DEMOTE
    soft_slip_stage_demote: int = DEFAULT_SOFT_SLIP_STAGE_DEMOTE
    graduate_base_correct: int = DEFAULT_GRADUATE_BASE_CORRECT
    graduate_easy_correct: int = DEFAULT_GRADUATE_EASY_CORRECT
    graduate_hard_correct: int = DEFAULT_GRADUATE_HARD_CORRECT
    graduate_pure_slip_correct: int = DEFAULT_GRADUATE_PURE_SLIP_CORRECT
    stubborn_major_weight: float = DEFAULT_STUBBORN_MAJOR_WEIGHT
    stubborn_soft_weight: float = DEFAULT_STUBBORN_SOFT_WEIGHT
    stage0_heavy_drop_threshold: int = DEFAULT_STAGE0_HEAVY_DROP_THRESHOLD
    stage0_max_consecutive: int = DEFAULT_STAGE0_MAX_CONSECUTIVE

    # 思源报表
    report_enabled: bool = DEFAULT_REPORT_ENABLED
    report_doc_id: str = ""
    report_notebook_id: str = ""
    report_doc_title: str = DEFAULT_REPORT_DOC_TITLE
    report_recent_days: int = DEFAULT_REPORT_RECENT_DAYS
    report_top_n: int = DEFAULT_REPORT_TOP_N
    report_future_days: int = DEFAULT_REPORT_FUTURE_DAYS

    # 截图字号自适应归一化
    image_text_normalization_enabled: bool = DEFAULT_IMAGE_TEXT_NORMALIZATION_ENABLED
    image_target_text_pt: float = DEFAULT_IMAGE_TARGET_TEXT_PT

    @property
    def headers(self) -> Dict[str, str]:
        """思源 API 请求头（由 API_TOKEN 派生）。"""
        return {
            "Authorization": f"Token {self.api_token}",
            "Content-Type": "application/json",
        }


def _as_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _abort_config(message: str) -> None:
    """配置在联网前就无法使用时立即退出，避免向思源发送错误 Token。"""
    print(f"❌ 配置错误：{message}")
    sys.exit(1)


def _validate_config_keys(raw: dict) -> None:
    """校验键名与必填项；任何会导致空 Token 的情况都在此拦截。"""
    for legacy, current in CONFIG_KEY_ALIASES.items():
        if legacy in raw and current not in raw:
            _abort_config(
                f"检测到旧键名 {legacy!r}，当前版本只读取 {current!r}。"
                f"请把 config.json 中的 {legacy!r} 改为 {current!r} 后重试。"
            )

    unknown = sorted(set(raw) - set(CONFIG_KEY_TO_FIELD))
    if unknown:
        print(f"⚠️  未知配置项将被忽略（请检查拼写）: {', '.join(unknown)}")

    missing = [key for key in REQUIRED_CONFIG_KEYS if not raw.get(key)]
    if missing:
        _abort_config(
            f"缺少必填项或值为空: {', '.join(missing)}。"
            f"可参考 config.json.example 补齐。"
        )

    token = str(raw.get("API_TOKEN", "")).strip()
    if token.upper() in _TOKEN_PLACEHOLDERS or token.upper().startswith("YOUR_"):
        _abort_config(
            "API_TOKEN 仍是空值或占位符。请在思源「设置 → 关于 → API Token」复制真实 Token "
            "填入 config.json。为避免触发思源 429「认证失败次数过多」锁定，"
            "本次运行未发起任何网络请求。"
        )


def load_config(config_path: str = "config.json") -> Config:
    """
    从 config.json 读取并校验配置，返回 Config 实例。

    兼容旧配置文件：SCORE_THRESHOLD / EXCLUDE_RECENT_DAYS / MAX_PAGES / 网络相关项
    缺失时使用默认值；旧阈值项仍被读取，但新选题引擎不再使用。
    """
    if not os.path.isfile(config_path):
        print(f"❌ 未找到配置文件 {config_path}")
        print("   请复制 config.json.example 为 config.json，并填写你的实际配置。")
        print("   参考命令: cp config.json.example config.json")
        sys.exit(1)

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        _abort_config(f"无法读取 {config_path}: {exc}")

    if not isinstance(cfg, dict):
        _abort_config(f"{config_path} 顶层必须是 JSON 对象")

    _validate_config_keys(cfg)

    # auto : 依次探测 [配置地址, 127.0.0.1, localhost, 默认网关]，自动适配 NAT / mirrored 模式
    # fixed: 仅使用 SIYUAN_URL 中的地址，不做自动探测
    host_mode = str(cfg.get("SIYUAN_HOST_MODE", DEFAULT_SIYUAN_HOST_MODE)).strip().lower()
    if host_mode not in ("auto", "fixed"):
        print(f"⚠️  未知的 SIYUAN_HOST_MODE={host_mode!r}，已回退为 auto")
        host_mode = "auto"

    return Config(
        siyuan_url=str(cfg["SIYUAN_URL"]).strip(),
        api_token=str(cfg["API_TOKEN"]).strip(),
        notebook_id=cfg["NOTEBOOK_ID"],
        siyuan_data_path=cfg["SIYUAN_DATA_PATH"],
        target_folders=cfg["TARGET_FOLDERS"],
        min_pages=_as_int(cfg.get("MIN_PAGES"), 1),
        max_pages=_as_int(cfg.get("MAX_PAGES"), DEFAULT_MAX_PAGES),
        score_threshold=cfg.get("SCORE_THRESHOLD", DEFAULT_SCORE_THRESHOLD),
        exclude_recent_days=_as_int(cfg.get("EXCLUDE_RECENT_DAYS"), DEFAULT_EXCLUDE_RECENT_DAYS),
        siyuan_host_mode=host_mode,
        connect_timeout=float(cfg.get("CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)),
        read_timeout=float(cfg.get("READ_TIMEOUT", DEFAULT_READ_TIMEOUT)),
        connect_retries=int(cfg.get("CONNECT_RETRIES", DEFAULT_CONNECT_RETRIES)),
        retry_backoff=float(cfg.get("RETRY_BACKOFF", DEFAULT_RETRY_BACKOFF)),
        probe_timeout=float(cfg.get("PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT)),
        cooldown_concept=_as_int(cfg.get("COOLDOWN_CONCEPT"), DEFAULT_COOLDOWN_CONCEPT),
        cooldown_thinking=_as_int(cfg.get("COOLDOWN_THINKING"), DEFAULT_COOLDOWN_THINKING),
        cooldown_soft=_as_int(cfg.get("COOLDOWN_SOFT"), DEFAULT_COOLDOWN_SOFT),
        cooldown_stage0_to_1=_as_int(cfg.get("COOLDOWN_STAGE0_TO_1"), DEFAULT_COOLDOWN_STAGE0_TO_1),
        cooldown_stage1_to_2=_as_int(cfg.get("COOLDOWN_STAGE1_TO_2"), DEFAULT_COOLDOWN_STAGE1_TO_2),
        cooldown_stage2=_as_int(cfg.get("COOLDOWN_STAGE2"), DEFAULT_COOLDOWN_STAGE2),
        soft_slip_consecutive_demote=_as_int(
            cfg.get("SOFT_SLIP_CONSECUTIVE_DEMOTE"), DEFAULT_SOFT_SLIP_CONSECUTIVE_DEMOTE),
        soft_slip_stage_demote=_as_int(
            cfg.get("SOFT_SLIP_STAGE_DEMOTE"), DEFAULT_SOFT_SLIP_STAGE_DEMOTE),
        graduate_base_correct=_as_int(
            cfg.get("GRADUATE_BASE_CORRECT"), DEFAULT_GRADUATE_BASE_CORRECT),
        graduate_easy_correct=_as_int(
            cfg.get("GRADUATE_EASY_CORRECT"), DEFAULT_GRADUATE_EASY_CORRECT),
        graduate_hard_correct=_as_int(
            cfg.get("GRADUATE_HARD_CORRECT"), DEFAULT_GRADUATE_HARD_CORRECT),
        graduate_pure_slip_correct=_as_int(
            cfg.get("GRADUATE_PURE_SLIP_CORRECT"), DEFAULT_GRADUATE_PURE_SLIP_CORRECT),
        stubborn_major_weight=_as_float(
            cfg.get("STUBBORN_MAJOR_WEIGHT"), DEFAULT_STUBBORN_MAJOR_WEIGHT),
        stubborn_soft_weight=_as_float(
            cfg.get("STUBBORN_SOFT_WEIGHT"), DEFAULT_STUBBORN_SOFT_WEIGHT),
        stage0_heavy_drop_threshold=_as_int(
            cfg.get("STAGE0_HEAVY_DROP_THRESHOLD"), DEFAULT_STAGE0_HEAVY_DROP_THRESHOLD),
        stage0_max_consecutive=_as_int(
            cfg.get("STAGE0_MAX_CONSECUTIVE"), DEFAULT_STAGE0_MAX_CONSECUTIVE),
        report_enabled=_as_bool(cfg.get("REPORT_ENABLED"), DEFAULT_REPORT_ENABLED),
        report_doc_id=str(cfg.get("REPORT_DOC_ID", "") or "").strip(),
        report_notebook_id=str(cfg.get("REPORT_NOTEBOOK_ID", "") or "").strip(),
        report_doc_title=str(
            cfg.get("REPORT_DOC_TITLE", DEFAULT_REPORT_DOC_TITLE) or DEFAULT_REPORT_DOC_TITLE
        ).strip(),
        report_recent_days=_as_int(
            cfg.get("REPORT_RECENT_DAYS"), DEFAULT_REPORT_RECENT_DAYS),
        report_top_n=_as_int(cfg.get("REPORT_TOP_N"), DEFAULT_REPORT_TOP_N),
        report_future_days=_as_int(
            cfg.get("REPORT_FUTURE_DAYS"), DEFAULT_REPORT_FUTURE_DAYS),
        image_text_normalization_enabled=_as_bool(
            cfg.get("IMAGE_TEXT_NORMALIZATION_ENABLED"),
            DEFAULT_IMAGE_TEXT_NORMALIZATION_ENABLED),
        image_target_text_pt=_as_float(
            cfg.get("IMAGE_TARGET_TEXT_PT"), DEFAULT_IMAGE_TARGET_TEXT_PT),
    )


# ============================================================
#  配置单例访问（显式触发，非导入期）
# ============================================================
_CONFIG: Optional[Config] = None


def set_config(cfg: Config) -> Config:
    """显式设置配置单例（供 shim / 测试注入）。"""
    global _CONFIG
    _CONFIG = cfg
    return _CONFIG


def get_config(config_path: str = "config.json") -> Config:
    """获取配置单例；若尚未加载则按需加载（由调用方显式触发）。"""
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config(config_path)
    return _CONFIG


def reset_config() -> None:
    """清空配置单例（供测试或配置重载使用）。"""
    global _CONFIG
    _CONFIG = None
