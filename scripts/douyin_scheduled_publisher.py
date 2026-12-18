#!/usr/bin/env python3
"""分身抖音（MIUI XSpace User 999）定时发布 / 草稿箱原子工具（V3.7）。

功能：
1. 无线 ADB 推送已通过双层 QC 的成片 .mp4 与 3:4 竖版封面 .jpg 至手机相册，并通过
   Android 13 MediaStore (`content call --uri content://media --method scan_file`) 即时注册；
2. 拉起指定 Android 用户（默认 `--user 999` 分身抖音），自动选片、设置 3:4 自定义封面（零裁切）；
3. 严格按 SKU 在「我的橱窗 / 选品车」匹配同款商品并挂载小黄车（严禁模糊错挂；若未找到精确
   SKU，默认 fail-closed 拦截或按 `--on-missing-sku draft` 退回存草稿并告警）；
4. 支持调用抖音原生「AI 润色」与多高热 `#话题` 挂载，并对润色结果做零价格/零极限词合规复检；
5. 通过 RapidOCR 三行冗余闭环拨轮精确设置次日错峰「定时发布」时间（默认次日
   `11:45` / `17:35` / `20:20` 北京时间），避开整点竞争高峰；
6. 确认上传完成后，可通过本次 push-media 返回的 batch_id 显式清理本次中转文件。

用法示例：
  # 查看次日三档错峰发布时间计划（dry-run，无需连接手机）
  python scripts/douyin_scheduled_publisher.py --plan-slots 3

  # 实机定时发布单条视频至分身抖音（次日 17:35）
  python scripts/douyin_scheduled_publisher.py \\
    --serial 192.168.1.100:5555 --user 999 --action push-media \\
    --video workspace/2026-12-01/03_publish/2026-12-01_DY26651_立领腰带中长大衣_v1.mp4 \\
    --cover workspace/2026-12-01/03_publish/2026-12-01_DY26651_立领腰带中长大衣_v1_cover.jpg \\
    --tag DY26651

  # 闭环拨动定时发布时间滚轮至次日 17:35（北京时间）
  python scripts/douyin_scheduled_publisher.py \\
    --serial 192.168.1.100:5555 --action dial-picker \\
    --schedule-date tomorrow --schedule-time 17:35 --out-png dy26651_ready.png
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="strict")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="strict")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.tools.adb_transport import adb_screencap_bytes, run_adb_with_reconnect

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# ── 默认常量 ──────────────────────────────────────────────────────────────────
DEFAULT_DOUYIN_PKG = "com.ss.android.ugc.aweme"
DEFAULT_DOUYIN_ACTIVITY = "com.ss.android.ugc.aweme/.splash.SplashActivity"
DEFAULT_DUAL_USER_ID = 999
DEFAULT_REMOTE_DRAFT_DIR = "/storage/emulated/0/DCIM/DouyinDraft"
BATCH_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,48}-[0-9a-f]{32}")


def _batch_media_paths(batch_id: str) -> Tuple[str, str]:
    if not BATCH_ID_PATTERN.fullmatch(batch_id):
        raise ValueError("必须提供 push-media 返回的 batch_id")
    return (
        f"{DEFAULT_REMOTE_DRAFT_DIR}/{batch_id}.mp4",
        f"{DEFAULT_REMOTE_DRAFT_DIR}/{batch_id}_cover.jpg",
    )


def validate_local_media_template(video_path: Path, spec_path: str = "", plan_path: str = "") -> Dict[str, Any]:
    """Fail closed on task/plan template conflict and measured media duration before device access."""
    from src.core.editorial_templates import resolve_template
    spec = {}
    plan = {}
    if spec_path:
        with open(spec_path, "r", encoding="utf-8-sig") as f:
            spec = json.load(f)
    if plan_path:
        with open(plan_path, "r", encoding="utf-8-sig") as f:
            plan = json.load(f)
    template_id, template = resolve_template(spec)
    plan_id = plan.get("editorial_template") if plan else None
    if plan_id and plan_id != template_id:
        raise ValueError(f"模板标识冲突: job_spec={template_id}, plan={plan_id}")
    if not video_path.is_file():
        raise FileNotFoundError(f"视频文件不存在: {video_path}")
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video_path)],
                           capture_output=True, text=True, encoding="utf-8", errors="strict", check=True)
    duration = float(json.loads(probe.stdout)["format"]["duration"])
    low, high = template["duration_range"]
    if not low <= duration <= high:
        raise ValueError(f"实测媒体时长 {duration:.3f}s 超出模板 {template_id} 范围 {low:g}~{high:g}s")
    result = {"editorial_template": template_id, "duration_sec": duration}
    if template_id == "decision_28_40":
        from src.core.editorial_templates import verify_copy_file
        result["publish_copy"] = verify_copy_file(spec, plan, video_path.with_name("copywriting.md"))
    return result

# 女装带货短视频次日三档错峰黄金发布时间（Asia/Shanghai 北京时间）
# 避开 12:00 / 18:00 / 20:00 整点扎堆发片潮，提前 15-25 分钟完成审核与冷启动：
# - 11:45：承接 12:00-13:15 午休刷机高峰
# - 17:35：承接 18:00-19:30 下班通勤与饭前逛女装高峰
# - 20:20：承接 20:30-22:30 晚间女装全天最高成交窗口
RECOMMENDED_STAGGERED_SLOTS: Tuple[str, ...] = ("11:45", "17:35", "20:20")
# 账号处于每日 2 条挂车视频限额时，优先取午休 + 晚间成交双主峰
RECOMMENDED_STAGGERED_SLOTS_2: Tuple[str, ...] = ("11:45", "20:20")
DEFAULT_PUBLISH_QUEUE_PATH = "workspace/publish_queue.json"
# 无线 ADB 端点缓存（由久一坊采集器与发布器共享），用于补全 adb.exe 候选路径
DEFAULT_WIRELESS_CACHE_PATH = r"D:\tmp\dy-video-state\adb_wireless.json"
# 中文直输可用的系统输入法（ADBKeyboard 广播注入，免 root、免 u2 IME 依赖）
ADB_KEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"
ADB_INPUT_B64_ACTION = "ADB_INPUT_B64"

# 抖音购物车视频每日数量限额弹窗特征词（命中立即 Fail-Closed 中止挂车发布，禁止裸发）
QUOTA_LIMIT_KEYWORDS: Tuple[str, ...] = (
    "购物车视频数量已经达到限额",
    "可发布的购物车视频数量已经达到限额",
    "明日再尝试添加商品",
    "请明日再尝试添加商品到视频中",
)


class QuotaLimitExceededError(RuntimeError):
    """抖音当日可发布的购物车视频数量已达平台硬限额（需延期至次日优先补排）。"""


class HumanVerificationRequiredError(RuntimeError):
    """检测到抖音人机安全验证（滑块/拼图/点选），必须立即 Fail-Closed 中止一切自动操作。"""


MIUI_WIRELESS_BANNER_KEYWORDS: Tuple[str, ...] = (
    "已连接到无线调试",
    "点按即可关闭无线调试",
    "无线调试已连接",
)

HUMAN_VERIFICATION_STRONG_KEYWORDS: Tuple[str, ...] = (
    "请完成安全验证",
    "安全验证",
    "拖拽到这里",
    "向右滑动完成拼图",
    "拖动滑块",
    "完成拼图",
    "请按顺序点击",
    "最重的动物",
    "旋转图片",
    "验证后继续",
    "滑块验证",
)

HUMAN_VERIFICATION_COMBO_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("滑动", "拼图"),
    ("验证", "刷新"),
    ("拖动", "验证"),
)


# 合规校验：润色后正文禁止出现价格数字或典型广告法极限词
# 注：法定纺织品成分标注（如 100%绵羊毛/桑蚕丝/纯棉）按 GB/T 属于客观成分，不误判为功效绝对化用语
_LEGAL_FABRIC_100_RE = re.compile(
    r"100%\s*(?:绵羊毛|羊毛|山羊绒|羊绒|桑蚕丝|真丝|纯棉|全棉|棉|亚麻|莫代尔|聚酯纤维|白鹅绒|白鸭绒)"
)
PROHIBITED_COPY_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"[¥￥]\s*\d+", "含人民币价格符号"),
    (r"\d+(?:\.\d+)?\s*(?:元|块|折|米)", "含明确价格/折扣表述"),
    (r"(?:全网最|史上最|第一名|顶级|极致|绝对|100%|百分百|秒杀全网|包治|永久)", "含广告法极限/绝对化用语"),
)

def _wireless_cache_paths() -> Tuple[str, ...]:
    """返回无线 ADB 端点缓存文件的标准探测顺序。"""
    return (
        DEFAULT_WIRELESS_CACHE_PATH,
        str(PROJECT_ROOT / "output" / "collector_debug" / "adb_wireless.json"),
        "output/collector_debug/adb_wireless.json",
        str(Path.home() / ".dy-video-state" / "adb_wireless.json"),
    )


def resolve_default_wireless_serial(explicit_serial: str = "") -> str:
    """按显式参数、ADB_WIRELESS_TARGET 环境变量、无线缓存 JSON 顺序解析目标设备序列号。"""
    direct = str(explicit_serial or "").strip()
    if direct:
        return direct
    env_target = (os.environ.get("ADB_WIRELESS_TARGET") or "").strip()
    if env_target:
        return env_target
    for cfg_path in (
        DEFAULT_WIRELESS_CACHE_PATH,
        str(PROJECT_ROOT / "output" / "collector_debug" / "adb_wireless.json"),
        "output/collector_debug/adb_wireless.json",
    ):
        try:
            saved = json.loads(Path(cfg_path).read_text(encoding="utf-8")).get("serial")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(saved, str) and saved.strip():
            return saved.strip()
    return ""


def _default_adb_candidates() -> Tuple[str, ...]:
    """按环境变量、PATH、无线缓存与本机 platform-tools 常见位置探测 adb 可执行文件。"""
    env_adb = (os.environ.get("ADB_PATH") or "").strip()
    cands: List[str] = []
    if env_adb:
        cands.append(env_adb)
    which_adb = shutil.which("adb")
    if which_adb:
        cands.append(which_adb)
    for cfg_path in _wireless_cache_paths():
        try:
            saved = json.loads(Path(cfg_path).read_text(encoding="utf-8")).get("adb_path")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(saved, str) and saved.strip():
            cands.append(saved.strip())
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = (os.environ.get(env_key) or "").strip()
        if root:
            cands.append(str(Path(root) / "platform-tools" / "adb.exe"))
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        cands.append(str(Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe"))
    home = Path.home()
    cands.extend(
        [
            str(home / "Downloads" / "Mobile Devices" / "one-sku-study" / "one-sku-study" / "platform-tools" / "adb.exe"),
            str(home / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / "adb.exe"),
            r"D:\tools\platform-tools-latest-windows\platform-tools\adb.exe",
            "adb",
        ]
    )
    return tuple(cands)


# ── 纯函数工具（便于单元测试与 Agent 复用）─────────────────────────────────────
def resolve_beijing_now(now: Optional[_dt.datetime] = None) -> _dt.datetime:
    """返回北京时间（Asia/Shanghai）当前时间。"""
    if now is not None:
        return now
    if ZoneInfo is not None:
        try:
            return _dt.datetime.now(ZoneInfo("Asia/Shanghai"))
        except Exception:
            pass
    return _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8)))


def resolve_schedule_datetime(
    schedule_date: str,
    schedule_time: str,
    now: Optional[_dt.datetime] = None,
) -> _dt.datetime:
    """解析目标定时发布日期与时间（默认次日，校验 >= 当前时间 + 2 小时且 <= 14 天）。"""
    bj_now = resolve_beijing_now(now)
    date_s = (schedule_date or "tomorrow").strip().lower()
    if date_s in ("tomorrow", "next_day", "next", "明天", "次日"):
        target_d = (bj_now + _dt.timedelta(days=1)).date()
    elif date_s in ("today", "今天"):
        target_d = bj_now.date()
    else:
        m_ymd = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", date_s)
        m_md = re.fullmatch(r"(\d{1,2})[月/-](\d{1,2})日?", date_s)
        if m_ymd:
            target_d = _dt.date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
        elif m_md:
            target_d = _dt.date(bj_now.year, int(m_md.group(1)), int(m_md.group(2)))
        else:
            raise ValueError(f"无法解析定时日期: {schedule_date!r}（支持 tomorrow / YYYY-MM-DD / M月D日）")

    m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})", (schedule_time or "").strip())
    if not m_hm:
        raise ValueError(f"无法解析定时时间: {schedule_time!r}（应为 HH:MM，例如 17:35）")
    hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"定时时间越界: {hh:02d}:{mm:02d}")

    target_dt = _dt.datetime(target_d.year, target_d.month, target_d.day, hh, mm, tzinfo=bj_now.tzinfo)
    if target_dt < bj_now + _dt.timedelta(hours=2):
        raise ValueError(
            f"抖音定时发布要求至少提前 2 小时：当前北京时间 {bj_now.strftime('%Y-%m-%d %H:%M')}，"
            f"目标 {target_dt.strftime('%Y-%m-%d %H:%M')} 不满足要求"
        )
    if target_dt > bj_now + _dt.timedelta(days=14):
        raise ValueError(f"抖音定时发布最多支持未来 14 天内，目标 {target_dt.strftime('%Y-%m-%d %H:%M')} 超限")
    return target_dt


def format_douyin_picker_date(dt: _dt.datetime) -> str:
    """将日期格式化为抖音时间滚轮格式（不补零，如 `12月2日`）。"""
    return f"{dt.month}月{dt.day}日"


def plan_next_day_slots(
    count: int = 3,
    custom_slots: Optional[Sequence[str]] = None,
    now: Optional[_dt.datetime] = None,
) -> List[Dict[str, str]]:
    """生成次日（明天）错峰发布时间槽列表（2 条配额默认取午休+晚间黄金双峰 11:45 / 20:20）。"""
    if count <= 0:
        raise ValueError("count 必须 >= 1")
    if custom_slots:
        slots = list(custom_slots)
    elif count == 2:
        slots = list(RECOMMENDED_STAGGERED_SLOTS_2)
    else:
        slots = list(RECOMMENDED_STAGGERED_SLOTS)
    if count > len(slots):
        raise ValueError(f"请求槽位数 {count} 超出预设档位数 {len(slots)}，请通过 --slots 自定义")
    bj_now = resolve_beijing_now(now)
    tomorrow = (bj_now + _dt.timedelta(days=1)).date()
    result: List[Dict[str, str]] = []
    for idx in range(count):
        hm = slots[idx]
        dt = resolve_schedule_datetime(tomorrow.isoformat(), hm, now=bj_now)
        result.append(
            {
                "slot_index": str(idx + 1),
                "date_iso": dt.strftime("%Y-%m-%d"),
                "picker_date": format_douyin_picker_date(dt),
                "time_hm": dt.strftime("%H:%M"),
                "datetime_bj": dt.strftime("%Y-%m-%d %H:%M"),
            }
        )
    return result


def parse_bounds(bounds: str) -> Optional[Tuple[int, int, int, int]]:
    m = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", (bounds or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def normalize_sku_token(text: str) -> str:
    """规范化 SKU 标识：去空格并转大写（兼容 `S265 76` vs `S26576`）。"""
    return re.sub(r"\s+", "", (text or "").upper())


OUT_OF_STOCK_KEYWORDS: Tuple[str, ...] = (
    "无库存",
    "已售罄",
    "库存0",
    "库存 0",
    "已下架",
    "失效",
)
# 商品卡片区域判定：同一 SKU 标题与库存文本的纵向邻近容差（px）
SKU_CARD_Y_TOLERANCE = 160
# 商品卡片邻近电商信号词（用于区分真实商品卡片与「历史搜索」短标签）
SKU_CARD_SIGNAL_KEYWORDS: Tuple[str, ...] = ("到手价", "月销", "赚", "库存", "佣金", "售罄", "抢光", "下架")
# 结果列表区域兜底基线（无 Tab 栏时卡片 y1 必须不低于此值）
SKU_RESULT_LIST_MIN_Y = 340
# 截断卡片判定：标题含省略号且邻近至少命中 N 类电商信号
TRUNCATED_CARD_MIN_SIGNAL_HITS = 2
TRUNCATED_CARD_PRICE_TOLERANCE = 1.0
# 「历史搜索」标题下方紧邻标签带的判定纵深（px）与短芯片文本长度上限
HISTORY_CHIP_BAND_PX = 420
HISTORY_CHIP_MAX_CHARS = 16
# 商品列表 Tab 栏（选品车 / 我的橱窗 / 专属高佣）锚点文案
SKU_TAB_BAR_KEYWORDS: Tuple[str, ...] = ("选品车", "我的橱窗", "专属高佣")
# 「选品车」空态时需切换的 Tab 名称（V4.2：优先「专属高佣」高佣池，回退我的橱窗）
SKU_TAB_SWITCH_LABELS: Tuple[str, ...] = ("专属高佣", "我的橱窗")
# 抖音短标题硬上限（V4.3.2：超长直接截断，避免输入框截断导致正文与预期不一致）
SHORT_TITLE_MAX_CHARS = 10


def _node_center_y(bounds: Optional[Tuple[int, int, int, int]]) -> Optional[int]:
    if not bounds:
        return None
    return (bounds[1] + bounds[3]) // 2


def _is_out_of_stock_text(text: str) -> bool:
    norm = re.sub(r"\s+", "", (text or ""))
    for kw in OUT_OF_STOCK_KEYWORDS:
        if re.sub(r"\s+", "", kw) in norm:
            return True
    return False


def _collect_sku_card_texts(xml_text: str) -> List[Tuple[str, Tuple[int, int, int, int]]]:
    """提取可参与商品卡片匹配的文本节点（跳过空文本、无尺寸 bounds 与 EditText 输入框）。"""
    texts: List[Tuple[str, Tuple[int, int, int, int]]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return texts
    for node in root.iter("node"):
        if "EditText" in (node.attrib.get("class") or ""):
            continue
        txt = (node.attrib.get("text") or "").strip()
        if not txt:
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b or (b[2] - b[0] <= 0 or b[3] - b[1] <= 0):
            continue
        texts.append((txt, b))
    return texts


def _find_history_search_y(texts: Sequence[Tuple[str, Tuple[int, int, int, int]]]) -> Optional[int]:
    """定位「历史搜索」标题节点中心 Y（不存在返回 None）。"""
    for txt, b in texts:
        if "历史搜索" in txt:
            return _node_center_y(b)
    return None


def _has_card_signal(texts: Sequence[str]) -> bool:
    return any(any(kw in t for kw in SKU_CARD_SIGNAL_KEYWORDS) for t in texts)


def find_all_exact_sku_nodes_in_xml(xml_text: str, sku_id: str) -> List[Dict[str, Any]]:
    """在抖音商品列表中找出全部精确命中 SKU 的卡片节点，并按邻近文本判定各卡片是否有库存。"""
    target_sku = normalize_sku_token(sku_id)
    if not target_sku or not xml_text:
        return []
    texts = _collect_sku_card_texts(xml_text)
    if not texts:
        return []
    hist_y = _find_history_search_y(texts)

    pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(target_sku)}(?![A-Z0-9])")
    matches: List[Dict[str, Any]] = []
    for txt, b in texts:
        if len(txt) < 4:
            continue
        if not pattern.search(normalize_sku_token(txt)):
            continue
        x1, y1, x2, y2 = b
        cy = (y1 + y2) // 2
        neighbours = [
            (t, bb) for t, bb in texts
            if t is not txt and bb != b
            and abs((_node_center_y(bb) or 0) - cy) <= SKU_CARD_Y_TOLERANCE
        ]
        neighbour_texts = [t for t, _ in neighbours]
        if (
            hist_y is not None
            and len(txt) <= HISTORY_CHIP_MAX_CHARS
            and hist_y < cy <= hist_y + HISTORY_CHIP_BAND_PX
            and not _has_card_signal(neighbour_texts)
        ):
            continue
        status_texts = [t for t in neighbour_texts if _is_out_of_stock_text(t)]
        matches.append(
            {
                "title": txt,
                "bounds": [x1, y1, x2, y2],
                "checkbox_xy": [70, y1 + 125],
                "in_stock": not status_texts,
                "stock_texts": status_texts,
            }
        )
    return matches


def _find_sku_tab_bar_bottom_y(texts: Sequence[Tuple[str, Tuple[int, int, int, int]]]) -> Optional[int]:
    """若页面存在商品列表 Tab 栏（选品车 / 我的橱窗 / 专属高佣），返回其底边 Y。"""
    bottoms = [
        b[3] for txt, b in texts
        if any(kw in txt for kw in SKU_TAB_BAR_KEYWORDS) and len(txt) <= 12
    ]
    return max(bottoms) if bottoms else None


def _xml_has_active_sku_search_query(xml_text: str, sku_id: str, max_y2: int) -> bool:
    """确认当前页面顶部搜索框确实处于针对目标 SKU 的检索结果态（防未搜索 Tab 误挂）。"""
    target_sku = normalize_sku_token(sku_id)
    if not target_sku or not xml_text:
        return False
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return False
    pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(target_sku)}(?![A-Z0-9])")
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip()
        if not txt or not pattern.search(normalize_sku_token(txt)):
            continue
        cls = node.attrib.get("class") or ""
        b = parse_bounds(node.attrib.get("bounds", ""))
        if "EditText" in cls:
            return True
        if b and b[3] <= max_y2:
            return True
    return False


def _count_result_commerce_card_rows(
    texts: Sequence[Tuple[str, Tuple[int, int, int, int]]],
    min_y1: int,
) -> int:
    """按纵向聚类统计结果列表区内的全部商品卡片总数（含未截断卡片）。"""
    anchor_ys = sorted(
        _node_center_y(b) or 0
        for txt, b in texts
        if b[1] >= min_y1 and any(kw in txt for kw in ("到手价", "月销", "赚"))
    )
    if not anchor_ys:
        return 0
    clusters = 1
    prev_y = anchor_ys[0]
    for y in anchor_ys[1:]:
        if y - prev_y > SKU_CARD_Y_TOLERANCE:
            clusters += 1
            prev_y = y
    return clusters


def _extract_price_values(texts: Sequence[str]) -> List[float]:
    """从卡片邻近文本中提取商品售价（忽略「赚￥xx」佣金，兼容拆行「到手价」+「520」）。"""
    prices: List[float] = []
    has_price_label = any("到手价" in t for t in texts)
    for t in texts:
        cleaned = re.sub(r"赚\s*[¥￥]?\s*\d+(?:\.\d+)?", "", t)
        for m in re.finditer(r"[¥￥]\s*(\d+(?:\.\d+)?)", cleaned):
            try:
                prices.append(float(m.group(1)))
            except ValueError:
                continue
        if not any(ch in cleaned for ch in "¥￥"):
            m = re.search(r"到手价\s*(\d+(?:\.\d+)?)", cleaned)
            if m:
                try:
                    prices.append(float(m.group(1)))
                except ValueError:
                    pass
            elif has_price_label and re.fullmatch(r"\d+(?:\.\d{1,2})?", cleaned.strip()):
                try:
                    prices.append(float(cleaned.strip()))
                except ValueError:
                    pass
    return prices


def find_unique_truncated_search_card_in_xml(
    xml_text: str,
    sku_id: str,
    *,
    expected_price: Optional[float] = None,
    brand_hints: Sequence[str] = (),
) -> Optional[Dict[str, Any]]:
    """搜索结果标题被省略号截断时的安全兜底：仅当确认已搜目标 SKU 且结果区全局唯一卡片通过核验才返回。

    严格 Fail-Closed：未证实搜索框含目标 SKU、结果列表总卡片数 != 1、无库存、价格不符或品牌提示词未命中均返回 None。
    """
    if not str(sku_id or "").strip() or not xml_text:
        return None
    texts = _collect_sku_card_texts(xml_text)
    if not texts:
        return None
    tab_y2 = _find_sku_tab_bar_bottom_y(texts)
    min_y1 = (tab_y2 + 1) if tab_y2 is not None else SKU_RESULT_LIST_MIN_Y
    if not _xml_has_active_sku_search_query(xml_text, sku_id, max_y2=min_y1):
        return None
    if _count_result_commerce_card_rows(texts, min_y1) != 1:
        return None

    cards: List[Tuple[str, Tuple[int, int, int, int], List[str]]] = []
    for txt, b in texts:
        if b[1] < min_y1:
            continue
        if ".." not in txt and "…" not in txt:
            continue
        cy = (b[1] + b[3]) // 2
        neighbour_texts = [
            t for t, bb in texts
            if bb != b and -60 <= ((_node_center_y(bb) or 0) - cy) <= 240
        ]
        signal_hits = sum(
            1 for kw in ("到手价", "月销", "赚", "库存") if any(kw in t for t in neighbour_texts)
        )
        if signal_hits < TRUNCATED_CARD_MIN_SIGNAL_HITS:
            continue
        cards.append((txt, b, neighbour_texts))
    if len(cards) != 1:
        return None

    title, bounds, neighbour_texts = cards[0]
    out_of_stock_words = ("售罄", "下架", "无货", "抢光")
    if any(
        _is_out_of_stock_text(t) or any(w in t for w in out_of_stock_words)
        for t in neighbour_texts
    ):
        return None
    if expected_price is not None:
        prices = _extract_price_values(neighbour_texts)
        if not any(abs(p - float(expected_price)) <= TRUNCATED_CARD_PRICE_TOLERANCE for p in prices):
            return None
    hints = [str(h).strip() for h in (brand_hints or ()) if str(h).strip()]
    if hints and not any(h in title for h in hints):
        return None

    x1, y1, x2, y2 = bounds
    return {
        "title": title,
        "bounds": [x1, y1, x2, y2],
        "checkbox_xy": [70, y1 + 125],
        "in_stock": True,
        "stock_texts": [],
        "matched_by": "unique_truncated_card",
    }


def _brand_hints_from_title(title: str) -> List[str]:
    """从已核实商品标题中提取品牌/品名提示词（英文品牌串与【】内品牌词）。"""
    text = str(title or "").strip()
    if not text:
        return []
    hints: List[str] = []
    m = re.match(r"([A-Za-z][A-Za-z0-9]{2,})", text)
    if m:
        hints.append(m.group(1))
    for m in re.finditer(r"[【\[]([^】\]]{2,12})[】\]]", text):
        hints.append(m.group(1))
    return hints


def find_exact_sku_node_in_xml(xml_text: str, sku_id: str) -> Optional[Dict[str, object]]:
    """在抖音「我的橱窗 / 选品车」UI 树中严格匹配精确 SKU（拒绝模糊错挂），优先返回有库存的匹配项。

    多条均有库存时仍返回首个匹配项，调用方应改用 `find_all_exact_sku_nodes_in_xml`
    判定 `AMBIGUOUS_SKU`；全部无库存时返回 None。
    """
    matches = find_all_exact_sku_nodes_in_xml(xml_text, sku_id)
    for item in matches:
        if item["in_stock"]:
            return {
                "title": item["title"],
                "bounds": item["bounds"],
                "checkbox_xy": item["checkbox_xy"],
                "in_stock": True,
                "stock_texts": item["stock_texts"],
            }
    return None


def find_sku_tab_switch_target(xml_text: str) -> Optional[Dict[str, Any]]:
    """「选品车」无商品时，定位需切换的「专属高佣 / 我的橱窗」Tab 中心坐标（纯函数便于离线测试）。

    V4.2：按 `SKU_TAB_SWITCH_LABELS` 的**顺序优先**选取（专属高佣 > 我的橱窗），
    同屏多 Tab 时不再按 XML 节点顺序碰运气。
    """
    if not xml_text:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    candidates: List[Dict[str, Any]] = []
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not txt:
            continue
        label = next((lb for lb in SKU_TAB_SWITCH_LABELS if lb in txt), None)
        if not label:
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b or (b[2] - b[0] <= 0 or b[3] - b[1] <= 0):
            continue
        candidates.append({
            "label": label,
            "text": txt,
            "bounds": list(b),
            "center_xy": [(b[0] + b[2]) // 2, (b[1] + b[3]) // 2],
        })
    if not candidates:
        return None
    candidates.sort(key=lambda c: SKU_TAB_SWITCH_LABELS.index(c["label"]))
    return candidates[0]


def audit_publish_copy_compliance(title: str, desc: str) -> List[str]:
    """对抖音发布标题与润色后正文进行合规审计（禁止价格数字与极限词；豁免法定纺织品 100% 材质成分标注）。"""
    violations: List[str] = []
    combined = f"{title or ''}\n{desc or ''}"
    sanitized = _LEGAL_FABRIC_100_RE.sub("", combined)
    for pattern, label in PROHIBITED_COPY_PATTERNS:
        m = re.search(pattern, sanitized)
        if m:
            violations.append(f"{label}: 命中 {m.group(0)!r}")
    return violations


def detect_quota_limit_prompt(text_or_xml: str) -> Optional[str]:
    """检测抖音是否弹出「今日可发布的购物车视频数量已经达到限额」硬限额拦截提示。"""
    s = str(text_or_xml or "")
    for kw in QUOTA_LIMIT_KEYWORDS:
        if kw in s:
            return kw
    return None


def detect_miui_wireless_banner(text: str) -> Optional[str]:
    """检测 MIUI 顶部无线调试常驻通知横幅特征词，命中返回特征词，否则返回 None。"""
    s = str(text or "")
    for kw in MIUI_WIRELESS_BANNER_KEYWORDS:
        if kw in s:
            return kw
    return None


def detect_human_verification_prompt(text: str) -> Optional[str]:
    """检测抖音人机安全验证弹窗（仅做检测与 Fail-Closed 熔断，严禁任何求解/点击/拖拽）。"""
    s = str(text or "")
    for kw in HUMAN_VERIFICATION_STRONG_KEYWORDS:
        if kw in s:
            return kw
    for a, b in HUMAN_VERIFICATION_COMBO_PAIRS:
        if a in s and b in s:
            return f"{a}+{b}"
    return None


_PUBLISH_PLACEHOLDER_TEXTS = {"添加标题", "添加作品描述", "添加作品描述..", "添加作品描述..."}


def _clean_edittext_value(raw_text: str) -> str:
    txt = str(raw_text or "").strip()
    if txt in _PUBLISH_PLACEHOLDER_TEXTS or txt.rstrip(".。") in ("添加标题", "添加作品描述"):
        return ""
    return txt


def parse_publish_page_text_fields(xml_text: str) -> Dict[str, Any]:
    """精准区分发布页「添加标题（<=18字）」与「添加作品描述（含#话题）」双 EditText，兼容单 EditText。"""
    empty: Dict[str, Any] = {
        "title_text": "",
        "title_bounds": None,
        "description_text": "",
        "description_bounds": None,
        "has_dual_fields": False,
    }
    if not xml_text:
        return empty
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return empty

    nodes: List[Dict[str, Any]] = []
    for node in root.iter("node"):
        if "EditText" not in (node.attrib.get("class") or ""):
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b:
            continue
        raw_text = (node.attrib.get("text") or "").strip()
        hint = (node.attrib.get("hint") or "").strip()
        desc = (node.attrib.get("content-desc") or "").strip()
        cy = (b[1] + b[3]) // 2
        nodes.append({
            "raw_text": raw_text,
            "clean_text": _clean_edittext_value(raw_text),
            "meta": f"{hint}\n{raw_text}\n{desc}",
            "bounds": list(b),
            "cy": cy,
        })

    if not nodes:
        return empty
    if len(nodes) == 1:
        return {
            "title_text": "",
            "title_bounds": None,
            "description_text": nodes[0]["clean_text"],
            "description_bounds": nodes[0]["bounds"],
            "has_dual_fields": False,
        }

    nodes.sort(key=lambda n: n["cy"])
    title_node: Optional[Dict[str, Any]] = None
    desc_node: Optional[Dict[str, Any]] = None

    for n in nodes:
        if "添加标题" in n["meta"] and title_node is None:
            title_node = n
        elif "添加作品描述" in n["meta"] and desc_node is None:
            desc_node = n

    if title_node is None:
        for n in nodes:
            if n is not desc_node and n["cy"] < 880:
                title_node = n
                break
    if desc_node is None:
        for n in reversed(nodes):
            if n is not title_node and n["cy"] >= 850:
                desc_node = n
                break
    if title_node is None and desc_node is not None and len(nodes) >= 2:
        for n in nodes:
            if n is not desc_node:
                title_node = n
                break
    if desc_node is None and title_node is not None and len(nodes) >= 2:
        for n in reversed(nodes):
            if n is not title_node:
                desc_node = n
                break

    has_dual = bool(title_node is not None and desc_node is not None and title_node is not desc_node)
    return {
        "title_text": title_node["clean_text"] if title_node else "",
        "title_bounds": title_node["bounds"] if title_node else None,
        "description_text": desc_node["clean_text"] if desc_node else "",
        "description_bounds": desc_node["bounds"] if desc_node else None,
        "has_dual_fields": has_dual,
    }


def audit_publish_title_and_description(
    title_text: str,
    description_text: str,
    *,
    max_title_chars: int = 18,
    min_hashtags: int = 4,
) -> Dict[str, Any]:
    """校验发布页双输入框：标题不含 #话题且 <=18 字，描述框 #话题 >=4 且双方均零违规词。"""
    title = str(title_text or "").strip()
    desc = str(description_text or "").strip()
    problems: List[str] = []
    if "#" in title or count_hashtags(title) > 0:
        problems.append("标题框误填 #话题，#话题 仅允许放在作品描述框")
    if len(title) > int(max_title_chars):
        problems.append(f"标题字数 {len(title)} > 上限 {int(max_title_chars)} 字")
    desc_hashtags = count_hashtags(desc)
    if desc_hashtags < max(1, int(min_hashtags)):
        problems.append(f"作品描述 #话题 数量 {desc_hashtags} < 要求 {int(min_hashtags)}")
    violations = audit_publish_copy_compliance(title, desc)
    problems.extend(violations)
    return {
        "passed": not problems,
        "title_text": title,
        "title_char_count": len(title),
        "max_title_chars": int(max_title_chars),
        "description_text": desc,
        "description_hashtag_count": desc_hashtags,
        "min_hashtags": int(min_hashtags),
        "violations": violations,
        "problems": problems,
    }


def verify_product_edit_page_sku(text: str, expected_sku_id: str) -> Dict[str, Any]:
    """在「编辑商品信息」页对完整 SKU 执行词边界强校验，防止截断卡片货不对板。"""
    s = str(text or "")
    is_edit_page = ("编辑商品信息" in s) or ("商品标题" in s)
    sku = normalize_sku_token(expected_sku_id)
    found_skus = sorted(
        set(m.upper() for m in re.findall(r"(?<![A-Za-z0-9])[A-Za-z]{1,3}\d{4,6}(?![A-Za-z0-9])", s))
    )
    matched = False
    if is_edit_page and sku:
        matched = bool(
            re.search(rf"(?<![A-Za-z0-9]){re.escape(sku)}(?![A-Za-z0-9])", s, re.IGNORECASE)
        )
    return {
        "is_edit_page": is_edit_page,
        "expected_sku": sku,
        "matched": matched,
        "found_skus": found_skus,
    }


def sanitize_short_title(short_title: str, max_chars: int = SHORT_TITLE_MAX_CHARS) -> str:
    """去首尾空白并把短标题干净截断到 `<= max_chars` 字（同时剥掉截断处的尾随标点）。

    抖音短标题硬上限 10 字，超长会被输入框静默截断或提交失败，故统一在此收敛；
    未超限时原样返回（仅去首尾空白），保证既有合规短标题零改动。
    """
    text = str(short_title or "").strip()
    limit = max(1, int(max_chars))
    if len(text) <= limit:
        return text
    return text[:limit].rstrip(" \t，,、;；:：-—_/|")


def resolve_picker_delta(cur: int, tgt: int, wrap: int = 0) -> int:
    """计算滚轮滑动格数：抖音时间滚轮是有界线性滚轮，恒返回单调差值 `tgt - cur`，绝不跨 00/59 回卷。

    `wrap` 参数保留仅为兼容既有调用签名，不参与计算（0 与 24/60 行为一致）。
    """
    return tgt - cur


def count_hashtags(text: str) -> int:
    """统计正文中的独立 `#话题` 数量（按 `#` 前缀词计，忽略单独的 `#` 字符）。"""
    return len(re.findall(r"#\s*[^\s#]+", str(text or "")))


# ============ V4.2 发布文案话题治理（纯函数，便于单测）============
# 目标：① 严格去重；② 过滤与商品明显跑偏的无关话题；③ 为唐小木女装/女鞋
# 作品提供核心检索词兜底；④ 总话题数收敛到 4~5 个。
TOPIC_MIN_COUNT = 4
TOPIC_MAX_COUNT = 5

# 核心检索词兜底（按品类命中顺序回退；`#唐小木` 为品牌锚点，恒定保留）
BRAND_ANCHOR_TOPIC = "#唐小木"
# ⚠️ 细分词只在**已核实属性**命中时才用，严禁按品类粗暴套用：
#   鸭绒外套不得补 `#鹅绒服`；马丁靴/普通鞋靴不得补 `#雪地靴`。
# 因此细分词单独成表，按"属性证据关键词"判定，而非按品类判定。
ATTRIBUTE_TOPIC_RULES: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("鹅绒", "鹅绒服"), "#鹅绒服"),
    (("雪地靴",), "#雪地靴"),
)

# 通用品类词兜底（**季节中性**：不含材质/鞋型/季节细分断言，避免商品属性误述）
CATEGORY_FALLBACK_TOPICS: Dict[str, Tuple[str, ...]] = {
    "down": ("#羽绒服穿搭",),
    "shoe": ("#女鞋穿搭",),
    "apparel": ("#穿搭分享",),
}

# 季节信号词：**只**从已核实商品标题（product_hint）里取，
# 杜绝把"夏季连衣裙"补成 `#冬季外套`、把无标题的商品盲补季节。
WINTER_SIGNAL_KEYWORDS: Tuple[str, ...] = (
    "秋冬", "冬季", "冬天", "冬款", "加绒", "加厚",
    # 材质/鞋型本身即隐含秋冬（仅在已核实标题命中时生效，不从正文猜）
    "羽绒", "鹅绒", "鸭绒", "雪地靴", "大衣", "毛衣",
)
SUMMER_SIGNAL_KEYWORDS: Tuple[str, ...] = (
    "夏季", "夏天", "夏款", "清凉", "薄款", "短袖", "冰丝",
)

# 季节细分词：只信已核实商品标题里的季节信号
SEASON_TOPIC_RULES: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (WINTER_SIGNAL_KEYWORDS, "#冬季外套"),
    (SUMMER_SIGNAL_KEYWORDS, "#夏季穿搭"),
)

# 外套类季节词：仅当已核实标题**明确**为外套/大衣/羽绒服/鹅绒服时才允许补
# （PR #24 P1：「冬季加绒裤」「加厚毛衣」等非外套冬季品不得被补 `#冬季外套`）。
COAT_SEASON_KEYWORDS: Tuple[str, ...] = ("外套", "大衣", "羽绒服", "鹅绒服")
COAT_WINTER_TOPIC = "#冬季外套"
# 非外套冬季品的**中性季节词**（只说季节，不给商品安"外套"属性）
WINTER_NEUTRAL_TOPIC = "#冬季穿搭"

# 官方热榜词（季节属性），仅在已核实标题命中秋冬信号时补
OFFICIAL_WINTER_HOT_TOPIC = "#秋冬女生的年度风格穿搭"

# product_hint 缺失时的**安全中性兜底**：只补品牌 + 中性穿搭词，
# 绝不猜材质、鞋型或季节（正文里的比较句不足以作为商品属性证据）。
# 数量留足 4 个，保证缺失标题时仍能凑满 min_count 而不必动用任何属性词。
NEUTRAL_TOPIC_POOL: Tuple[str, ...] = (
    "#日常穿搭", "#穿搭分享", "#今日穿搭", "#好物分享",
)

# 比较句：命中后其后的词不得被当作本品属性证据。
# `比` / `像` 必须带比较尾词（还/更/一样…）才算比较句，避免把"比基尼"这类
# 含标记字的正常商品名误砍。
COMPARISON_PATTERNS: Tuple[str, ...] = (
    r"比[^，。！？、；,\.!?;]{0,24}?(?:还|更|一样|般|得上|不过)",
    r"像[^，。！？、；,\.!?;]{0,24}?(?:一样|似的|般)",
    r"(?:胜过|不如|媲美|同款)[^，。！？、；,\.!?;]*",
)

# 通用补充话题（核心词不足 4 个时按顺序补齐，避免话题过少触发平台冷启动）
WINTER_GENERIC_POOL: Tuple[str, ...] = (
    "#秋冬穿搭",
    "#女装分享",
    "#显瘦穿搭",
    "#高性价比好物",
)
# 无季节信号时的补充池（季节中性，不给商品安季节）
SEASON_NEUTRAL_GENERIC_POOL: Tuple[str, ...] = (
    "#女装分享",
    "#显瘦穿搭",
    "#高性价比好物",
)
# 弱词全集：品牌锚点置换时优先砍掉的"末尾弱词"候选
GENERIC_TOPIC_POOL: Tuple[str, ...] = (
    WINTER_GENERIC_POOL + SEASON_NEUTRAL_GENERIC_POOL + NEUTRAL_TOPIC_POOL
)

# 品类关键词（用于识别商品属于哪一类，顺序即优先级）
CATEGORY_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("shoe", ("雪地靴", "短靴", "长靴", "马丁靴", "女鞋", "鞋")),
    ("down", ("鹅绒服", "羽绒服", "羽绒", "鸭绒", "鹅绒")),
    ("apparel", ("女装", "大衣", "针织", "毛衣", "连衣裙", "半身裙", "外套", "裤")),
)

# 明显跑偏的无关话题（商品为鹅绒服/女装/女鞋时，旅游类话题会把流量带偏）
OFF_TOPIC_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"旅游穿搭攻略", "旅游类话题与带货品类无关"),
    (r"出游穿什么", "旅游类话题与带货品类无关"),
    (r"旅行穿搭", "旅游类话题与带货品类无关"),
    (r"自驾游", "旅游类话题与带货品类无关"),
    (r"露营", "露营类话题与带货品类无关"),
)


def _topic_key(topic: str) -> str:
    """话题去重键：去掉 `#`、空格与英文大小写差异（保留中文原样）。"""
    return re.sub(r"[\s#]+", "", str(topic or "")).lower()


def extract_topics(text: str) -> List[str]:
    """按出现顺序提取 `#话题`（保留原始写法）。"""
    return re.findall(r"#\s*[^\s#]+", str(text or ""))


def strip_topics(text: str) -> str:
    """去掉正文中的全部 `#话题`，返回主体文案。"""
    return re.sub(r"\s*#\s*[^\s#]+", "", str(text or "")).strip()


def detect_product_category(*texts: str) -> str:
    """按关键词识别商品品类（shoe / down / apparel），识别不出返回空串。"""
    blob = " ".join(str(t or "") for t in texts)
    for cat, kws in CATEGORY_KEYWORDS:
        if any(kw in blob for kw in kws):
            return cat
    return ""


def filter_off_topic(topics: Sequence[str]) -> Tuple[List[str], List[str]]:
    """过滤明显跑偏的无关话题，返回 (保留, 被剔除)。"""
    kept: List[str] = []
    dropped: List[str] = []
    for t in topics:
        body = re.sub(r"[\s#]+", "", str(t or ""))
        if any(re.search(p, body) for p, _ in OFF_TOPIC_PATTERNS):
            dropped.append(t)
        else:
            kept.append(t)
    return kept, dropped


def detect_attribute_topics(*texts: str) -> List[str]:
    """仅按**已核实属性关键词**返回细分话题（鹅绒/雪地靴）。

    商品标题或已核实属性里没有对应关键词时返回空列表——杜绝把鸭绒外套
    补成 `#鹅绒服`、把马丁靴补成 `#雪地靴` 这类属性误述。
    """
    blob = " ".join(str(t or "") for t in texts)
    out: List[str] = []
    for kws, topic in ATTRIBUTE_TOPIC_RULES:
        if any(kw in blob for kw in kws) and topic not in out:
            out.append(topic)
    return out


def strip_comparison_clauses(text: str) -> str:
    """剔除**比较句片段**（"比鹅绒服还暖" / "像雪地靴一样"）。

    被比较的词描述的是"别的东西"，不是本品属性；据此补细分话题即属性误述。
    做法：以比较标记为界，砍掉标记之后直到下一个标点的片段。
    """
    s = str(text or "")
    if not s:
        return s
    for pattern in COMPARISON_PATTERNS:
        s = re.sub(pattern, " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _verified_attribute_topics(product_hint: str) -> List[str]:
    """细分词只信**已核实商品标题/属性**；`product_hint` 缺失时不猜。

    V4.2 P1-B：此前 product_hint 为空会退回正文取证，导致"鸭绒外套比鹅绒服还暖"
    被误补 `#鹅绒服`。正文含对比/引用语境，不足以作为本品材质证据，故一律不采信。
    """
    hint = str(product_hint or "").strip()
    if not hint:
        return []
    # 即便提供了标题，也先剔除其中的比较句片段，避免"XX比鹅绒服还暖"式标题误判
    return detect_attribute_topics(strip_comparison_clauses(hint))


def _verified_season_topics(product_hint: str, category: str = "") -> List[str]:
    """季节细分词只信已核实商品标题（缺 product_hint 时不补，杜绝夏季连衣裙配冬季外套）。

    鞋靴类（`category == "shoe"`）一律不补，避免给雪地靴安上"外套"属性。

    PR #24 P1：冬季信号 ≠ 外套属性。「冬季加绒裤」「加厚毛衣」等非外套冬季品
    只补中性季节词 `#冬季穿搭`；仅当标题**明确**为外套/大衣/羽绒服/鹅绒服时
    才补 `#冬季外套`。
    """
    if category == "shoe":
        return []
    hint = strip_comparison_clauses(str(product_hint or ""))
    if not hint:
        return []
    out: List[str] = []
    for kws, topic in SEASON_TOPIC_RULES:
        if not any(kw in hint for kw in kws):
            continue
        if topic == COAT_WINTER_TOPIC and not any(kw in hint for kw in COAT_SEASON_KEYWORDS):
            topic = WINTER_NEUTRAL_TOPIC
        if topic not in out:
            out.append(topic)
    return out


def _has_winter_signal(product_hint: str) -> bool:
    """已核实标题是否含秋冬信号（决定能否补官方秋冬热榜词 / 秋冬通用词）。"""
    hint = strip_comparison_clauses(str(product_hint or ""))
    if not hint:
        return False
    return any(kw in hint for kw in WINTER_SIGNAL_KEYWORDS)


def _brand_topic_present(topics: Sequence[str]) -> bool:
    anchor = _topic_key(BRAND_ANCHOR_TOPIC)
    return any(_topic_key(t) == anchor for t in topics)


def _ensure_brand_topic(kept: List[str], limit: int) -> Tuple[List[str], List[str], List[str]]:
    """确保 `#唐小木` 在话题列表内；已满额时按优先级置换**末尾弱词**。

    置换顺序：先砍末尾的通用词（GENERIC_TOPIC_POOL 成员），再砍末尾任意非品牌词。
    返回 (新列表, 新增, 被置换掉的)。
    """
    if _brand_topic_present(kept) or limit <= 0:
        return kept, [], []
    generic_keys = {_topic_key(t) for t in GENERIC_TOPIC_POOL}
    victim_idx = None
    for idx in range(len(kept) - 1, -1, -1):
        if _topic_key(kept[idx]) in generic_keys:
            victim_idx = idx
            break
    if victim_idx is None:
        for idx in range(len(kept) - 1, -1, -1):
            if _topic_key(kept[idx]) != _topic_key(BRAND_ANCHOR_TOPIC):
                victim_idx = idx
                break
    if victim_idx is None:
        return kept, [], []
    removed = kept.pop(victim_idx)
    kept.insert(min(victim_idx, len(kept)), BRAND_ANCHOR_TOPIC)
    return kept, [BRAND_ANCHOR_TOPIC], [removed]


def normalize_publish_topics(
    text: str,
    *,
    product_hint: str = "",
    min_count: int = TOPIC_MIN_COUNT,
    max_count: int = TOPIC_MAX_COUNT,
) -> Dict[str, Any]:
    """规范化发布正文的 `#话题`：去重 + 过滤跑偏 + 核心词兜底 + 数量收敛到 4~5。

    兜底口径（V4.2 P1-B 收口）：
      · `#唐小木` 品牌锚点恒保留（满额时置换末尾弱词，总数仍维持 4~5）；
      · 细分词（`#鹅绒服` / `#雪地靴`）**只**在 `product_hint`（已核实商品标题/
        属性）命中时添加；`product_hint` 缺失时一律不猜，正文比较句不算证据；
      · 季节词（`#冬季外套` / `#冬季穿搭` / `#夏季穿搭` / 官方秋冬热榜词）同样只信
        `product_hint` 里的季节信号，鞋靴类不补"外套"季节词；非外套冬季品
        （如「冬季加绒裤」「加厚毛衣」）只补中性 `#冬季穿搭`，不给商品安"外套"属性；
      · 品类兜底只补**季节中性**通用词；`product_hint` 缺失时进一步收敛为
        中性品牌/穿搭词（`#唐小木` + `#日常穿搭` / `#穿搭分享`）。

    返回 {"text", "topics", "dropped", "added", "category", "product_hint_used"}，
    `text` 为已重排话题（主体文案在前，话题按顺序追加）的可直接粘贴正文。
    """
    raw = extract_topics(text)
    body = strip_topics(text)
    hint = str(product_hint or "").strip()

    kept: List[str] = []
    seen = set()
    dropped: List[str] = []
    for t in raw:
        key = _topic_key(t)
        if not key:
            continue
        if key in seen:
            dropped.append(t)
            continue
        seen.add(key)
        kept.append(t)

    kept, off_topic = filter_off_topic(kept)
    dropped.extend(off_topic)

    category = detect_product_category(hint) if hint else detect_product_category(body, " ".join(raw))
    limit = max(1, int(max_count))
    floor = max(1, int(min_count))
    winter_ok = _has_winter_signal(hint)

    # 兜底池：品牌锚点 → 已核实属性细分词 → 已核实季节词 → 通用品类词
    fallbacks: List[str] = [BRAND_ANCHOR_TOPIC]
    fallbacks.extend(_verified_attribute_topics(hint))
    fallbacks.extend(_verified_season_topics(hint, category))
    if winter_ok:
        fallbacks.append(OFFICIAL_WINTER_HOT_TOPIC)
    # 品类词只在有已核实标题时使用；hint 缺失时连品类都不猜（正文里的
    # "鸭绒外套"/"连衣裙"可能只是举例或对比，不足以确定本品品类）
    if hint and category:
        fallbacks.extend(CATEGORY_FALLBACK_TOPICS.get(category, ()))

    # product_hint 缺失：禁止猜材质/鞋型/季节，只允许中性品牌 + 穿搭词；
    # 有标题但无秋冬信号时也不补 `#秋冬穿搭` / 官方秋冬热榜词（不给商品安季节）。
    if not hint:
        fill_pool: Tuple[str, ...] = NEUTRAL_TOPIC_POOL
    elif winter_ok:
        fill_pool = WINTER_GENERIC_POOL
    else:
        fill_pool = SEASON_NEUTRAL_GENERIC_POOL

    added: List[str] = []
    for fb in fallbacks:
        if len(kept) >= limit:
            break
        key = _topic_key(fb)
        if key and key not in seen:
            seen.add(key)
            kept.append(fb)
            added.append(fb)

    if len(kept) > limit:
        kept = kept[:limit]

    for pool in (fallbacks, fill_pool):
        for fb in pool:
            if len(kept) >= floor or len(kept) >= limit:
                break
            key = _topic_key(fb)
            if key and key not in seen:
                seen.add(key)
                kept.append(fb)
                added.append(fb)

    # 满额且缺品牌词 → 置换末尾弱词，确保 `#唐小木` 一定在
    kept, brand_added, brand_dropped = _ensure_brand_topic(kept, limit)
    for t in brand_added:
        if t not in added:
            added.append(t)
    dropped.extend(brand_dropped)

    new_text = body + (" " + " ".join(kept) if kept else "")
    return {
        "text": new_text.strip(),
        "topics": kept,
        "dropped": dropped,
        "added": added,
        "category": category,
        "product_hint_used": hint,
    }


def verify_publish_copy_text(text: str, min_hashtags: int = 4) -> Dict[str, Any]:
    """校验当前发布正文的话题数与合规性，返回可直出 JSON 的明细（不含价格/极限词且话题达标）。"""
    body = str(text or "").strip()
    hashtag_count = count_hashtags(body)
    violations = audit_publish_copy_compliance("", body)
    problems: List[str] = []
    if hashtag_count < max(1, int(min_hashtags)):
        problems.append(f"#话题 数量 {hashtag_count} < 要求 {int(min_hashtags)}")
    problems.extend(violations)
    return {
        "passed": not problems,
        "text": body,
        "char_count": len(body),
        "hashtag_count": hashtag_count,
        "min_hashtags": int(min_hashtags),
        "violations": violations,
        "problems": problems,
    }


# ============ V4.3 合规置顶评论（纯函数，便于单测）============
# 目标：用纯尺码/身高体重/颜色挑选类提问拉升评论率，
# 同时**绝对禁止**站外导流与官方明令禁止的利益诱导词（防封号）。
PINNED_COMMENT_FORBIDDEN_TOKENS: Tuple[str, ...] = (
    # 站外导流
    "微信", "小程序", "加V", "加v", "加微", "微信号", "v信", "vx", "VX", "威信",
    "二维码", "扫码", "链接", "站外", "公众号", "淘宝", "天猫", "京东", "拼多多",
    # 官方明令禁止的利益诱导 / 服务承诺
    "私信", "领福利", "加急发货", "运费险", "7天无理由", "七天无理由",
    "返现", "红包", "免费送", "好评返", "拍下立减", "先到先得", "内部价",
)


def _assert_pinned_comment_compliant(text: str) -> None:
    """置顶评论合规断言：命中任一违禁词即抛 AssertionError（fail-closed）。"""
    body = str(text or "")
    hits = [tok for tok in PINNED_COMMENT_FORBIDDEN_TOKENS if tok in body]
    assert not hits, f"置顶评论命中违禁词（站外导流/利益诱导）: {hits}"
    price_hits = audit_publish_copy_compliance("", body)
    assert not price_hits, f"置顶评论命中价格/极限词: {price_hits}"


#: 前导括号前缀（【唐小木】/ [唐小木] /（…））与前导英文品牌码/SKU 码（CONCISETXM / YR26199 / B0807）
_LEADING_BRACKET_PREFIX_RE = re.compile(r"^\s*[\[【(（]\s*[^\]】)）]{0,24}\s*[\]】)）]\s*")
_LEADING_ASCII_CODE_RE = re.compile(
    r"^\s*[A-Za-z][A-Za-z0-9_\-]{1,23}(?=[\s\[\【(（\u4e00-\u9fff])")
#: 品类层级分隔符（`女鞋/雪地靴`、`女装>鹅绒服` 取末级）
_CATEGORY_SEPARATORS: Tuple[str, ...] = (">", "＞", "/", "／")


def _clean_display_category(category: str) -> str:
    """取末级品类词，避免把 `女鞋/雪地靴` 这类层级串直接拼进话术。"""
    s = str(category or "").strip()
    if not s:
        return ""
    for sep in _CATEGORY_SEPARATORS:
        if sep in s:
            parts = [p.strip() for p in s.split(sep) if p.strip()]
            if parts:
                s = parts[-1]
    return s


def _clean_display_title(product_title: str) -> str:
    """去除前导英文品牌码 / 括号前缀 / 前导 SKU 码，让置顶话术读起来像真人。

    `CONCISETXM【唐小木】雪地靴 YR26199` → `雪地靴 YR26199`；
    清洗后为空则返回空串（调用方不再拼接标题）。
    """
    s = str(product_title or "").strip()
    prev = None
    while s and s != prev:
        prev = s
        s = _LEADING_BRACKET_PREFIX_RE.sub("", s, count=1).strip()
        m = _LEADING_ASCII_CODE_RE.match(s)
        if m:
            s = s[m.end():].strip()
    return s


def generate_pinned_comment(
    product_title: str,
    category: str = "",
    colors: Optional[List[str]] = None,
    size_tips: str = "",
) -> str:
    """生成自然口语化的评论区置顶答疑话术（V4.3）。

    只允许尺码 / 身高体重 / 颜色挑选类提问（提升评论率），
    强制合规底线：绝不包含微信/小程序/加V/私信领福利/加急发货/送运费险/
    7天无理由等站外导流或官方明令禁止的利益诱导词，并内置断言校验。
    """
    title = _clean_display_title(product_title)
    cat = _clean_display_category(category)
    color_list = [str(c).strip() for c in (colors or []) if str(c).strip()]

    parts: List[str] = []
    head = f"姐妹们挑{f'{cat}' if cat else '这款'}别纠结～"
    if title:
        head = f"{head}{title}"
    parts.append(head + "我按日常尺码穿，不确定码数的评论区扣【身高+体重】，我一个个回。")
    if color_list:
        joined = "、".join(color_list[:4])
        parts.append(f"{joined}这几个色我都上身试过，纠结颜色的说下平时穿什么色多，我帮你挑。")
    else:
        parts.append("纠结颜色的评论区说下平时穿什么色多，我帮你挑。")
    tips = str(size_tips or "").strip()
    if tips:
        parts.append(tips)

    comment = "".join(parts)

    try:
        _assert_pinned_comment_compliant(comment)
    except AssertionError:
        # 入参自带违禁词 → 丢弃可选片段后重试一次，仍不合规则抛错（fail-closed）
        safe = (f"姐妹们挑{f'{cat}' if cat else '这款'}别纠结～"
                + (f"{title}" if title else "")
                + "不确定码数的评论区扣【身高+体重】，我一个个回；"
                  "纠结颜色的说下平时穿什么色多，我帮你挑。")
        _assert_pinned_comment_compliant(safe)
        return safe
    return comment


# ============ V4.3 五维标签一致性审计（纯函数，便于单测）============
# 口播 ASR / 画面 OCR / 标题关键词 / 3~5 个精准垂类话题 / 目标高峰发布时段。
FIVE_DIM_MAX = 20

#: 垂类核心词（按 target_niche 兜底扩展；命中越多越垂直）
NICHE_CORE_KEYWORDS: Tuple[str, ...] = (
    "穿搭", "女装", "上身", "版型", "显瘦", "面料", "尺码", "搭配",
    "试穿", "质感", "颜色", "保暖", "羽绒", "大衣", "毛衣", "针织",
    "连衣裙", "半身裙", "外套", "女鞋", "靴",
)

#: 官方推荐的目标高峰发布时段（北京时间）
TARGET_PUBLISH_WINDOWS: Tuple[Tuple[int, int], ...] = (
    (11 * 60, 13 * 60),        # 11:00-13:00 午休高峰
    (17 * 60, 21 * 60 + 30),   # 17:00-21:30 晚间成交高峰
)

TAG_COUNT_MIN = 3
TAG_COUNT_MAX = 5


def _niche_keywords(target_niche: str) -> List[str]:
    """目标垂类词表：垂类名本身 + 通用带货垂类核心词。"""
    kws = [str(target_niche or "").strip()]
    kws.extend(NICHE_CORE_KEYWORDS)
    return [k for k in kws if k]


def _keyword_hits(text: str, keywords: Sequence[str]) -> List[str]:
    body = str(text or "")
    return sorted({k for k in keywords if k and k in body})


def _score_text_dim(name: str, text: str, keywords: Sequence[str]) -> Dict[str, Any]:
    hits = _keyword_hits(text, keywords)
    n = len(hits)
    if n >= 4:
        score = FIVE_DIM_MAX
    elif n >= 2:
        score = 14
    elif n == 1:
        score = 8
    else:
        score = 0
    passed = score >= 12
    return {
        "name": name,
        "score": score,
        "max": FIVE_DIM_MAX,
        "passed": passed,
        "hits": hits,
        "detail": f"命中垂类词 {n} 个: {hits or '无'}",
        "suggestion": "" if passed else f"{name}缺少垂类词（建议至少覆盖 2 个：{list(keywords[:6])}）",
    }


def _parse_publish_minutes(publish_time: str) -> Optional[int]:
    """把 'HH:MM' / 'YYYY-MM-DD HH:MM' 解析为当日分钟数；无法解析返回 None。"""
    s = str(publish_time or "").strip()
    if not s:
        return None
    m = re.search(r"(\d{1,2})\s*[:：]\s*(\d{1,2})", s)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def audit_five_dim_tag_consistency(
    asr_text: str,
    ocr_text: str,
    title: str,
    hashtags: List[str],
    publish_time: str = "",
    target_niche: str = "女装穿搭",
) -> Dict[str, Any]:
    """五维标签一致性审计（V4.3）。

    维度：口播 ASR / 画面 OCR / 标题关键词 / 3~5 个精准垂类话题 /
    目标高峰发布时段（11:00-13:00 或 17:00-21:30）。
    输出总分（满分 100）、是否垂直一致与具体纠偏建议。
    """
    keywords = _niche_keywords(target_niche)
    dims: List[Dict[str, Any]] = []

    dims.append(_score_text_dim("口播ASR", asr_text, keywords))
    dims.append(_score_text_dim("画面OCR", ocr_text, keywords))
    dims.append(_score_text_dim("标题关键词", title, keywords))

    # —— 话题维度 ——
    tags = [str(t).strip() for t in (hashtags or []) if str(t).strip()]
    tag_hits = [t for t in tags if _keyword_hits(t, keywords)]
    n_tags = len(tags)
    n_rel = len(tag_hits)
    count_ok = TAG_COUNT_MIN <= n_tags <= TAG_COUNT_MAX
    if count_ok and n_rel == n_tags:
        tag_score = FIVE_DIM_MAX
    elif count_ok and n_rel >= max(1, n_tags - 1):
        tag_score = 14
    elif n_tags >= 1 and n_rel >= 1:
        tag_score = 8
    else:
        tag_score = 0
    tag_passed = tag_score >= 12
    dims.append({
        "name": "垂类话题",
        "score": tag_score,
        "max": FIVE_DIM_MAX,
        "passed": tag_passed,
        "hits": tag_hits,
        "detail": f"话题 {n_tags} 个（要求 {TAG_COUNT_MIN}~{TAG_COUNT_MAX}），垂类相关 {n_rel} 个",
        "suggestion": "" if tag_passed else (
            f"话题需 3~5 个且全部垂类相关（当前 {n_tags} 个 / 相关 {n_rel} 个）"),
    })

    # —— 发布时段维度 ——
    minutes = _parse_publish_minutes(publish_time)
    if minutes is None:
        time_score = 0
        time_passed = False
        time_detail = f"发布时段无法解析: {publish_time!r}"
    else:
        in_window = any(lo <= minutes <= hi for lo, hi in TARGET_PUBLISH_WINDOWS)
        time_score = FIVE_DIM_MAX if in_window else 0
        time_passed = in_window
        time_detail = f"发布时刻 {minutes // 60:02d}:{minutes % 60:02d}" + (
            " 命中高峰时段" if in_window else " 未命中 11:00-13:00 / 17:00-21:30")
    dims.append({
        "name": "发布时段",
        "score": time_score,
        "max": FIVE_DIM_MAX,
        "passed": time_passed,
        "hits": [],
        "detail": time_detail,
        "suggestion": "" if time_passed else "改到 11:00-13:00 或 17:00-21:30 高峰时段发布",
    })

    total = sum(int(d["score"]) for d in dims)
    max_total = sum(int(d["max"]) for d in dims)
    is_vertical = all(bool(d["passed"]) for d in dims) and total >= 70
    suggestions = [d["suggestion"] for d in dims if d.get("suggestion")]
    return {
        "total_score": total,
        "max_score": max_total,
        "is_vertical": is_vertical,
        "target_niche": str(target_niche or ""),
        "dimensions": dims,
        "suggestions": suggestions,
        "hashtags": tags,
        "publish_time": str(publish_time or ""),
    }


def find_ui_node_by_text(
    xml_text: str,
    keywords: Sequence[str],
    *,
    y_range: Optional[Tuple[int, int]] = None,
    exact: bool = False,
) -> Optional[Dict[str, Any]]:
    """在 uiautomator XML 树中按关键词与可选 Y 坐标区间查找首个匹配节点及中心坐标。"""
    if not xml_text or not keywords:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
        if not txt:
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b or (b[2] - b[0] <= 0 or b[3] - b[1] <= 0):
            continue
        cx, cy = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
        if y_range and not (y_range[0] <= cy <= y_range[1]):
            continue
        matched = any((txt == kw if exact else kw in txt) for kw in keywords)
        if matched:
            return {"text": txt, "bounds": list(b), "center_xy": [cx, cy]}
    return None


CLIPBOARD_POPUP_SIGNALS = ("剪贴板", "发现商品", "商品口令", "检测到复制")
CLIPBOARD_POPUP_DISMISS_TEXTS = ("暂不", "忽略", "取消", "关闭", "知道了")


def find_clipboard_popup_dismiss_node(xml_text: str) -> Optional[Dict[str, Any]]:
    """识别「检测到剪贴板商品口令」识别弹窗并返回其关闭/忽略按钮坐标（无弹窗返回 None）。

    仅当 XML 同时命中剪贴板识别特征与关闭按钮文案时才返回节点，避免把发布页
    常态的「取消 / 关闭」误判成弹窗而乱点。关闭文案按「暂不 > 忽略 > 取消 > 关闭 > 知道了」
    优先级逐个查找，保证优先选择最不打扰的忽略动作。
    """
    tokens = _extract_xml_tokens(xml_text)
    if not tokens:
        return None
    joined = "\n".join(tokens)
    if not any(sig in joined for sig in CLIPBOARD_POPUP_SIGNALS):
        return None
    for text in CLIPBOARD_POPUP_DISMISS_TEXTS:
        node = find_ui_node_by_text(xml_text, (text,))
        if node:
            return node
    return None


STARTUP_PROMO_POPUP_SIGNALS: Tuple[str, ...] = (
    "开启设置",
    "获得更多点赞",
    "发现通讯录",
    "开启通知",
    "青少年模式",
    "推荐朋友",
)
STARTUP_PROMO_DISMISS_TEXTS: Tuple[str, ...] = (
    "暂时不用",
    "以后再说",
    "暂不开启",
    "我知道了",
    "忽略",
    "暂不",
)


def find_startup_popup_action(
    xml_text: str, *, draft_policy: str = "save_draft"
) -> Optional[Dict[str, Any]]:
    """识别分身抖音启动后的推广/权限弹窗与「继续编辑作品吗？」草稿浮层，无明确弹窗信号返回 None。"""
    policy = str(draft_policy or "save_draft").strip().lower()
    if policy not in ("save_draft", "resume"):
        raise ValueError(f"不支持的 draft_policy={draft_policy!r}，仅允许 save_draft 或 resume")
    tokens = _extract_xml_tokens(xml_text)
    if not tokens:
        return None
    joined = "\n".join(tokens)

    if "继续编辑作品" in joined or "继续编辑" in joined:
        save_node = find_ui_node_by_text(xml_text, ("存草稿",), exact=True) or find_ui_node_by_text(
            xml_text, ("存草稿",)
        )
        resume_node = find_ui_node_by_text(xml_text, ("去编辑",), exact=True) or find_ui_node_by_text(
            xml_text, ("去编辑",)
        )
        if policy == "save_draft" and save_node:
            return {"action": "DISMISS_DRAFT_SAVE", **save_node}
        if policy == "resume" and resume_node:
            return {"action": "RESUME_DRAFT_EDIT", **resume_node}

    if any(sig in joined for sig in STARTUP_PROMO_POPUP_SIGNALS):
        for btn_text in STARTUP_PROMO_DISMISS_TEXTS:
            btn = find_ui_node_by_text(xml_text, (btn_text,), exact=True)
            if btn:
                return {"action": "DISMISS_PROMO_POPUP", **btn}
    return None


def is_schedule_picker_open(ocr_texts: Sequence[str], xml_text: str = "") -> bool:
    """校验「发布时间（北京时区）」定时滚轮弹窗是否已真实弹起（不误匹配高级设置页静态文案）。"""
    joined = "\n".join(str(t or "") for t in (ocr_texts or [])) + "\n" + str(xml_text or "")
    return ("北京时区" in joined) or ("发布时间" in joined and "确定" in joined)


def _extract_xml_tokens(xml_text: str) -> List[str]:
    """提取 uiautomator XML 树中所有非空 text / content-desc。"""
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    tokens: List[str] = []
    for node in root.iter("node"):
        for attr in ("text", "content-desc"):
            val = (node.attrib.get(attr) or "").strip()
            if val:
                tokens.append(val)
    return tokens


def detect_douyin_publish_screen(xml_text: str) -> str:
    """依据真实 Mi 10S 分身抖音 XML 节点特征精准判定当前页面状态。"""
    tokens = _extract_xml_tokens(xml_text)
    if not tokens:
        return "UNKNOWN"
    token_set = set(tokens)
    joined = "\n".join(tokens)

    def has_any(*kws: str) -> bool:
        return any(kw in joined for kw in kws)

    def has_exact(*kws: str) -> bool:
        return any(kw in token_set for kw in kws)

    # 1. 添加标签底部弹窗（含「添加标签」与「商品 / 添加作品同款商品 / 小程序」）
    if has_any("添加标签") and has_any("添加作品同款商品", "小程序", "影视演艺", "标签使用要求"):
        return "TAG_SHEET"

    # 2. 商品搜索 / 选品车 / 橱窗页
    if has_any("选品车", "我的橱窗", "专属高佣", "商品橱窗", "搜索商品"):
        return "PRODUCT_SEARCH"

    # 3. 发布页（须先于封面编辑页：新版发布页同含「AI智能封面」与「发布成功后将保存内容至本地」）
    if has_any(
        "编辑封面", "修改封面", "AI 编辑封面", "AI编辑封面", "AI修改封面", "AI 修改封面",
        "AI智能封面",
    ) or (
        has_any("发作品") and has_any("添加标签", "添加作品描述", "限时日常", "添加标题")
    ):
        return "PUBLISH_PAGE"

    # 4. 封面编辑页（须命中独立「保存」按钮 +「智能封面 / 隐藏元素 / 文字样式 / 相册」，避免被「保存草稿 / 保存内容至本地」误触发）
    if has_exact("保存", "保存，按钮") and has_any("智能封面", "隐藏元素", "文字样式", "点击输入文字", "相册"):
        return "COVER_EDITOR"

    # 5. 相册选片页（含「所有照片 / 所有视频 / 往日回忆」或「全部 + 视频 + 图片」）
    if has_any("所有照片", "所有视频", "往日回忆") or (has_any("全部") and has_any("视频") and has_any("图片")):
        return "ALBUM_PICKER"

    # 6. 视频预览 / 剪辑页（含「下一步」及编辑工具或「选择」确认按钮）
    if has_any("下一步") and has_any("剪辑", "音乐", "贴纸", "文字", "特效", "配音", "自动字幕", "封面", "选音乐", "选择"):
        return "VIDEO_EDITOR"

    # 7. 拍摄页（含「相册」+「分段拍 / 选择音乐 / 创作灵感 / 特效 / 翻转」）
    if has_any("相册") and has_any("分段拍", "选择音乐", "创作灵感", "开直播", "特效", "翻转"):
        return "CAMERA_SHOOT"

    # 8. 首页 Feed（含底栏「拍摄，按钮」或「首页，按钮 / 推荐 / 我，按钮」）
    if has_any("拍摄，按钮") or (has_any("首页") and has_any("推荐", "关注", "我，按钮", "消息，按钮")):
        return "HOME_FEED"

    return "UNKNOWN"


def find_album_first_media_node(xml_text: str) -> Optional[Dict[str, Any]]:
    """在抖音相册页 XML 中定位首个媒体缩略图卡片中心坐标（优先 root_view 容器）。"""
    if not xml_text:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    preferred: List[Tuple[int, int, List[int]]] = []
    fallback: List[Tuple[int, int, List[int]]] = []
    for node in root.iter("node"):
        if node.attrib.get("clickable") != "true":
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b:
            continue
        x1, y1, x2, y2 = b
        w, h = x2 - x1, y2 - y1
        if y1 < 220 or y2 > 2150 or w < 200 or h < 200 or w > 600:
            continue
        rid = (node.attrib.get("resource-id") or "").strip()
        if rid.endswith("root_view"):
            preferred.append((y1, x1, [x1, y1, x2, y2]))
        elif not rid.endswith("jqg"):
            fallback.append((y1, x1, [x1, y1, x2, y2]))
    pool = preferred or fallback
    if not pool:
        return None
    pool.sort(key=lambda item: (item[0], item[1]))
    _, _, bounds = pool[0]
    return {
        "bounds": bounds,
        "center_xy": [(bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2],
    }


def find_growth_plan_ocr_action(
    ocr_items: Sequence[Tuple[str, int, int]],
) -> Optional[Dict[str, Any]]:
    """根据「电商带货 / 新人成长计划」WebView 页的 OCR 识别结果决定下一步点击目标。

    纯函数，严格区分：
      1. 新人成长计划页：锚定「电商视频投稿享专属流量激励」行最近的「去发布」按钮（绝不误点「去备播 / 去学习」）；
      2. 电商带货页：命中「新人成长计划」或「电商视频投稿」入口点击进入；
      3. 电商带货页已渲染但无成长计划入口：返回 GROWTH_PLAN_UNAVAILABLE 供调用方 fail-closed。
    """
    items = [(str(t or "").strip(), int(cx), int(cy)) for t, cx, cy in (ocr_items or []) if str(t or "").strip()]
    if not items:
        return None

    go_pub_btns = [it for it in items if it[0] == "去发布" or "去发布" in it[0]]
    video_anchors = [
        it for it in items
        if any(kw in it[0] for kw in ("电商视频投稿", "电商视频", "专属流量激励", "专属流量"))
    ]
    has_growth_title = any("新人成长计划" in it[0] or "成长任务" in it[0] for it in items)

    if go_pub_btns and video_anchors:
        anchor_y = video_anchors[0][2]
        best = min(go_pub_btns, key=lambda b: abs(b[2] - anchor_y))
        return {
            "action": "TAP_GROWTH_PLAN_PUBLISH",
            "text": best[0],
            "center_xy": [best[1], best[2]],
        }
    if go_pub_btns and has_growth_title:
        return None

    gp_entry = next((it for it in items if "新人成长计划" in it[0]), None)
    if gp_entry:
        return {
            "action": "TAP_ECOMMERCE_GROWTH_PLAN",
            "text": gp_entry[0],
            "center_xy": [gp_entry[1], gp_entry[2]],
        }
    if video_anchors:
        view_btns = [it for it in items if "去查看" in it[0]]
        target = min(view_btns, key=lambda b: abs(b[2] - video_anchors[0][2])) if view_btns else video_anchors[0]
        return {
            "action": "TAP_ECOMMERCE_GROWTH_PLAN",
            "text": target[0],
            "center_xy": [target[1], target[2]],
        }

    ecommerce_markers = ("选品广场", "全部数据", "结算佣金", "结算有效订单", "爆品合伙人")
    if sum(1 for it in items if any(mk in it[0] for mk in ecommerce_markers)) >= 2:
        return {"action": "GROWTH_PLAN_UNAVAILABLE"}

    return None


# ── V3.9 跨日结转待排期队列（publish_queue.json，带文件锁与原子 fsync 写盘）──────
@contextlib.contextmanager
def _queue_file_lock(queue_path: Path, timeout_sec: float = 5.0):
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = queue_path.with_name(f".{queue_path.name}.lock")
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    fd: Optional[int] = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}:{time.time()}\n".encode("ascii", errors="ignore"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                if lock_path.exists() and (time.time() - lock_path.stat().st_mtime) > 60.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError(f"等待队列文件锁超时 ({lock_path})")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def load_publish_queue(queue_path: Path, *, strict: bool = False) -> Dict[str, Any]:
    if not queue_path.exists():
        return {"schema_version": "3.9", "items": []}
    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
        if strict:
            raise RuntimeError(f"队列文件结构非法（缺少 items 列表）: {queue_path}")
    except Exception as exc:
        if strict:
            raise RuntimeError(f"读取待排期队列失败（拒绝覆盖以防数据丢失）: {queue_path} -> {exc}") from exc
    return {"schema_version": "3.9", "items": []}


def save_publish_queue(queue_path: Path, data: Dict[str, Any]) -> None:
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(queue_path.parent),
            prefix=f".{queue_path.stem}_",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_name = tf.name
            tf.write(json.dumps(data, ensure_ascii=False, indent=2))
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_name, str(queue_path))
    except Exception:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def enqueue_deferred_video(
    queue_path: Path,
    *,
    sku_id: str,
    video_path: str,
    cover_path: str,
    copywriting_path: str = "",
    reason: str = "QUOTA_EXCEEDED",
    deferred_date: str = "",
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """将当日因平台挂车限额未排期的成片登记入结转队列（带排他锁与严格读取，次日优先占位）。"""
    sku = normalize_sku_token(sku_id)
    if not sku:
        raise ValueError("sku_id 不能为空")
    if not str(video_path or "").strip() or not str(cover_path or "").strip():
        raise ValueError("video_path 与 cover_path 均不能为空")
    bj_now = resolve_beijing_now(now)
    with _queue_file_lock(queue_path):
        q = load_publish_queue(queue_path, strict=True)
        items = [it for it in q["items"] if normalize_sku_token(str(it.get("sku_id") or "")) != sku]
        entry = {
            "sku_id": sku,
            "video_path": str(video_path).strip(),
            "cover_path": str(cover_path).strip(),
            "copywriting_path": str(copywriting_path or "").strip(),
            "status": "QUOTA_DEFERRED",
            "reason": str(reason or "QUOTA_EXCEEDED"),
            "deferred_date": deferred_date or bj_now.strftime("%Y-%m-%d"),
            "updated_at": bj_now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        items.append(entry)
        q["items"] = items
        q["updated_at"] = entry["updated_at"]
        save_publish_queue(queue_path, q)
    return entry


def mark_queue_item_scheduled(
    queue_path: Path,
    sku_id: str,
    scheduled_datetime: str,
    now: Optional[_dt.datetime] = None,
    *,
    upsert: bool = False,
    video_path: str = "",
    cover_path: str = "",
    product_title: str = "",
) -> bool:
    """排期成功后更新结转队列状态为 SCHEDULED（带排他锁防并发覆盖；upsert=True 时新产直发自动登记）。"""
    sku = normalize_sku_token(sku_id)
    bj_now = resolve_beijing_now(now)
    ts = bj_now.strftime("%Y-%m-%d %H:%M:%S")
    with _queue_file_lock(queue_path):
        q = load_publish_queue(queue_path, strict=not upsert)
        changed = False
        for it in q["items"]:
            if normalize_sku_token(str(it.get("sku_id") or "")) == sku:
                it["status"] = "SCHEDULED"
                it["scheduled_datetime"] = str(scheduled_datetime)
                if video_path:
                    it["video_path"] = str(video_path).strip()
                if cover_path:
                    it["cover_path"] = str(cover_path).strip()
                if product_title:
                    it["product_title"] = str(product_title).strip()
                it["updated_at"] = ts
                changed = True
        if not changed and upsert:
            q["items"].append({
                "sku_id": sku,
                "status": "SCHEDULED",
                "scheduled_datetime": str(scheduled_datetime),
                "video_path": str(video_path or "").strip(),
                "cover_path": str(cover_path or "").strip(),
                "product_title": str(product_title or "").strip(),
                "created_at": ts,
                "updated_at": ts,
            })
            changed = True
        if changed:
            q["updated_at"] = ts
            save_publish_queue(queue_path, q)
    return changed


def plan_daily_quota_allocation(
    queue_path: Path,
    *,
    daily_quota: int = 2,
    custom_slots: Optional[Sequence[str]] = None,
    now: Optional[_dt.datetime] = None,
    verify_files_exist: bool = True,
    scored_pool_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """按账号每日挂车额度生成次日排期分配计划：扣除次日已排槽位、优先消耗结转队列，剩余再安排新采新剪。"""
    slots = plan_next_day_slots(count=daily_quota, custom_slots=custom_slots, now=now)
    target_date_iso = slots[0]["date_iso"] if slots else ""
    q = load_publish_queue(queue_path, strict=False)
    pending: List[Dict[str, Any]] = []
    already_scheduled_for_target: List[Dict[str, Any]] = []
    occupied_times: set = set()
    missing_files: List[Dict[str, Any]] = []
    occupied_skus: set = set()
    already_published_for_target: List[Dict[str, Any]] = []
    for it in q["items"]:
        st = str(it.get("status") or "").upper()
        sku = str(it.get("sku_id") or "").strip()
        if st in ("PUBLISHED", "POSTED", "DELIVERED"):
            pdt = str(it.get("published_datetime") or it.get("publish_datetime") or "").strip()
            if target_date_iso and pdt.startswith(target_date_iso) and (not sku or sku not in occupied_skus):
                already_published_for_target.append(it)
                if sku:
                    occupied_skus.add(sku)
            continue
        if st == "SCHEDULED":
            sdt = str(it.get("scheduled_datetime") or "").strip()
            if target_date_iso and sdt.startswith(target_date_iso):
                if not sku or sku not in occupied_skus:
                    already_scheduled_for_target.append(it)
                    if sku:
                        occupied_skus.add(sku)
                m_hm = re.search(r"(\d{1,2}:\d{2})", sdt)
                if m_hm:
                    occupied_times.add(m_hm.group(1).zfill(5))
            continue
        if st not in ("QUOTA_DEFERRED", "READY_TO_SCHEDULE"):
            continue
        if sku and sku in occupied_skus:
            continue
        vp = Path(str(it.get("video_path") or ""))
        cp = Path(str(it.get("cover_path") or ""))
        if verify_files_exist and (not vp.is_file() or not cp.is_file()):
            missing_files.append({"sku_id": it.get("sku_id"), "video_path": str(vp), "cover_path": str(cp)})
            continue
        pending.append(it)
        if sku:
            occupied_skus.add(sku)

    remaining_quota = max(0, daily_quota - len(already_scheduled_for_target) - len(already_published_for_target))
    free_slots = [s for s in slots if s["time_hm"] not in occupied_times][:remaining_quota]

    pair_plan: Dict[str, Any] = {"pair": [], "gaps": ["low", "high"], "reason": "无候选价格资料"}
    carryover_assigned: List[Dict[str, Any]] = []
    new_slots: List[Dict[str, Any]] = []
    if free_slots:
        try:
            from src.tools.jiuyifang_product_scorer import select_daily_price_pair
            if scored_pool_path:
                with Path(scored_pool_path).open("r", encoding="utf-8-sig") as f:
                    pool_payload = json.load(f)
                scored_all = pool_payload.get("ranked", []) if isinstance(pool_payload, dict) else []
                recommended_skus = {"".join(ch for ch in str(x.get("sku") or x.get("sku_id") or "").upper() if ch.isalnum())
                                    for x in pool_payload.get("recommended", []) if isinstance(x, dict)}
                scored = [x for x in scored_all if isinstance(x, dict)]
                from src.tools.jiuyifang_product_scorer import validate_eligibility_evidence
                for x in scored:
                    sku_key = "".join(ch for ch in str(x.get("sku") or x.get("sku_id") or "").upper() if ch.isalnum())
                    valid, evidence_reasons = validate_eligibility_evidence(x)
                    x["eligibility_evidence_reasons"] = evidence_reasons
                    x["recommend"] = bool(x.get("recommend")) and sku_key in recommended_skus and valid
            else:
                scored = []
            pair_plan = select_daily_price_pair(scored, target_date_iso,
                                                already_scheduled_for_target)
            def _sku(v: Any) -> str:
                return "".join(ch for ch in str(v or "").upper() if ch.isalnum())
            pending_by_sku = {_sku(it.get("sku_id")): it for it in pending}
            for slot, pick in zip(free_slots, pair_plan.get("pair", [])):
                sku = _sku(pick.get("sku"))
                item = pending_by_sku.get(sku)
                if item:
                    carryover_assigned.append({**slot, "source": "carryover_queue",
                                               "price_tier": pick["tier"], "item": item})
                else:
                    new_slots.append({**slot, "source": "new_production",
                                      "price_tier": pick["tier"], "candidate": pick})
            pair_plan["unfilled_slots"] = max(0, len(free_slots) - len(pair_plan.get("pair", [])))
        except (ImportError, TypeError, ValueError):
            pair_plan["reason"] = "配对计算失败，阻止盲目补位"

    return {
        "daily_quota": daily_quota,
        "total_slots": len(slots),
        "already_scheduled_count": len(already_scheduled_for_target),
        "already_published_count": len(already_published_for_target),
        "remaining_quota": remaining_quota,
        "carryover_assigned": carryover_assigned,
        "remaining_deferred_count": max(0, len(pending) - len(carryover_assigned)),
        "new_production_needed": len(new_slots),
        "new_production_slots": new_slots,
        "missing_queue_files": missing_files,
        "pair_plan": pair_plan,
    }


def _resolve_target_date_iso(schedule_date: str, now: Optional[_dt.datetime] = None) -> str:
    """将 today / tomorrow / YYYY-MM-DD / M月D日 解析为标准 YYYY-MM-DD 日期字符串。"""
    bj_now = resolve_beijing_now(now)
    date_s = (schedule_date or "today").strip().lower()
    if date_s in ("today", "今天"):
        return bj_now.date().isoformat()
    if date_s in ("tomorrow", "next_day", "next", "明天", "次日"):
        return (bj_now + _dt.timedelta(days=1)).date().isoformat()
    m_ymd = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", date_s)
    if m_ymd:
        return _dt.date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))).isoformat()
    m_md = re.fullmatch(r"(\d{1,2})[月/-](\d{1,2})日?", date_s)
    if m_md:
        return _dt.date(bj_now.year, int(m_md.group(1)), int(m_md.group(2))).isoformat()
    raise ValueError(f"无法解析目标日期: {schedule_date!r}（支持 today / tomorrow / YYYY-MM-DD）")


def check_local_daily_quota(
    queue_path: Path,
    *,
    daily_quota: int = 2,
    schedule_date: str = "today",
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """纯本地 0 秒限额预检：统计 publish_queue.json 中目标日期已 SCHEDULED 条目数。"""
    quota = max(0, int(daily_quota))
    target_date_iso = _resolve_target_date_iso(schedule_date, now=now)
    q = load_publish_queue(queue_path, strict=False)
    scheduled_skus: List[str] = []
    published_skus: List[str] = []
    seen_skus: set = set()
    for it in q.get("items", []):
        sku = str(it.get("sku_id") or "").strip()
        if not sku:
            continue
        status = str(it.get("status") or "").upper()
        sdt = str(it.get("scheduled_datetime") or "").strip()
        published_at = str(it.get("published_datetime") or it.get("publish_datetime") or "").strip()
        if status in ("PUBLISHED", "POSTED", "DELIVERED") and published_at.startswith(target_date_iso):
            if sku not in seen_skus:
                published_skus.append(sku)
                seen_skus.add(sku)
        elif status == "SCHEDULED" and sdt.startswith(target_date_iso) and sku not in seen_skus:
            scheduled_skus.append(sku)
            seen_skus.add(sku)
    scheduled_count = len(scheduled_skus) + len(published_skus)
    remaining = max(0, quota - scheduled_count)
    return {
        "target_date": target_date_iso,
        "daily_quota": quota,
        "scheduled_count": scheduled_count,
        "remaining": remaining,
        "quota_full": scheduled_count >= quota,
        "scheduled_skus": scheduled_skus,
        "published_skus": published_skus,
    }


def parse_picker_ocr_boxes(
    ocr_items: Sequence[Tuple[Sequence[Sequence[float]], str, float]],
    crop_y_offset: int = 1520,
) -> Tuple[str, Optional[int], Optional[int]]:
    """从时间滚轮 RapidOCR 框中三行冗余解析 `(日期, 小时, 分钟)`。

    中间选中行 y≈1840（优先级 0），上一行 y≈1710（值+1，优先级 1），下一行 y≈1975（值-1，优先级 1）。
    彻底避免偶发单行数字 OCR 漏检或 `51` 误识为 `5l`。
    """
    date_s = ""
    h_cands: List[Tuple[int, int]] = []
    m_cands: List[Tuple[int, int]] = []
    for box, txt, _ in ocr_items or []:
        cx = sum(float(p[0]) for p in box) / 4.0
        cy = sum(float(p[1]) for p in box) / 4.0 + float(crop_y_offset)
        clean = (
            (txt or "")
            .strip()
            .replace("O", "0")
            .replace("o", "0")
            .replace("l", "1")
            .replace("I", "1")
        )
        if cx < 400 and 1775 <= cy <= 1905:
            date_s = (txt or "").strip()
            continue
        digits = re.sub(r"\D", "", clean)
        if not digits:
            continue
        val = int(digits)
        if 1775 <= cy <= 1905:
            prio, adj = 0, val
        elif 1645 <= cy < 1775:
            prio, adj = 1, val + 1
        elif 1905 < cy <= 2035:
            prio, adj = 1, val - 1
        else:
            continue
        if 400 <= cx <= 700 and 0 <= adj <= 23:
            h_cands.append((prio, adj))
        elif cx > 700 and 0 <= adj <= 59:
            m_cands.append((prio, adj))
    h_cands.sort()
    m_cands.sort()
    return date_s, (h_cands[0][1] if h_cands else None), (m_cands[0][1] if m_cands else None)


# ── 极速后端适配（uiautomator2 长连接 / adb 兜底）──────────────────────────────
class FastPhoneBackend:
    """复用同一 uiautomator2 长连接与常驻 OCR 的极速手机控制后端，u2 不可用时自动降级 adb。

    连接为惰性且只尝试一次：首次需要触控/截屏时才建立长连接，避免纯离线路径被
    `u2.connect()` 的握手超时拖慢。
    """

    def __init__(self, adb_path: str, serial: str, *, requested: str = "auto") -> None:
        self.adb_path = adb_path
        self.serial = serial
        self.requested = (requested or "auto").strip().lower()
        self.active = "adb" if self.requested == "adb" else "pending"
        self._device = None
        self._ocr = None
        self._resolved = self.requested == "adb"

    @property
    def is_u2(self) -> bool:
        return self.active == "u2"

    def get_ocr(self):
        """常驻 RapidOCR 引擎（单进程内只初始化一次，避免每帧重复加载 ONNX 模型）。"""
        if self._ocr is None:
            from rapidocr_onnxruntime import RapidOCR

            self._ocr = RapidOCR()
        return self._ocr

    def _inject_adb_env(self) -> None:
        """把本机 adb.exe 注入 ADBUTILS_ADB_PATH 与 PATH，避免冷启动时 adbutils 找不到 adb。"""
        candidate = str(self.adb_path or "").strip()
        if not candidate:
            return
        resolved = Path(candidate)
        if not resolved.is_file():
            return
        os.environ["ADBUTILS_ADB_PATH"] = str(resolved)
        adb_dir = str(resolved.parent)
        parts = [p for p in (os.environ.get("PATH") or "").split(os.pathsep) if p]
        target = os.path.normcase(os.path.normpath(adb_dir))
        if not any(os.path.normcase(os.path.normpath(p)) == target for p in parts):
            os.environ["PATH"] = os.pathsep.join([adb_dir, *parts])

    def ensure(self) -> bool:
        """惰性建立 u2 长连接；`auto` 失败时静默降级 adb，显式 `u2` 失败则抛错。"""
        if self._resolved:
            return self.is_u2
        self._resolved = True
        self._inject_adb_env()
        try:
            import uiautomator2 as u2

            device = u2.connect(self.serial)
            device.window_size()
        except Exception as exc:
            if self.requested == "u2":
                self.active = "adb"
                raise RuntimeError(f"uiautomator2 连接 {self.serial} 失败: {exc}") from exc
            self.active = "adb"
            return False
        self._device = device
        self.active = "u2"
        return True

    def device(self):
        if self._device is None:
            raise RuntimeError("uiautomator2 后端未连接")
        return self._device

    def close(self) -> None:
        """释放 uiautomator2 长连接并停止手机端 uiautomator 服务，避免日常使用抖音时后台常驻。"""
        dev = self._device
        self._device = None
        if dev is not None:
            try:
                dev.stop_uiautomator()
            except Exception:
                pass


# ── ADB 实机控制器 ─────────────────────────────────────────────────────────────
class DouyinScheduledPublisher:
    """通过无线 ADB 驱动分身抖音完成定时发布或存草稿。"""

    def __init__(
        self,
        adb_path: str,
        serial: str,
        user_id: int = DEFAULT_DUAL_USER_ID,
        debug_dir: str = "output/douyin_schedule_debug",
        *,
        backend: str = "auto",
    ) -> None:
        self.adb_path = adb_path
        self.serial = serial
        self.user_id = user_id
        self.debug_dir = Path(debug_dir)
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        self._ocr = None
        self._last_verify_copy_xml = ""
        self._backend = FastPhoneBackend(adb_path, serial, requested=backend)
        self.backend = self._backend.requested

    def _get_ocr(self):
        if self._ocr is None:
            self._ocr = self._backend.get_ocr()
        return self._ocr

    def _use_u2(self) -> bool:
        """惰性确认后端可用性并回写实际后端名（u2 连接失败时自动降级 adb）。"""
        self._backend.ensure()
        self.backend = self._backend.active
        return self._backend.is_u2

    def close(self) -> None:
        """关闭手机控制后端并停止 uiautomator2 端侧服务。"""
        self._backend.close()

    def adb(
        self,
        *args: str,
        check: bool = True,
        timeout: int = 60,
        retry_on_disconnect: bool = True,
    ) -> subprocess.CompletedProcess:
        res, live_serial = run_adb_with_reconnect(
            self.adb_path,
            self.serial,
            args,
            check=check,
            timeout=timeout,
            retry_on_disconnect=retry_on_disconnect,
        )
        self.serial = live_serial
        return res

    def _resolve_local_path(self, filename: str) -> Path:
        """兼容纯文件名（落入 debug_dir）与带目录相对/绝对路径（含 ./foo.png），并自动创建父目录。"""
        raw = str(filename or "").strip()
        if not raw:
            raise ValueError("输出文件名不能为空")
        p = Path(raw)
        has_dir = p.is_absolute() or ("/" in raw) or ("\\" in raw) or len(p.parts) > 1
        local = p if has_dir else (self.debug_dir / p)
        local.parent.mkdir(parents=True, exist_ok=True)
        return local

    @staticmethod
    def _jitter_xy(x: int, y: int, *, min_px: int = 4, max_px: int = 7) -> Tuple[int, int]:
        """为触控坐标注入 ±4..7px 随机微抖动，避免每次命中绝对相同像素点。"""
        dx = random.choice((-1, 1)) * random.randint(min_px, max_px)
        dy = random.choice((-1, 1)) * random.randint(min_px, max_px)
        return max(0, int(x) + dx), max(0, int(y) + dy)

    def dismiss_wireless_banner_if_needed(self, *, shot_name: str = "_banner_guard.png") -> bool:
        """检测 MIUI 顶部无线调试通知横幅并上滑划走，防止遮挡顶部控件误触。"""
        dismissed = False
        for _ in range(2):
            xml = ""
            try:
                xml = self.dump_xml("_banner_guard.xml")
            except Exception:
                xml = ""
            hit = detect_miui_wireless_banner(xml)
            if not hit:
                try:
                    items = self._ocr_scan_items(shot_name)
                except Exception:
                    items = []
                if items:
                    top_text = "\n".join(txt for txt, _cx, cy in items if cy <= 350)
                    full_text = "\n".join(txt for txt, _cx, _cy in items)
                    hit = detect_miui_wireless_banner(top_text) or detect_miui_wireless_banner(full_text)
            if not hit:
                return dismissed
            self.swipe(540, 210, 540, 20, duration_ms=180, wait=0.5, jitter=False)
            dismissed = True
        return dismissed

    def check_human_verification_on_screen(self, xml_text: str = "", *, ocr_text: str = "") -> Optional[str]:
        """人机安全验证 Fail-Closed 熔断探针：仅检测并立即抛错中止，严禁任何点击或拖拽。"""
        combined = "\n".join(part for part in (xml_text, ocr_text) if part)
        if not combined:
            try:
                combined = self.dump_xml("_human_verify_check.xml")
            except Exception:
                combined = ""
        hit = detect_human_verification_prompt(combined)
        if hit:
            raise HumanVerificationRequiredError(
                f"HUMAN_VERIFICATION_REQUIRED: 检测到抖音人机安全验证（{hit}），已立即中止一切自动点击，请人工手动完成验证"
            )
        return None

    def clear_focused_input_human(self, *, fallback_backspaces: int = 0) -> Dict[str, Any]:
        """拟人安全清空当前焦点输入框：优先 u2 clear_text / ADB_CLEAR_TEXT，退格兜底强制拟人间隔且 <=30 次。"""
        if int(fallback_backspaces) <= 0:
            if self._use_u2():
                try:
                    self._backend.device().clear_text()
                    return {"method": "u2_clear_text", "backspaces": 0, "capped": False}
                except Exception:
                    pass
            res = self.adb("shell", "am", "broadcast", "-a", "ADB_CLEAR_TEXT", check=False)
            if getattr(res, "returncode", 1) == 0:
                return {"method": "adb_clear_text", "backspaces": 0, "capped": False}
        capped = int(fallback_backspaces) > 30
        count = min(30, max(0, int(fallback_backspaces)))
        for _ in range(count):
            self.keyevent(67, wait=0.0)
            time.sleep(random.uniform(0.04, 0.09))
        return {"method": "keyevent_del", "backspaces": count, "capped": capped}

    def dismiss_startup_popups(
        self, *, draft_policy: str = "save_draft", max_rounds: int = 3
    ) -> List[Dict[str, Any]]:
        """清理启动分身抖音后的推广/权限弹窗与「继续编辑作品吗？」草稿浮层。"""
        actions: List[Dict[str, Any]] = []
        for idx in range(max(1, int(max_rounds))):
            try:
                xml = self.dump_xml(f"_startup_popup_{idx}.xml")
            except Exception:
                break
            act = find_startup_popup_action(xml, draft_policy=draft_policy)
            if not act:
                break
            self.tap(act["center_xy"][0], act["center_xy"][1], wait=0.8)
            actions.append(act)
        return actions

    def tap(
        self,
        x: int,
        y: int,
        wait: float = 1.5,
        *,
        jitter: bool = True,
        guard_top_banner: bool = False,
    ) -> None:
        if guard_top_banner and int(y) < 350:
            self.dismiss_wireless_banner_if_needed()
        tx, ty = self._jitter_xy(x, y) if jitter else (int(x), int(y))
        if self._use_u2():
            self._backend.device().click(tx, ty)
        else:
            self.adb("shell", "input", "tap", str(tx), str(ty))
        if wait > 0:
            time.sleep(wait + (random.uniform(0.02, 0.16) if jitter else 0.0))

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 350,
        wait: float = 0.8,
        *,
        jitter: bool = True,
    ) -> None:
        if jitter:
            sx1, sy1 = self._jitter_xy(x1, y1)
            sx2, sy2 = self._jitter_xy(x2, y2)
            actual_ms = max(80, int(duration_ms * random.uniform(0.92, 1.14)))
        else:
            sx1, sy1, sx2, sy2 = int(x1), int(y1), int(x2), int(y2)
            actual_ms = int(duration_ms)
        if self._use_u2():
            self._backend.device().swipe(
                sx1, sy1, sx2, sy2, duration=max(0.05, actual_ms / 1000.0)
            )
        else:
            self.adb("shell", "input", "swipe", str(sx1), str(sy1), str(sx2), str(sy2), str(actual_ms))
        if wait > 0:
            time.sleep(wait + (random.uniform(0.02, 0.14) if jitter else 0.0))

    def keyevent(self, keycode: int, wait: float = 0.4) -> None:
        if self._use_u2():
            self._backend.device().press(int(keycode))
        else:
            self.adb("shell", "input", "keyevent", str(keycode))
        if wait > 0:
            time.sleep(wait)

    def dismiss_keyboard_safe(self, wait: float = 0.8) -> None:
        """统一用 KEYCODE_BACK (4) 收起输入法/浮层，避免硬点顶部坐标误触返回。"""
        self.keyevent(4, wait=wait)

    def move_cursor_to_end(self, wait: float = 0.3) -> None:
        """多次 DPAD_DOWN (20) 下压到末行后再 MOVE_END (123)，确保多行 EditText 光标落到全文末尾。"""
        for _ in range(4):
            self.keyevent(20, wait=0.05)
        self.keyevent(123, wait=wait)

    def screencap(self, filename: str) -> Path:
        local = self._resolve_local_path(filename)
        if self._use_u2():
            self._backend.device().screenshot(str(local))
            return local
        data = adb_screencap_bytes(self.adb_path, self.serial)
        if data:
            local.write_bytes(data)
            return local
        # 兜底落盘模式：写入 /data/local/tmp 而非 /sdcard，避免被 Android MediaStore 索引污染系统相册首位
        remote = "/data/local/tmp/_dy_pub_scr.png"
        self.adb("shell", "screencap", "-p", remote)
        self.adb("pull", remote, str(local))
        self.adb("shell", "rm", "-f", remote, check=False, retry_on_disconnect=False)
        return local

    def dump_xml(self, filename: str) -> str:
        if self._use_u2():
            try:
                xml_text = self._backend.device().dump_hierarchy()
            except Exception:
                xml_text = ""
            if xml_text:
                self._resolve_local_path(filename).write_text(xml_text, encoding="utf-8")
                return xml_text
        local = self._resolve_local_path(filename)
        remote = "/data/local/tmp/_dy_pub_ui.xml"
        self.adb("shell", "uiautomator", "dump", remote, check=False)
        res = self.adb("pull", remote, str(local), check=False)
        self.adb("shell", "rm", "-f", remote, check=False, retry_on_disconnect=False)
        if res.returncode != 0 or not local.exists():
            return ""
        return local.read_text(encoding="utf-8", errors="replace")

    def _current_ime_id(self) -> str:
        try:
            out = self.adb("shell", "settings", "get", "secure", "default_input_method", check=False).stdout or ""
        except Exception:
            return ""
        return (out if isinstance(out, str) else out.decode("utf-8", errors="replace")).strip()

    @staticmethod
    def _split_text_chunks(text: str, *, chunk_min: int = 1, chunk_max: int = 2) -> List[str]:
        cmin = max(1, int(chunk_min))
        cmax = max(cmin, int(chunk_max))
        chunks: List[str] = []
        idx = 0
        while idx < len(text):
            step = random.randint(cmin, cmax)
            chunks.append(text[idx : idx + step])
            idx += step
        return chunks

    def input_chinese_text(
        self,
        text: str,
        *,
        clear_first: bool = False,
        slow_type: bool = True,
        chunk_min: int = 1,
        chunk_max: int = 2,
        delay_min: float = 0.18,
        delay_max: float = 0.42,
    ) -> Dict[str, Any]:
        """中文拟人慢速输入：默认逐块（1-2字）慢速注入，杜绝 0ms 瞬时整段灌入触发风控。"""
        payload = str(text or "")
        if not payload.strip():
            raise ValueError("待输入文本不能为空")
        chunks = (
            self._split_text_chunks(payload, chunk_min=chunk_min, chunk_max=chunk_max)
            if slow_type
            else [payload]
        )
        dmin = max(0.0, float(delay_min))
        dmax = max(dmin, float(delay_max))

        if self._use_u2():
            device = self._backend.device()
            try:
                for idx, chunk in enumerate(chunks):
                    device.send_keys(chunk, clear=bool(clear_first and idx == 0))
                    if slow_type and idx < len(chunks) - 1:
                        time.sleep(random.uniform(dmin, dmax))
                return {
                    "input_method": "u2_send_keys",
                    "text": payload,
                    "slow_type": bool(slow_type),
                    "chunks_count": len(chunks),
                }
            except Exception:
                pass
        original_ime = self._current_ime_id()
        self.adb("shell", "ime", "set", ADB_KEYBOARD_IME)
        try:
            if clear_first:
                self.adb("shell", "am", "broadcast", "-a", "ADB_CLEAR_TEXT")
                if slow_type:
                    time.sleep(random.uniform(0.12, 0.25))
            for idx, chunk in enumerate(chunks):
                encoded = base64.b64encode(chunk.encode("utf-8")).decode("ascii")
                self.adb(
                    "shell", "am", "broadcast", "-a", ADB_INPUT_B64_ACTION,
                    "--es", "msg", encoded,
                )
                if slow_type and idx < len(chunks) - 1:
                    time.sleep(random.uniform(dmin, dmax))
        finally:
            if original_ime:
                self.adb("shell", "ime", "set", original_ime, check=False)
        return {
            "input_method": "adbkeyboard_b64",
            "text": payload,
            "slow_type": bool(slow_type),
            "chunks_count": len(chunks),
            "restored_ime": original_ime,
        }

    def check_quota_limit_on_screen(self, dump_name: str = "_quota_check.xml") -> Optional[str]:
        """核查当前屏幕是否弹出抖音每日购物车视频硬限额弹窗（XML 与 OCR 均不可读时 Fail-Closed 抛错）。"""
        xml = self.dump_xml(dump_name)
        if xml:
            hit = detect_quota_limit_prompt(xml)
            if hit:
                raise QuotaLimitExceededError(hit)
        shot = self.screencap("_quota_check.png")
        try:
            res, _ = self._get_ocr()(str(shot))
            ocr_joined = "\n".join(str(item[1]) for item in (res or []) if len(item) >= 2)
        except Exception as exc:
            if not xml:
                raise RuntimeError(f"无法读取屏幕 UI 树且 OCR 失败，拒绝放行限额检查: {exc}") from exc
            return None
        hit = detect_quota_limit_prompt(ocr_joined)
        if hit:
            raise QuotaLimitExceededError(hit)
        return None

    def apply_ai_short_title(self, max_wait_sec: float = 12.0) -> Dict[str, Any]:
        """在抖音添加商品/编辑短标题页调用内置「AI小应帮写标题」，对比点击前后差异且稳定+合规后采纳（0 拼音错字）。"""
        xml = self.dump_xml("_ai_title_entry.xml")
        ai_btn = find_ui_node_by_text(xml, ("AI小应帮写", "AI帮写", "帮写标题"))
        if not ai_btn:
            raise RuntimeError("当前页面未检测到「AI小应帮写标题」入口，请确认已进入商品短标题编辑页")

        # 记录点击前页面已有静态文本，防止误把原商品标题或静态占位符当成 AI 新生成结果
        pre_texts: set = set()
        try:
            pre_root = ET.fromstring(xml)
            for node in pre_root.iter("node"):
                t0 = (node.attrib.get("text") or "").strip()
                if t0:
                    pre_texts.add(t0)
        except ET.ParseError:
            pass

        self.tap(ai_btn["center_xy"][0], ai_btn["center_xy"][1], wait=2.0)
        # 输入法弹起会遮挡 WebView 内的「采纳/使用」按钮，先统一收起再开始轮询
        self.dismiss_keyboard_safe(wait=0.6)

        deadline = time.time() + max(4.0, float(max_wait_sec))
        last_candidate = ""
        stable_hits = 0
        accept_node: Optional[Dict[str, Any]] = None
        while time.time() < deadline:
            cur_xml = self.dump_xml("_ai_title_poll.xml")
            accept_node = find_ui_node_by_text(cur_xml, ("采纳", "使用", "填入", "确认使用"), exact=True)
            if not accept_node:
                accept_node = self._locate_accept_button_via_ocr()
            cand_text = ""
            try:
                root = ET.fromstring(cur_xml)
                for node in root.iter("node"):
                    t = (node.attrib.get("text") or "").strip()
                    if t in pre_texts:
                        continue
                    if 4 <= len(t) <= 30 and not any(
                        skip in t for skip in ("AI小应", "帮写", "采纳", "换一批", "生成中", "重新生成", "取消", "保存", "字数")
                    ):
                        b = parse_bounds(node.attrib.get("bounds", ""))
                        if b and 400 <= (b[1] + b[3]) // 2 <= 1800:
                            cand_text = t
                            break
            except ET.ParseError:
                pass
            if accept_node and cand_text:
                if cand_text == last_candidate:
                    stable_hits += 1
                else:
                    last_candidate = cand_text
                    stable_hits = 0
                if stable_hits >= 1:
                    break
            time.sleep(1.0)

        if not accept_node or not last_candidate or stable_hits < 1:
            raise RuntimeError("AI小应帮写标题超时或流式结果尚未稳定，拒绝采纳未完稿标题")
        violations = audit_publish_copy_compliance(last_candidate, "")
        if violations:
            return {
                "accepted": False,
                "candidate_title": last_candidate,
                "violations": violations,
            }
        self.tap(accept_node["center_xy"][0], accept_node["center_xy"][1], wait=1.0)
        return {
            "accepted": True,
            "candidate_title": last_candidate,
            "violations": [],
        }

    def _locate_accept_button_via_ocr(self) -> Optional[Dict[str, Any]]:
        """XML 未暴露 WebView 按钮时，用常驻 RapidOCR 识别「采纳/使用/填入」坐标兜底。"""
        try:
            shot = self.screencap("_ai_title_ocr.png")
            res, _ = self._get_ocr()(str(shot))
        except Exception:
            return None
        for item in res or []:
            if len(item) < 2:
                continue
            txt = str(item[1] or "").strip()
            if not any(kw in txt for kw in ("采纳", "使用", "填入")):
                continue
            box = item[0]
            cx = int(sum(float(p[0]) for p in box) / 4.0)
            cy = int(sum(float(p[1]) for p in box) / 4.0)
            return {"text": txt, "center_xy": [cx, cy], "source": "ocr"}
        return None

    def set_short_title(
        self,
        short_title: str,
        *,
        confirm_done: bool = True,
        expected_sku_id: str = "",
    ) -> Dict[str, Any]:
        """合规审计通过后按 10 字上限收敛并直接填入短标题（零等待 AI 生成），审计不过则拒绝写入。"""
        original_title = str(short_title or "").strip()
        if not original_title:
            raise ValueError("短标题不能为空")
        violations = audit_publish_copy_compliance(original_title, "")
        if violations:
            return {
                "accepted": False,
                "short_title": original_title,
                "original_short_title": original_title,
                "truncated": False,
                "violations": violations,
            }
        title = sanitize_short_title(original_title, SHORT_TITLE_MAX_CHARS)
        truncated = title != original_title
        edit_node = None
        xml = self.dump_xml("_short_title_entry.xml")
        if str(expected_sku_id or "").strip():
            sku_check = verify_product_edit_page_sku(xml, expected_sku_id)
            if (
                sku_check["is_edit_page"]
                and not sku_check["matched"]
                and not sku_check["found_skus"]
                and self.serial != "mock"
            ):
                ocr_items = self._ocr_scan_items("_short_title_entry.png")
                if ocr_items:
                    ocr_joined = "\n".join(txt for txt, _cx, _cy in ocr_items)
                    sku_check = verify_product_edit_page_sku(f"{xml}\n{ocr_joined}", expected_sku_id)
            if sku_check["is_edit_page"] and not sku_check["matched"]:
                remove_node = find_ui_node_by_text(xml, ("移除",), exact=True)
                removed = False
                if remove_node:
                    self.tap(remove_node["center_xy"][0], remove_node["center_xy"][1], wait=0.8)
                    removed = True
                return {
                    "accepted": False,
                    "sku_mismatch": True,
                    "removed_mismatched_product": removed,
                    "expected_sku": sku_check["expected_sku"],
                    "found_skus": sku_check["found_skus"],
                    "violations": [
                        f"编辑商品信息页 SKU 不匹配: 期望 {sku_check['expected_sku']}，实际={sku_check['found_skus']}"
                    ],
                }
        try:
            root = ET.fromstring(xml)
            for node in root.iter("node"):
                if "EditText" not in (node.attrib.get("class") or ""):
                    continue
                b = parse_bounds(node.attrib.get("bounds", ""))
                if b and 300 <= (b[1] + b[3]) // 2 <= 2100:
                    edit_node = {"bounds": list(b), "center_xy": [(b[0] + b[2]) // 2, (b[1] + b[3]) // 2]}
                    break
        except ET.ParseError:
            edit_node = None
        if not edit_node:
            raise RuntimeError("未检测到短标题 EditText 输入框，请确认已进入商品短标题编辑页")
        self.tap(edit_node["center_xy"][0], edit_node["center_xy"][1], wait=0.8)
        input_result = self.input_chinese_text(title, clear_first=True)
        self.dismiss_keyboard_safe(wait=0.8)

        confirm_clicked = False
        returned_to_publish_page = False
        if confirm_done:
            confirm_kw = ("完成编辑", "完成", "确定", "保存")
            after_xml = self.dump_xml("_short_title_after.xml")
            confirm_node = find_ui_node_by_text(
                after_xml, confirm_kw, y_range=(1800, 2360), exact=True
            ) or find_ui_node_by_text(after_xml, confirm_kw, y_range=(80, 280), exact=True)
            if not confirm_node and "编辑商品信息" in after_xml:
                confirm_node = self._find_node_with_ocr_fallback(
                    after_xml, confirm_kw, shot_name="_short_title_after.png", exact=True
                )
            if confirm_node:
                self.tap(
                    confirm_node["center_xy"][0],
                    confirm_node["center_xy"][1],
                    wait=1.2,
                    guard_top_banner=True,
                )
                confirm_clicked = True
                confirmed_xml = self.dump_xml("_short_title_confirmed.xml")
                returned_to_publish_page = detect_douyin_publish_screen(confirmed_xml) == "PUBLISH_PAGE"

        return {
            "accepted": True,
            "short_title": title,
            "original_short_title": original_title,
            "truncated": truncated,
            "violations": [],
            "confirm_clicked": confirm_clicked,
            "returned_to_publish_page": returned_to_publish_page,
            **input_result,
        }

    def read_edittext_text(self) -> str:
        """读取当前页面可见 EditText 的文本内容（用于发布前正文终审）。"""
        xml = self.dump_xml("_verify_copy.xml")
        self._last_verify_copy_xml = xml
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            return ""
        texts: List[str] = []
        for node in root.iter("node"):
            if "EditText" not in (node.attrib.get("class") or ""):
                continue
            txt = (node.attrib.get("text") or "").strip()
            if txt:
                texts.append(txt)
        return "\n".join(texts)

    def verify_publish_copy_on_screen(self, min_hashtags: int = 4,
                                      product_hint: str = "",
                                      publish_time: str = "",
                                      asr_text: str = "",
                                      ocr_text: str = "",
                                      target_niche: str = "女装穿搭") -> Dict[str, Any]:
        """读取当前 EditText 正文，校验 #话题 数量达标且合规零违规，返回明细供 CLI 直出。

        V4.2：同时给出 `normalized` 建议（去重 + 过滤跑偏 + 核心词兜底），供人工/后续步骤复用。

        V4.2 P1-B：`product_hint` 必须由调用方显式传入已核实商品标题——它是话题
        兜底唯一可信的材质/季节证据来源。缺失时 `normalized` 只补中性品牌/穿搭词，
        绝不从正文比较句猜材质或盲补季节。

        V4.3：接入五维标签一致性审计（`five_dim_audit`）与合规置顶答疑评论生成
        （`pinned_comment`，命中违禁词即 fail-closed 判失败并写入 `problems`）。
        """
        self._last_verify_copy_xml = ""
        body = self.read_edittext_text()
        fields = parse_publish_page_text_fields(self._last_verify_copy_xml)
        has_dual = bool(fields.get("has_dual_fields"))
        eval_body = fields["description_text"] if has_dual else body
        report = verify_publish_copy_text(eval_body, min_hashtags=min_hashtags)
        report["title_text"] = fields.get("title_text", "")
        report["description_text"] = fields.get("description_text", "") if has_dual else body
        report["has_dual_fields"] = has_dual
        if has_dual:
            dual_audit = audit_publish_title_and_description(
                fields["title_text"],
                fields["description_text"],
                min_hashtags=min_hashtags,
            )
            report["dual_field_audit"] = dual_audit
            if not dual_audit["passed"]:
                report["passed"] = False
                for prob in dual_audit["problems"]:
                    if prob not in report["problems"]:
                        report["problems"].append(prob)
        normalized = normalize_publish_topics(eval_body, product_hint=product_hint)
        report["normalized"] = normalized
        report["screen_text_found"] = bool(body or (has_dual and (fields["title_text"] or fields["description_text"])))
        report["five_dim_audit"] = audit_five_dim_tag_consistency(
            asr_text=asr_text or eval_body,
            ocr_text=ocr_text or product_hint or eval_body,
            title=fields["title_text"] or eval_body or product_hint,
            hashtags=normalized.get("topics") or extract_topics(eval_body),
            publish_time=publish_time,
            target_niche=target_niche,
        )
        pinned_seed = str(product_hint or strip_topics(eval_body)).strip()
        if pinned_seed:
            try:
                report["pinned_comment"] = generate_pinned_comment(
                    pinned_seed, category=str(normalized.get("category") or "")
                )
            except AssertionError as pc_err:
                report["pinned_comment"] = ""
                report["passed"] = False
                report["problems"].append(str(pc_err))
        else:
            report["pinned_comment"] = ""
        return report

    def append_hashtag_chips(self, count: int = 4) -> Dict[str, Any]:
        """点击推荐 #话题 胶囊前强制 KEYCODE_MOVE_END (123) 定位文末并合规预检，杜绝插进句中或误退页面。"""
        added: List[str] = []
        for idx in range(max(1, int(count))):
            self.move_cursor_to_end(wait=0.35)
            xml = self.dump_xml(f"_hashtag_{idx + 1}.xml")
            chip = None
            try:
                root = ET.fromstring(xml)
                for node in root.iter("node"):
                    cls_name = (node.attrib.get("class") or "")
                    if "EditText" in cls_name:
                        continue
                    t = (node.attrib.get("text") or "").strip()
                    if not t.startswith("#") or t in ("#", "#话题", "#添加话题") or t in added:
                        continue
                    if not (2 <= len(t) <= 20):
                        continue
                    if audit_publish_copy_compliance(t, ""):
                        continue
                    # V4.2：推荐胶囊也不得引入重复或明显跑偏的话题
                    if _topic_key(t) in {_topic_key(x) for x in added}:
                        continue
                    if filter_off_topic([t])[1]:
                        continue
                    b = parse_bounds(node.attrib.get("bounds", ""))
                    if b and 700 <= (b[1] + b[3]) // 2 <= 1650:
                        chip = {"text": t, "center_xy": [(b[0] + b[2]) // 2, (b[1] + b[3]) // 2]}
                        break
            except ET.ParseError:
                chip = None
            if not chip:
                break
            self.tap(chip["center_xy"][0], chip["center_xy"][1], wait=0.8)
            added.append(chip["text"])
        if added:
            self.dismiss_keyboard_safe(wait=0.8)
        return {"added_hashtags": added, "count": len(added)}

    def push_and_scan_media(self, video_path: Path, cover_path: Path, tag: str, *, spec_path: str = "", plan_path: str = "") -> Tuple[str, str, str]:
        """推送成片与 3:4 封面至手机中转相册并调用 Android 13 MediaStore scan_file 即时刷新。"""
        if not video_path.exists():
            raise FileNotFoundError(f"视频文件不存在: {video_path}")
        if not cover_path.exists():
            raise FileNotFoundError(f"封面文件不存在: {cover_path}")
        validate_local_media_template(video_path, spec_path, plan_path)

        prefix = re.sub(r"[^A-Za-z0-9_-]", "_", tag)[:48] or "video"
        batch_id = f"{prefix}-{uuid.uuid4().hex}"
        remote_video, remote_cover = _batch_media_paths(batch_id)

        self.adb("shell", "mkdir", "-p", DEFAULT_REMOTE_DRAFT_DIR)
        self.adb("push", str(video_path), remote_video)
        self.adb("push", str(cover_path), remote_cover)
        # 更新 mtime 确保位于相册最新前两位
        self.adb("shell", "touch", remote_video, remote_cover)
        for rp in (remote_video, remote_cover):
            self.adb("shell", "content", "call", "--uri", "content://media", "--method", "scan_file", "--arg", rp, check=False)
            self.adb(
                "shell",
                "am",
                "broadcast",
                "--user",
                "0",
                "-a",
                "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                "-d",
                f"file://{rp}",
                check=False,
            )
        return batch_id, remote_video, remote_cover

    def cleanup_remote_batch(self, batch_id: str) -> Tuple[str, str]:
        paths = _batch_media_paths(batch_id)
        # Paths are built from a validated transfer ID, never a user-supplied path or glob.
        # Android 13 mksh 兼容：拆分为无嵌套子 shell 的清晰逐文件非符号链接校验 + 删除。
        directory = DEFAULT_REMOTE_DRAFT_DIR
        dir_chk = self.adb(
            "shell",
            f'if [ -L "{directory}" ]; then exit 2; fi; if [ ! -e "{directory}" ]; then echo ABSENT; else echo PRESENT; fi',
            retry_on_disconnect=False,
        )
        dir_stdout = getattr(dir_chk, "stdout", "") or ""
        if not isinstance(dir_stdout, str):
            dir_stdout = ""
        if "ABSENT" not in dir_stdout:
            for path in paths:
                rm_cmd = (
                    f'if [ -L "{path}" ]; then exit 2; fi; '
                    f'if [ -e "{path}" ]; then rm -f -- "{path}"; fi; '
                    f'if [ -e "{path}" ] || [ -L "{path}" ]; then exit 3; fi'
                )
                self.adb("shell", rm_cmd, retry_on_disconnect=False)
        for path in paths:
            self.adb(
                "shell", "content", "call",
                "--uri", "content://media", "--method", "scan_file", "--arg", path,
                check=False,
            )
            self.adb(
                "shell", "am", "broadcast", "--user", "0",
                "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                "-d", f"file://{path}", check=False,
            )
        return paths

    def launch_cloned_douyin(self) -> None:
        self.adb("shell", "am", "start", "--user", str(self.user_id), "-n", DEFAULT_DOUYIN_ACTIVITY)
        time.sleep(2.5)

    @staticmethod
    def _human_pause(pause_range: Tuple[float, float]) -> None:
        lo = max(0.0, float(pause_range[0]))
        hi = max(lo, float(pause_range[1]))
        if hi > 0:
            time.sleep(random.uniform(lo, hi))

    def _find_node_with_ocr_fallback(
        self,
        xml_text: str,
        keywords: Sequence[str],
        *,
        shot_name: str,
        y_range: Optional[Tuple[int, int]] = None,
        exact: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """优先从 XML 节点查找目标控件；未命中时使用常驻 RapidOCR 识别屏幕坐标兜底。"""
        node = find_ui_node_by_text(xml_text, keywords, y_range=y_range, exact=exact)
        if node:
            return node
        try:
            shot = self.screencap(shot_name)
            res, _ = self._get_ocr()(str(shot))
        except Exception:
            return None
        for item in res or []:
            if len(item) < 2:
                continue
            txt = str(item[1] or "").strip()
            if not txt:
                continue
            matched = any((txt == kw if exact else kw in txt) for kw in keywords)
            if not matched:
                continue
            box = item[0]
            cx = int(sum(float(p[0]) for p in box) / 4.0)
            cy = int(sum(float(p[1]) for p in box) / 4.0)
            if y_range and not (y_range[0] <= cy <= y_range[1]):
                continue
            return {"text": txt, "center_xy": [cx, cy], "source": "ocr"}
        return None

    def _ocr_scan_items(self, shot_name: str) -> List[Tuple[str, int, int]]:
        """截屏并执行常驻 OCR，返回 `(text, cx, cy)` 列表（供 WebView/Lynx 页面导航）。"""
        try:
            shot = self.screencap(shot_name)
            res, _ = self._get_ocr()(str(shot))
        except Exception:
            return []
        items: List[Tuple[str, int, int]] = []
        for item in res or []:
            if len(item) < 2:
                continue
            txt = str(item[1] or "").strip()
            if not txt:
                continue
            box = item[0]
            cx = int(sum(float(p[0]) for p in box) / 4.0)
            cy = int(sum(float(p[1]) for p in box) / 4.0)
            items.append((txt, cx, cy))
        return items

    @staticmethod
    def _preview_selection_state(xml: str) -> str:
        """判定预览页「选择」勾选状态：selected / unselected / unknown（Fail-Closed 不猜）。"""
        if not xml:
            return "unknown"
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            return "unknown"
        state = "unknown"
        for node in root.iter("node"):
            txt = re.sub(r"\s+", "", (node.attrib.get("text") or node.attrib.get("content-desc") or ""))
            checked = str(node.attrib.get("checked", "") or "").strip().lower()
            selected = str(node.attrib.get("selected", "") or "").strip().lower()
            if not txt:
                continue
            if ("已选" in txt or "取消选择" in txt) or (txt == "选择" and (checked == "true" or selected == "true")):
                return "selected"
            if txt == "选择" and (checked == "false" or checked == ""):
                if checked == "false":
                    state = "unselected"
                elif state == "unknown":
                    state = "unselected"
            if "○" in txt and "选择" in txt and "已选" not in txt and "取消" not in txt:
                return "unselected"
            if ("●" in txt or "✓" in txt or "√" in txt) and "选择" in txt:
                return "selected"
        return state

    def _find_preview_select_node(
        self,
        xml: str,
        *,
        shot_name: str,
    ) -> Optional[Dict[str, Any]]:
        """在相册视频预览页左下角定位**未勾选**的「选择」控件（已勾选节点跳过，防反选）。"""
        try:
            root = ET.fromstring(xml or "")
        except ET.ParseError:
            root = None
        if root is not None:
            for node in root.iter("node"):
                txt = re.sub(r"\s+", "", (node.attrib.get("text") or node.attrib.get("content-desc") or ""))
                if txt != "选择":
                    continue
                checked = str(node.attrib.get("checked", "") or "").strip().lower()
                selected = str(node.attrib.get("selected", "") or "").strip().lower()
                if checked == "true" or selected == "true":
                    continue
                b = parse_bounds(node.attrib.get("bounds", ""))
                if not b or (b[2] - b[0] <= 0 or b[3] - b[1] <= 0):
                    continue
                cx, cy = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
                if cx <= 460 and 1950 <= cy <= 2360:
                    return {"text": txt, "bounds": list(b), "center_xy": [cx, cy], "source": "xml"}
        ocr_items = self._ocr_scan_items(shot_name)
        for item in ocr_items or []:
            if not item or len(item) < 3:
                continue
            text, second, third = item[0], item[1], item[2]
            if isinstance(third, (tuple, list)) and len(third) == 4:
                box = third
                cx = int((float(box[0]) + float(box[2])) / 2.0)
                cy = int((float(box[1]) + float(box[3])) / 2.0)
            else:
                try:
                    cx, cy = int(second), int(third)
                except (TypeError, ValueError):
                    continue
            t = re.sub(r"\s+", "", str(text or ""))
            if not t or "已选" in t or "取消" in t or "●" in t or "✓" in t or "√" in t:
                continue
            if (t == "选择" or t == "○选择" or (t.endswith("选择") and len(t) <= 4)) and cx <= 460 and 1950 <= cy <= 2360:
                return {
                    "text": text,
                    "center_xy": (cx, cy),
                    "source": "ocr",
                }
        return None

    def _find_preview_select_node_with_ocr_fallback(
        self,
        xml: str,
        *,
        shot_name: str,
    ) -> Optional[Dict[str, Any]]:
        node = self._find_preview_select_node(xml, shot_name=shot_name)
        if node:
            return node
        fallback = self._find_node_with_ocr_fallback(
            xml, ("○ 选择", "○选择", "选择"), shot_name=shot_name, y_range=(1950, 2360), exact=True
        )
        if not fallback:
            return None
        cx, cy = fallback.get("center_xy", (9999, 9999))
        label = re.sub(r"\s+", "", str(fallback.get("text", "") or ""))
        if cx > 460 or not (1950 <= cy <= 2360):
            return None
        if any(tok in label for tok in ("已选", "取消", "●", "✓", "√")):
            return None
        return fallback

    def navigate_to_publish_page(
        self,
        *,
        step_timeout_sec: float = 12.0,
        pause_range: Tuple[float, float] = (1.2, 2.2),
        entry_mode: str = "home_shoot",
        allow_entry_fallback: bool = False,
        draft_policy: str = "save_draft",
        spec_path: str = "",
        plan_path: str = "",
    ) -> Dict[str, Any]:
        """从分身抖音拟人自动导航至发布页。

        entry_mode:
          - `growth_plan`：我 → 电商带货 → 新人成长计划 → 电商视频投稿享专属流量激励「去发布」（+15% 官方流量扶持入口）→ 所有视频 → 首片 → 下一步 → 发布页；
          - `home_shoot`：首页拍摄 → 相册 → 视频 → 首片 → 下一步 → 发布页。
        """
        mode = str(entry_mode or "home_shoot").strip().lower()
        if mode not in ("growth_plan", "home_shoot"):
            raise ValueError(f"不支持的 entry_mode={entry_mode!r}，仅允许 growth_plan 或 home_shoot")
        active_mode = mode
        t0 = time.monotonic()
        steps: List[str] = []
        video_tab_clicked = False
        thumbnail_clicked = False
        preview_selected = False
        preview_next_streak = 0
        growth_plan_unavailable_hits = 0
        budget_sec = max(float(step_timeout_sec) * 5.0, 40.0)

        for idx in range(20):
            if time.monotonic() - t0 > budget_sec:
                break
            xml = self.dump_xml(f"_nav_{idx}.xml")
            self.check_human_verification_on_screen(xml)
            screen = detect_douyin_publish_screen(xml)
            if screen == "PUBLISH_PAGE":
                growth_plan_used = "TAP_GROWTH_PLAN_PUBLISH" in steps
                if mode == "growth_plan" and not allow_entry_fallback and not growth_plan_used:
                    raise RuntimeError(
                        "GROWTH_PLAN_ENTRY_UNVERIFIED: 已落至发布页但未确认经过「新人成长计划 → 去发布」入口，按 fail-closed 阻断"
                    )
                return {
                    "screen": "PUBLISH_PAGE",
                    "entry_mode": mode,
                    "effective_entry_mode": active_mode,
                    "growth_plan_used": growth_plan_used,
                    "steps": steps,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            if screen == "HOME_FEED":
                if active_mode == "growth_plan":
                    ec_btn = find_ui_node_by_text(xml, ("电商带货",), exact=False)
                    if ec_btn:
                        self.tap(ec_btn["center_xy"][0], ec_btn["center_xy"][1], wait=0.0)
                        steps.append("TAP_PROFILE_ECOMMERCE")
                        self._human_pause(pause_range)
                        continue
                    me_btn = self._find_node_with_ocr_fallback(
                        xml, ("我，按钮", "我"), shot_name=f"_nav_{idx}.png", y_range=(2050, 2400)
                    )
                    if not me_btn:
                        raise RuntimeError("首页未找到底栏「我」按钮，无法进入电商带货新人成长计划")
                    self.tap(me_btn["center_xy"][0], me_btn["center_xy"][1], wait=0.0)
                    steps.append("TAP_HOME_PROFILE")
                    self._human_pause(pause_range)
                    continue
                btn = self._find_node_with_ocr_fallback(
                    xml, ("拍摄，按钮", "拍摄"), shot_name=f"_nav_{idx}.png", y_range=(1900, 2400)
                )
                if not btn:
                    raise RuntimeError("首页未找到「拍摄」按钮")
                self.tap(btn["center_xy"][0], btn["center_xy"][1], wait=0.0)
                steps.append("TAP_HOME_SHOOT")
                self._human_pause(pause_range)
                continue
            if screen == "CAMERA_SHOOT":
                btn = self._find_node_with_ocr_fallback(
                    xml, ("相册",), shot_name=f"_nav_{idx}.png", y_range=(1600, 2200), exact=True
                ) or self._find_node_with_ocr_fallback(xml, ("相册",), shot_name=f"_nav_{idx}.png")
                if not btn:
                    raise RuntimeError("拍摄页未找到「相册」入口")
                self.tap(btn["center_xy"][0], btn["center_xy"][1], wait=0.0)
                steps.append("TAP_CAMERA_ALBUM")
                self._human_pause(pause_range)
                continue
            if screen == "ALBUM_PICKER":
                if "所有视频" in xml:
                    video_tab_clicked = True
                if not video_tab_clicked:
                    vtab = self._find_node_with_ocr_fallback(
                        xml, ("视频",), shot_name=f"_nav_{idx}.png", y_range=(200, 420), exact=True
                    )
                    video_tab_clicked = True
                    if vtab:
                        self.tap(vtab["center_xy"][0], vtab["center_xy"][1], wait=0.0, guard_top_banner=True)
                        steps.append("TAP_ALBUM_VIDEO_TAB")
                        self._human_pause(pause_range)
                        continue
                if thumbnail_clicked:
                    nxt = self._find_node_with_ocr_fallback(
                        xml, ("下一步",), shot_name=f"_nav_{idx}.png", y_range=(1800, 2400)
                    )
                    if nxt:
                        self.tap(nxt["center_xy"][0], nxt["center_xy"][1], wait=0.0)
                        steps.append("TAP_ALBUM_NEXT")
                        self._human_pause(pause_range)
                        continue
                thumb = find_album_first_media_node(xml)
                if not thumb:
                    raise RuntimeError("相册页未找到可点击的首位视频缩略图")
                self.tap(thumb["center_xy"][0], thumb["center_xy"][1], wait=0.0)
                thumbnail_clicked = True
                steps.append("TAP_ALBUM_FIRST_VIDEO")
                self._human_pause(pause_range)
                continue
            if screen == "VIDEO_EDITOR":
                # 预览页「选择」勾选状态以 XML checked/selected 为准：
                # 已选节点绝不重复点击（防反选）；状态未知且未选过时，仅在找到未勾选节点时点一次；
                # 连续两次「下一步」仍停留预览页 → 勾选状态不可确认，安全停止而不是盲点「选择」。
                sel_state = self._preview_selection_state(xml)
                if sel_state == "selected":
                    preview_selected = True
                need_select = sel_state == "unselected" or (sel_state == "unknown" and not preview_selected)
                if need_select:
                    sel_node = self._find_preview_select_node_with_ocr_fallback(xml, shot_name=f"_nav_{idx}.png")
                    if sel_node:
                        self.tap(sel_node["center_xy"][0], sel_node["center_xy"][1], wait=0.0)
                        steps.append("TAP_PREVIEW_SELECT")
                        preview_selected = True
                        preview_next_streak = 0
                        self._human_pause(pause_range)
                        continue
                nxt = self._find_node_with_ocr_fallback(
                    xml, ("下一步",), shot_name=f"_nav_{idx}.png", y_range=(1800, 2400)
                ) or self._find_node_with_ocr_fallback(xml, ("下一步",), shot_name=f"_nav_{idx}.png")
                if not nxt:
                    raise RuntimeError("视频编辑页未找到「下一步」按钮")
                if preview_next_streak >= 2:
                    raise RuntimeError(
                        "PREVIEW_SELECT_STATE_UNKNOWN: 预览页连续两次「下一步」仍停留，"
                        f"勾选状态={sel_state}，安全停止以避免反选或死循环"
                    )
                self.tap(nxt["center_xy"][0], nxt["center_xy"][1], wait=0.0)
                steps.append("TAP_EDITOR_NEXT")
                preview_next_streak += 1
                self._human_pause(pause_range)
                continue
            popup_act = find_startup_popup_action(xml, draft_policy=draft_policy)
            if popup_act:
                self.tap(popup_act["center_xy"][0], popup_act["center_xy"][1], wait=0.0)
                steps.append(popup_act["action"])
                self._human_pause(pause_range)
                continue
            if active_mode == "growth_plan":
                ocr_items = self._ocr_scan_items(f"_nav_{idx}.png")
                if ocr_items:
                    self.check_human_verification_on_screen(
                        ocr_text="\n".join(txt for txt, _, _ in ocr_items)
                    )
                gp_act = find_growth_plan_ocr_action(ocr_items)
                if gp_act:
                    act_name = gp_act["action"]
                    if act_name in ("TAP_ECOMMERCE_GROWTH_PLAN", "TAP_GROWTH_PLAN_PUBLISH"):
                        cx, cy = gp_act["center_xy"]
                        self.tap(cx, cy, wait=0.0)
                        steps.append(act_name)
                        self._human_pause(pause_range)
                        continue
                    if act_name == "GROWTH_PLAN_UNAVAILABLE":
                        growth_plan_unavailable_hits += 1
                        if growth_plan_unavailable_hits >= 2:
                            if allow_entry_fallback:
                                active_mode = "home_shoot"
                                steps.append("ENTRY_FALLBACK_HOME_SHOOT")
                                self.adb("shell", "input", "keyevent", "4", check=False)
                                self._human_pause(pause_range)
                                continue
                            raise RuntimeError(
                                "GROWTH_PLAN_ENTRY_UNAVAILABLE: 电商带货页未找到「新人成长计划」入口，按 fail-closed 阻断"
                            )
                        self._human_pause(pause_range)
                        continue
            nxt = self._find_node_with_ocr_fallback(xml, ("下一步",), shot_name=f"_nav_{idx}.png")
            sel_state = self._preview_selection_state(xml)
            need_unknown_select = (
                sel_state == "unselected" or (sel_state == "unknown" and not preview_selected)
            ) and steps.count("TAP_PREVIEW_SELECT") < 1
            if nxt and need_unknown_select:
                # 预览页 XML 未暴露「选择」节点而落入 UNKNOWN，或上一次点「下一步」灰显无变化：
                # 仅在确认未勾选（或从未勾选）时点一次「选择」，随后不再重复点击防反选。
                sel_fallback = self._find_preview_select_node_with_ocr_fallback(
                    xml, shot_name=f"_nav_{idx}.png"
                )
                if sel_fallback:
                    self.tap(sel_fallback["center_xy"][0], sel_fallback["center_xy"][1], wait=0.0)
                    steps.append("TAP_PREVIEW_SELECT")
                    preview_selected = True
                    preview_next_streak = 0
                    self._human_pause(pause_range)
                    continue
            if nxt:
                if preview_next_streak >= 2:
                    raise RuntimeError(
                        "PREVIEW_SELECT_STATE_UNKNOWN: 预览页连续两次「下一步」仍停留，"
                        f"勾选状态={sel_state}，安全停止以避免反选或死循环"
                    )
                self.tap(nxt["center_xy"][0], nxt["center_xy"][1], wait=0.0)
                steps.append("TAP_UNKNOWN_NEXT")
                preview_next_streak += 1
                self._human_pause(pause_range)
            elif pause_range[1] > 0:
                time.sleep(0.4)

        raise RuntimeError(f"前段导航超时未能落地发布页（entry_mode={mode}），已执行步骤={steps}")

    def apply_custom_cover_from_album(
        self,
        *,
        step_timeout_sec: float = 12.0,
        pause_range: Tuple[float, float] = (1.2, 2.2),
    ) -> Dict[str, Any]:
        """在发布页自动进入「编辑封面 → 相册 → 首位 3:4 封面图 → 保存」并返回发布页。"""
        t0 = time.monotonic()
        steps: List[str] = []
        album_cover_picked = False
        budget_sec = max(float(step_timeout_sec) * 3.0, 25.0)

        for idx in range(12):
            if time.monotonic() - t0 > budget_sec:
                break
            xml = self.dump_xml(f"_cover_{idx}.xml")
            self.check_human_verification_on_screen(xml)
            screen = detect_douyin_publish_screen(xml)
            if screen == "PUBLISH_PAGE":
                if album_cover_picked:
                    return {
                        "cover_applied": True,
                        "screen": "PUBLISH_PAGE",
                        "steps": steps,
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    }
                btn = self._find_node_with_ocr_fallback(
                    xml,
                    ("编辑封面", "修改封面", "AI 编辑封面", "AI编辑封面", "AI修改封面",
                     "AI 修改封面", "AI智能封面", "选封面"),
                    shot_name=f"_cover_{idx}.png",
                )
                if not btn:
                    raise RuntimeError("发布页未找到「编辑封面/修改封面」按钮")
                self.tap(btn["center_xy"][0], btn["center_xy"][1], wait=0.0)
                steps.append("TAP_EDIT_COVER")
                self._human_pause(pause_range)
                continue
            if screen == "COVER_EDITOR":
                if album_cover_picked:
                    save_btn = self._find_node_with_ocr_fallback(
                        xml, ("保存", "完成", "确定"), shot_name=f"_cover_{idx}.png", y_range=(80, 350), exact=True
                    ) or self._find_node_with_ocr_fallback(
                        xml, ("保存", "完成", "确定"), shot_name=f"_cover_{idx}.png"
                    )
                    if not save_btn:
                        raise RuntimeError("封面编辑页未找到「保存」按钮")
                    self.tap(save_btn["center_xy"][0], save_btn["center_xy"][1], wait=0.0, guard_top_banner=True)
                    steps.append("TAP_COVER_SAVE")
                    self._human_pause(pause_range)
                    continue
                alb_btn = self._find_node_with_ocr_fallback(
                    xml, ("相册", "+ 相册"), shot_name=f"_cover_{idx}.png", exact=True
                ) or self._find_node_with_ocr_fallback(
                    xml, ("+ 相册", "相册"), shot_name=f"_cover_{idx}.png"
                )
                if not alb_btn:
                    raise RuntimeError("封面编辑页未找到「相册」入口")
                self.tap(alb_btn["center_xy"][0], alb_btn["center_xy"][1], wait=0.0)
                steps.append("TAP_COVER_ALBUM")
                self._human_pause(pause_range)
                continue
            if screen == "ALBUM_PICKER":
                thumb = find_album_first_media_node(xml)
                if not thumb:
                    raise RuntimeError("封面相册页未找到首位 3:4 封面图")
                self.tap(thumb["center_xy"][0], thumb["center_xy"][1], wait=0.0)
                album_cover_picked = True
                steps.append("TAP_COVER_FIRST_IMAGE")
                self._human_pause(pause_range)
                continue
            confirm_btn = self._find_node_with_ocr_fallback(
                xml, ("完成", "确定", "保存"), shot_name=f"_cover_{idx}.png"
            )
            if confirm_btn:
                self.tap(confirm_btn["center_xy"][0], confirm_btn["center_xy"][1], wait=0.0)
                steps.append("TAP_COVER_CONFIRM")
                self._human_pause(pause_range)
            elif pause_range[1] > 0:
                time.sleep(0.4)

        raise RuntimeError(f"自定义封面设置超时，已执行步骤={steps}")

    def open_product_tag_and_check_quota(
        self,
        *,
        step_timeout_sec: float = 10.0,
        pause_range: Tuple[float, float] = (1.2, 2.2),
    ) -> Dict[str, Any]:
        """在发布页点击「添加标签 → 商品/添加作品同款商品」，并立即执行挂车限额检测（命中即抛 QuotaLimitExceededError）。"""
        t0 = time.monotonic()
        steps: List[str] = []
        budget_sec = max(float(step_timeout_sec) * 2.5, 20.0)

        for idx in range(8):
            if time.monotonic() - t0 > budget_sec:
                break
            xml = self.dump_xml(f"_tag_{idx}.xml")
            self.check_human_verification_on_screen(xml)
            if detect_miui_wireless_banner(xml):
                self.dismiss_wireless_banner_if_needed()
                continue
            hit = detect_quota_limit_prompt(xml)
            if hit:
                raise QuotaLimitExceededError(hit)
            screen = detect_douyin_publish_screen(xml)
            if screen == "PUBLISH_PAGE":
                tag_btn = self._find_node_with_ocr_fallback(
                    xml, ("添加标签",), shot_name=f"_tag_{idx}.png"
                )
                if not tag_btn:
                    raise RuntimeError("发布页未找到「添加标签」入口")
                self.tap(tag_btn["center_xy"][0], tag_btn["center_xy"][1], wait=0.0)
                steps.append("TAP_ADD_TAG")
                self._human_pause(pause_range)
                continue
            if screen == "TAG_SHEET":
                prod_btn = self._find_node_with_ocr_fallback(
                    xml, ("添加作品同款商品", "商品"), shot_name=f"_tag_{idx}.png"
                )
                if not prod_btn:
                    raise RuntimeError("添加标签弹窗未找到「商品 / 添加作品同款商品」")
                self.tap(prod_btn["center_xy"][0], prod_btn["center_xy"][1], wait=0.0)
                steps.append("TAP_TAG_PRODUCT")
                self._human_pause(pause_range)
                self.check_quota_limit_on_screen("_assist_quota.xml")
                after_xml = self.dump_xml("_after_tag_product.xml")
                return {
                    "quota_ok": True,
                    "screen": detect_douyin_publish_screen(after_xml),
                    "steps": steps,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            if screen == "PRODUCT_SEARCH":
                self.check_quota_limit_on_screen("_assist_quota.xml")
                return {
                    "quota_ok": True,
                    "screen": "PRODUCT_SEARCH",
                    "steps": steps,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            if pause_range[1] > 0:
                time.sleep(0.4)

        raise RuntimeError(f"打开商品标签页超时，已执行步骤={steps}")

    def _reveal_advanced_settings_schedule(self, xml_text: str, *, settle_sec: float = 1.2) -> Optional[str]:
        """发布页场景兜底：向上轻滑露出「高级设置」并点开，弹窗停稳后若仍无「定时发布」再在弹窗内上滑一次。

        仅在首帧既未打开滚轮也未见「定时发布」，且当前处于发布页（或已存在「高级设置」）时介入；
        其余场景返回 None，调用方保持原逻辑零额外滑动。
        """
        screen = detect_douyin_publish_screen(xml_text)
        adv = find_ui_node_by_text(xml_text, ("高级设置",))
        if screen != "PUBLISH_PAGE" and not adv:
            return None
        if not adv:
            self.swipe(540, 1850, 540, 950, duration_ms=420, wait=max(0.4, float(settle_sec)))
            xml_text = self.dump_xml("_adv_reveal_settings.xml")
            adv = find_ui_node_by_text(xml_text, ("高级设置",))
        if not adv:
            return xml_text
        self.tap(adv["center_xy"][0], adv["center_xy"][1], wait=max(0.8, float(settle_sec)))
        sheet_xml = self.dump_xml("_adv_sheet_expanded.xml")
        if find_ui_node_by_text(sheet_xml, ("定时发布",)):
            return sheet_xml
        self.swipe(540, 2050, 540, 1150, duration_ms=420, wait=max(0.4, float(settle_sec)))
        return self.dump_xml("_adv_sheet_scrolled.xml")

    def open_and_dial_schedule_picker(
        self,
        target_dt: _dt.datetime,
        out_png: str,
        *,
        swipe_settle_sec: float = 1.8,
    ) -> Dict[str, object]:
        """在「高级设置」底部弹窗滑到底后，等待惯性停稳 → 点开「定时发布」→ 确认出现「发布时间（北京时区）」再启动拨轮。

        V4.3.2：兼容直接从发布页进入的场景——首帧未见「定时发布」时先上滑露出「高级设置」并点开，
        再在弹窗内上滑露出「定时发布」；若首帧已可见「定时发布」或滚轮已打开，则完全保持原行为零额外滑动。
        """
        time.sleep(max(0.0, float(swipe_settle_sec)))
        first_xml = self.dump_xml("_adv_sheet_1.xml")
        if not is_schedule_picker_open([], xml_text=first_xml) and not find_ui_node_by_text(
            first_xml, ("定时发布",)
        ):
            revealed = self._reveal_advanced_settings_schedule(first_xml, settle_sec=swipe_settle_sec)
            if revealed:
                first_xml = revealed
        for attempt in range(2):
            xml = first_xml if attempt == 0 else self.dump_xml(f"_adv_sheet_{attempt + 1}.xml")
            if is_schedule_picker_open([], xml_text=xml):
                break
            sched_node = find_ui_node_by_text(xml, ("定时发布",), y_range=(900, 2250)) or find_ui_node_by_text(
                xml, ("定时发布",)
            )
            if sched_node:
                self.tap(sched_node["center_xy"][0], sched_node["center_xy"][1], wait=1.5)
            else:
                shot = self.screencap(f"_adv_sheet_{attempt + 1}.png")
                res, _ = self._get_ocr()(str(shot))
                ocr_texts = [str(item[1]) for item in (res or []) if len(item) >= 2]
                if is_schedule_picker_open(ocr_texts):
                    break
                tapped = False
                for item in (res or []):
                    if len(item) >= 2 and "定时发布" in str(item[1]):
                        box = item[0]
                        cx = int(sum(float(p[0]) for p in box) / 4.0)
                        cy = int(sum(float(p[1]) for p in box) / 4.0)
                        if 900 <= cy <= 2250:
                            self.tap(cx, cy, wait=1.5)
                            tapped = True
                            break
                if not tapped and attempt == 0:
                    time.sleep(1.0)
                    continue
            # 校验「发布时间（北京时区）」弹窗是否真实弹起，避免惯性漏触导致盲拨
            verify_xml = self.dump_xml(f"_picker_open_check_{attempt + 1}.xml")
            if is_schedule_picker_open([], xml_text=verify_xml):
                break
            verify_shot = self.screencap(f"_picker_open_check_{attempt + 1}.png")
            vres, _ = self._get_ocr()(str(verify_shot))
            if is_schedule_picker_open([str(it[1]) for it in (vres or []) if len(it) >= 2]):
                break
            if attempt == 1:
                raise RuntimeError("点击「定时发布」后未检测到「发布时间（北京时区）」时间滚轮，请检查高级设置弹窗位置")
        return self.dial_schedule_picker(target_dt, out_png=out_png)

    def dial_schedule_picker(self, target_dt: _dt.datetime, out_png: str) -> Dict[str, object]:
        """在已打开的「发布时间（北京时区）」滚轮弹窗上闭环拨轮至精确目标时间并确认。"""
        import numpy as np
        from PIL import Image

        target_date = format_douyin_picker_date(target_dt)
        target_day = target_dt.day
        target_h = target_dt.hour
        target_m = target_dt.minute
        ocr = self._get_ocr()

        def read_once() -> Tuple[str, Optional[int], Optional[int], List[str]]:
            shot = self.screencap("_picker_step.png")
            with Image.open(shot) as im_raw:
                im = im_raw.convert("RGB")
                # 同时覆盖标题栏 y=1320..2140，便于快速校验「发布时间（北京时区）」弹窗存在性
                crop_arr = np.array(im.crop((0, 1320, 1080, 2140)))
            res, _ = ocr(crop_arr)
            texts = [str(it[1]) for it in (res or []) if len(it) >= 2]
            d, h, m = parse_picker_ocr_boxes(res or [], crop_y_offset=1320)
            return d, h, m, texts

        # 单调区间约束：绝不跨 00/59 方向反卷；连续两轮读数不变时自动放大滑动步长防卡死
        stuck_state: Dict[str, Any] = {"key": None, "repeat": 0, "boost": 1.0}

        def nudge(x: int, cur: int, tgt: int, *, slot: str = "") -> None:
            diff = resolve_picker_delta(cur, tgt)
            if diff == 0:
                return
            step_key = f"{slot}:{cur}->{tgt}"
            if stuck_state["key"] == step_key:
                stuck_state["repeat"] += 1
            else:
                stuck_state["key"] = step_key
                stuck_state["repeat"] = 0
                stuck_state["boost"] = 1.0
            if stuck_state["repeat"] >= 2:
                stuck_state["boost"] = min(2.0, stuck_state["boost"] * 1.25)
            boost = stuck_state["boost"]
            rows = min(abs(diff), 4)
            dy = int(rows * 128 * boost)
            duration = int(650 * (1.0 + (boost - 1.0) * 0.5))
            if diff > 0:
                self.swipe(x, 2050, x, 2050 - dy, duration_ms=duration, wait=0.6)
            else:
                self.swipe(x, 1630, x, 1630 + dy, duration_ms=duration, wait=0.6)

        matched = False
        last_seen: Tuple[str, Optional[int], Optional[int]] = ("", None, None)
        missing_picker_streak = 0
        for _ in range(20):
            d, h, m, hdr_texts = read_once()
            last_seen = (d, h, m)
            has_full_wheel = bool(d and h is not None and m is not None)
            if not has_full_wheel and not is_schedule_picker_open(hdr_texts):
                missing_picker_streak += 1
                if missing_picker_streak >= 2:
                    raise RuntimeError(
                        "未检测到「发布时间（北京时区）」时间滚轮弹窗（可能是高级设置滑动惯性导致漏触），"
                        "请改用 --action open-and-dial-picker 或等待 1.8s 后重新点击「定时发布」"
                    )
                time.sleep(0.8)
                continue
            missing_picker_streak = 0
            if d and h is not None and m is not None:
                if target_date in d and h == target_h and m == target_m:
                    matched = True
                    break
                m_day = re.search(r"(\d+)日", d)
                if m_day and int(m_day.group(1)) != target_day:
                    nudge(240, int(m_day.group(1)), target_day, slot="day")
                    continue
                if h != target_h:
                    nudge(540, h, target_h, slot="hour")
                if m != target_m:
                    nudge(840, m, target_m, slot="minute")
            else:
                time.sleep(0.5)

        if not matched:
            raise RuntimeError(
                f"时间滚轮未能锁定目标 {target_date} {target_h:02d}:{target_m:02d}，最后读数={last_seen}"
            )
        # 点击「确定」并关闭「高级设置」
        self.tap(940, 1439, wait=1.2)
        self.tap(71, 1002, wait=1.2)
        shot = self.screencap(out_png)
        return {
            "locked": True,
            "target_datetime": target_dt.strftime("%Y-%m-%d %H:%M"),
            "picker_date": target_date,
            "verify_screenshot": str(shot),
        }

    def publish_assist(
        self,
        *,
        video: str = "",
        cover: str = "",
        tag: str = "video",
        sku_id: str = "",
        short_title: str = "",
        product_title: str = "",
        publish_mode: str = "immediate",
        schedule_time: str = "",
        hashtag_count: int = 4,
        out_png: str = "publish_assist.png",
        step_timeout_sec: float = 12.0,
        auto_navigate: bool = True,
        entry_mode: str = "growth_plan",
        allow_entry_fallback: bool = False,
        ignore_local_quota: bool = False,
        queue_path: str = DEFAULT_PUBLISH_QUEUE_PATH,
        daily_quota: int = 2,
        pause_range: Tuple[float, float] = (1.2, 2.2),
        draft_policy: str = "save_draft",
        spec_path: str = "",
        plan_path: str = "",
    ) -> Dict[str, Any]:
        """单进程复用长连接与常驻 OCR 的发布辅助状态机（Fail-Closed，绝不自动点击最终「发布」）。

        支持本地 0 秒限额预检、`navigate_to_publish_page` → `apply_custom_cover_from_album` →
        `open_product_tag_and_check_quota` 全链路拟人串联，并在 `finally` 中自动关闭 `uiautomator2`。

        `product_title`（V4.2 P1-B）：已核实商品标题。优先用入参；未传时自动采用
        选品车 `SKU_MATCHED` 命中的真实卡片标题。它是话题兜底唯一可信的材质/季节
        证据来源——缺失时只补中性品牌/穿搭词，绝不从正文比较句猜材质。
        """
        states: List[Dict[str, Any]] = []
        step_timings_ms: Dict[str, int] = {}
        # 已核实商品标题（供话题兜底取证）；运行中可能被 SKU_MATCHED 补全
        verified_product_title = str(product_title or "").strip()
        if not isinstance(video, str) or not video.strip():
            raise ValueError("发布前必须提供非空视频路径")
        checked_media = validate_local_media_template(Path(video), spec_path, plan_path)

        def record(state: str, **extra: Any) -> None:
            states.append({"state": state, "at": time.strftime("%H:%M:%S"), **extra})

        def fail_closed(code: str, detail: str, *, take_shot: bool = True, **extra: Any) -> Dict[str, Any]:
            record(code, detail=detail)
            shot = ""
            if take_shot:
                try:
                    shot = str(self.screencap(out_png))
                except Exception:
                    shot = ""
            return {
                "status": code,
                "detail": detail,
                "serial": self.serial,
                "backend": self.backend,
                "screenshot": shot,
                "states": states,
                "step_timings_ms": step_timings_ms,
                "final_publish_clicked": False,
                **extra,
            }

        batch_id = ""
        try:
            record("START", publish_mode=publish_mode, backend=self.backend, auto_navigate=auto_navigate)

            if not ignore_local_quota:
                t_step = time.monotonic()
                local_date = publish_mode if publish_mode in ("today", "tomorrow") else "today"
                local_quota = check_local_daily_quota(
                    Path(queue_path), daily_quota=daily_quota, schedule_date=local_date
                )
                step_timings_ms["precheck_quota"] = int((time.monotonic() - t_step) * 1000)
                if local_quota["quota_full"]:
                    return fail_closed(
                        "LOCAL_QUOTA_FULL",
                        f"本地队列显示 {local_quota['target_date']} 已排满 {local_quota['scheduled_count']}/{local_quota['daily_quota']} 条挂车视频",
                        take_shot=False,
                        local_quota=local_quota,
                    )
                record("LOCAL_QUOTA_OK", **local_quota)

            if video and cover:
                t_step = time.monotonic()
                batch_id, remote_video, remote_cover = self.push_and_scan_media(
                    Path(video), Path(cover), tag=tag, **({"spec_path": spec_path, "plan_path": plan_path} if spec_path or plan_path else {})
                )
                step_timings_ms["push_media"] = int((time.monotonic() - t_step) * 1000)
                record("MEDIA_PUSHED", batch_id=batch_id, remote_video=remote_video, remote_cover=remote_cover)
            else:
                batch_id = ""
                record("MEDIA_PUSH_SKIPPED", reason="未提供 --video/--cover")

            t_step = time.monotonic()
            self.launch_cloned_douyin()
            step_timings_ms["launch"] = int((time.monotonic() - t_step) * 1000)
            record("CLONED_APP_LAUNCHED", user_id=self.user_id)

            if self.serial != "mock":
                self.dismiss_wireless_banner_if_needed()
                popup_actions = self.dismiss_startup_popups(draft_policy=draft_policy)
                if popup_actions:
                    record("STARTUP_POPUPS_DISMISSED", actions=[a.get("action") for a in popup_actions])

            if auto_navigate:
                t_step = time.monotonic()
                try:
                    nav_res = self.navigate_to_publish_page(
                        step_timeout_sec=step_timeout_sec,
                        pause_range=pause_range,
                        entry_mode=entry_mode,
                        allow_entry_fallback=allow_entry_fallback,
                        draft_policy=draft_policy,
                    )
                except HumanVerificationRequiredError:
                    raise
                except RuntimeError as nav_err:
                    step_timings_ms["navigate_to_publish_page"] = int((time.monotonic() - t_step) * 1000)
                    msg = str(nav_err)
                    if "GROWTH_PLAN_ENTRY_UNVERIFIED" in msg:
                        err_code = "GROWTH_PLAN_ENTRY_UNVERIFIED"
                    elif "GROWTH_PLAN_ENTRY_UNAVAILABLE" in msg:
                        err_code = "GROWTH_PLAN_ENTRY_UNAVAILABLE"
                    else:
                        err_code = "NAVIGATE_FAILED"
                    return fail_closed(err_code, msg, batch_id=batch_id, entry_mode=entry_mode)
                step_timings_ms["navigate_to_publish_page"] = int((time.monotonic() - t_step) * 1000)
                if (
                    str(entry_mode or "").strip().lower() == "growth_plan"
                    and not allow_entry_fallback
                    and not bool(nav_res.get("growth_plan_used"))
                ):
                    return fail_closed(
                        "GROWTH_PLAN_ENTRY_UNVERIFIED",
                        "导航返回发布页但未证实经过「新人成长计划 → 去发布」入口（growth_plan_used=False），按 fail-closed 阻断",
                        batch_id=batch_id,
                        entry_mode=entry_mode,
                    )
                record(
                    "NAVIGATED_TO_PUBLISH_PAGE",
                    entry_mode=nav_res.get("entry_mode", entry_mode),
                    growth_plan_used=bool(nav_res.get("growth_plan_used")),
                    steps=nav_res.get("steps", []),
                )

                if cover:
                    t_step = time.monotonic()
                    cov_res = self.apply_custom_cover_from_album(
                        step_timeout_sec=step_timeout_sec, pause_range=pause_range
                    )
                    step_timings_ms["apply_custom_cover"] = int((time.monotonic() - t_step) * 1000)
                    record("CUSTOM_COVER_APPLIED", steps=cov_res.get("steps", []))

                t_step = time.monotonic()
                try:
                    tag_res = self.open_product_tag_and_check_quota(
                        step_timeout_sec=step_timeout_sec, pause_range=pause_range
                    )
                except QuotaLimitExceededError as q_err:
                    step_timings_ms["open_product_tag_and_check_quota"] = int((time.monotonic() - t_step) * 1000)
                    return fail_closed("QUOTA_EXCEEDED", str(q_err), batch_id=batch_id)
                step_timings_ms["open_product_tag_and_check_quota"] = int((time.monotonic() - t_step) * 1000)
                record("QUOTA_OK", steps=tag_res.get("steps", []))
            else:
                t_step = time.monotonic()
                try:
                    self.check_quota_limit_on_screen("_assist_quota.xml")
                except QuotaLimitExceededError as q_err:
                    step_timings_ms["check_quota"] = int((time.monotonic() - t_step) * 1000)
                    return fail_closed("QUOTA_EXCEEDED", str(q_err), batch_id=batch_id)
                step_timings_ms["check_quota"] = int((time.monotonic() - t_step) * 1000)
                record("QUOTA_OK")

            if sku_id:
                t_step = time.monotonic()
                sku_xml = self.dump_xml("_assist_sku.xml")
                self.check_human_verification_on_screen(sku_xml)
                # V4.3.2：新版抖音在选品前会弹出「检测到剪贴板商品口令」识别浮层，需先关闭再查 SKU
                popup_dismiss = find_clipboard_popup_dismiss_node(sku_xml)
                if popup_dismiss:
                    self.tap(popup_dismiss["center_xy"][0], popup_dismiss["center_xy"][1], wait=0.0)
                    record("CLIPBOARD_POPUP_DISMISSED", text=popup_dismiss.get("text", ""))
                    self._human_pause(pause_range)
                    sku_xml = self.dump_xml("_assist_sku_after_popup.xml")
                    self.check_human_verification_on_screen(sku_xml)
                matches = find_all_exact_sku_nodes_in_xml(sku_xml, sku_id)
                if not matches:
                    tab_target = find_sku_tab_switch_target(sku_xml)
                    if tab_target:
                        record("SKU_TAB_SWITCHED", label=tab_target["label"])
                        if auto_navigate:
                            self.tap(
                                tab_target["center_xy"][0],
                                tab_target["center_xy"][1],
                                wait=0.0,
                                guard_top_banner=True,
                            )
                            self._human_pause(pause_range)
                            sku_xml = self.dump_xml("_assist_sku_tab.xml")
                            matches = find_all_exact_sku_nodes_in_xml(sku_xml, sku_id)
                in_stock = [m for m in matches if m["in_stock"]]
                if not matches:
                    trunc_card = find_unique_truncated_search_card_in_xml(
                        sku_xml,
                        sku_id,
                        brand_hints=_brand_hints_from_title(verified_product_title),
                    )
                    if trunc_card:
                        record(
                            "SKU_TRUNCATED_CARD_FALLBACK",
                            title=trunc_card["title"],
                            bounds=trunc_card["bounds"],
                        )
                        matches = [trunc_card]
                        in_stock = [trunc_card]
                step_timings_ms["sku_match"] = int((time.monotonic() - t_step) * 1000)
                if not matches:
                    return fail_closed(
                        "NO_IN_STOCK_SKU",
                        f"未在选品车中找到精确 SKU={sku_id}（含无库存项 {len(matches)} 条）",
                        batch_id=batch_id,
                    )
                if not in_stock:
                    return fail_closed(
                        "NO_IN_STOCK_SKU",
                        f"精确 SKU={sku_id} 全部无库存/已下架（{len(matches)} 条）",
                        batch_id=batch_id,
                    )
                if len(in_stock) > 1:
                    return fail_closed(
                        "AMBIGUOUS_SKU",
                        f"精确 SKU={sku_id} 命中 {len(in_stock)} 条有库存卡片，拒绝盲选",
                        batch_id=batch_id,
                        candidates=[{"title": m["title"], "bounds": m["bounds"]} for m in in_stock],
                    )
                record("SKU_MATCHED", title=in_stock[0]["title"], bounds=in_stock[0]["bounds"])
                # V4.2 P1-B：选品车命中的真实卡片标题即"已核实商品标题"，
                # 优先作为话题兜底的取证依据（无入参 product_title 时）。
                if not verified_product_title:
                    verified_product_title = str(in_stock[0].get("title") or "").strip()
                if auto_navigate and in_stock[0].get("checkbox_xy"):
                    cxy = in_stock[0]["checkbox_xy"]
                    self.tap(cxy[0], cxy[1], wait=0.0)
                    self._human_pause(pause_range)
            else:
                record("SKU_SKIPPED", reason="未提供 --sku-id")

            if short_title:
                t_step = time.monotonic()
                import inspect
                try:
                    _st_params = inspect.signature(self.set_short_title).parameters
                    _accepts_sku = ("expected_sku_id" in _st_params) or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in _st_params.values()
                    )
                except (TypeError, ValueError):
                    _accepts_sku = False
                title_result = (
                    self.set_short_title(short_title, expected_sku_id=sku_id)
                    if (sku_id and _accepts_sku)
                    else self.set_short_title(short_title)
                )
                step_timings_ms["short_title"] = int((time.monotonic() - t_step) * 1000)
                if title_result.get("sku_mismatch"):
                    return fail_closed(
                        "SKU_MISMATCH_ON_EDIT_PAGE",
                        f"编辑商品信息页完整 SKU 与目标 {sku_id} 不符，已中止并尝试移除",
                        batch_id=batch_id,
                        removed_mismatched_product=bool(title_result.get("removed_mismatched_product")),
                        expected_sku=title_result.get("expected_sku", sku_id),
                        found_skus=title_result.get("found_skus", []),
                    )
                if not title_result.get("accepted"):
                    return fail_closed(
                        "SHORT_TITLE_REJECTED",
                        "短标题未通过合规审计",
                        batch_id=batch_id,
                        violations=title_result.get("violations", []),
                    )
                confirm_clicked = bool(title_result.get("confirm_clicked"))
                returned_to_publish = bool(title_result.get("returned_to_publish_page"))
                if not confirm_clicked or not returned_to_publish:
                    reason = (
                        "短标题确认按钮缺失或未能点击"
                        if not confirm_clicked
                        else "点击短标题确认后未返回发布页"
                    )
                    return fail_closed(
                        "SHORT_TITLE_CONFIRM_FAILED",
                        f"{reason}，已中止且不记录 SHORT_TITLE_FILLED",
                        batch_id=batch_id,
                        confirm_clicked=confirm_clicked,
                        returned_to_publish_page=returned_to_publish,
                    )
                record(
                    "SHORT_TITLE_FILLED",
                    short_title=title_result.get("short_title", short_title),
                    truncated=bool(title_result.get("truncated")),
                    original_short_title=title_result.get("original_short_title", short_title),
                    confirm_clicked=confirm_clicked,
                    returned_to_publish_page=returned_to_publish,
                )

            if hashtag_count > 0 and not checked_media.get("publish_copy"):
                cur_xml = self.dump_xml("_assist_before_hashtags.xml")
                if detect_douyin_publish_screen(cur_xml) == "PUBLISH_PAGE":
                    t_step = time.monotonic()
                    tag_append = self.append_hashtag_chips(count=hashtag_count)
                    step_timings_ms["append_hashtags"] = int((time.monotonic() - t_step) * 1000)
                    record("HASHTAGS_APPENDED", **tag_append)

            t_step = time.monotonic()
            # V4.2 P1-B + V4.3：显式透传已核实商品标题；保持 2 参数调用兼容外部桩函数，再于发布链路补齐含排期时段的五维标签审计与置顶评论校验。
            copy_report = self.verify_publish_copy_on_screen(
                min_hashtags=hashtag_count,
                product_hint=verified_product_title,
            )
            if checked_media.get("publish_copy"):
                from src.core.editorial_templates import screen_matches_copy
                if not screen_matches_copy(checked_media["publish_copy"], copy_report):
                    return fail_closed("COPY_VERIFY_FAILED", "发布页面与签署文案不一致或无法读取", batch_id=batch_id)
            step_timings_ms["verify_copy"] = int((time.monotonic() - t_step) * 1000)
            target_pub_time = schedule_time or ("11:45" if publish_mode in ("today", "tomorrow") else "")
            norm_topics = (copy_report.get("normalized") or {}).get("topics") or extract_topics(
                str(copy_report.get("text") or "")
            )
            five_dim_audit = audit_five_dim_tag_consistency(
                asr_text=str(copy_report.get("text") or short_title or verified_product_title),
                ocr_text=str(verified_product_title or short_title or copy_report.get("text") or ""),
                title=str(copy_report.get("text") or short_title or verified_product_title),
                hashtags=norm_topics,
                publish_time=target_pub_time,
            )
            copy_report["five_dim_audit"] = five_dim_audit
            if copy_report.get("screen_text_found") and not copy_report.get("passed"):
                return fail_closed(
                    "COPY_VERIFY_FAILED",
                    "正文 #话题 数量、合规审计或置顶评论校验未达标",
                    batch_id=batch_id,
                    problems=copy_report.get("problems", []),
                    five_dim_audit=five_dim_audit,
                )
            pinned_seed = str(verified_product_title or short_title).strip()
            pinned_comment = str(copy_report.get("pinned_comment") or "")
            if pinned_seed and not pinned_comment:
                try:
                    pinned_comment = generate_pinned_comment(
                        pinned_seed,
                        category=str((copy_report.get("normalized") or {}).get("category") or ""),
                    )
                except AssertionError as pc_err:
                    return fail_closed(
                        "PINNED_COMMENT_FORBIDDEN",
                        str(pc_err),
                        batch_id=batch_id,
                    )
            record("COPY_VERIFIED", hashtag_count=copy_report.get("hashtag_count"),
                   passed=copy_report.get("passed"),
                   product_hint=verified_product_title,
                   five_dim_score=five_dim_audit.get("total_score"))

            if publish_mode in ("today", "tomorrow"):
                t_step = time.monotonic()
                target_dt = resolve_schedule_datetime(publish_mode, schedule_time or "11:45")
                picker_result = self.open_and_dial_schedule_picker(target_dt, out_png=out_png)
                step_timings_ms["schedule_picker"] = int((time.monotonic() - t_step) * 1000)
                record("SCHEDULE_DIALED", target_datetime=picker_result.get("target_datetime"))
            else:
                picker_result = {}
                record("SCHEDULE_SKIPPED", publish_mode=publish_mode)

            shot = str(self.screencap(out_png))
            record("AWAITING_FINAL_CONFIRM")
            return {
                "status": "AWAITING_FINAL_CONFIRM",
                "detail": "已就绪，最终「发布」按钮需人工终审确认（严禁自动点击）",
                "serial": self.serial,
                "backend": self.backend,
                "batch_id": batch_id,
                "entry_mode": entry_mode,
                "publish_mode": publish_mode,
                "schedule": picker_result,
                "copy_report": copy_report,
                "five_dim_audit": copy_report.get("five_dim_audit"),
                "pinned_comment": pinned_comment,
                "screenshot": shot,
                "states": states,
                "step_timings_ms": step_timings_ms,
                "final_publish_clicked": False,
            }
        except HumanVerificationRequiredError as hv_err:
            return fail_closed("HUMAN_VERIFICATION_REQUIRED", str(hv_err), batch_id=batch_id)
        finally:
            self._backend.close()


def resolve_adb_binary(explicit: str = "") -> str:
    if explicit and Path(explicit).exists():
        return explicit
    for cand in _default_adb_candidates():
        if cand == "adb" or Path(cand).exists():
            return cand
    return "adb"


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="分身抖音（User 999）定时发布 / 限额结转队列 / 原子 UI 工具（V3.9）")
    p.add_argument("--plan-slots", type=int, default=0, help="仅打印次日错峰发布时间槽 JSON（例如 2 或 3）")
    p.add_argument("--slots", type=str, default="", help="自定义逗号分隔时间槽，默认 2槽=11:45,20:20 / 3槽=11:45,17:35,20:20")
    p.add_argument("--daily-quota", type=int, default=2, help="当前账号每日可发购物车视频硬限额（默认 2）")
    p.add_argument("--queue-path", type=str, default=DEFAULT_PUBLISH_QUEUE_PATH, help="跨日结转待排期队列 JSON 路径")
    p.add_argument("--spec-path", type=str, default="", help="发布前核对任务模板的 job_spec.json")
    p.add_argument("--plan-path", type=str, default="", help="发布前核对模板一致性的 plan.json")
    p.add_argument("--target-date", type=str, default="", help="queue-plan 目标日 YYYY-MM-DD（默认明天；测试/人工预览可指定）")
    p.add_argument("--scored-pool", type=str, default="", help="选品评分器输出 scored_pool.json；缺省时仅做配额预检，不产生新制指派")
    p.add_argument("--sku-id", type=str, default="", help="队列登记/回写时的精确 SKU 编号")
    p.add_argument("--copywriting", type=str, default="", help="队列登记时的文案文件路径（可选）")
    p.add_argument("--defer-reason", type=str, default="QUOTA_EXCEEDED", help="队列延期原因")
    p.add_argument("--scheduled-datetime", type=str, default="", help="排期完成后回写队列的时间（YYYY-MM-DD HH:MM）")
    p.add_argument("--upsert", action="store_true", default=False, help="queue-mark-scheduled 未命中时自动追加新记录为 SCHEDULED")
    p.add_argument("--adb", type=str, default="", help="adb.exe 路径")
    p.add_argument("--serial", type=str, default="", help="目标无线 ADB 序列号（如 192.168.1.100:5555）")
    p.add_argument("--user", type=int, default=DEFAULT_DUAL_USER_ID, help="Android 用户 ID（MIUI 软件分身默认 999）")
    p.add_argument(
        "--action",
        choices=(
            "plan",
            "precheck-quota",
            "queue-plan",
            "queue-defer",
            "queue-mark-scheduled",
            "push-media",
            "dial-picker",
            "open-and-dial-picker",
            "cleanup-media",
            "launch",
            "screencap",
            "dump-xml",
            "check-quota",
            "ai-short-title",
            "set-short-title",
            "verify-copy",
            "append-hashtags",
            "publish-assist",
        ),
        default="plan",
    )
    p.add_argument("--video", type=str, default="", help="本地成片 .mp4 路径")
    p.add_argument("--cover", type=str, default="", help="本地 3:4 封面 .jpg 路径")
    p.add_argument("--tag", type=str, default="video", help="手机中转文件 ASCII 前缀")
    p.add_argument("--batch-id", default="", help="cleanup-media 必填：本次 push-media 返回的 batch_id")
    p.add_argument("--schedule-date", type=str, default=None, help="目标日期（precheck-quota 默认 today；dial-picker 默认 tomorrow；支持 YYYY-MM-DD / M月D日）")
    p.add_argument("--schedule-time", type=str, default="11:45", help="定时时间（HH:MM 北京时间）")
    p.add_argument("--swipe-settle-sec", type=float, default=1.8, help="open-and-dial-picker 滑到底部弹窗后的惯性稳定等待秒数")
    p.add_argument("--hashtag-count", type=int, default=4, help="append-hashtags 追加推荐 #话题 数量（默认 4）")
    p.add_argument("--out-png", type=str, default="scheduled_ready.png", help="截屏输出路径（支持纯文件名或带目录相对/绝对路径）")
    p.add_argument("--out-xml", type=str, default="screen_ui.xml", help="dump-xml 输出路径")
    p.add_argument("--debug-dir", type=str, default="output/douyin_schedule_debug", help="调试截屏输出目录")
    p.add_argument(
        "--backend",
        choices=("auto", "u2", "adb"),
        default="auto",
        help="手机控制后端：auto=u2 优先自动降级 adb（默认），u2=强制 uiautomator2，adb=纯 adb",
    )
    p.add_argument("--short-title", type=str, default="", help="set-short-title / publish-assist 直填的短标题")
    p.add_argument(
        "--product-title",
        type=str,
        default="",
        help="verify-copy / publish-assist 的已核实商品标题（话题兜底唯一可信的材质/季节证据来源；"
             "缺失时只补中性品牌/穿搭词，绝不从正文比较句猜材质或盲补季节）",
    )
    p.add_argument("--min-hashtags", type=int, default=4, help="verify-copy 要求的 #话题 最低数量")
    p.add_argument(
        "--publish-mode",
        choices=("immediate", "today", "tomorrow"),
        default="immediate",
        help="发布模式：immediate=跳过定时拨轮，today/tomorrow=复用 resolve_schedule_datetime",
    )
    p.add_argument(
        "--auto-navigate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="publish-assist 是否自动串联前段拟人导航（默认开启，可用 --no-auto-navigate 关闭）",
    )
    p.add_argument(
        "--entry-mode",
        choices=("growth_plan", "home_shoot"),
        default="growth_plan",
        help="publish-assist 发布入口模式：growth_plan=电商带货→新人成长计划→去发布（+15%%流量扶持，默认），home_shoot=首页拍摄入口",
    )
    p.add_argument(
        "--allow-entry-fallback",
        action="store_true",
        default=False,
        help="growth_plan 入口过期或不可见时允许显式回退至 home_shoot（默认关闭，严格 fail-closed）",
    )
    p.add_argument(
        "--ignore-local-quota",
        action="store_true",
        default=False,
        help="publish-assist 跳过本地 publish_queue.json 0 秒限额预检",
    )
    p.add_argument(
        "--draft-policy",
        choices=("save_draft", "resume"),
        default="save_draft",
        help="启动分身抖音遇到「继续编辑作品吗？」草稿浮层时的处理策略：save_draft=点存草稿（默认），resume=点去编辑",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    custom_slots = [s.strip() for s in args.slots.split(",") if s.strip()] if args.slots else None

    if args.action == "precheck-quota":
        report = check_local_daily_quota(
            Path(args.queue_path),
            daily_quota=args.daily_quota,
            schedule_date=args.schedule_date or "today",
        )
        print(
            json.dumps(
                {"status": "QUOTA_EXCEEDED" if report["quota_full"] else "OK", **report},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 3 if report["quota_full"] else 0

    if args.action == "queue-plan":
        plan_now = None
        if args.target_date:
            target_day = _dt.date.fromisoformat(args.target_date)
            target_tz = ZoneInfo("Asia/Shanghai") if ZoneInfo is not None else None
            plan_now = _dt.datetime.combine(target_day - _dt.timedelta(days=1), _dt.time(12, 0), tzinfo=target_tz)
        alloc = plan_daily_quota_allocation(
            Path(args.queue_path),
            daily_quota=args.daily_quota,
            custom_slots=custom_slots,
            now=plan_now,
            scored_pool_path=Path(args.scored_pool) if args.scored_pool else None,
        )
        print(json.dumps({"status": "OK", "timezone": "Asia/Shanghai", **alloc}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "queue-defer":
        if not args.sku_id.strip() or not args.video.strip() or not args.cover.strip():
            print(
                json.dumps(
                    {"status": "ERROR", "message": "queue-defer 必须同时提供 --sku-id、--video 与 --cover"},
                    ensure_ascii=False,
                )
            )
            return 2
        entry = enqueue_deferred_video(
            Path(args.queue_path),
            sku_id=args.sku_id,
            video_path=args.video,
            cover_path=args.cover,
            copywriting_path=args.copywriting,
            reason=args.defer_reason,
        )
        print(json.dumps({"status": "OK", "action": "queue-defer", "entry": entry}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "queue-mark-scheduled":
        ok = mark_queue_item_scheduled(
            Path(args.queue_path),
            args.sku_id,
            args.scheduled_datetime,
            upsert=args.upsert,
            video_path=args.video,
            cover_path=args.cover,
            product_title=args.product_title,
        )
        print(json.dumps({"status": "OK" if ok else "NOT_FOUND", "sku_id": args.sku_id}, ensure_ascii=False))
        return 0 if ok else 1

    if args.plan_slots > 0 or args.action == "plan":
        n = args.plan_slots if args.plan_slots > 0 else 3
        slots = plan_next_day_slots(count=n, custom_slots=custom_slots)
        print(json.dumps({"status": "OK", "timezone": "Asia/Shanghai", "slots": slots}, ensure_ascii=False, indent=2))
        return 0

    resolved_serial = resolve_default_wireless_serial(args.serial)
    if not resolved_serial:
        print(
            json.dumps(
                {"status": "ERROR", "message": "实机操作必须提供 --serial 或配置 ADB_WIRELESS_TARGET / adb_wireless.json"},
                ensure_ascii=False,
            )
        )
        return 2

    if args.action == "cleanup-media" and not BATCH_ID_PATTERN.fullmatch(args.batch_id):
        print(json.dumps({"status": "ERROR", "message": "cleanup-media 必须提供 push-media 返回的 --batch-id"}, ensure_ascii=False))
        return 2

    pub = DouyinScheduledPublisher(
        adb_path=resolve_adb_binary(args.adb),
        serial=resolved_serial,
        user_id=args.user,
        debug_dir=args.debug_dir,
        backend=args.backend,
    )
    try:
        return _dispatch_device_action(pub, args)
    finally:
        pub.close()


def _dispatch_device_action(pub: DouyinScheduledPublisher, args: argparse.Namespace) -> int:

    if args.action == "launch":
        pub.launch_cloned_douyin()
        print(json.dumps({"status": "OK", "action": "launch", "user_id": args.user, "serial": pub.serial}, ensure_ascii=False))
        return 0

    if args.action == "screencap":
        out_p = pub.screencap(args.out_png)
        print(json.dumps({"status": "OK", "action": "screencap", "path": str(out_p), "serial": pub.serial}, ensure_ascii=False))
        return 0

    if args.action == "dump-xml":
        xml_txt = pub.dump_xml(args.out_xml)
        out_p = pub._resolve_local_path(args.out_xml)
        print(json.dumps({"status": "OK" if xml_txt else "EMPTY", "action": "dump-xml", "path": str(out_p), "chars": len(xml_txt), "serial": pub.serial}, ensure_ascii=False))
        return 0 if xml_txt else 1

    if args.action == "check-quota":
        try:
            pub.check_quota_limit_on_screen()
        except QuotaLimitExceededError as q_err:
            print(json.dumps({"status": "QUOTA_EXCEEDED", "matched_keyword": str(q_err), "serial": pub.serial}, ensure_ascii=False))
            return 3
        print(json.dumps({"status": "OK", "quota_exceeded": False, "serial": pub.serial}, ensure_ascii=False))
        return 0

    if args.action == "ai-short-title":
        res = pub.apply_ai_short_title()
        print(json.dumps({"status": "OK" if res.get("accepted") else "REJECTED", **res}, ensure_ascii=False, indent=2))
        return 0 if res.get("accepted") else 1

    if args.action == "set-short-title":
        if not args.short_title.strip():
            print(json.dumps({"status": "ERROR", "message": "set-short-title 必须提供 --short-title"}, ensure_ascii=False))
            return 2
        res = pub.set_short_title(args.short_title)
        if res.get("accepted") and not (
            res.get("confirm_clicked") and res.get("returned_to_publish_page")
        ):
            res = {**res, "status": "CONFIRM_FAILED",
                   "message": "短标题已输入但未确认返回发布页，按 fail-closed 中止"}
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps({"status": "OK" if res.get("accepted") else "REJECTED", **res}, ensure_ascii=False, indent=2))
        return 0 if res.get("accepted") else 1

    if args.action == "verify-copy":
        # V4.2 P1-B：显式透传已核实商品标题；缺失时话题兜底只补中性词
        expected = None
        if args.spec_path or args.plan_path:
            if not (args.video and args.spec_path and args.plan_path):
                raise ValueError("终审文案需要视频、规格与计划文件")
            expected = validate_local_media_template(Path(args.video), args.spec_path, args.plan_path).get("publish_copy")
        report = pub.verify_publish_copy_on_screen(
            min_hashtags=args.min_hashtags, product_hint=args.product_title)
        if expected:
            from src.core.editorial_templates import screen_matches_copy
            if not screen_matches_copy(expected, report):
                report["passed"] = False
                report.setdefault("problems", []).append("页面与签署文案不一致或无法读取")
        print(
            json.dumps(
                {"status": "OK" if report.get("passed") else "FAILED", **report},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if report.get("passed") else 1

    if args.action == "publish-assist":
        result = pub.publish_assist(
            video=args.video,
            cover=args.cover,
            tag=args.tag,
            sku_id=args.sku_id,
            short_title=args.short_title,
            product_title=args.product_title,
            publish_mode=args.publish_mode,
            schedule_time=args.schedule_time,
            hashtag_count=args.hashtag_count,
            out_png=args.out_png,
            auto_navigate=args.auto_navigate,
            entry_mode=args.entry_mode,
            allow_entry_fallback=args.allow_entry_fallback,
            ignore_local_quota=args.ignore_local_quota,
            queue_path=args.queue_path,
            daily_quota=args.daily_quota,
            draft_policy=args.draft_policy,
            spec_path=args.spec_path,
            plan_path=args.plan_path,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") == "AWAITING_FINAL_CONFIRM" else 3

    if args.action == "append-hashtags":
        res = pub.append_hashtag_chips(count=args.hashtag_count)
        print(json.dumps({"status": "OK", **res}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "push-media":
        batch_id, rv, rc = pub.push_and_scan_media(Path(args.video), Path(args.cover), tag=args.tag,
                                                   spec_path=args.spec_path, plan_path=args.plan_path)
        print(json.dumps({"status": "OK", "batch_id": batch_id, "remote_video": rv, "remote_cover": rc, "serial": pub.serial}, ensure_ascii=False))
        return 0

    if args.action == "dial-picker":
        dt = resolve_schedule_datetime(args.schedule_date or "tomorrow", args.schedule_time)
        res = pub.dial_schedule_picker(dt, out_png=args.out_png)
        print(json.dumps({"status": "OK", **res}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "open-and-dial-picker":
        dt = resolve_schedule_datetime(args.schedule_date or "tomorrow", args.schedule_time)
        res = pub.open_and_dial_schedule_picker(dt, out_png=args.out_png, swipe_settle_sec=args.swipe_settle_sec)
        print(json.dumps({"status": "OK", **res}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "cleanup-media":
        paths = pub.cleanup_remote_batch(args.batch_id)
        print(json.dumps({"status": "OK", "batch_id": args.batch_id, "cleaned_files": paths, "serial": pub.serial}, ensure_ascii=False))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
