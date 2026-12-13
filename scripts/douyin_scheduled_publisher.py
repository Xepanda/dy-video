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

def _default_adb_candidates() -> Tuple[str, ...]:
    """按环境变量、PATH、无线缓存与本机 platform-tools 常见位置探测 adb 可执行文件。"""
    env_adb = (os.environ.get("ADB_PATH") or "").strip()
    cands: List[str] = []
    if env_adb:
        cands.append(env_adb)
    which_adb = shutil.which("adb")
    if which_adb:
        cands.append(which_adb)
    for cfg_path in (
        DEFAULT_WIRELESS_CACHE_PATH,
        str(Path.home() / ".dy-video-state" / "adb_wireless.json"),
    ):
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
# 「选品车」空态时需切换的 Tab 名称
SKU_TAB_SWITCH_LABELS: Tuple[str, ...] = ("我的橱窗", "专属高佣")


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


def find_all_exact_sku_nodes_in_xml(xml_text: str, sku_id: str) -> List[Dict[str, Any]]:
    """在抖音商品列表中找出全部精确命中 SKU 的卡片节点，并按邻近文本判定各卡片是否有库存。"""
    target_sku = normalize_sku_token(sku_id)
    if not target_sku or not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    texts: List[Tuple[str, Tuple[int, int, int, int]]] = []
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip()
        if not txt:
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b or (b[2] - b[0] <= 0 or b[3] - b[1] <= 0):
            continue
        texts.append((txt, b))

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
        status_texts = [t for t, _ in neighbours if _is_out_of_stock_text(t)]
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
    """「选品车」无商品时，定位需切换的「我的橱窗 / 专属高佣」Tab 中心坐标（纯函数便于离线测试）。"""
    if not xml_text:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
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
        return {
            "label": label,
            "text": txt,
            "bounds": list(b),
            "center_xy": [(b[0] + b[2]) // 2, (b[1] + b[3]) // 2],
        }
    return None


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


def resolve_picker_delta(cur: int, tgt: int, wrap: int = 0) -> int:
    """计算滚轮滑动格数：抖音时间滚轮是有界线性滚轮，恒返回单调差值 `tgt - cur`，绝不跨 00/59 回卷。

    `wrap` 参数保留仅为兼容既有调用签名，不参与计算（0 与 24/60 行为一致）。
    """
    return tgt - cur


def count_hashtags(text: str) -> int:
    """统计正文中的独立 `#话题` 数量（按 `#` 前缀词计，忽略单独的 `#` 字符）。"""
    return len(re.findall(r"#\s*[^\s#]+", str(text or "")))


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


def is_schedule_picker_open(ocr_texts: Sequence[str], xml_text: str = "") -> bool:
    """校验「发布时间（北京时区）」定时滚轮弹窗是否已真实弹起（不误匹配高级设置页静态文案）。"""
    joined = "\n".join(str(t or "") for t in (ocr_texts or [])) + "\n" + str(xml_text or "")
    return ("北京时区" in joined) or ("发布时间" in joined and "确定" in joined)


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
) -> bool:
    """排期成功后更新结转队列状态为 SCHEDULED（带排他锁防并发覆盖）。"""
    sku = normalize_sku_token(sku_id)
    bj_now = resolve_beijing_now(now)
    with _queue_file_lock(queue_path):
        q = load_publish_queue(queue_path, strict=True)
        changed = False
        for it in q["items"]:
            if normalize_sku_token(str(it.get("sku_id") or "")) == sku:
                it["status"] = "SCHEDULED"
                it["scheduled_datetime"] = str(scheduled_datetime)
                it["updated_at"] = bj_now.strftime("%Y-%m-%d %H:%M:%S")
                changed = True
        if changed:
            q["updated_at"] = bj_now.strftime("%Y-%m-%d %H:%M:%S")
            save_publish_queue(queue_path, q)
    return changed


def plan_daily_quota_allocation(
    queue_path: Path,
    *,
    daily_quota: int = 2,
    custom_slots: Optional[Sequence[str]] = None,
    now: Optional[_dt.datetime] = None,
    verify_files_exist: bool = True,
) -> Dict[str, Any]:
    """按账号每日挂车额度生成次日排期分配计划：扣除次日已排槽位、优先消耗结转队列，剩余再安排新采新剪。"""
    slots = plan_next_day_slots(count=daily_quota, custom_slots=custom_slots, now=now)
    target_date_iso = slots[0]["date_iso"] if slots else ""
    q = load_publish_queue(queue_path, strict=False)
    pending: List[Dict[str, Any]] = []
    already_scheduled_for_target: List[Dict[str, Any]] = []
    occupied_times: set = set()
    missing_files: List[Dict[str, Any]] = []
    for it in q["items"]:
        st = str(it.get("status") or "").upper()
        if st == "SCHEDULED":
            sdt = str(it.get("scheduled_datetime") or "").strip()
            if target_date_iso and sdt.startswith(target_date_iso):
                already_scheduled_for_target.append(it)
                m_hm = re.search(r"(\d{1,2}:\d{2})", sdt)
                if m_hm:
                    occupied_times.add(m_hm.group(1).zfill(5))
            continue
        if st not in ("QUOTA_DEFERRED", "READY_TO_SCHEDULE"):
            continue
        vp = Path(str(it.get("video_path") or ""))
        cp = Path(str(it.get("cover_path") or ""))
        if verify_files_exist and (not vp.is_file() or not cp.is_file()):
            missing_files.append({"sku_id": it.get("sku_id"), "video_path": str(vp), "cover_path": str(cp)})
            continue
        pending.append(it)

    remaining_quota = max(0, daily_quota - len(already_scheduled_for_target))
    free_slots = [s for s in slots if s["time_hm"] not in occupied_times][:remaining_quota]

    carryover_assigned: List[Dict[str, Any]] = []
    new_slots: List[Dict[str, str]] = []
    for idx, slot in enumerate(free_slots):
        if idx < len(pending):
            carryover_assigned.append({**slot, "source": "carryover_queue", "item": pending[idx]})
        else:
            new_slots.append(slot)

    return {
        "daily_quota": daily_quota,
        "total_slots": len(slots),
        "already_scheduled_count": len(already_scheduled_for_target),
        "remaining_quota": remaining_quota,
        "carryover_assigned": carryover_assigned,
        "remaining_deferred_count": max(0, len(pending) - len(carryover_assigned)),
        "new_production_needed": len(new_slots),
        "new_production_slots": new_slots,
        "missing_queue_files": missing_files,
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

    def tap(self, x: int, y: int, wait: float = 1.5, *, jitter: bool = True) -> None:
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

    def set_short_title(self, short_title: str) -> Dict[str, Any]:
        """合规审计通过后直接填入短标题（零等待 AI 生成），审计不过则拒绝写入。"""
        title = str(short_title or "").strip()
        if not title:
            raise ValueError("短标题不能为空")
        violations = audit_publish_copy_compliance(title, "")
        if violations:
            return {"accepted": False, "short_title": title, "violations": violations}
        edit_node = None
        xml = self.dump_xml("_short_title_entry.xml")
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
        return {"accepted": True, "short_title": title, "violations": [], **input_result}

    def read_edittext_text(self) -> str:
        """读取当前页面可见 EditText 的文本内容（用于发布前正文终审）。"""
        xml = self.dump_xml("_verify_copy.xml")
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

    def verify_publish_copy_on_screen(self, min_hashtags: int = 4) -> Dict[str, Any]:
        """读取当前 EditText 正文，校验 #话题 数量达标且合规零违规，返回明细供 CLI 直出。"""
        body = self.read_edittext_text()
        report = verify_publish_copy_text(body, min_hashtags=min_hashtags)
        report["screen_text_found"] = bool(body)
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

    def push_and_scan_media(self, video_path: Path, cover_path: Path, tag: str) -> Tuple[str, str, str]:
        """推送成片与 3:4 封面至手机中转相册并调用 Android 13 MediaStore scan_file 即时刷新。"""
        if not video_path.exists():
            raise FileNotFoundError(f"视频文件不存在: {video_path}")
        if not cover_path.exists():
            raise FileNotFoundError(f"封面文件不存在: {cover_path}")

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
        directory = DEFAULT_REMOTE_DRAFT_DIR
        cmd = f'[ -d "{directory}" ] && [ ! -L "{directory}" ] && '
        cmd += ' && '.join(f'[ ! -L "{path}" ]' for path in paths)
        cmd += ' && rm -f -- ' + ' '.join(f'"{path}"' for path in paths)
        cmd += ' && ' + ' && '.join(f'[ ! -e "{path}" ] && [ ! -L "{path}" ]' for path in paths)
        # 破坏性删除禁止在模糊断连后自动重试
        self.adb("shell", cmd, retry_on_disconnect=False)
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

    def open_and_dial_schedule_picker(
        self,
        target_dt: _dt.datetime,
        out_png: str,
        *,
        swipe_settle_sec: float = 1.8,
    ) -> Dict[str, object]:
        """在「高级设置」底部弹窗滑到底后，等待惯性停稳 → 点开「定时发布」→ 确认出现「发布时间（北京时区）」再启动拨轮。"""
        time.sleep(max(0.0, float(swipe_settle_sec)))
        for attempt in range(2):
            xml = self.dump_xml(f"_adv_sheet_{attempt + 1}.xml")
            if is_schedule_picker_open([], xml_text=xml):
                break
            sched_node = find_ui_node_by_text(xml, ("定时发布",), y_range=(900, 2250))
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
        publish_mode: str = "immediate",
        schedule_time: str = "",
        hashtag_count: int = 4,
        out_png: str = "publish_assist.png",
        step_timeout_sec: float = 12.0,
    ) -> Dict[str, Any]:
        """单进程复用长连接与常驻 OCR 的发布辅助状态机（Fail-Closed，绝不自动点击最终「发布」）。

        按 `wait_until` 事件轮询串联推片 → 拉起分身抖音 → 限额检查 → SKU 卡片筛选与状态上报；
        命中 `QUOTA_EXCEEDED` / `NO_IN_STOCK_SKU` / `AMBIGUOUS_SKU` / 未知弹窗时停机并输出结构化 JSON。
        """
        states: List[Dict[str, Any]] = []

        def record(state: str, **extra: Any) -> None:
            states.append({"state": state, "at": time.strftime("%H:%M:%S"), **extra})

        def fail_closed(code: str, detail: str, **extra: Any) -> Dict[str, Any]:
            record(code, detail=detail)
            shot = ""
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
                "final_publish_clicked": False,
                **extra,
            }

        record("START", publish_mode=publish_mode, backend=self.backend)

        if video and cover:
            batch_id, remote_video, remote_cover = self.push_and_scan_media(
                Path(video), Path(cover), tag=tag
            )
            record("MEDIA_PUSHED", batch_id=batch_id, remote_video=remote_video, remote_cover=remote_cover)
        else:
            batch_id = ""
            record("MEDIA_PUSH_SKIPPED", reason="未提供 --video/--cover")

        self.launch_cloned_douyin()
        record("CLONED_APP_LAUNCHED", user_id=self.user_id)

        try:
            self.check_quota_limit_on_screen("_assist_quota.xml")
        except QuotaLimitExceededError as q_err:
            return fail_closed("QUOTA_EXCEEDED", str(q_err), batch_id=batch_id)
        record("QUOTA_OK")

        if sku_id:
            sku_xml = self.dump_xml("_assist_sku.xml")
            matches = find_all_exact_sku_nodes_in_xml(sku_xml, sku_id)
            in_stock = [m for m in matches if m["in_stock"]]
            if not matches:
                tab_target = find_sku_tab_switch_target(sku_xml)
                if tab_target:
                    record("SKU_TAB_SWITCH_AVAILABLE", label=tab_target["label"])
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
        else:
            record("SKU_SKIPPED", reason="未提供 --sku-id")

        if short_title:
            title_result = self.set_short_title(short_title)
            if not title_result.get("accepted"):
                return fail_closed(
                    "SHORT_TITLE_REJECTED",
                    "短标题未通过合规审计",
                    batch_id=batch_id,
                    violations=title_result.get("violations", []),
                )
            record("SHORT_TITLE_FILLED", short_title=short_title)

        copy_report = self.verify_publish_copy_on_screen(min_hashtags=hashtag_count)
        if copy_report.get("screen_text_found") and not copy_report.get("passed"):
            return fail_closed(
                "COPY_VERIFY_FAILED",
                "正文 #话题 数量或合规审计未达标",
                batch_id=batch_id,
                problems=copy_report.get("problems", []),
            )
        record("COPY_VERIFIED", hashtag_count=copy_report.get("hashtag_count"), passed=copy_report.get("passed"))

        if publish_mode in ("today", "tomorrow"):
            target_dt = resolve_schedule_datetime(publish_mode, schedule_time or "11:45")
            picker_result = self.open_and_dial_schedule_picker(target_dt, out_png=out_png)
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
            "publish_mode": publish_mode,
            "schedule": picker_result,
            "copy_report": copy_report,
            "screenshot": shot,
            "states": states,
            "final_publish_clicked": False,
        }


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
    p.add_argument("--sku-id", type=str, default="", help="队列登记/回写时的精确 SKU 编号")
    p.add_argument("--copywriting", type=str, default="", help="队列登记时的文案文件路径（可选）")
    p.add_argument("--defer-reason", type=str, default="QUOTA_EXCEEDED", help="队列延期原因")
    p.add_argument("--scheduled-datetime", type=str, default="", help="排期完成后回写队列的时间（YYYY-MM-DD HH:MM）")
    p.add_argument("--adb", type=str, default="", help="adb.exe 路径")
    p.add_argument("--serial", type=str, default="", help="目标无线 ADB 序列号（如 192.168.1.100:5555）")
    p.add_argument("--user", type=int, default=DEFAULT_DUAL_USER_ID, help="Android 用户 ID（MIUI 软件分身默认 999）")
    p.add_argument(
        "--action",
        choices=(
            "plan",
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
    p.add_argument("--schedule-date", type=str, default="tomorrow", help="定时日期（tomorrow / YYYY-MM-DD / M月D日）")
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
    p.add_argument("--min-hashtags", type=int, default=4, help="verify-copy 要求的 #话题 最低数量")
    p.add_argument(
        "--publish-mode",
        choices=("immediate", "today", "tomorrow"),
        default="immediate",
        help="发布模式：immediate=跳过定时拨轮，today/tomorrow=复用 resolve_schedule_datetime",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    custom_slots = [s.strip() for s in args.slots.split(",") if s.strip()] if args.slots else None

    if args.action == "queue-plan":
        alloc = plan_daily_quota_allocation(
            Path(args.queue_path),
            daily_quota=args.daily_quota,
            custom_slots=custom_slots,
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
        ok = mark_queue_item_scheduled(Path(args.queue_path), args.sku_id, args.scheduled_datetime)
        print(json.dumps({"status": "OK" if ok else "NOT_FOUND", "sku_id": args.sku_id}, ensure_ascii=False))
        return 0 if ok else 1

    if args.plan_slots > 0 or args.action == "plan":
        n = args.plan_slots if args.plan_slots > 0 else 3
        slots = plan_next_day_slots(count=n, custom_slots=custom_slots)
        print(json.dumps({"status": "OK", "timezone": "Asia/Shanghai", "slots": slots}, ensure_ascii=False, indent=2))
        return 0

    if not args.serial:
        print(json.dumps({"status": "ERROR", "message": "实机操作必须提供 --serial（避免多 ADB 端点冲突）"}, ensure_ascii=False))
        return 2

    if args.action == "cleanup-media" and not BATCH_ID_PATTERN.fullmatch(args.batch_id):
        print(json.dumps({"status": "ERROR", "message": "cleanup-media 必须提供 push-media 返回的 --batch-id"}, ensure_ascii=False))
        return 2

    pub = DouyinScheduledPublisher(
        adb_path=resolve_adb_binary(args.adb),
        serial=args.serial,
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
        print(json.dumps({"status": "OK" if res.get("accepted") else "REJECTED", **res}, ensure_ascii=False, indent=2))
        return 0 if res.get("accepted") else 1

    if args.action == "verify-copy":
        report = pub.verify_publish_copy_on_screen(min_hashtags=args.min_hashtags)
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
            publish_mode=args.publish_mode,
            schedule_time=args.schedule_time,
            hashtag_count=args.hashtag_count,
            out_png=args.out_png,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") == "AWAITING_FINAL_CONFIRM" else 3

    if args.action == "append-hashtags":
        res = pub.append_hashtag_chips(count=args.hashtag_count)
        print(json.dumps({"status": "OK", **res}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "push-media":
        batch_id, rv, rc = pub.push_and_scan_media(Path(args.video), Path(args.cover), tag=args.tag)
        print(json.dumps({"status": "OK", "batch_id": batch_id, "remote_video": rv, "remote_cover": rc, "serial": pub.serial}, ensure_ascii=False))
        return 0

    if args.action == "dial-picker":
        dt = resolve_schedule_datetime(args.schedule_date, args.schedule_time)
        res = pub.dial_schedule_picker(dt, out_png=args.out_png)
        print(json.dumps({"status": "OK", **res}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "open-and-dial-picker":
        dt = resolve_schedule_datetime(args.schedule_date, args.schedule_time)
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
