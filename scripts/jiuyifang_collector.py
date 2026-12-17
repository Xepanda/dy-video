#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
jiuyifang_collector.py - 小米/安卓真机「久一坊」小程序防风控素材与链接自动化采集器
===================================================================================
职责：
  通过本地 ADB（优先局域网 Wi-Fi ADB）+ RapidOCR 纯外部视觉定位 + 拟人按压触控，
  安全完成「久一坊」签约主播商品的：
    0. 加橱窗（自动选择已绑定抖音号，已加过自动跳过）
    1. 复制商品抖音链接（通过系统原生剪贴板历史 + UIA 精准提取完整 URL）
    2. 进入「去剪辑 → 主号 → 直播剪辑」自动识别本场全部讲解时间片段
    3. 逐段「导出视频 → 开始下载」（自动处理首次相册授权、断点跳过已下片段）
    4. 监控 `/sdcard/Pictures/WeiXin/mmexport*.mp4` 下载完成后自动 `adb pull` 拉回本地并用 `ffprobe` 校验
    5. 自动调用仓库内 `src.tools.fetch_product_link` 抓取商品规格与参考图，产出可直接投入剪辑流水线的 `job_spec.json`

安全与防风控硬约束：
  - 纯外部 ADB 视觉 + 拟人触控（75~135ms 按压时长 + 随机微偏移），绝不 Hook/改包/碰微信协议；
  - 每次 UI 操作之间强制 3.0~4.8 秒随机停顿（可调，但禁止低于安全下限 2.0s）；
  - 启动前强制校验手机与本机时钟偏差（防止时钟错乱触发「服务器打瞌睡」签名拒登）；
  - 每步截屏后自动检测风控/验证码/报错弹窗，一旦命中立即熔断停止并留存现场截图，绝不强行绕过。

常用示例：
  # 1) 完整采集工作台「有素材」列表第 1 个商品的全部主号讲解片段并生成 job_spec.json
  python scripts/jiuyifang_collector.py --mode full --product-index 0 --segments all

  # 2) 已在某场「直播剪辑」页面，续下第 2,3,4 个讲解片段并合并进现有目录
  python scripts/jiuyifang_collector.py --mode clip-editor --segments 2,3,4 --output-dir data/raw_samples/jiuyifang_S26522

  # 3) 仅检查连接、时钟偏差与当前页面 OCR 识别结果（零点击）
  python scripts/jiuyifang_collector.py --mode inspect
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import ipaddress
import math
import json
import os
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.tools.adb_transport import (
    TRANSIENT_ADB_ERROR_HINTS,
    adb_screencap_bytes,
    is_transient_adb_error,
)
from src.tools.fetch_product_link import (
    ProductFetchBlockedError,
    ProductFetchError,
    extract_product_url,
    fetch_product_from_url,
    merge_product_into_spec,
)

# ---------------------------------------------------------------- 常量与安全红线

MIN_SAFE_DELAY_SEC = 2.0
MAX_PRODUCTS_HARD_CAP = 10
MAX_SEGMENTS_HARD_CAP = 8
MAX_CLOCK_DRIFT_SEC = 180

RISK_KEYWORDS = (
    "服务器打瞌睡",
    "用户信息获取异常",
    "请登录后重试",
    "安全验证",
    "滑动拼图",
    "拖动滑块",
    "人机验证",
    "行为验证",
    "请先登录",
    "扫码登录",
    "访问频率过高",
    "操作过于频繁",
    "账号异常",
    "环境异常",
    "下载失败",
    "网络错误",
)

SEGMENT_TIME_RE = re.compile(r"(\d{1,2}:\d{2})\s*[~～\-—]\s*(\d{1,2}:\d{2})")
MP4_FILENAME_RE = re.compile(r"([A-Za-z0-9_\-]{6,64}\.mp4)", re.IGNORECASE)
SKU_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}\d{3,6}[A-Za-z0-9\-]*)(?![A-Za-z0-9])")
FILE_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GB|MB|M|KB|K)\b", re.IGNORECASE)
WECHAT_SAFE_SIZE_MB = 120.0
HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>\]\)）】]+", re.IGNORECASE)

DEFAULT_WIRELESS_CONFIG = os.path.join(PROJECT_ROOT, "output", "collector_debug", "adb_wireless.json")
MAX_DIRECT_DOWNLOAD_BYTES = 1_500_000_000  # 1.5 GB 单片直链硬上限，防恶意超长流写爆磁盘
PRODUCT_PAGE_DOMAINS = ("haohuo.jinritemai.com", "jinritemai.com")


def _default_adb_candidates(wireless_config_path: Optional[str] = None) -> Tuple[str, ...]:
    """基于标准环境变量与本地无线缓存探测本机 Android platform-tools 下的 adb 路径（不含个人硬编码路径）。"""
    cands: List[str] = []
    cfg_path = wireless_config_path or DEFAULT_WIRELESS_CONFIG
    cfg = load_wireless_config(cfg_path)
    saved_adb = str(cfg.get("adb_path") or "").strip()
    if saved_adb:
        cands.append(saved_adb)
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env_key, "").strip()
        if root:
            cands.append(os.path.join(root, "platform-tools", "adb.exe"))
            cands.append(os.path.join(root, "platform-tools", "adb"))
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        cands.append(os.path.join(local_app, "Android", "Sdk", "platform-tools", "adb.exe"))
    return tuple(cands)


class CollectorError(RuntimeError):
    """采集流程通用异常。"""


class WirelessConnectionError(CollectorError):
    """无线 ADB 连接、配对或设备授权异常。"""


class ScreenLockedError(CollectorError):
    """手机处于熄屏或锁屏状态，无法执行视觉点击采集。"""


class RiskBlockedError(CollectorError):
    """检测到风控、验证码、登录墙或服务端错误，触发强制安全熔断。"""


class ClockDriftError(CollectorError):
    """手机系统时间与本机偏差过大（极易导致防盗链签名校验失败）。"""


class SkuSyncMismatchError(CollectorError):
    """直播剪辑页商品与工作台目标 SKU/标题不一致且无法切换，按 Fail-Closed 拦截防串品。"""


# ---------------------------------------------------------------- 数据结构

@dataclasses.dataclass
class AdbDevice:
    serial: str
    state: str
    transport_type: str
    model: str = ""
    product: str = ""
    device: str = ""
    transport_id: str = ""


def classify_adb_transport(serial: str) -> str:
    """识别 ADB 设备传输类型：wireless_tls（Android 11+ 原生无线调试）/ wireless_tcpip（5555）/ usb。"""
    s = (serial or "").strip()
    if not s:
        return "usb"
    if "_adb-tls-connect._tcp" in s or s.startswith("adb-"):
        return "wireless_tls"
    if ":" in s:
        _, port_str = s.rsplit(":", 1)
        if port_str.isdigit():
            return "wireless_tcpip" if int(port_str) == 5555 else "wireless_tls"
        return "wireless_tls"
    return "usb"


def parse_adb_devices(devices_output: str) -> List[AdbDevice]:
    """解析 `adb devices` 或 `adb devices -l` 输出为结构化设备列表。"""
    devices: List[AdbDevice] = []
    for raw_line in (devices_output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        kv: Dict[str, str] = {}
        for tok in parts[2:]:
            if ":" in tok:
                k, v = tok.split(":", 1)
                kv[k] = v
        devices.append(
            AdbDevice(
                serial=serial,
                state=state,
                transport_type=classify_adb_transport(serial),
                model=kv.get("model", ""),
                product=kv.get("product", ""),
                device=kv.get("device", ""),
                transport_id=kv.get("transport_id", ""),
            )
        )
    return devices


def parse_mdns_services(mdns_output: str) -> List[Dict[str, str]]:
    """解析 `adb mdns services` 输出，提取无线调试 `_adb-tls-connect._tcp` 端点列表。"""
    services: List[Dict[str, str]] = []
    for raw_line in (mdns_output or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("list of "):
            continue
        parts = re.split(r"\s+", line)
        if len(parts) < 3:
            continue
        name, svc_type, endpoint = parts[0], parts[1], parts[2]
        if ":" not in endpoint:
            continue
        host, port = endpoint.rsplit(":", 1)
        if not port.isdigit():
            continue
        services.append(
            {
                "name": name,
                "service_type": svc_type,
                "endpoint": endpoint,
                "host": host,
                "port": port,
            }
        )
    return services


def pick_preferred_wireless_device(devices: Sequence[AdbDevice]) -> Optional[AdbDevice]:
    """从在线设备中优先选择 Android 11+ 原生 TLS 无线调试设备，其次为 tcpip:5555 设备。"""
    online_wireless = [
        d for d in devices if d.state == "device" and d.transport_type in ("wireless_tls", "wireless_tcpip")
    ]
    if not online_wireless:
        return None
    online_wireless.sort(key=lambda d: (0 if d.transport_type == "wireless_tls" else 1, d.serial))
    return online_wireless[0]


def parse_power_and_lock_state(power_output: str, window_output: str) -> Dict[str, Any]:
    """解析 `dumpsys power` 与 `dumpsys window` 输出，判断屏幕唤醒与锁屏状态。"""
    wake_m = re.search(r"mWakefulness=([A-Za-z]+)", power_output or "")
    stay_m = re.search(r"mStayOn=(true|false)", power_output or "", re.IGNORECASE)
    dream_lock_m = re.search(r"mDreamingLockscreen=(true|false)", window_output or "", re.IGNORECASE)
    showing_lock_m = re.search(r"mShowingLockscreen=(true|false)", window_output or "", re.IGNORECASE)
    keyguard_m = re.search(r"isStatusBarKeyguard=(true|false)", window_output or "", re.IGNORECASE)
    focus_m = re.search(r"mCurrentFocus=Window\{[^\n]*?\s+([^\s\}]+)\}", window_output or "")

    wakefulness = wake_m.group(1) if wake_m else "Unknown"
    stay_on = (stay_m.group(1).lower() == "true") if stay_m else None
    locked = any(
        m and m.group(1).lower() == "true"
        for m in (dream_lock_m, showing_lock_m, keyguard_m)
    )
    current_focus = focus_m.group(1) if focus_m else ""
    if "Keyguard" in current_focus:
        locked = True
    return {
        "wakefulness": wakefulness,
        "awake": wakefulness.lower() == "awake",
        "stay_on": stay_on,
        "locked": locked,
        "current_focus": current_focus,
    }


def parse_battery_info(battery_output: str) -> Dict[str, Any]:
    """解析 `dumpsys battery` 输出中的电量与供电状态。"""
    level_m = re.search(r"level:\s*(\d+)", battery_output or "")
    ac_m = re.search(r"AC powered:\s*(true|false)", battery_output or "", re.IGNORECASE)
    usb_m = re.search(r"USB powered:\s*(true|false)", battery_output or "", re.IGNORECASE)
    wl_m = re.search(r"Wireless powered:\s*(true|false)", battery_output or "", re.IGNORECASE)
    return {
        "level": int(level_m.group(1)) if level_m else None,
        "ac_powered": (ac_m.group(1).lower() == "true") if ac_m else None,
        "usb_powered": (usb_m.group(1).lower() == "true") if usb_m else None,
        "wireless_powered": (wl_m.group(1).lower() == "true") if wl_m else None,
    }


def load_wireless_config(path: Optional[str]) -> Dict[str, Any]:
    """读取本地无线调试缓存配置（不入库）。"""
    if not path or not os.path.isfile(path) or os.path.islink(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_wireless_config(path: Optional[str], data: Dict[str, Any]) -> None:
    """持久化最近一次成功的无线 ADB 连接参数，便于下次免 USB 自动重连。"""
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        existing = load_wireless_config(path)
        existing.update({k: v for k, v in data.items() if v is not None})
        existing["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

@dataclasses.dataclass
class OcrBox:
    text: str
    cx: int
    cy: int
    x1: int
    y1: int
    x2: int
    y2: int
    score: float


@dataclasses.dataclass
class SegmentPill:
    label: str
    start_hhmm: str
    end_hhmm: str
    cx: int
    cy: int


@dataclasses.dataclass
class SafetyConfig:
    delay_min: float = 3.0
    delay_max: float = 4.6
    press_min_ms: int = 75
    press_max_ms: int = 135
    jitter_px: int = 5
    max_products: int = 1
    max_segments: int = 4
    download_timeout_sec: int = 300
    ignore_clock_check: bool = False

    def validate(self) -> None:
        if self.delay_min < MIN_SAFE_DELAY_SEC:
            raise ValueError(
                f"delay_min={self.delay_min}s 低于安全下限 {MIN_SAFE_DELAY_SEC}s，禁止高频点击"
            )
        if self.delay_max < self.delay_min:
            self.delay_max = self.delay_min + 0.8
        if self.max_products < 1 or self.max_products > MAX_PRODUCTS_HARD_CAP:
            raise ValueError(f"max_products 必须在 1..{MAX_PRODUCTS_HARD_CAP} 之间")
        if self.max_segments < 1 or self.max_segments > MAX_SEGMENTS_HARD_CAP:
            raise ValueError(f"max_segments 必须在 1..{MAX_SEGMENTS_HARD_CAP} 之间")


# ---------------------------------------------------------------- 纯函数 OCR 解析工具（易于离线单测）

def parse_rapidocr_result(raw_result: Any) -> List[OcrBox]:
    """将 RapidOCR 原始返回转换为结构化 OcrBox 列表。"""
    boxes: List[OcrBox] = []
    if not raw_result:
        return boxes
    for item in raw_result:
        if not item or len(item) < 3:
            continue
        poly, text, score = item[0], str(item[1] or "").strip(), float(item[2])
        if not text or not poly or len(poly) < 4:
            continue
        xs = [float(p[0]) for p in poly]
        ys = [float(p[1]) for p in poly]
        x1, x2 = int(round(min(xs))), int(round(max(xs)))
        y1, y2 = int(round(min(ys))), int(round(max(ys)))
        boxes.append(
            OcrBox(
                text=text,
                cx=(x1 + x2) // 2,
                cy=(y1 + y2) // 2,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                score=score,
            )
        )
    return boxes


def detect_risk_prompt(boxes: Sequence[OcrBox]) -> Optional[str]:
    """扫描页面文案，命中风控/验证码/服务端报错关键词时返回命中文本。"""
    benign_substrings = (
        "温馨提示",
        "粘贴到系统浏览器",
        "粘贴到系统浏",
        "可能导致下载失败",
        "下载或保存过程中请勿",
        "切换页面、返回",
    )
    for b in boxes:
        if any(s in b.text for s in benign_substrings):
            continue
        for kw in RISK_KEYWORDS:
            if kw in b.text:
                return f"{kw} ({b.text})"
    return None


def find_text(
    boxes: Sequence[OcrBox],
    keyword: str,
    *,
    exact: bool = False,
    y_range: Optional[Tuple[int, int]] = None,
    x_range: Optional[Tuple[int, int]] = None,
) -> Optional[OcrBox]:
    """按关键词和可选坐标区域查找最匹配按钮（优先 y 更靠上、置信度更高）。"""
    matches = find_all_text(boxes, keyword, exact=exact, y_range=y_range, x_range=x_range)
    return matches[0] if matches else None


def find_all_text(
    boxes: Sequence[OcrBox],
    keyword: str,
    *,
    exact: bool = False,
    y_range: Optional[Tuple[int, int]] = None,
    x_range: Optional[Tuple[int, int]] = None,
) -> List[OcrBox]:
    matched: List[OcrBox] = []
    for b in boxes:
        if y_range and not (y_range[0] <= b.cy <= y_range[1]):
            continue
        if x_range and not (x_range[0] <= b.cx <= x_range[1]):
            continue
        t = b.text.strip()
        if exact:
            if t == keyword:
                matched.append(b)
        else:
            if keyword in t:
                matched.append(b)
    matched.sort(key=lambda b: (b.cy // 40, b.cx))
    return matched


def parse_time_segments(boxes: Sequence[OcrBox], min_y: int = 1800) -> List[SegmentPill]:
    """从「直播剪辑」页底部解析所有商品讲解时间片段 pill，按行、列有序返回。"""
    pills: List[SegmentPill] = []
    seen = set()
    for b in boxes:
        if b.cy < min_y:
            continue
        m = SEGMENT_TIME_RE.search(b.text)
        if not m:
            continue
        start_s, end_s = m.group(1), m.group(2)
        label = f"{start_s} ~ {end_s}"
        if label in seen:
            continue
        seen.add(label)
        pills.append(
            SegmentPill(
                label=label,
                start_hhmm=start_s,
                end_hhmm=end_s,
                cx=b.cx,
                cy=b.cy,
            )
        )
    # 按直播时间顺序排序，避免跨行 y 像素抖动导致顺序错位
    pills.sort(key=lambda p: (p.start_hhmm, p.end_hhmm, p.cy, p.cx))
    return pills


def parse_export_filename(boxes: Sequence[OcrBox]) -> Optional[str]:
    """从「文件下载」页提取官方导出文件名（如 20261121085940_20261121090530.mp4）。"""
    for b in boxes:
        m = MP4_FILENAME_RE.search(b.text)
        if m:
            return m.group(1)
    return None


def parse_export_file_size_mb(boxes: Sequence[OcrBox]) -> Optional[float]:
    """从「文件下载」页 OCR 提取视频文件大小（统一折算为 MB），用于判断 >120MB 自动走直链。"""
    for b in boxes:
        m = FILE_SIZE_RE.search(b.text or "")
        if not m:
            continue
        val = float(m.group(1))
        unit = m.group(2).upper()
        if unit == "GB":
            return round(val * 1024.0, 2)
        if unit in ("MB", "M"):
            return round(val, 2)
        if unit in ("KB", "K"):
            return round(val / 1024.0, 2)
    return None


def extract_sku_from_product_info(fetched: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """从 fetch_product_from_url() 返回的结构化商品信息中提取完整标题（优先 raw_title）与精确 SKU。"""
    if not isinstance(fetched, dict):
        return "", ""
    prod = fetched.get("product") if isinstance(fetched.get("product"), dict) else fetched
    raw_title = str(
        prod.get("raw_title")
        or fetched.get("raw_title")
        or prod.get("title")
        or prod.get("name")
        or fetched.get("title")
        or fetched.get("product_title")
        or ""
    ).strip()
    display_title = str(
        prod.get("name") or prod.get("title") or raw_title
    ).strip()
    explicit_sku = str(prod.get("sku_id") or fetched.get("sku_id") or "").strip().upper()
    if explicit_sku and SKU_RE.fullmatch(explicit_sku):
        return display_title or raw_title, explicit_sku
    for cand_title in (raw_title, display_title):
        if not cand_title:
            continue
        collapsed = re.sub(r"([A-Za-z]{1,3}\d{2,5})\s+(\d{1,3})\b", r"\1\2", cand_title)
        m = SKU_RE.search(collapsed)
        if m:
            return display_title or raw_title, m.group(1).upper()
    return display_title or raw_title, ""


def _clean_product_title_for_match(title: str) -> str:
    """去除品牌前缀、店铺方括号标签、英文款号/字母数字与标点，提取纯中文商品核心名。"""
    s = str(title or "")
    s = re.sub(r"[【\[][^】\]]{1,24}[】\]]", " ", s)
    s = re.sub(r"[A-Za-z0-9]+", " ", s)
    return "".join(re.findall(r"[\u4e00-\u9fff]+", s))


def titles_seem_same_product(card_title: str, editor_title: str) -> bool:
    """当工作台卡片 SKU 被截断时，用去品牌噪声后的核心中文商品名做 Fail-Closed 二级防串品核验。"""
    a = _clean_product_title_for_match(card_title)
    b = _clean_product_title_for_match(editor_title)
    # Fail-Closed：任意一方无有效中文核心名（如空 OCR / 纯英文品牌头）一律拒绝放行
    if len(a) < 2 or len(b) < 2:
        return False
    # 短词（如“大衣”“衫”）不做子串包含放行，至少 4 个中文核心字才允许子串包含
    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return True
    a_grams = {a[i : i + 2] for i in range(len(a) - 1)}
    b_grams = {b[i : i + 2] for i in range(len(b) - 1)}
    if not a_grams or not b_grams:
        return False
    overlap = len(a_grams & b_grams)
    min_len = min(len(a_grams), len(b_grams))
    return overlap >= max(2, int(math.ceil(min_len * 0.4)))


def parse_product_title_and_sku(boxes: Sequence[OcrBox], y_range: Tuple[int, int] = (1800, 2020)) -> Tuple[str, str]:
    """从「直播剪辑」页商品信息区域提取商品标题片段与 SKU 编号（自动修复 OCR 空格拆断如 'S265 76' -> 'S26576'）。"""
    parts = [
        b.text.strip()
        for b in sorted(boxes, key=lambda item: (item.cy // 30, item.cx))
        if y_range[0] <= b.cy <= y_range[1]
        and not any(k in b.text for k in ("销量", "销售额", "搜索商品"))
        and not SEGMENT_TIME_RE.search(b.text)
    ]
    joined = " ".join(parts).strip()
    sku = ""
    # 先对拼接全文折叠字母+数字间被 OCR 误拆的空格（如 'S265 76' -> 'S26576'）
    collapsed = re.sub(r"([A-Za-z]{1,3}\d{2,5})\s+(\d{1,3})\b", r"\1\2", joined)
    for text_cand in (collapsed, *parts):
        m = SKU_RE.search(text_cand)
        if m:
            sku = m.group(1).upper()
            break
    return joined, sku


def _pill_duration_minutes(pill: SegmentPill) -> int:
    """计算讲解片段时长（分钟，支持跨午夜）。"""
    try:
        sh, sm = (int(x) for x in pill.start_hhmm.split(":"))
        eh, em = (int(x) for x in pill.end_hhmm.split(":"))
        diff = (eh * 60 + em) - (sh * 60 + sm)
        if diff < 0:
            diff += 24 * 60
        return max(1, diff)
    except Exception:
        return 3


def select_segments_for_pills(
    pills: Sequence[SegmentPill],
    spec: str,
    hard_cap: int,
) -> List[int]:
    """根据 --segments 规格选取片段索引；'auto' 智能优先 2~6 分钟中短片段（防 14 分钟超大视频下载超时）。"""
    total = len(pills)
    if total <= 0:
        return []
    raw = (spec or "all").strip().lower()
    if raw != "auto":
        return select_segment_indices(total, spec, hard_cap)

    scored: List[Tuple[int, int, int]] = []
    for idx, p in enumerate(pills):
        mins = _pill_duration_minutes(p)
        # 梯队：0=黄金 2~6 分钟；1=次优 1 分钟或 7~8 分钟；2=超长 >=9 分钟（极易触发微信下载超时）
        if 2 <= mins <= 6:
            tier = 0
            dist = abs(mins - 3)
        elif mins == 1 or 7 <= mins <= 8:
            tier = 1
            dist = abs(mins - 3)
        else:
            tier = 2
            dist = mins
        scored.append((tier, dist, idx))
    scored.sort()

    max_pick = min(max(1, hard_cap), 2)
    chosen: List[int] = []
    total_mins = 0
    for _, _, idx in scored:
        mins = _pill_duration_minutes(pills[idx])
        if chosen and (len(chosen) >= max_pick or total_mins >= 5):
            break
        chosen.append(idx)
        total_mins += mins
    chosen.sort()
    return chosen


def detect_live_account_tabs(boxes: Sequence[OcrBox], y_range: Tuple[int, int] = (360, 580)) -> List[OcrBox]:
    """从「直播记录」页顶部标签栏识别可用账号分类标签（主号 / 全部 / 矩阵号 / 其他账号等）。"""
    tab_keywords = ("主号", "全部", "矩阵", "其他", "分号", "达人", "小号", "切片", "授权")
    tabs: List[OcrBox] = []
    seen = set()
    for b in sorted(boxes, key=lambda item: item.cx):
        if not (y_range[0] <= b.cy <= y_range[1]):
            continue
        t = b.text.strip()
        if not t or t in seen:
            continue
        if any(k in t for k in tab_keywords):
            seen.add(t)
            tabs.append(b)
    return tabs


DRAWER_SEARCH_HINTS: Tuple[str, ...] = ("搜索", "输入商品", "款号")
DRAWER_SEARCH_Y_RANGE: Tuple[int, int] = (560, 1000)


def find_drawer_search_input(boxes: Sequence[OcrBox]) -> Optional[OcrBox]:
    """定位「搜索商品」抽屉顶部的搜索输入框（OCR 命中「搜索/输入商品/款号」或位于顶部固定搜索栏）。"""
    for b in sorted(boxes, key=lambda item: item.cy):
        if not (DRAWER_SEARCH_Y_RANGE[0] <= b.cy <= DRAWER_SEARCH_Y_RANGE[1]):
            continue
        t = (b.text or "").strip()
        if t and any(hint in t for hint in DRAWER_SEARCH_HINTS):
            return b
    return None


def is_ascii_alnum_token(text: str) -> bool:
    """判断款号是否为可直接 `adb shell input text` 输入的纯 ASCII 字母数字（不含空格/中文）。"""
    s = (text or "").strip()
    return bool(s) and bool(re.fullmatch(r"[A-Za-z0-9]+", s))


def is_boxes_stuck(prev_texts: Sequence[str], cur_texts: Sequence[str]) -> bool:
    """连续两次 OCR 文本完全相同即判定列表已触底（用于抽屉翻页提前退出）。"""
    return bool(prev_texts) and list(prev_texts) == list(cur_texts)


_ASR_CATEGORY_LEXICON: Dict[str, Tuple[str, ...]] = {
    "羽绒服": ("羽绒", "鹅绒", "鸭绒", "充绒", "毛领", "防风", "保暖外套"),
    "大衣": ("大衣", "羊毛", "羊绒", "毛呢", "翻领", "双排扣"),
    "毛衣针织": ("毛衣", "针织", "绞花", "打底", "开衫", "羊绒衫", "套头"),
    "裤装": ("裤", "卫裤", "牛仔裤", "阔腿", "腰围", "裤长", "加绒裤"),
    "女鞋": ("靴", "雪地靴", "马丁靴", "鞋底", "增高", "脚踝", "尺码正拍"),
    "裙装": ("裙", "半身裙", "连衣裙", "裙摆"),
}


def pick_preferred_livestream_button(
    boxes: Sequence[OcrBox],
    *,
    y_range: Optional[Tuple[int, int]] = None,
) -> Optional[OcrBox]:
    """优先选择带「推荐剪辑」角标对应的直播场次入口，降低配角串款概率（Issue #34 Item 5A）。"""
    scoped = [
        b for b in boxes
        if y_range is None or (y_range[0] <= b.cy <= y_range[1])
    ]
    recommend_tags = [
        b for b in scoped
        if any(tok in b.text for tok in ("推荐剪辑", "推荐", "主推"))
    ]
    action_btns = [
        b for b in scoped
        if any(tok in b.text for tok in ("去下载", "查看片段", "进入", "去剪辑"))
    ]
    if recommend_tags and action_btns:
        best_btn = None
        best_dist = 10**9
        for tag in recommend_tags:
            for btn in action_btns:
                dist = abs(btn.cy - tag.cy)
                if dist < best_dist and dist <= 260:
                    best_dist = dist
                    best_btn = btn
        if best_btn is not None:
            return best_btn
    return action_btns[0] if action_btns else None


def assess_asr_category_alignment(
    segments: Sequence[Dict[str, Any]],
    product_title: str,
    *,
    window_sec: float = 60.0,
    min_hits: int = 2,
) -> Dict[str, Any]:
    """前 60s ASR 品类词命中预检：识别主讲外套、目标品仅为配角挂链的串款场次（Issue #34 Item 5A）。"""
    title = str(product_title or "")
    target_cat = None
    for cat, kws in _ASR_CATEGORY_LEXICON.items():
        if any(k in title for k in kws):
            target_cat = cat
            break
    window_texts = [
        str(s.get("text") or "")
        for s in (segments or [])
        if float(s.get("start", 0.0) or 0.0) <= window_sec
    ]
    joined = " ".join(window_texts)
    counts: Dict[str, int] = {}
    for cat, kws in _ASR_CATEGORY_LEXICON.items():
        counts[cat] = sum(joined.count(k) for k in kws)
    target_hits = counts.get(target_cat, 0) if target_cat else 0
    other_sorted = sorted(
        ((c, n) for c, n in counts.items() if c != target_cat and n > 0),
        key=lambda x: x[1],
        reverse=True,
    )
    dominant_other = other_sorted[0][0] if other_sorted else None
    dominant_other_hits = other_sorted[0][1] if other_sorted else 0
    aligned = True
    if target_cat:
        if target_hits < min_hits:
            aligned = False
        elif dominant_other and dominant_other_hits >= max(min_hits * 2, target_hits * 2):
            aligned = False
    return {
        "target_category": target_cat,
        "target_hits": target_hits,
        "dominant_other_category": dominant_other,
        "dominant_other_hits": dominant_other_hits,
        "aligned": aligned,
        "recommend_next_livestream": not aligned,
    }


def find_workbench_card_for_target_sku(boxes: Sequence[OcrBox], target_sku: str) -> Optional[OcrBox]:
    """在「工作台 → 有素材」当前屏按精确 SKU 锚定对应商品卡片的「去剪辑」按钮。

    每张卡片以「去剪辑」按钮为锚点，取其上方 `(max(900, btn.cy - 360), btn.cy)` 区域 OCR 文本，
    使用严格词边界正则匹配目标 SKU（大小写不敏感）；未命中返回 None。
    """
    target = re.sub(r"\s+", "", (target_sku or "").upper())
    if not target:
        return None
    pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(target)}(?![A-Z0-9])")
    for btn in find_all_text(boxes, "去剪辑", y_range=(1250, 2260)):
        y_lo = max(900, btn.cy - 360)
        card_text = "\n".join(
            re.sub(r"\s+", "", (b.text or "").upper())
            for b in boxes
            if y_lo <= b.cy <= btn.cy
        )
        if pattern.search(card_text):
            return btn
    return None


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _verified_local_digest(path: str, size: int) -> Optional[str]:
    """Only trust a stable, readable MP4 with the exact expected byte count."""
    try:
        before = _snapshot(os.stat(path, follow_symlinks=False))
        if size <= 0 or before[2] != size or not os.path.isfile(path):
            return None
        probe = ffprobe_verify(path)
        duration = probe["duration_sec"]
        if (
            probe["size_bytes"] != size or not math.isfinite(duration)
            or duration <= 0 or probe["width"] <= 0 or probe["height"] <= 0
        ):
            return None
        digest = _file_sha256(path)
        if _snapshot(os.stat(path, follow_symlinks=False)) == before:
            return digest
    except (OSError, ValueError, KeyError, CollectorError, subprocess.SubprocessError):
        pass
    return None


def _valid_phone_export(path: str) -> bool:
    return bool(re.fullmatch(r"/sdcard/Pictures/WeiXin/[^/\x00\r\n]+\.[mM][pP]4", path))


def verify_copied_phone_files(
    phone_files: Dict[str, int],
    verify_dirs: Sequence[str],
    remote_sha256: Callable[[str, int], Optional[str]],
) -> Dict[str, Dict[str, Any]]:
    """Metadata locates candidates; current bytes and a media probe verify them."""
    copied_index: Dict[str, Dict[str, Any]] = {}
    for root_dir in verify_dirs:
        if not root_dir or not os.path.isdir(root_dir):
            continue
        for dirpath, _, filenames in os.walk(root_dir):
            if "product_meta.json" not in filenames:
                continue
            try:
                with open(os.path.join(dirpath, "product_meta.json"), encoding="utf-8") as f:
                    meta = json.load(f)
            except (ValueError, OSError):
                continue
            if not isinstance(meta, dict) or not isinstance(meta.get("downloaded_clips"), list):
                continue
            for clip in meta["downloaded_clips"]:
                if not isinstance(clip, dict):
                    continue
                phone_p = str(clip.get("phone_path") or "")
                local_p = str(clip.get("local_path") or "")
                phone_fn = phone_p.rsplit("/", 1)[-1]
                if (
                    not _valid_phone_export(phone_p) or not local_p
                    or phone_fn not in phone_files or phone_fn in copied_index
                ):
                    continue
                size = phone_files[phone_fn]
                digest = _verified_local_digest(local_p, size)
                if digest and remote_sha256(phone_p, size) == digest:
                    copied_index[phone_fn] = {
                        "phone_path": phone_p,
                        "phone_size_bytes": size,
                        "local_path": os.path.abspath(local_p),
                        "local_size_bytes": size,
                        "local_sha256": digest,
                        "sku_id": meta.get("sku_id", ""),
                    }
    return copied_index


def select_segment_indices(total: int, spec: str, hard_cap: int) -> List[int]:
    """解析 --segments 参数（'all' 或 '1,2,3'，1-based），返回去重有序的 0-based 索引。"""
    if total <= 0:
        return []
    raw = (spec or "all").strip().lower()
    if raw == "all":
        idxs = list(range(min(total, hard_cap)))
        return idxs
    chosen: List[int] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        n = int(tok)
        if 1 <= n <= total:
            zero = n - 1
            if zero not in chosen:
                chosen.append(zero)
    return chosen[:hard_cap]


def parse_ls_mp4_sizes(ls_output: str) -> Dict[str, int]:
    """解析 `ls -la /sdcard/Pictures/WeiXin` 输出为 `{filename: size_bytes}`。"""
    result: Dict[str, int] = {}
    for line in (ls_output or "").splitlines():
        line = line.strip()
        if not line.lower().endswith(".mp4"):
            continue
        parts = line.split()
        # 常见 Android toybox ls -la 格式: -rw-rw---- 1 root everybody 274829701 2026-11-28 17:02 mmexport....mp4
        if len(parts) >= 8:
            fname = parts[-1]
            for idx in (4, 3):
                if idx < len(parts) and parts[idx].isdigit():
                    result[fname] = int(parts[idx])
                    break
    return result


def parse_ui_xml_for_url(xml_text: str) -> Optional[str]:
    """从 uiautomator XML 文本中提取最新一条抖音商品详情 URL（兼容多条粘贴拼接）。"""
    if not xml_text:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip()
        if any(dom in txt for dom in ("haohuo.jinritemai.com", "jinritemai.com", "douyin.com", "v.douyin.com")):
            # 若草稿中存在多条 URL 首尾拼接，按 https?:// 切分并取最后一条最新粘贴的链接
            parts = [p.strip() for p in re.split(r"(?=https?://)", txt) if p.strip()]
            for cand in reversed(parts):
                if any(dom in cand for dom in ("haohuo.jinritemai.com", "jinritemai.com", "douyin.com")):
                    try:
                        return extract_product_url(cand)
                    except ProductFetchError:
                        continue
    return None


def parse_ui_xml_for_any_url(xml_text: str) -> Optional[str]:
    """从 uiautomator XML 中提取最新一条视频直链 http/https URL（排除商品详情页域名，优先 .mp4 / 对象存储 CDN）。"""
    if not xml_text:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    found: List[str] = []
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip()
        low_txt = txt.lower()
        if "http://" not in low_txt and "https://" not in low_txt:
            continue
        for m in HTTP_URL_RE.finditer(txt):
            u = m.group(0).rstrip(".,;!?")
            parsed = urllib.parse.urlparse(u)
            host_low = (parsed.hostname or "").lower()
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                continue
            # 排除步骤 1 残留在剪贴板中的商品详情页链接，防止把 HTML 当成视频直链下载
            if any(dom in host_low for dom in PRODUCT_PAGE_DOMAINS):
                continue
            found.append(u)
    if not found:
        return None
    for u in reversed(found):
        low = u.lower()
        if ".mp4" in low or any(k in low for k in ("oss-", "myqcloud", "aliyuncs", "download", "vod", "jiuyifang")):
            return u
    return found[-1]


FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
TRUSTED_FAKE_IP_HOST_SUFFIXES = ("jyfcm.com",)


def _is_trusted_fake_ip_host(host: str) -> bool:
    """严格域后缀匹配（仅 `h == suffix` 或 `h.endswith("." + suffix)`），禁止宽松子串匹配。"""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    return any(h == s or h.endswith("." + s) for s in TRUSTED_FAKE_IP_HOST_SUFFIXES)


def _validate_public_http_url(url: str, *, allow_fake_ip: bool = False) -> str:
    """校验直链必须为公网 http/https URL，拒绝回环/内网/链路本地/元数据 IP（防 SSRF）。

    OpenClash Fake-IP 网段 198.18.0.0/15 仅对可信域名（jyfcm.com 及其子域）或显式
    `allow_fake_ip=True` 放行；其余所有非公网网段无论是否开启 allow_fake_ip 一律拒绝。
    """
    clean_url = (url or "").strip()
    parsed = urllib.parse.urlparse(clean_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise CollectorError(f"直链 URL 非法（仅允许 http/https）: {url!r}")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CollectorError(f"直链域名解析失败 ({host}): {exc}") from exc
    if not addr_infos:
        raise CollectorError(f"直链域名未解析到有效地址: {host}")
    trusted_fake = _is_trusted_fake_ip_host(host)
    for info in addr_infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise CollectorError(f"直链解析到非法 IP ({ip_str}): {host}") from exc
        if ip_obj.version == 4 and ip_obj in FAKE_IP_NETWORK:
            if trusted_fake or allow_fake_ip:
                continue
            raise CollectorError(
                f"拒绝访问 Fake-IP 非可信域名地址（防 SSRF）: {host} -> {ip_str}"
            )
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise CollectorError(f"拒绝访问非公网地址（防 SSRF）: {host} -> {ip_str}")
    return clean_url


class _SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """限制最多 5 跳重定向，并对每一跳目标重新校验 scheme 与公网 IP（防重定向 SSRF / ftp 协议跳转）。"""

    max_redirections = 5

    def __init__(self, *, allow_fake_ip: bool = False) -> None:
        super().__init__()
        self.allow_fake_ip = bool(allow_fake_ip)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_target = _validate_public_http_url(newurl, allow_fake_ip=self.allow_fake_ip)
        return super().redirect_request(req, fp, code, msg, headers, safe_target)


def download_video_direct_http(
    url: str,
    local_path: str,
    timeout: int = 300,
    *,
    max_bytes: int = MAX_DIRECT_DOWNLOAD_BYTES,
    allow_fake_ip: bool = False,
) -> Dict[str, Any]:
    """通过官方复制直链在 PC 端原子流式下载视频并执行 ffprobe 校验（含 SSRF/重定向/上限/总耗时门禁）。"""
    clean_url = _validate_public_http_url(url, allow_fake_ip=allow_fake_ip)
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    tmp_path = f"{local_path}.part"
    wall_timeout = max(30, int(timeout))
    deadline = time.monotonic() + wall_timeout
    try:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        req = urllib.request.Request(
            clean_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                )
            },
        )
        opener = urllib.request.build_opener(_SafeHttpRedirectHandler(allow_fake_ip=allow_fake_ip))
        total_written = 0
        expected_len: Optional[int] = None
        with opener.open(req, timeout=min(60, wall_timeout)) as resp, open(tmp_path, "wb") as out_f:
            cl_hdr = resp.headers.get("Content-Length") if resp.headers else None
            if cl_hdr and str(cl_hdr).strip().isdigit():
                expected_len = int(str(cl_hdr).strip())
                if expected_len > max_bytes:
                    raise CollectorError(
                        f"直链声明体积 ({expected_len / (1024 * 1024):.1f} MB) 超过安全上限 "
                        f"({max_bytes / (1024 * 1024):.0f} MB)"
                    )
            while True:
                if time.monotonic() > deadline:
                    raise CollectorError(f"直链下载超过总耗时上限 ({wall_timeout}s): {clean_url[:80]}")
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > max_bytes:
                    raise CollectorError(
                        f"直链下载写入字节 ({total_written}) 超过安全上限 ({max_bytes} bytes)"
                    )
                out_f.write(chunk)
        if expected_len is not None and total_written != expected_len:
            raise CollectorError(
                f"直链下载不完整 ({total_written} != Content-Length {expected_len} bytes)"
            )
        if total_written < 100_000:
            raise CollectorError(f"直链下载文件异常过小 ({total_written} bytes): {clean_url[:80]}")
        probe = ffprobe_verify(tmp_path)
        os.replace(tmp_path, local_path)
        return {
            **probe,
            "local_sha256": _file_sha256(local_path),
            "download_url": clean_url,
            "download_method": "direct_link",
        }
    except CollectorError:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise CollectorError(f"直链下载失败: {exc}") from exc


def is_pill_highlighted_yellow(image_path: str, box: OcrBox) -> bool:
    """通过像素色差判断「有素材」等筛选标签是否已处于黄色高亮选中态，避免重复点击取消筛选。"""
    try:
        from PIL import Image

        with Image.open(image_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            # 采样文字框外沿左侧/上侧背景像素（避开黑色文字本身）
            samples = [
                (max(0, box.x1 - 12), box.cy),
                (min(w - 1, box.x2 + 12), box.cy),
                (box.cx, max(0, box.y1 - 8)),
                (box.cx, min(h - 1, box.y2 + 8)),
            ]
            yellow_hits = 0
            for sx, sy in samples:
                r, g, b = rgb.getpixel((sx, sy))
                if r > 220 and g > 200 and (r - b) > 35:
                    yellow_hits += 1
            return yellow_hits >= 2
    except Exception:
        return False


def detect_screen_state(boxes: Sequence[OcrBox]) -> str:
    """粗粒度识别当前所处页面，方便断点恢复与日志诊断。"""
    texts = [b.text for b in boxes]
    joined = "\n".join(texts)
    if "保存图片或视频到你的相册" in joined and find_text(boxes, "允许", y_range=(1900, 2250)):
        return "PERMISSION_DIALOG"
    if "添加橱窗" in joined and "请选择" in joined:
        return "SHOWCASE_DIALOG"
    if "文件下载" in joined or ("开始下载" in joined and "文件名" in joined):
        return "DOWNLOAD_PAGE"
    if "导出视频" in joined and ("直播剪辑" in joined or "搜索商品" in joined):
        return "CLIP_EDITOR"
    if "直播记录" in joined and find_text(boxes, "主号", y_range=(350, 600)):
        return "LIVE_LIST"
    if "工作台" in joined and ("有素材" in joined or "批量添加橱窗" in joined):
        return "WORKBENCH"
    if ("久一坊" in joined or ("工作台" in joined and "申请进度" in joined)) and find_text(boxes, "首页", y_range=(2100, 2340)):
        return "MINI_HOME"
    return "UNKNOWN"


# ---------------------------------------------------------------- ADB & OCR 运行时封装

def resolve_adb_path(explicit: Optional[str] = None, wireless_config_path: Optional[str] = None) -> str:
    if explicit and os.path.isfile(explicit):
        return explicit
    env_adb = os.environ.get("ADB_PATH", "").strip()
    if env_adb and os.path.isfile(env_adb):
        return env_adb
    for cand in _default_adb_candidates(wireless_config_path=wireless_config_path):
        if os.path.isfile(cand):
            return cand
    found = shutil.which("adb")
    if found:
        return found
    raise CollectorError("未找到 adb.exe，请通过 --adb 参数或 ADB_PATH 环境变量指定路径")


def ffprobe_verify(video_path: str) -> Dict[str, Any]:
    """校验下载视频完整性与可解码性。"""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate",
        "-of",
        "json",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise CollectorError(f"ffprobe 校验失败 ({video_path}): {res.stderr.strip()}")
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        raise CollectorError(f"视频缺少有效 video 流: {video_path}")
    fmt = info.get("format") or {}
    return {
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "fps": str(v_stream.get("r_frame_rate") or ""),
        "codec": str(v_stream.get("codec_name") or ""),
        "duration_sec": round(float(fmt.get("duration") or 0.0), 2),
        "size_bytes": int(fmt.get("size") or os.path.getsize(video_path)),
    }


class ScreenOCR:
    def __init__(self) -> None:
        self._engine = None

    def _get_engine(self):
        if self._engine is None:
            from rapidocr_onnxruntime import RapidOCR

            self._engine = RapidOCR()
        return self._engine

    def scan(self, image_path: str) -> List[OcrBox]:
        res, _ = self._get_engine()(image_path)
        return parse_rapidocr_result(res)


class AdbClient:
    def __init__(
        self,
        adb_path: str,
        serial: Optional[str] = None,
        safety: Optional[SafetyConfig] = None,
        auto_wifi: bool = True,
        *,
        wireless_only: bool = False,
        wireless_config_path: Optional[str] = DEFAULT_WIRELESS_CONFIG,
        max_reconnect_retries: int = 3,
    ) -> None:
        self.adb = adb_path
        self.serial = serial
        self.safety = safety or SafetyConfig()
        self.safety.validate()
        self.auto_wifi = auto_wifi
        self.wireless_only = wireless_only
        self.wireless_config_path = wireless_config_path
        self.max_reconnect_retries = max(1, int(max_reconnect_retries))
        self.transport_type = "unknown"
        self.screen_w = 1080
        self.screen_h = 2340

    def _raw(self, args: List[str], timeout: int = 30) -> str:
        cmd = [self.adb] + args
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise CollectorError(f"adb {' '.join(args)} 超时 (>{timeout}s)") from e
        out = res.stdout.decode("utf-8", errors="replace").strip()
        err = res.stderr.decode("utf-8", errors="replace").strip()
        if res.returncode != 0:
            raise CollectorError(f"adb {' '.join(args)} 失败 (rc={res.returncode}): {err or out}")
        return out

    def list_devices(self) -> List[AdbDevice]:
        """获取当前 ADB server 下全部设备及其连接状态与传输类型。"""
        out = self._raw(["devices", "-l"], timeout=15)
        return parse_adb_devices(out)

    def discover_mdns_wireless_targets(self) -> List[Dict[str, str]]:
        """通过 Android 11+ mDNS 自动发现局域网内开启无线调试的 `_adb-tls-connect._tcp` 设备。"""
        try:
            out = self._raw(["mdns", "services"], timeout=10)
        except Exception:
            return []
        svcs = parse_mdns_services(out)
        return [s for s in svcs if "_adb-tls-connect" in s.get("service_type", "")]

    def pair(self, pair_addr: str, pair_code: str) -> str:
        """执行 Android 11+ 无线调试首次配对（`adb pair IP:PAIR_PORT CODE`）。"""
        addr = (pair_addr or "").strip()
        code = (pair_code or "").strip()
        if ":" not in addr:
            raise WirelessConnectionError(f"配对地址格式错误（需为 IP:配对端口）: {addr}")
        if not code or not code.isdigit():
            raise WirelessConnectionError("配对码必须为手机「使用配对码配对设备」页面显示的 6 位数字")
        out = self._raw(["pair", addr, code], timeout=20)
        if "successfully paired" not in out.lower():
            raise WirelessConnectionError(f"无线配对未成功: {out}")
        return out

    def _try_connect_wireless_endpoint(self, endpoint: str) -> bool:
        """尝试连接（或在 offline 时先断开再重连）指定无线端点，并用 `echo ok` 验证可用性。"""
        ep = (endpoint or "").strip()
        if not ep:
            return False
        try:
            devs = self.list_devices()
            existing = next((d for d in devs if d.serial == ep), None)
            if existing and existing.state == "offline":
                try:
                    self._raw(["disconnect", ep], timeout=8)
                except Exception:
                    pass
            elif existing and existing.state == "unauthorized":
                raise WirelessConnectionError(
                    f"无线设备 {ep} 处于 unauthorized 未授权状态：请在手机弹窗勾选「一律允许使用这台计算机进行调试」后重试"
                )
            if not existing or existing.state != "device":
                out = self._raw(["connect", ep], timeout=12)
                low = out.lower()
                if "failed to authenticate" in low or "unauthorized" in low:
                    raise WirelessConnectionError(
                        f"无线设备 {ep} 认证/授权失败 ({out})：请先执行 --mode pair 完成配对或在手机端确认调试授权弹窗"
                    )
                if "unable to connect" in low or "cannot connect" in low or "failed" in low:
                    return False
            # 轻量响应探针，防止幽灵在线连接
            try:
                ping = self._raw(["-s", ep, "shell", "echo ok"], timeout=8)
            except CollectorError as ping_err:
                if "unauthorized" in str(ping_err).lower():
                    raise WirelessConnectionError(
                        f"无线设备 {ep} 处于 unauthorized 未授权状态：请在手机弹窗勾选「一律允许使用这台计算机进行调试」后重试"
                    ) from ping_err
                raise
            return "ok" in ping
        except WirelessConnectionError:
            raise
        except Exception:
            return False

    def _is_current_wireless(self) -> bool:
        return classify_adb_transport(self.serial or "") in ("wireless_tls", "wireless_tcpip")

    def _reconnect_wireless(self) -> bool:
        """无线 ADB 瞬时掉线自动恢复：先重连原端点，失败则尝试 mDNS 发现新端口。"""
        if not self.serial or not self._is_current_wireless():
            return False
        target = self.serial
        for attempt in range(1, self.max_reconnect_retries + 1):
            print(f"  [ADB-WIFI] 检测到无线连接瞬时中断，正在尝试第 {attempt}/{self.max_reconnect_retries} 次自动重连 ({target})...")
            try:
                self._raw(["disconnect", target], timeout=8)
            except Exception:
                pass
            time.sleep(min(1.5 * attempt, 4.0))
            if self._try_connect_wireless_endpoint(target):
                print(f"  [ADB-WIFI] 无线重连成功: {target}")
                return True
            # 若手机重启 Wi-Fi 导致 TLS 端口变化，尝试 mDNS 自动重发现
            host = target.rsplit(":", 1)[0] if ":" in target else ""
            for svc in self.discover_mdns_wireless_targets():
                ep = svc["endpoint"]
                if (not host or svc["host"] == host) and self._try_connect_wireless_endpoint(ep):
                    self.serial = ep
                    self.transport_type = classify_adb_transport(ep)
                    self._persist_wireless_state()
                    print(f"  [ADB-WIFI] 通过 mDNS 捕获到新无线调试端口并恢复连接: {ep}")
                    return True
        return False

    def _run_device_cmd(self, sub_args: List[str], timeout: int = 30) -> str:
        """带无线断连自动重连保护的设备级 ADB 命令执行器。"""
        assert self.serial, "请先调用 connect()"
        try:
            return self._raw(["-s", self.serial] + sub_args, timeout=timeout)
        except CollectorError as e:
            if self._is_current_wireless() and is_transient_adb_error(str(e)):
                if self._reconnect_wireless():
                    return self._raw(["-s", self.serial] + sub_args, timeout=timeout)
            raise

    def _persist_wireless_state(self) -> None:
        if not self.serial or not self._is_current_wireless():
            return
        host, port = ("", "")
        if ":" in self.serial:
            host, port = self.serial.rsplit(":", 1)
        save_wireless_config(
            self.wireless_config_path,
            {
                "target": self.serial,
                "host": host,
                "port": int(port) if port.isdigit() else None,
                "transport_type": self.transport_type,
                "adb_path": self.adb,
            },
        )

    def connect(self) -> str:
        """
        无线优先连接状态机（Android 11+ 原生无线调试优先，全程免 USB）：
          1. 显式 --serial / ADB_WIRELESS_TARGET / ADB_SERIAL
          2. 当前在线无线设备（优先原生 TLS 动态端口，其次 tcpip:5555）
          3. `adb mdns services` 自动发现 `_adb-tls-connect._tcp`
          4. 本地缓存 `adb_wireless.json` 的最近无线端点（含同主机 :5555 兜底）
          5. 若未开启 --wireless-only 且存在 USB 设备，可选自动切 tcpip:5555（兼容旧流程）
        """
        explicit = (
            self.serial
            or os.environ.get("ADB_WIRELESS_TARGET", "").strip()
            or os.environ.get("ADB_SERIAL", "").strip()
            or None
        )
        devices = self.list_devices()

        if explicit:
            t_type = classify_adb_transport(explicit)
            if self.wireless_only and t_type == "usb":
                raise WirelessConnectionError(
                    f"已开启 --wireless-only 无线专用模式，拒绝连接 USB 设备 '{explicit}'；"
                    "请传入手机「无线调试」页面显示的 IP:端口（如 192.168.1.100:37493）"
                )
            if t_type in ("wireless_tls", "wireless_tcpip"):
                if not self._try_connect_wireless_endpoint(explicit):
                    raise WirelessConnectionError(
                        f"无法连接指定无线设备 {explicit}。请确认：\n"
                        "  1) 手机「设置 → 开发者选项 → 无线调试」开关已打开；\n"
                        "  2) 手机与电脑在同一局域网且路由器未开启 AP 隔离；\n"
                        "  3) 手机无线调试端口未发生变化（若已变化请更新 --serial IP:新端口）；\n"
                        "  4) 本电脑已在手机「已配对的设备」列表中（未配对请先执行 --mode pair）。"
                    )
                self.serial = explicit
            else:
                online_usb = [d.serial for d in devices if d.state == "device"]
                if explicit not in online_usb:
                    raise CollectorError(f"指定设备 {explicit} 未在线，当前在线设备: {online_usb}")
                self.serial = explicit
        else:
            chosen: Optional[str] = None

            # 1) 优先复用已在线且响应正常的无线设备（原生 TLS > tcpip:5555）
            wireless_online = [
                d for d in devices if d.state == "device" and d.transport_type in ("wireless_tls", "wireless_tcpip")
            ]
            wireless_online.sort(key=lambda d: (0 if d.transport_type == "wireless_tls" else 1, d.serial))
            for dev in wireless_online:
                if self._try_connect_wireless_endpoint(dev.serial):
                    chosen = dev.serial
                    break

            # 2) mDNS 自动发现 Android 11+ 无线调试端点
            if not chosen:
                for svc in self.discover_mdns_wireless_targets():
                    if self._try_connect_wireless_endpoint(svc["endpoint"]):
                        chosen = svc["endpoint"]
                        break

            # 2.5) 尝试自动重连列表中处于 offline 状态的无线端点（优先原生 TLS）
            if not chosen:
                wireless_offline = [
                    d for d in devices if d.state == "offline" and d.transport_type in ("wireless_tls", "wireless_tcpip")
                ]
                wireless_offline.sort(key=lambda d: (0 if d.transport_type == "wireless_tls" else 1, d.serial))
                for dev in wireless_offline:
                    if self._try_connect_wireless_endpoint(dev.serial):
                        chosen = dev.serial
                        break

            # 3) 尝试本地缓存的最近一次无线端点
            saved_cfg = load_wireless_config(self.wireless_config_path)
            saved_target = str(saved_cfg.get("target") or "").strip()
            saved_host = str(saved_cfg.get("host") or "").strip()
            if not chosen and saved_target:
                if self._try_connect_wireless_endpoint(saved_target):
                    chosen = saved_target
                elif saved_host and f"{saved_host}:5555" != saved_target:
                    if self._try_connect_wireless_endpoint(f"{saved_host}:5555"):
                        chosen = f"{saved_host}:5555"

            # 4) 仅在非 wireless_only 模式下允许 USB 回退/引导
            if not chosen:
                usb_devs = [d.serial for d in devices if d.state == "device" and d.transport_type == "usb"]
                if usb_devs and not self.wireless_only:
                    usb = usb_devs[0]
                    if self.auto_wifi:
                        ip = self._detect_wifi_ip(usb)
                        if ip:
                            self._raw(["-s", usb, "tcpip", "5555"])
                            time.sleep(2.5)
                            target = f"{ip}:5555"
                            if self._try_connect_wireless_endpoint(target):
                                chosen = target
                                print(f"  [ADB-WIFI] 已从 USB 自动引导至无线 {target}（后续建议改用 Android 11+ 原生无线调试以彻底免插线）")
                            else:
                                chosen = usb
                        else:
                            chosen = usb
                    else:
                        chosen = usb

            if not chosen:
                diag_states = [f"{d.serial}({d.state}/{d.transport_type})" for d in devices]
                raise WirelessConnectionError(
                    "未检测到可用的无线 ADB 设备。\n"
                    f"  当前设备状态: {diag_states or '无'}\n"
                    f"  已尝试缓存端点: {saved_target or '无'}\n"
                    "  排查步骤:\n"
                    "    1) 打开手机「设置 → 更多设置 → 开发者选项 → 无线调试」；\n"
                    "    2) 核对页面中的「IP 地址和端口」，执行：\n"
                    "       python scripts/jiuyifang_collector.py --mode doctor --wireless-only --serial <IP:端口>\n"
                    "    3) 若首次连接电脑，请先点击「使用配对码配对设备」并执行：\n"
                    "       python scripts/jiuyifang_collector.py --mode pair --pair-addr <IP:配对端口> --pair-code <6位配对码>"
                )
            self.serial = chosen

        self.transport_type = classify_adb_transport(self.serial)
        if self._is_current_wireless():
            self._persist_wireless_state()

        # 读取真实分辨率
        wm_out = self.shell("wm size")
        m = re.search(r"(\d+)x(\d+)", wm_out)
        if m:
            self.screen_w, self.screen_h = int(m.group(1)), int(m.group(2))
        return self.serial

    def _detect_wifi_ip(self, usb_serial: str) -> Optional[str]:
        try:
            out = self._raw(["-s", usb_serial, "shell", "ip -f inet addr show wlan0"])
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", out)
            return m.group(1) if m else None
        except Exception:
            return None

    def shell(self, cmd: str, timeout: int = 30) -> str:
        return self._run_device_cmd(["shell", cmd], timeout=timeout)

    def get_power_and_lock_state(self) -> Dict[str, Any]:
        power_out = self.shell("dumpsys power | grep -E 'mWakefulness=|mStayOn=' | head -n 5 || true", timeout=15)
        win_out = self.shell(
            "dumpsys window | grep -E 'mCurrentFocus|isStatusBarKeyguard|mShowingLockscreen|mDreamingLockscreen' | head -n 6 || true",
            timeout=15,
        )
        return parse_power_and_lock_state(power_out, win_out)

    def ensure_screen_awake(self, auto_wakeup: bool = True) -> Dict[str, Any]:
        """无线脱离电脑后防熄屏/锁屏前置校验；熄屏时尝试唤醒，仍未亮屏或处于锁屏时快速报错阻断误点击。"""
        state = self.get_power_and_lock_state()
        if not state["awake"] and auto_wakeup:
            print("  [ADB-WIFI] 检测到手机处于休眠/熄屏状态，发送 KEYCODE_WAKEUP (224) 唤醒屏幕...")
            self.shell("input keyevent 224", timeout=10)
            time.sleep(1.2)
            state = self.get_power_and_lock_state()
        if state["locked"]:
            raise ScreenLockedError(
                "手机当前处于锁屏状态，无法执行视觉点击采集。"
                "请先解锁手机，并建议在「开发者选项」开启「充电时保持唤醒」或关闭自动锁屏。"
            )
        if not state["awake"]:
            raise ScreenLockedError(
                f"手机屏幕当前未唤醒（wakefulness={state['wakefulness']}），无法执行视觉点击采集。"
                "请先亮屏解锁，并确认小米手机已开启「USB 调试（安全设置）」与「充电时保持唤醒」。"
            )
        return state

    def wireless_doctor(self, debug_dir: str) -> Dict[str, Any]:
        """零点击无线调试全链路健康体检（连接类型/系统配置/MIUI安全触控/供电锁屏/时钟/无线截屏拉取带宽）。"""
        checks: List[Dict[str, str]] = []
        adb_ver = self._raw(["version"], timeout=10).splitlines()[0]
        is_wl = self._is_current_wireless()
        checks.append(
            {
                "name": "wireless_transport",
                "status": "PASS" if is_wl else "WARN",
                "detail": f"当前设备 {self.serial} 传输模式={self.transport_type}",
            }
        )

        android_rel = self.shell("getprop ro.build.version.release", timeout=10).strip()
        model = self.shell("getprop ro.product.model", timeout=10).strip()
        adb_wifi = self.shell("settings get global adb_wifi_enabled", timeout=10).strip()
        stay_plugged = self.shell("settings get global stay_on_while_plugged_in", timeout=10).strip()
        wlan_out = self.shell("ip -f inet addr show wlan0 2>/dev/null || true", timeout=10)
        ip_m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", wlan_out)
        wlan_ip = ip_m.group(1) if ip_m else ""
        checks.append(
            {
                "name": "android_wireless_setting",
                "status": "PASS" if adb_wifi == "1" else "WARN",
                "detail": (
                    f"Android {android_rel} ({model}) | adb_wifi_enabled={adb_wifi} "
                    f"| stay_on_while_plugged_in={stay_plugged} | wlan0={wlan_ip or 'N/A'}"
                ),
            }
        )

        # 小米 MIUI / HyperOS 专属校验：检查「USB 调试（安全设置）」(INJECT_EVENTS) 开关
        miui_ver = self.shell("getprop ro.miui.ui.version.name", timeout=10).strip()
        miui_adb_input: Optional[bool] = None
        if miui_ver:
            adb_input_prop = self.shell("getprop persist.security.adbinput", timeout=10).strip()
            miui_adb_input = adb_input_prop == "1"
            checks.append(
                {
                    "name": "miui_adb_input_security",
                    "status": "PASS" if miui_adb_input else "FAIL",
                    "detail": (
                        f"MIUI/HyperOS ({miui_ver}) persist.security.adbinput={adb_input_prop or '0'}"
                        + (
                            "（已开启「USB 调试（安全设置）」，允许无线模拟触控）"
                            if miui_adb_input
                            else "（未开启「USB 调试（安全设置）」，无线触控将报 INJECT_EVENTS 失败！）"
                        )
                    ),
                }
            )

        bat = parse_battery_info(self.shell("dumpsys battery", timeout=10))
        bat_lvl = bat.get("level")
        checks.append(
            {
                "name": "battery_and_power",
                "status": "PASS" if (bat_lvl is None or bat_lvl >= 25 or bat.get("ac_powered")) else "WARN",
                "detail": f"电量={bat_lvl}% | AC充电={bat.get('ac_powered')} | USB供电={bat.get('usb_powered')}",
            }
        )

        power_lock = self.get_power_and_lock_state()
        checks.append(
            {
                "name": "screen_awake_unlocked",
                "status": "FAIL" if power_lock["locked"] else ("PASS" if power_lock["awake"] else "WARN"),
                "detail": f"wakefulness={power_lock['wakefulness']} | locked={power_lock['locked']} | stay_on={power_lock['stay_on']} | focus={power_lock['current_focus']}",
            }
        )

        drift = self.check_clock_drift(raise_on_exceed=False)
        checks.append(
            {
                "name": "clock_sync",
                "status": "PASS" if drift <= MAX_CLOCK_DRIFT_SEC else "FAIL",
                "detail": f"手机与电脑时钟偏差 {drift:.1f}s（阈值 ≤{MAX_CLOCK_DRIFT_SEC}s）",
            }
        )

        # 无线截屏 + adb pull 实测（不产生任何触控点击）
        os.makedirs(debug_dir, exist_ok=True)
        probe_png = os.path.join(debug_dir, "_wireless_doctor_probe.png")
        t0 = time.time()
        png_size = 0
        probe_err = ""
        try:
            self.screenshot(probe_png)
            png_size = os.path.getsize(probe_png) if os.path.isfile(probe_png) else 0
        except Exception as e:
            probe_err = str(e)
        latency_ms = round((time.time() - t0) * 1000, 1)
        checks.append(
            {
                "name": "wireless_screencap_pull",
                "status": "PASS" if (not probe_err and png_size > 10_000) else "FAIL",
                "detail": (
                    f"无线截屏+拉取成功 ({png_size / 1024:.1f} KB, 耗时 {latency_ms} ms)"
                    if (not probe_err and png_size > 10_000)
                    else f"无线截屏+拉取失败: {probe_err or f'文件过小 ({png_size} bytes)'}"
                ),
            }
        )

        wx_mp4s: Dict[str, int] = {}
        wx_err = ""
        try:
            wx_mp4s = self.list_weixin_mp4s()
        except Exception as e:
            wx_err = str(e)
        checks.append(
            {
                "name": "weixin_storage_readable",
                "status": "PASS" if not wx_err else "FAIL",
                "detail": (
                    f"/sdcard/Pictures/WeiXin 可访问（当前已有 {len(wx_mp4s)} 个 mp4）"
                    if not wx_err
                    else f"/sdcard/Pictures/WeiXin 访问失败: {wx_err}"
                ),
            }
        )

        mdns_svcs = self.discover_mdns_wireless_targets()
        checks.append(
            {
                "name": "mdns_autodiscovery",
                "status": "PASS" if mdns_svcs else "WARN",
                "detail": f"mDNS 发现 {len(mdns_svcs)} 个无线调试服务" + ("" if mdns_svcs else "（Windows/路由器未广播时将自动回退到本地缓存端点）"),
            }
        )

        overall_ok = all(c["status"] != "FAIL" for c in checks) and is_wl
        return {
            "overall_ok": overall_ok,
            "adb_version": adb_ver,
            "serial": self.serial,
            "transport_type": self.transport_type,
            "is_wireless": is_wl,
            "screen": f"{self.screen_w}x{self.screen_h}",
            "android_release": android_rel,
            "model": model,
            "miui_version": miui_ver or None,
            "miui_adb_input_enabled": miui_adb_input,
            "stay_on_while_plugged_in": stay_plugged,
            "wlan_ip": wlan_ip,
            "adb_wifi_enabled": adb_wifi == "1",
            "battery": bat,
            "power_lock": power_lock,
            "clock_drift_sec": round(drift, 2),
            "screencap_probe": {"path": probe_png, "size_bytes": png_size, "latency_ms": latency_ms},
            "weixin_mp4_count": len(wx_mp4s),
            "mdns_services": mdns_svcs,
            "wireless_config_path": self.wireless_config_path,
            "checks": checks,
        }

    def check_clock_drift(self, *, raise_on_exceed: bool = True) -> float:
        """检查手机与本机 UTC 时间戳偏差（秒），超过阈值默认抛 ClockDriftError。"""
        remote_ts_str = self.shell("date +%s").strip()
        if not remote_ts_str.isdigit():
            return 0.0
        drift = abs(float(remote_ts_str) - time.time())
        if raise_on_exceed and drift > MAX_CLOCK_DRIFT_SEC and not self.safety.ignore_clock_check:
            raise ClockDriftError(
                f"手机系统时间与本机偏差 {drift:.0f}s（超过 {MAX_CLOCK_DRIFT_SEC}s 安全阈值），"
                "请先在手机「日期和时间」开启自动校准，避免小程序报「服务器打瞌睡」！"
            )
        return drift

    def _pace(self, wait_min: Optional[float] = None, wait_max: Optional[float] = None) -> float:
        lo = self.safety.delay_min if wait_min is None else max(wait_min, 0.3)
        hi = self.safety.delay_max if wait_max is None else max(wait_max, lo)
        pause = random.uniform(lo, hi)
        time.sleep(pause)
        return pause

    def human_tap(
        self,
        x: int,
        y: int,
        *,
        wait_min: Optional[float] = None,
        wait_max: Optional[float] = None,
        label: str = "",
    ) -> None:
        j = self.safety.jitter_px
        tx = max(1, min(self.screen_w - 2, int(x) + random.randint(-j, j)))
        ty = max(1, min(self.screen_h - 2, int(y) + random.randint(-j, j)))
        ex = max(1, min(self.screen_w - 2, tx + random.randint(-2, 2)))
        ey = max(1, min(self.screen_h - 2, ty + random.randint(-2, 2)))
        press_ms = random.randint(self.safety.press_min_ms, self.safety.press_max_ms)
        time.sleep(random.uniform(0.18, 0.42))
        self.shell(f"input swipe {tx} {ty} {ex} {ey} {press_ms}")
        pause = self._pace(wait_min, wait_max)
        tag = f" [{label}]" if label else ""
        print(f"  [TAP]{tag} ({tx},{ty})->({ex},{ey}) {press_ms}ms | wait {pause:.2f}s")

    def human_swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        dur_ms: Optional[int] = None,
        wait_min: Optional[float] = None,
        wait_max: Optional[float] = None,
        label: str = "",
    ) -> None:
        sx1, sy1 = int(x1) + random.randint(-8, 8), int(y1) + random.randint(-8, 8)
        sx2, sy2 = int(x2) + random.randint(-8, 8), int(y2) + random.randint(-8, 8)
        d = dur_ms or random.randint(520, 820)
        time.sleep(random.uniform(0.2, 0.45))
        self.shell(f"input swipe {sx1} {sy1} {sx2} {sy2} {d}")
        pause = self._pace(wait_min, wait_max)
        tag = f" [{label}]" if label else ""
        print(f"  [SWIPE]{tag} ({sx1},{sy1})->({sx2},{sy2}) {d}ms | wait {pause:.2f}s")

    def keyevent(self, code: int, wait_min: float = 0.6, wait_max: float = 1.0) -> None:
        self.shell(f"input keyevent {int(code)}")
        self._pace(wait_min, wait_max)

    def screenshot(self, local_path: str) -> str:
        """优先内存流直写本地 PNG（手机零落盘），失败再回退 `/data/local/tmp` 落盘拉取。"""
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        if self.serial:
            data = adb_screencap_bytes(self.adb, self.serial)
            if data:
                with open(local_path, "wb") as f:
                    f.write(data)
                return local_path
        remote = "/data/local/tmp/_jyf_cap.png"
        self.shell(f"screencap -p {remote}", timeout=20)
        self._run_device_cmd(["pull", remote, local_path], timeout=30)
        self.shell(f"rm -f {remote}", timeout=15)
        return local_path

    def dump_ui_xml(self, local_path: str) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        remote = "/sdcard/_jyf_ui.xml"
        self.shell(f"uiautomator dump {remote}", timeout=20)
        self._run_device_cmd(["pull", remote, local_path], timeout=20)
        self.shell(f"rm -f {remote}", timeout=15)
        with open(local_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()

    def list_weixin_mp4s(self) -> Dict[str, int]:
        out = self.shell("ls -la /sdcard/Pictures/WeiXin 2>/dev/null || true", timeout=20)
        return parse_ls_mp4_sizes(out)

    def pull_file(
        self,
        remote_path: str,
        local_path: str,
        timeout: int = 180,
        *,
        expected_size: Optional[int] = None,
    ) -> str:
        """原子拉取手机文件：先落本机系统临时盘（本地 SSD），核验非空与大小后再搬移到目标路径。

        目标路径可能位于 SMB/NAS（如 Y:），`adb pull` 直写会因网络文件系统抖动产生半截文件；
        因此统一先落到 `tempfile.gettempdir()`，跨卷时用 `shutil.copyfile` + 校验 + `os.replace`。
        """
        target = os.path.abspath(local_path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        fd, staging = tempfile.mkstemp(prefix="_jyf_pull_", suffix=".part")
        os.close(fd)
        try:
            if os.path.exists(staging):
                os.remove(staging)
            self._run_device_cmd(["pull", remote_path, staging], timeout=timeout)
            if not os.path.isfile(staging):
                raise CollectorError(f"adb pull 未产出本地文件: {staging}")
            actual_size = os.path.getsize(staging)
            if actual_size <= 0:
                raise CollectorError(f"adb pull 拉取文件为空 (0 bytes): {remote_path}")
            if expected_size is not None and expected_size > 0 and actual_size != expected_size:
                raise CollectorError(
                    f"adb pull 文件不完整 ({actual_size} != 预期 {expected_size} bytes): {remote_path}"
                )
            self._stage_to_target(staging, target)
            if not os.path.isfile(target) or os.path.getsize(target) <= 0:
                raise CollectorError(f"落地目标文件校验失败: {target}")
            return local_path
        except Exception:
            try:
                if os.path.exists(staging):
                    os.remove(staging)
            except OSError:
                pass
            raise

    @staticmethod
    def _stage_to_target(staging: str, target: str) -> None:
        """把临时盘暂存文件搬到最终目标；同卷走 `os.replace`，跨卷（C:/D: → Y:）先复制再原子替换。"""
        if os.path.normcase(os.path.splitdrive(staging)[0]) == os.path.normcase(os.path.splitdrive(target)[0]):
            os.replace(staging, target)
            return
        copy_tmp = f"{target}.part"
        try:
            shutil.copyfile(staging, copy_tmp)
            if os.path.getsize(copy_tmp) != os.path.getsize(staging):
                raise CollectorError(f"跨卷复制大小不一致: {copy_tmp}")
            os.replace(copy_tmp, target)
        except Exception:
            try:
                if os.path.exists(copy_tmp):
                    os.remove(copy_tmp)
            except OSError:
                pass
            raise

    def _verified_export_command(
        self, path: str, size: int, digest: Optional[str] = None,
    ) -> Optional[str]:
        """Re-read the exact remote object; refuse if its stat changes during hashing."""
        if not self.serial or not _valid_phone_export(path) or size <= 0:
            return None
        if digest is not None and not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        cmd = (
            f"p={shlex.quote(path)}; "
            '[ -f "$p" ] && [ ! -L "$p" ] || exit 1; '
            'before=$(stat -c "%d:%i:%s:%y:%z" "$p") || exit 1; '
            f'[ "$(stat -c %s "$p")" = "{size}" ] || exit 1; '
            'line=$(sha256sum < "$p") || exit 1; sha=${line%% *}; '
            '[ "$(stat -c "%d:%i:%s:%y:%z" "$p")" = "$before" ] '
            '&& [ ! -L "$p" ] || exit 1; '
        )
        if digest is None:
            cmd += 'printf "%s\n" "$sha"'
        else:
            cmd += (
                f'[ "$sha" = "{digest}" ] && rm -- "$p" && '
                '[ ! -e "$p" ] && [ ! -L "$p" ] && printf "REMOVED\\n"'
            )
        try:
            timeout = max(180, self.safety.download_timeout_sec)
            if digest is None:
                return self.shell(cmd, timeout=timeout).strip()
            # Never retry a destructive command after an ambiguous transport failure.
            return self._raw(["-s", self.serial, "shell", cmd], timeout=timeout).strip()
        except (CollectorError, OSError, subprocess.SubprocessError):
            return None

    def phone_export_sha256(self, path: str, size: int) -> Optional[str]:
        result = self._verified_export_command(path, size)
        return result if result and re.fullmatch(r"[0-9a-f]{64}", result) else None

    def remove_verified_phone_export(self, path: str, size: int, digest: str) -> bool:
        return self._verified_export_command(path, size, digest) == "REMOVED"

# ---------------------------------------------------------------- 核心采集编排器

class JiuyifangCollector:
    def __init__(
        self,
        adb: AdbClient,
        ocr: ScreenOCR,
        debug_dir: str,
        *,
        clean_phone: bool = False,
        fetch_product_info: bool = True,
        download_mode: str = "auto",
        allow_fake_ip: bool = False,
    ) -> None:
        self.adb = adb
        self.ocr = ocr
        self.debug_dir = debug_dir
        self.clean_phone = clean_phone
        self.fetch_product_info = fetch_product_info
        self.download_mode = (download_mode or "auto").strip().lower()
        self.allow_fake_ip = bool(allow_fake_ip)
        os.makedirs(self.debug_dir, exist_ok=True)
        self._shot_seq = 0

    def _capture_and_scan(self, tag: str, check_risk: bool = True) -> Tuple[str, List[OcrBox]]:
        self._shot_seq += 1
        shot_path = os.path.join(self.debug_dir, f"{self._shot_seq:03d}_{tag}.png")
        self.adb.screenshot(shot_path)
        boxes = self.ocr.scan(shot_path)
        if check_risk:
            risk = detect_risk_prompt(boxes)
            if risk:
                raise RiskBlockedError(f"触发安全熔断（{tag}）: 检测到「{risk}」，现场截图: {shot_path}")
        return shot_path, boxes

    def inspect_screen(self) -> Dict[str, Any]:
        shot, boxes = self._capture_and_scan("inspect", check_risk=False)
        state = detect_screen_state(boxes)
        risk = detect_risk_prompt(boxes)
        segments = [dataclasses.asdict(s) for s in parse_time_segments(boxes)]
        return {
            "screenshot": shot,
            "state": state,
            "risk": risk,
            "export_filename": parse_export_filename(boxes),
            "segments": segments,
            "box_count": len(boxes),
        }

    def extract_clipboard_url_via_native_input(self, *, allow_any_http: bool = False) -> str:
        """
        MIUI/Android 12+ 免装 App 精准读取剪贴板中的链接（抖音商品链接或久一坊官方视频直链）：
        打开本地全新空草稿（绝不发送）→ 点击输入框 → 粘贴或点剪贴板历史 → UIA 读出全文 → 精准退回微信。
        """
        label = "官方视频直链" if allow_any_http else "抖音商品链接"
        print(f"  [CLIP] 通过原生输入框 + 剪贴板历史提取完整{label}...")
        # 使用唯一临时草稿号避免历史草稿拼接旧链接
        dummy_num = f"999{int(time.time()) % 100000}"
        self.adb.shell(f"am start -a android.intent.action.SENDTO -d smsto:{dummy_num}")
        time.sleep(1.6)
        w, h = self.adb.screen_w, self.adb.screen_h
        # 1) 点击底部短信输入框聚焦弹起键盘
        self.adb.human_tap(int(w * 0.50), int(h * 0.93), wait_min=0.9, wait_max=1.2, label="聚焦输入框")
        # 2) 先尝试标准 KEYCODE_PASTE (279)
        self.adb.keyevent(279, wait_min=0.7, wait_max=0.9)
        xml_path = os.path.join(self.debug_dir, f"{self._shot_seq:03d}_clip.xml")
        xml_text = self.adb.dump_ui_xml(xml_path)
        parser_fn = parse_ui_xml_for_any_url if allow_any_http else parse_ui_xml_for_url
        url = parser_fn(xml_text)

        if not url:
            # 3) MIUI 剪贴板隐私保护下，点击键盘剪贴板历史图标（✂）再点第一条记录
            self.adb.human_tap(int(w * 0.65), int(h * 0.652), wait_min=0.8, wait_max=1.1, label="打开剪贴板历史")
            self.adb.human_tap(int(w * 0.42), int(h * 0.728), wait_min=0.8, wait_max=1.1, label="选择最新剪贴板链接")
            xml_text = self.adb.dump_ui_xml(xml_path)
            url = parser_fn(xml_text)

        # 逐次按返回键，检测到前台回到 com.tencent.mm 立即停止（绝不误退工作台）
        for _ in range(3):
            focus = self.adb.shell("dumpsys window | grep mCurrentFocus || true")
            if "com.tencent.mm" in focus:
                break
            self.adb.keyevent(4, wait_min=0.55, wait_max=0.8)
        time.sleep(0.8)

        if not url:
            raise CollectorError(f"未能从手机剪贴板历史中提取到{label}，请确认已点击「复制链接」")
        print(f"  [CLIP] 成功提取{label}: {url[:110]}")
        return url

    def _dismiss_transient_dialogs(self, boxes: List[OcrBox], tag: str = "dialog") -> List[OcrBox]:
        """自动关闭阻挡工作台的普通提示窗（如「当前商品需单独开通权限 → 知道了」）及残留的底部橱窗弹窗。"""
        for i in range(3):
            ok_btn = find_text(boxes, "知道了", y_range=(1200, 1900)) or find_text(boxes, "我知道了", y_range=(1200, 1900))
            if ok_btn:
                self.adb.human_tap(ok_btn.cx, ok_btn.cy, wait_min=1.2, wait_max=1.8, label=f"关闭提示窗({ok_btn.text})")
                _, boxes = self._capture_and_scan(f"{tag}_dismiss_ok_{i + 1}")
                continue
            if detect_screen_state(boxes) == "SHOWCASE_DIALOG" or find_text(boxes, "选择要添加", y_range=(1100, 1450)):
                # 关闭底部「选择要添加橱窗的达人账号」弹层（右上角 × 按钮位置约 93%, 52%）
                self.adb.human_tap(
                    int(self.adb.screen_w * 0.93),
                    int(self.adb.screen_h * 0.52),
                    wait_min=1.2,
                    wait_max=1.8,
                    label="关闭残留橱窗弹窗",
                )
                _, boxes = self._capture_and_scan(f"{tag}_dismiss_showcase_{i + 1}")
                continue
            break
        return boxes

    def ensure_workbench_with_materials(self) -> List[OcrBox]:
        """支持从手机桌面 / 微信聊天页 / 久一坊任意首页自动进入「久一坊 → 工作台 → 有素材」。"""
        _, boxes = self._capture_and_scan("entry_check")
        boxes = self._dismiss_transient_dialogs(boxes, tag="entry")
        state = detect_screen_state(boxes)

        # 若当前停留在直播剪辑 / 文件下载 / 直播记录页，逐级安全返回至工作台
        for back_i in range(3):
            if state not in ("DOWNLOAD_PAGE", "CLIP_EDITOR", "LIVE_LIST"):
                break
            self.adb.human_tap(
                int(self.adb.screen_w * 0.055),
                int(self.adb.screen_h * 0.068),
                wait_min=2.5,
                wait_max=3.2,
                label=f"返回上一页({state})",
            )
            _, boxes = self._capture_and_scan(f"back_to_wb_{back_i + 1}")
            state = detect_screen_state(boxes)

        if state == "UNKNOWN":
            print("  [NAV] 当前不在久一坊内，正在拉起微信并打开「久一坊」小程序...")
            self.adb.shell("am start -n com.tencent.mm/.ui.LauncherUI")
            time.sleep(3.2)
            _, boxes = self._capture_and_scan("wechat_opened")
            state = detect_screen_state(boxes)

            # 若在微信主聊天列表（有「通讯录/发现」），下拉打开最近使用的小程序
            if state == "UNKNOWN" and (
                find_text(boxes, "通讯录", y_range=(2050, 2340))
                or find_text(boxes, "发现", y_range=(2050, 2340))
            ):
                w, h = self.adb.screen_w, self.adb.screen_h
                self.adb.human_swipe(
                    int(w * 0.5), int(h * 0.22), int(w * 0.5), int(h * 0.62),
                    dur_ms=650, wait_min=2.5, wait_max=3.2, label="下拉小程序栏"
                )
                _, boxes = self._capture_and_scan("wechat_mini_drawer")
                jyf_btn = find_text(boxes, "久一坊", y_range=(450, 1100))
                if not jyf_btn:
                    raise CollectorError("在微信下拉最近小程序中未找到「久一坊」图标")
                self.adb.human_tap(jyf_btn.cx, jyf_btn.cy - 45, wait_min=3.8, wait_max=4.6, label="打开久一坊")
                _, boxes = self._capture_and_scan("after_open_jyf")
                state = detect_screen_state(boxes)

        if state == "MINI_HOME":
            home_btn = find_text(boxes, "首页", y_range=(2100, 2340))
            if home_btn:
                self.adb.human_tap(home_btn.cx, home_btn.cy, wait_min=2.8, wait_max=3.6, label="首页")
                _, boxes = self._capture_and_scan("after_home")
            wb_btn = find_text(boxes, "工作台", y_range=(550, 950))
            if wb_btn:
                self.adb.human_tap(wb_btn.cx, wb_btn.cy, wait_min=3.2, wait_max=4.0, label="工作台")
                _, boxes = self._capture_and_scan("after_workbench")
                state = detect_screen_state(boxes)

        if state != "WORKBENCH":
            raise CollectorError(
                f"当前不在「工作台」页面（检测到状态={state}），请检查手机屏幕或使用 --mode clip-editor"
            )

        for pill_label in ("有素材", "有库存"):
            pill_box = find_text(boxes, pill_label, y_range=(1050, 1280))
            if pill_box:
                last_shot = os.path.join(self.debug_dir, f"{self._shot_seq:03d}_" + (
                    [f for f in sorted(os.listdir(self.debug_dir)) if f.startswith(f"{self._shot_seq:03d}_")][-1].split("_", 1)[1]
                ))
                if is_pill_highlighted_yellow(last_shot, pill_box):
                    print(f"  [SKIP] 「{pill_label}」筛选已处于选中态，无需重复点击")
                else:
                    self.adb.human_tap(pill_box.cx, pill_box.cy, wait_min=2.4, wait_max=3.2, label=f"筛选{pill_label}")
                    _, boxes = self._capture_and_scan(f"workbench_filter_{pill_label}")
        # 若工作台列表被前序滑动滚出底部导致当前屏无「去剪辑」，自动下拉回滚至列表顶部
        if not find_all_text(boxes, "去剪辑", y_range=(1250, 2260)):
            w, h = self.adb.screen_w, self.adb.screen_h
            for reset_i in range(3):
                self.adb.human_swipe(
                    int(w * 0.5), int(h * 0.42), int(w * 0.5), int(h * 0.88),
                    dur_ms=520, wait_min=1.5, wait_max=2.0, label=f"回滚工作台顶部({reset_i + 1})"
                )
                _, boxes = self._capture_and_scan(f"workbench_reset_top_{reset_i + 1}")
                if find_all_text(boxes, "去剪辑", y_range=(1250, 2260)):
                    break
        return boxes

    def download_single_segment_from_clip_editor(
        self,
        pill: SegmentPill,
        dest_dir: str,
        *,
        already_selected: bool = False,
    ) -> Dict[str, Any]:
        """
        在「直播剪辑」页选中指定时间片段 → 导出视频 → 开始下载 → 等待落盘 → adb pull → ffprobe 校验 → 返回「直播剪辑」页。
        """
        print(f"\n  [SEG] 处理片段 {pill.label} ({pill.cx},{pill.cy})")
        if not already_selected:
            self.adb.human_tap(pill.cx, pill.cy, wait_min=2.5, wait_max=3.4, label=f"选中片段 {pill.label}")

        _, boxes = self._capture_and_scan(f"editor_{pill.start_hhmm.replace(':', '')}")
        export_btn = find_text(boxes, "导出视频", y_range=(950, 1300))
        if not export_btn:
            raise CollectorError(f"在「直播剪辑」页未找到「导出视频」按钮（片段 {pill.label}）")

        self.adb.human_tap(export_btn.cx, export_btn.cy, wait_min=0.9, wait_max=1.1, label="导出视频")
        # 1.0s 瞬时巡检：防止 2 秒消失的 Toast（如「用户信息获取异常，请登录后重试」）被错过
        _, toast_boxes = self._capture_and_scan(f"dl_toast_{pill.start_hhmm.replace(':', '')}")
        dl_boxes: List[OcrBox] = toast_boxes
        if not (detect_screen_state(dl_boxes) == "DOWNLOAD_PAGE" or find_text(dl_boxes, "开始下载", y_range=(1200, 1600))):
            time.sleep(3.0)
            # 云端切片导出可能需要 5~18 秒，轮询等待进入「文件下载」页
            for export_wait in range(5):
                _, dl_boxes = self._capture_and_scan(f"dl_page_{pill.start_hhmm.replace(':', '')}_{export_wait}")
                if detect_screen_state(dl_boxes) == "DOWNLOAD_PAGE" or find_text(dl_boxes, "开始下载", y_range=(1200, 1600)):
                    break
                if export_wait == 1 and detect_screen_state(dl_boxes) == "CLIP_EDITOR":
                    eb2 = find_text(dl_boxes, "导出视频", y_range=(950, 1300))
                    if eb2:
                        self.adb.human_tap(eb2.cx, eb2.cy, wait_min=1.0, wait_max=1.2, label="重试导出视频")
                        self._capture_and_scan(f"dl_toast_retry_{pill.start_hhmm.replace(':', '')}")
                        time.sleep(2.8)
                        continue
                print(f"  [WAIT] 等待云端导出视频跳转下载页 ({export_wait + 1}/5)...")
                time.sleep(3.5)

        export_filename = parse_export_filename(dl_boxes)
        if not export_filename:
            export_filename = f"segment_{pill.start_hhmm.replace(':', '')}_{pill.end_hhmm.replace(':', '')}.mp4"
        local_target = os.path.join(dest_dir, export_filename)

        # 断点续传：本地已存在且 ffprobe 有效时直接跳过下载，节约风控额度
        if os.path.isfile(local_target) and os.path.getsize(local_target) > 100_000:
            try:
                probe = ffprobe_verify(local_target)
                print(f"  [SKIP] 本地已存在完整片段 {export_filename} ({probe['duration_sec']}s)，跳过重复下载")
                self._back_to_clip_editor()
                return {
                    "segment": pill.label,
                    "filename": export_filename,
                    "local_path": local_target,
                    "skipped": True,
                    **probe,
                }
            except Exception:
                pass

        file_size_mb = parse_export_file_size_mb(dl_boxes)
        copy_link_btn = find_text(dl_boxes, "复制链接", y_range=(1200, 1800))

        def _do_direct_download(btn: OcrBox, reason: str) -> Dict[str, Any]:
            print(f"  [DIRECT-DL] {reason}，走久一坊官方「复制链接」PC 直链拉取（零手机微信空间占用）...")
            self.adb.human_tap(btn.cx, btn.cy, wait_min=2.0, wait_max=2.8, label="复制视频直链")
            direct_url = self.extract_clipboard_url_via_native_input(allow_any_http=True)
            info = download_video_direct_http(
                direct_url,
                local_target,
                timeout=max(180, self.adb.safety.download_timeout_sec),
                allow_fake_ip=self.allow_fake_ip,
            )
            print(
                f"  [OK] 直链校验通过: {export_filename} | {info['width']}x{info['height']} "
                f"| {info['duration_sec']}s | {info['size_bytes'] / (1024 * 1024):.1f} MB"
            )
            self._back_to_clip_editor()
            return {
                "segment": pill.label,
                "filename": export_filename,
                "local_path": local_target,
                "phone_path": "",
                "cleaned_from_phone": True,
                "freed_phone_bytes": 0,
                "skipped": False,
                **info,
            }

        # V3.9: direct 模式或 auto 模式下文件体积 >=120MB（避开微信 125MB 沙盒超时红线）自动走官方复制直链
        if copy_link_btn and (
            self.download_mode == "direct"
            or (
                self.download_mode == "auto"
                and file_size_mb is not None
                and file_size_mb >= WECHAT_SAFE_SIZE_MB
            )
        ):
            reason = (
                "用户指定 --download-mode direct"
                if self.download_mode == "direct"
                else f"识别视频体积 {file_size_mb:.1f} MB ≥ {WECHAT_SAFE_SIZE_MB:.0f} MB 微信安全阈值"
            )
            return _do_direct_download(copy_link_btn, reason)

        start_btn = find_text(dl_boxes, "开始下载", y_range=(1280, 1550))
        if not start_btn:
            if copy_link_btn and self.download_mode != "wechat":
                return _do_direct_download(copy_link_btn, "未找到「开始下载」按钮，自动切官方直链")
            raise CollectorError(f"在「文件下载」页未找到「开始下载」按钮（{export_filename}）")

        before_files = self.adb.list_weixin_mp4s()
        self.adb.human_tap(start_btn.cx, start_btn.cy, wait_min=3.0, wait_max=4.0, label="开始下载")

        # 检查是否弹出首次「保存图片或视频到你的相册」权限框
        _, post_boxes = self._capture_and_scan(f"dl_started_{pill.start_hhmm.replace(':', '')}")
        if detect_screen_state(post_boxes) == "PERMISSION_DIALOG":
            allow_btn = find_text(post_boxes, "允许", y_range=(1900, 2250))
            if allow_btn:
                self.adb.human_tap(allow_btn.cx, allow_btn.cy, wait_min=3.5, wait_max=4.5, label="允许保存相册")

        # 轮询等待手机端 /sdcard/Pictures/WeiXin 出现新 mp4 且文件大小稳定；auto 模式下超时自动降级直链（风控熔断绝不吞掉）
        try:
            remote_name, remote_size = self._wait_for_downloaded_mp4(before_files, export_filename)
        except RiskBlockedError:
            raise
        except CollectorError as dl_err:
            if self.download_mode == "auto":
                _, retry_boxes = self._capture_and_scan(f"dl_fallback_check_{pill.start_hhmm.replace(':', '')}", check_risk=True)
                fb_copy = find_text(retry_boxes, "复制链接", y_range=(1200, 1800)) or copy_link_btn
                if fb_copy:
                    return _do_direct_download(fb_copy, f"微信相册保存超时/失败({dl_err})，自动降级直链")
            raise
        remote_path = f"/sdcard/Pictures/WeiXin/{remote_name}"

        print(f"  [PULL] 拉取 {remote_path} ({remote_size / (1024 * 1024):.1f} MB) -> {local_target}")
        self.adb.pull_file(
            remote_path,
            local_target,
            timeout=max(180, self.adb.safety.download_timeout_sec),
            expected_size=remote_size,
        )
        probe = ffprobe_verify(local_target)
        local_sha256 = _file_sha256(local_target)
        print(
            f"  [OK] 校验通过: {export_filename} | {probe['width']}x{probe['height']} "
            f"| {probe['duration_sec']}s | {probe['size_bytes'] / (1024 * 1024):.1f} MB"
        )

        cleaned_from_phone = False
        if self.clean_phone:
            cleaned_from_phone = self._remove_if_verified(remote_path, remote_size, local_target, local_sha256)
            print(f"  [CLEAN] {'已确认移除' if cleaned_from_phone else '未确认移除（核验或设备操作未通过）'}: {remote_path}")

        self._back_to_clip_editor()
        return {
            "segment": pill.label,
            "filename": export_filename,
            "local_path": local_target,
            "local_sha256": local_sha256,
            "phone_path": remote_path,
            "cleaned_from_phone": cleaned_from_phone,
            "freed_phone_bytes": remote_size if cleaned_from_phone else 0,
            "skipped": False,
            **probe,
        }

    def _back_to_clip_editor(self) -> None:
        """从「文件下载」页安全返回「直播剪辑」页。"""
        self.adb.human_tap(int(self.adb.screen_w * 0.055), int(self.adb.screen_h * 0.068), wait_min=2.5, wait_max=3.4, label="返回直播剪辑")

    def _wait_for_downloaded_mp4(self, before_files: Dict[str, int], label: str) -> Tuple[str, int]:
        deadline = time.time() + self.adb.safety.download_timeout_sec
        last_sizes: Dict[str, int] = {}
        stable_hits: Dict[str, int] = {}
        poll_count = 0

        while time.time() < deadline:
            time.sleep(3.5)
            poll_count += 1
            now_files = self.adb.list_weixin_mp4s()
            new_candidates = {
                fn: sz for fn, sz in now_files.items() if fn not in before_files and sz > 50_000
            }
            for fn, sz in sorted(new_candidates.items(), key=lambda kv: kv[1], reverse=True):
                if last_sizes.get(fn) == sz:
                    stable_hits[fn] = stable_hits.get(fn, 0) + 1
                else:
                    last_sizes[fn] = sz
                    stable_hits[fn] = 0
                if stable_hits[fn] >= 2:
                    time.sleep(1.0)
                    return fn, sz

            # 每 5 轮（~18s）顺手截屏做一次风控/下载失败熔断巡检
            if poll_count % 5 == 0:
                _, boxes = self._capture_and_scan(f"dl_poll_{poll_count}")
                pct_box = find_text(boxes, "%", y_range=(1300, 1500))
                if pct_box:
                    print(f"  [DL] {label} 下载中: {pct_box.text}")

        raise CollectorError(f"等待 {label} 下载超时（>{self.adb.safety.download_timeout_sec}s）")

    def collect_from_clip_editor(
        self,
        dest_dir: str,
        *,
        segments_spec: str = "all",
        product_url: Optional[str] = None,
        product_name_override: Optional[str] = None,
        added_to_showcase: Optional[bool] = None,
        source_account_tab: str = "主号",
        available_account_tabs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """从当前已打开的「直播剪辑」页下载指定讲解片段并更新 product_meta.json / job_spec.json。"""
        _, boxes = self._capture_and_scan("clip_editor_entry")
        state = detect_screen_state(boxes)
        if state != "CLIP_EDITOR":
            raise CollectorError(f"当前页面不是「直播剪辑」（检测到 {state}），请先进入直播剪辑页")

        pills = parse_time_segments(boxes)
        if not pills:
            raise CollectorError("在「直播剪辑」页底部未识别到商品讲解时间片段")

        title_ocr, sku_ocr = parse_product_title_and_sku(boxes)
        print(f"[INFO] 识别到商品: {product_name_override or title_ocr} | SKU={sku_ocr} | 账号来源={source_account_tab} | 共 {len(pills)} 个片段:")
        for i, p in enumerate(pills, 1):
            print(f"   #{i}: {p.label} @ ({p.cx},{p.cy})")

        chosen_indices = select_segments_for_pills(pills, segments_spec, self.adb.safety.max_segments)
        if not chosen_indices:
            raise CollectorError(f"未选中任何片段（segments={segments_spec}, total={len(pills)}）")
        if str(segments_spec).strip().lower() == "auto":
            picked_labels = [f"#{i + 1}({pills[i].label}, {_pill_duration_minutes(pills[i])}m)" for i in chosen_indices]
            print(f"[INFO] auto 智能片段优选: {', '.join(picked_labels)}")

        os.makedirs(dest_dir, exist_ok=True)
        downloaded_clips: List[Dict[str, Any]] = []
        for idx in chosen_indices:
            pill = pills[idx]
            clip_info = self.download_single_segment_from_clip_editor(
                pill,
                dest_dir,
                already_selected=(idx == 0 and len(downloaded_clips) == 0),
            )
            clip_info["source_account_tab"] = source_account_tab
            downloaded_clips.append(clip_info)

        return self._finalize_project_dir(
            dest_dir=dest_dir,
            product_name=product_name_override or title_ocr,
            sku_id=sku_ocr,
            product_url=product_url,
            added_to_showcase=added_to_showcase,
            available_segments=[p.label for p in pills],
            downloaded_clips=downloaded_clips,
            source_account_tab=source_account_tab,
            available_account_tabs=available_account_tabs or [source_account_tab],
        )

    def _remove_if_verified(self, remote_path: str, size: int, local_path: str, digest: str) -> bool:
        current = _verified_local_digest(local_path, size)
        return bool(current and current == digest and self.adb.remove_verified_phone_export(remote_path, size, current))

    def cleanup_phone_weixin_mp4s(
        self,
        *,
        verify_dirs: Sequence[str] = (),
        keep_latest: int = 0,
        dry_run: bool = True,
    ) -> Dict[str, Any]:
        """Preview by default; never remove a file without verifying the local and phone copy."""
        phone_files = self.adb.list_weixin_mp4s()
        total_bytes = sum(phone_files.values())
        verified_map = verify_copied_phone_files(phone_files, verify_dirs, self.adb.phone_export_sha256)
        protected = set(sorted(phone_files, reverse=True)[:max(0, keep_latest)])
        targets = sorted(set(verified_map) - protected)
        deleted: List[Dict[str, Any]] = []
        candidates: List[Dict[str, Any]] = []
        kept = [
            {"filename": fn, "size_mb": round(sz / (1024 * 1024), 2),
             "reason": "keep_latest" if fn in protected else "no_verified_local_copy"}
            for fn, sz in sorted(phone_files.items()) if fn not in targets
        ]
        freed_bytes = 0
        for fn in targets:
            info = verified_map[fn]
            size = info["phone_size_bytes"]
            row = {
                "filename": fn,
                "phone_path": info["phone_path"],
                "size_mb": round(size / (1024 * 1024), 2),
                "reason": f"verified_local_copy:{info.get('sku_id') or 'local'}",
            }
            candidates.append(row)
            if not dry_run:
                if self._remove_if_verified(info["phone_path"], size, info["local_path"], info["local_sha256"]):
                    freed_bytes += size
                    deleted.append({**row, "deleted": True})
                else:
                    kept.append({**row, "reason": "recheck_failed_or_removal_unconfirmed"})
        return {
            "dry_run": dry_run,
            "before_count": len(phone_files),
            "before_total_mb": round(total_bytes / (1024 * 1024), 2),
            "verified_copied_count": len(verified_map),
            "target_count": len(targets),
            "candidate_mb": round(sum(phone_files[fn] for fn in targets) / (1024 * 1024), 2),
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "after_count": len(phone_files) - len(deleted),  # based only on confirmed removals
            "candidate_files": candidates,
            "deleted_files": deleted,
            "kept_files": kept,
        }


    def _ordered_livestream_buttons(
        self,
        live_boxes: Sequence[OcrBox],
        live_edit_btns: Sequence[OcrBox],
    ) -> List[OcrBox]:
        """直播场次入口逻辑顺序：推荐场次置首并去重，保证 index 0/1 不会落到同一按钮。"""
        btns = list(live_edit_btns)
        preferred = pick_preferred_livestream_button(live_boxes, y_range=(680, 2300))
        ordered: List[OcrBox] = []
        if preferred is not None and any(
            b.cx == preferred.cx and b.cy == preferred.cy for b in btns
        ):
            ordered.append(preferred)
        for b in btns:
            if not any(b.cx == o.cx and b.cy == o.cy for o in ordered):
                ordered.append(b)
        return ordered

    def _run_category_precheck(self, dest_dir: str, product_title: str) -> Optional[Dict[str, Any]]:
        """对已下载首段前 60s 做 ASR 品类预检，识别主讲外套、目标品为配角的串款场次。"""
        try:
            mp4s = sorted(
                os.path.join(dest_dir, fn)
                for fn in os.listdir(dest_dir)
                if fn.lower().endswith(".mp4")
                and os.path.getsize(os.path.join(dest_dir, fn)) > 100_000
            )
        except OSError:
            return None
        if not mp4s:
            return None
        try:
            from src.core.asr_engine import AsrEngine
            engine = AsrEngine()
            segs = engine.transcribe_video(
                mp4s[0],
                cache_json_path=os.path.join(dest_dir, "asr_first60_cache.json"),
            )
        except Exception as e:
            print(f"  [ASR-PRECHECK] 首段 ASR 预检跳过（{e}）")
            return {"error": str(e), "aligned": None, "recommend_next_livestream": False}
        window = [
            s for s in (segs or [])
            if float(s.get("start", 0.0) or 0.0) <= 60.0
        ]
        check = assess_asr_category_alignment(window, product_title)
        print(
            f"  [ASR-PRECHECK] 目标品类={check.get('target_category')} 命中={check.get('target_hits')} "
            f"主导其他品类={check.get('dominant_other_category')} 对齐={check.get('aligned')}"
        )
        return check

    def _persist_category_check(self, dest_dir: str, check: Dict[str, Any]) -> None:
        meta_path = os.path.join(dest_dir, "product_meta.json")
        if not os.path.isfile(meta_path):
            return
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            meta["asr_category_check"] = check
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"  [ASR-PRECHECK] 写入 product_meta.json 失败（忽略）: {e}")

    def _reset_workbench_to_top(
        self,
        boxes: Sequence[OcrBox],
        *,
        normalized_target: Optional[str] = None,
        max_pulldowns: int = 5,
    ) -> Tuple[List[OcrBox], Optional[OcrBox]]:
        """工作台列表回顶（Issue #34 Item 2）：连续采集时若列表停在底部，先下滑回顶避免漏检顶部 SKU。

        固定顶栏文案（搜索商品/工作台/选品广场）始终存在，不能作为「已在顶部」证据；
        改为连续两屏文本指纹完全一致才判定触底/到顶，且至少执行一次下拉。
        """
        cur_boxes = list(boxes)
        w, h = self.adb.screen_w, self.adb.screen_h
        prev_fp: Optional[str] = None
        for step in range(max(1, max_pulldowns)):
            fp = "|".join(sorted(f"{b.text.strip()}@{b.cy // 40}" for b in cur_boxes if b.text.strip()))
            if prev_fp is not None and fp == prev_fp:
                break
            prev_fp = fp
            self.adb.human_swipe(
                int(w * 0.5), int(h * 0.34), int(w * 0.5), int(h * 0.84),
                dur_ms=640, wait_min=1.2, wait_max=1.8,
                label=f"工作台列表回顶({step + 1})",
            )
            _, cur_boxes = self._capture_and_scan(f"workbench_reset_top_{step + 1}")
            if normalized_target:
                hit = find_workbench_card_for_target_sku(cur_boxes, normalized_target)
                if hit is not None:
                    return cur_boxes, hit
        return cur_boxes, (find_workbench_card_for_target_sku(cur_boxes, normalized_target) if normalized_target else None)

    def collect_from_workbench(
        self,
        *,
        product_index: int = 0,
        livestream_index: int = 0,
        segments_spec: str = "all",
        output_root: str = os.path.join(PROJECT_ROOT, "data", "raw_samples"),
        skip_showcase: bool = False,
        folder_prefix: str = "jiuyifang_",
        skip_skus: Optional[Sequence[str]] = None,
        account_policy: str = "main_first",
        account_tab: Optional[str] = None,
        target_sku: Optional[str] = None,
    ) -> Dict[str, Any]:
        """从「工作台」开始走完单商品完整闭环：加橱窗 → 复制链接 → 去剪辑 → 主号优先/多账号评估 → 下载片段 → 拉取并生成 job_spec.json。"""
        skip_sku_set = {str(s).strip().upper() for s in (skip_skus or []) if str(s).strip()}
        boxes = self.ensure_workbench_with_materials()

        normalized_target = re.sub(r"\s+", "", (target_sku or "").upper())
        visible_idx = product_index
        go_edit_btns = find_all_text(boxes, "去剪辑", y_range=(1250, 2260))
        target_edit: Optional[OcrBox] = None
        if normalized_target:
            # 精确 OCR 锚定：当前屏命中即锁定；未命中先回顶（防前次采集停在底部漏检顶部 SKU），再缓慢上滑逐屏重扫
            target_edit = find_workbench_card_for_target_sku(boxes, normalized_target)
            if target_edit is None:
                boxes, target_edit = self._reset_workbench_to_top(
                    boxes, normalized_target=normalized_target
                )
            if target_edit is None:
                w, h = self.adb.screen_w, self.adb.screen_h
                prev_fingerprint: Optional[str] = None
                max_scrolls = 12
                for scroll_i in range(max_scrolls):
                    fingerprint = "|".join(
                        sorted(
                            f"{b.text.strip()}@{b.cy // 40}"
                            for b in boxes
                            if b.text.strip()
                        )
                    )
                    if prev_fingerprint is not None and fingerprint == prev_fingerprint:
                        print(f"  [SKU-ANCHOR] 连续 2 屏卡片文本一致，判定已触底提前退出（第 {scroll_i} 次翻页）")
                        break
                    prev_fingerprint = fingerprint
                    self.adb.human_swipe(
                        int(w * 0.5), int(h * 0.84), int(w * 0.5), int(h * 0.55),
                        dur_ms=720, wait_min=2.5, wait_max=3.3,
                        label=f"上滑查找目标 SKU={normalized_target}({scroll_i + 1})",
                    )
                    _, boxes = self._capture_and_scan(f"workbench_sku_anchor_{scroll_i + 1}")
                    target_edit = find_workbench_card_for_target_sku(boxes, normalized_target)
                    if target_edit is not None:
                        break
            if target_edit is None:
                raise CollectorError(f"在「工作台 → 有素材」未找到目标 SKU={normalized_target}")
            go_edit_btns = find_all_text(boxes, "去剪辑", y_range=(1250, 2260))
            for idx_btn, btn in enumerate(go_edit_btns):
                if btn.cx == target_edit.cx and btn.cy == target_edit.cy:
                    visible_idx = idx_btn
                    break

        # 若目标商品索引不在首屏可见范围，缓慢上滑商品列表将其完整滚入视野
        if not normalized_target and product_index > 0:
            w, h = self.adb.screen_w, self.adb.screen_h
            for step in range(product_index):
                self.adb.human_swipe(
                    int(w * 0.5), int(h * 0.84), int(w * 0.5), int(h * 0.55),
                    dur_ms=720, wait_min=2.5, wait_max=3.3, label=f"上滑查看第{step + 2}个商品"
                )
            _, boxes = self._capture_and_scan(f"workbench_scroll_{product_index}")
            go_edit_btns = find_all_text(boxes, "去剪辑", y_range=(1250, 2260))
            visible_idx = len(go_edit_btns) - 1 if go_edit_btns else 0

        if not go_edit_btns:
            raise CollectorError("在「工作台 → 有素材」未找到商品卡片的「去剪辑」按钮")
        if target_edit is None:
            target_edit = go_edit_btns[min(visible_idx, len(go_edit_btns) - 1)]
        row_y = (target_edit.cy - 60, target_edit.cy + 60)

        # 前置 SKU 去重（工作台卡片区域若已可见 SKU 且在 skip_skus 中，免点击直接跳过）
        card_title, card_sku = parse_product_title_and_sku(
            boxes, y_range=(max(900, target_edit.cy - 360), target_edit.cy)
        )
        if card_sku and card_sku in skip_sku_set:
            print(f"  [SKIP] 工作台第 {product_index} 号商品 SKU={card_sku} 已在历史/当日账本中，免点击跳过")
            return {
                "skipped_processed": True,
                "sku_id": card_sku,
                "product_name": card_title,
                "product_index": product_index,
            }

        # Step 0: 加橱窗
        added_showcase = False
        if not skip_showcase:
            add_btn = find_text(boxes, "加橱窗", y_range=row_y)
            if add_btn and "已加" not in add_btn.text:
                self.adb.human_tap(add_btn.cx, add_btn.cy, label="加橱窗")
                _, pop_boxes = self._capture_and_scan("showcase_popup")
                if detect_screen_state(pop_boxes) == "SHOWCASE_DIALOG":
                    confirm_btn = find_text(pop_boxes, "添加橱窗", y_range=(1250, 1900))
                    if confirm_btn:
                        self.adb.human_tap(confirm_btn.cx, confirm_btn.cy, label="确认添加橱窗")
                        added_showcase = True
                        _, post_sc_boxes = self._capture_and_scan("after_showcase_confirm")
                        boxes = self._dismiss_transient_dialogs(post_sc_boxes, tag="showcase")
                else:
                    boxes = self._dismiss_transient_dialogs(pop_boxes, tag="showcase")
                    added_showcase = True
            else:
                print("  [SKIP] 商品已加橱窗或未显示加橱窗按钮，跳过")

        # Step 1-2: 复制链接并精准提取
        copy_btn = find_text(boxes, "复制链接", y_range=row_y)
        product_url: Optional[str] = None
        if copy_btn:
            self.adb.human_tap(copy_btn.cx, copy_btn.cy, wait_min=2.5, wait_max=3.4, label="复制商品链接")
            product_url = self.extract_clipboard_url_via_native_input()
            # V3.9: 当工作台卡片 SKU 缺失、不足 6 位（可能被截断如 S265）或标题带省略号时，从商品链接反查完整 SKU 与全名
            _card_truncated = (not card_sku) or (len(card_sku) < 6) or ("..." in card_title) or ("…" in card_title)
            if _card_truncated and product_url and self.fetch_product_info:
                try:
                    pre_fetched = fetch_product_from_url(product_url, download_dir=None, max_images=0)
                    f_title, f_sku = extract_sku_from_product_info(pre_fetched)
                    if f_sku:
                        print(f"  [SKU-SYNC] 工作台卡片 SKU 截断，已通过商品详情链接补全真实 SKU={f_sku}")
                        card_sku = f_sku
                    if f_title and (not card_title or len(f_title) > len(card_title)):
                        card_title = f_title
                except Exception as pre_err:
                    print(f"  [SKU-SYNC] 商品详情预查跳过（将启用商品名二级核验）: {pre_err}")
                if card_sku and card_sku in skip_sku_set:
                    print(f"  [SKIP] 反查完整 SKU={card_sku} 已在历史/当日账本中，免进剪辑页跳过")
                    return {
                        "skipped_processed": True,
                        "sku_id": card_sku,
                        "product_name": card_title,
                        "product_index": product_index,
                    }
            # 返回后复核当前仍在工作台，如意外退到首页则自动重新进入
            _, boxes = self._capture_and_scan("after_clip_return")
            if detect_screen_state(boxes) != "WORKBENCH":
                boxes = self.ensure_workbench_with_materials()
            go_edit_btns = find_all_text(boxes, "去剪辑", y_range=(1250, 2260))
            if go_edit_btns:
                target_edit = go_edit_btns[min(visible_idx, len(go_edit_btns) - 1)]

        # Step 3: 点「去剪辑」→ 按策略选择账号标签（主号优先，必要时评估其他账号）→ 等待加载完成 → 选指定场次「去剪辑」
        self.adb.human_tap(target_edit.cx, target_edit.cy, wait_min=3.8, wait_max=4.6, label="进入直播记录")
        _, live_boxes = self._capture_and_scan("live_list")
        detected_tabs = detect_live_account_tabs(live_boxes)
        available_tab_names = [t.text for t in detected_tabs]

        def _wait_live_list_loaded(cur_boxes: List[OcrBox], tag_prefix: str) -> List[OcrBox]:
            for wait_try in range(3):
                if not find_text(cur_boxes, "加载中", y_range=(600, 1400)):
                    break
                print(f"  [WAIT] 直播记录仍在加载，等待 2.5s ({wait_try + 1}/3)...")
                time.sleep(2.5)
                _, cur_boxes = self._capture_and_scan(f"{tag_prefix}_wait_{wait_try + 1}")
            return cur_boxes

        chosen_account_tab = "全部"
        live_edit_btns: List[OcrBox] = []

        if account_tab:
            explicit_btn = find_text(live_boxes, account_tab, y_range=(360, 580))
            if explicit_btn:
                chosen_account_tab = explicit_btn.text
                self.adb.human_tap(explicit_btn.cx, explicit_btn.cy, wait_min=3.5, wait_max=4.4, label=f"切换账号标签({chosen_account_tab})")
                _, live_boxes = self._capture_and_scan("live_list_explicit_tab")
            live_boxes = _wait_live_list_loaded(live_boxes, "live_list_explicit")
            live_edit_btns = find_all_text(live_boxes, "去剪辑", y_range=(680, 2300))
        else:
            # 主号优先（main_first / main_only 均先查主号；main_first 在主号无场次时再评估全部/其他账号）
            main_tab = find_text(live_boxes, "主号", y_range=(360, 580))
            if main_tab and account_policy != "all":
                chosen_account_tab = main_tab.text
                self.adb.human_tap(main_tab.cx, main_tab.cy, wait_min=3.5, wait_max=4.4, label="切换主号直播")
                _, live_boxes = self._capture_and_scan("live_list_main")
            live_boxes = _wait_live_list_loaded(live_boxes, "live_list_main")
            live_edit_btns = find_all_text(live_boxes, "去剪辑", y_range=(680, 2300))

            if not live_edit_btns and account_policy == "main_first":
                fallback_tabs = [t for t in detected_tabs if "主号" not in t.text]
                for fb_i, fb_tab in enumerate(fallback_tabs):
                    print(f"  [SOURCE] 「主号」暂无可用场次，按 main_first 策略评估其他账号标签: {fb_tab.text}")
                    self.adb.human_tap(fb_tab.cx, fb_tab.cy, wait_min=3.5, wait_max=4.4, label=f"评估其他账号({fb_tab.text})")
                    _, fb_boxes = self._capture_and_scan(f"live_list_alt_{fb_i + 1}")
                    fb_boxes = _wait_live_list_loaded(fb_boxes, f"live_list_alt_{fb_i + 1}")
                    fb_btns = find_all_text(fb_boxes, "去剪辑", y_range=(680, 2300))
                    if fb_btns:
                        chosen_account_tab = fb_tab.text
                        live_boxes = fb_boxes
                        live_edit_btns = fb_btns
                        break

        if not live_edit_btns:
            raise CollectorError(
                f"在直播记录中未找到任何「去剪辑」场次（策略={account_policy}, 已检查标签={available_tab_names or [chosen_account_tab]}）"
            )
        ordered_btns = self._ordered_livestream_buttons(live_boxes, live_edit_btns)
        if livestream_index >= len(ordered_btns):
            livestream_index = 0
        if ordered_btns[livestream_index].cy != live_edit_btns[min(livestream_index, len(live_edit_btns) - 1)].cy:
            print(f"  [SOURCE] 优先命中「推荐剪辑」直播场次入口: y={ordered_btns[livestream_index].cy}")

        tried_buttons: set = set()
        attempt = 0
        current_index = livestream_index
        while True:
            chosen_btn = ordered_btns[current_index]
            tried_buttons.add((chosen_btn.cx, chosen_btn.cy))
            self.adb.human_tap(
                chosen_btn.cx,
                chosen_btn.cy,
                wait_min=4.0,
                wait_max=4.8,
                label=f"进入[{chosen_account_tab}]第{current_index + 1}场直播剪辑",
            )
            attempt_prefix = folder_prefix if attempt == 0 else f"{folder_prefix}L{attempt + 1}_"
            res = self._collect_after_entering_livestream(
                card_title=card_title,
                card_sku=card_sku,
                skip_sku_set=skip_sku_set,
                output_root=output_root,
                segments_spec=segments_spec,
                product_url=product_url,
                added_to_showcase=added_showcase,
                chosen_account_tab=chosen_account_tab,
                available_tab_names=available_tab_names,
                product_index=product_index,
                folder_prefix=attempt_prefix,
            )
            if res.get("skipped_processed"):
                return res
            dest_dir = str(res.get("dest_dir") or "")
            check = self._run_category_precheck(dest_dir, res.get("product_name") or card_title) if dest_dir else None
            if check:
                self._persist_category_check(dest_dir, check)
                res["asr_category_check"] = check
            next_candidate = next(
                (i for i, b in enumerate(ordered_btns) if (b.cx, b.cy) not in tried_buttons),
                None,
            )
            if not (check and check.get("recommend_next_livestream")):
                res["sku_id"] = res.get("sku_id")
                res["product_index"] = product_index
                res["source_account_tab"] = chosen_account_tab
                res["account_evaluation_required"] = ("主号" not in chosen_account_tab)
                return res
            if next_candidate is None or attempt >= 1:
                raise CollectorError("直播品类不一致，停止采集")
            print(
                f"  [ASR-PRECHECK] 前 60s 品类与目标品不一致（主导={check.get('dominant_other_category')}），"
                f"切换至另一场直播重试（第 {attempt + 2} 次）"
            )
            w, h = self.adb.screen_w, self.adb.screen_h
            self.adb.human_tap(
                int(w * 0.055), int(h * 0.068), wait_min=2.5, wait_max=3.2, label="返回直播记录"
            )
            _, live_boxes = self._capture_and_scan("live_list_after_category_mismatch")
            live_boxes = _wait_live_list_loaded(live_boxes, "live_list_after_category_mismatch")
            refreshed_btns = find_all_text(live_boxes, "去剪辑", y_range=(680, 2300))
            if not refreshed_btns:
                raise CollectorError("直播品类不一致，刷新后无可选场次")
            ordered_btns = self._ordered_livestream_buttons(live_boxes, refreshed_btns)
            current_index = next(
                (i for i, b in enumerate(ordered_btns) if (b.cx, b.cy) not in tried_buttons),
                None,
            )
            if current_index is None:
                raise CollectorError("直播品类不一致，无未尝试场次")
            attempt += 1

    def _collect_after_entering_livestream(
        self,
        *,
        card_title: str,
        card_sku: str,
        skip_sku_set: set,
        output_root: str,
        segments_spec: str,
        product_url: Optional[str],
        added_to_showcase: Optional[bool],
        chosen_account_tab: str,
        available_tab_names: List[str],
        product_index: int,
        folder_prefix: str,
    ) -> Dict[str, Any]:
        """进入某场直播剪辑页后：SKU 正向核验与切换 → 下载片段 → 落盘汇总。"""
        # 确定落盘目录名（优先按 SKU 命名）；久一坊直播剪辑页默认打开该场第 1 个商品，
        # 采用正向 Fail-Closed 核验：仅当 SKU 精确相等（或无 SKU 时标题核心词核验通过）才放行，否则自动切换并切失败阻断防串品
        _, ed_boxes = self._capture_and_scan("clip_editor_peek")
        title_ocr, sku_ocr = parse_product_title_and_sku(ed_boxes)
        norm_card_sku = re.sub(r"\s+", "", (card_sku or "").upper())
        norm_ed_sku = re.sub(r"\s+", "", (sku_ocr or "").upper())

        def _editor_matches_target(ed_sku: str, ed_title: str) -> bool:
            if norm_card_sku:
                return bool(ed_sku and ed_sku == norm_card_sku)
            if card_title:
                return bool(ed_title and titles_seem_same_product(card_title, ed_title))
            return True

        if not _editor_matches_target(norm_ed_sku, title_ocr):
            mismatch_desc = (
                f"当前剪辑页 SKU={sku_ocr or '缺失'} != 目标 SKU={card_sku}"
                if norm_card_sku
                else f"当前剪辑页标题「{title_ocr[:24]}」与工作台卡片「{card_title[:24]}」不匹配"
            )
            print(f"  [SKU-SYNC] 直播剪辑页默认商品与目标不符（{mismatch_desc}），自动点击「搜索商品」切换...")
            switched = False
            sku_boundary_re = (
                re.compile(rf"(?<![A-Z0-9]){re.escape(norm_card_sku)}(?![A-Z0-9])")
                if norm_card_sku
                else None
            )
            search_btn = find_text(ed_boxes, "搜索商品", y_range=(1550, 1950))
            if search_btn:
                self.adb.human_tap(search_btn.cx, search_btn.cy, wait_min=1.8, wait_max=2.4, label="剪辑页搜索商品")
                _, drawer_boxes = self._capture_and_scan("clip_editor_product_drawer")

                def _tap_drawer_match(boxes: Sequence[OcrBox]) -> Tuple[bool, bool]:
                    nonlocal ed_boxes, title_ocr, sku_ocr, norm_ed_sku
                    for bx in boxes:
                        if bx.cy <= 650:
                            continue
                        norm_bx = re.sub(r"\s+", "", bx.text.upper())
                        hit_by_sku = bool(sku_boundary_re and sku_boundary_re.search(norm_bx))
                        hit_by_title = bool(
                            not norm_card_sku and card_title and titles_seem_same_product(card_title, bx.text)
                        )
                        if not (hit_by_sku or hit_by_title):
                            continue
                        self.adb.human_tap(bx.cx, bx.cy, wait_min=2.5, wait_max=3.2, label=f"切换目标商品_{card_sku or card_title[:8]}")
                        _, ed_boxes = self._capture_and_scan("clip_editor_after_sku_switch")
                        title_ocr, sku_ocr = parse_product_title_and_sku(ed_boxes)
                        norm_ed_sku = re.sub(r"\s+", "", (sku_ocr or "").upper())
                        matched = _editor_matches_target(norm_ed_sku, title_ocr)
                        return matched, not matched
                    return False, False

                # 优先用抽屉顶部搜索框按款号过滤（商品排位靠后时避免翻页顺延触发 SkuSyncMismatchError）
                search_input = find_drawer_search_input(drawer_boxes)
                if search_input and is_ascii_alnum_token(norm_card_sku):
                    self.adb.human_tap(search_input.cx, search_input.cy, wait_min=0.8, wait_max=1.2, label="抽屉搜索框")
                    self.adb.shell(f"input text {norm_card_sku}", timeout=20)
                    self.adb.keyevent(66, wait_min=1.5, wait_max=2.0)
                    _, drawer_boxes = self._capture_and_scan("clip_editor_drawer_filtered")
                    switched, _ = _tap_drawer_match(drawer_boxes)
                    if switched:
                        print(f"  [SKU-SYNC] 抽屉搜索款号 {norm_card_sku} 直接命中并切换成功")
                    else:
                        print(f"  [SKU-SYNC] 抽屉搜索款号 {norm_card_sku} 未命中，回退翻页查找")

                prev_drawer_texts: List[str] = []
                for swipe_try in range(8):
                    if switched:
                        break
                    if prev_drawer_texts and is_boxes_stuck(
                        prev_drawer_texts, [b.text for b in drawer_boxes]
                    ):
                        print(f"  [SKU-SYNC] 商品抽屉连续两次 OCR 文本一致，判定已触底提前退出（第 {swipe_try} 次翻页）")
                        break
                    prev_drawer_texts = [b.text for b in drawer_boxes]
                    switched, tapped_wrong_row = _tap_drawer_match(drawer_boxes)
                    if switched:
                        break
                    # 若误点错行导致商品抽屉关闭，先重新点开「搜索商品」再继续翻页
                    if tapped_wrong_row or detect_screen_state(drawer_boxes) == "CLIP_EDITOR":
                        reopen_btn = find_text(ed_boxes, "搜索商品", y_range=(1550, 1950))
                        if not reopen_btn:
                            break
                        self.adb.human_tap(reopen_btn.cx, reopen_btn.cy, wait_min=1.8, wait_max=2.4, label="重开商品抽屉")
                    w, h = self.adb.screen_w, self.adb.screen_h
                    self.adb.human_swipe(
                        int(w * 0.5), int(h * 0.80), int(w * 0.5), int(h * 0.35),
                        dur_ms=480, wait_min=1.2, wait_max=1.6, label=f"商品抽屉下翻({swipe_try + 1})"
                    )
                    _, drawer_boxes = self._capture_and_scan(f"clip_editor_drawer_scroll_{swipe_try + 1}")
            if not switched:
                raise SkuSyncMismatchError(
                    f"[SKU-SYNC FAIL-CLOSED] 未能将直播剪辑页切换至目标商品"
                    f"（目标 SKU={card_sku or '未知'} / 标题={card_title[:24]}，当前剪辑页 SKU={sku_ocr or '未知'} / 标题={title_ocr[:24]}），"
                    "已中止下载以严防串品"
                )
        if sku_ocr and sku_ocr.upper() in skip_sku_set:
            print(f"  [SKIP] 进入剪辑页识别 SKU={sku_ocr} 已在跳过名单中，免下载返回工作台")
            return {
                "skipped_processed": True,
                "sku_id": sku_ocr.upper(),
                "product_name": title_ocr,
                "product_index": product_index,
            }
        folder_tag = sku_ocr or time.strftime("%Y%m%d_%H%M%S")
        dest_dir = os.path.join(output_root, f"{folder_prefix}{folder_tag}")

        res = self.collect_from_clip_editor(
            dest_dir=dest_dir,
            segments_spec=segments_spec,
            product_url=product_url,
            product_name_override=title_ocr or None,
            added_to_showcase=added_showcase,
            source_account_tab=chosen_account_tab,
            available_account_tabs=available_tab_names or [chosen_account_tab],
        )
        res["sku_id"] = sku_ocr or folder_tag
        res["product_name"] = title_ocr or card_title
        res["product_index"] = product_index
        res["source_account_tab"] = chosen_account_tab
        res["account_evaluation_required"] = ("主号" not in chosen_account_tab)
        return res

    def collect_batch_from_workbench(
        self,
        *,
        count: int = 2,
        start_index: int = 0,
        max_scan: int = 8,
        segments_spec: str = "all",
        output_root: str = os.path.join(PROJECT_ROOT, "data", "raw_samples"),
        skip_showcase: bool = False,
        folder_prefix: str = "",
        skip_skus: Optional[Sequence[str]] = None,
        cooldown_min_sec: float = 25.0,
        cooldown_max_sec: float = 45.0,
    ) -> Dict[str, Any]:
        """批量防风控采集 N 个未处理商品；遇风控立即熔断并保留已采完商品。"""
        target = max(1, int(count))
        skip_set: set = {str(s).strip().upper() for s in (skip_skus or []) if str(s).strip()}
        collected: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        risk_blocked: Optional[str] = None

        for idx in range(start_index, start_index + max(max_scan, target)):
            if len(collected) >= target:
                break
            try:
                item = self.collect_from_workbench(
                    product_index=idx,
                    segments_spec=segments_spec,
                    output_root=output_root,
                    skip_showcase=skip_showcase,
                    folder_prefix=folder_prefix,
                    skip_skus=sorted(skip_set),
                )
            except RiskBlockedError as re_err:
                risk_blocked = str(re_err)
                print(f"  [CIRCUIT-BREAKER] 批量采集触发风控熔断（已保留前 {len(collected)} 个商品）: {re_err}")
                break
            except Exception as e:
                print(f"  [WARN] 工作台第 {idx} 个商品采集失败，尝试下一个: {e}")
                errors.append({"product_index": idx, "error": str(e)})
                continue

            if item.get("skipped_processed"):
                skipped.append(item)
                if item.get("sku_id"):
                    skip_set.add(str(item["sku_id"]).upper())
                continue

            collected.append(item)
            if item.get("sku_id"):
                skip_set.add(str(item["sku_id"]).upper())

            if len(collected) < target and cooldown_max_sec > 0:
                cd = random.uniform(max(0.0, cooldown_min_sec), max(cooldown_min_sec, cooldown_max_sec))
                print(f"  [COOLDOWN] 商品间防风控冷却 {cd:.1f}s（已完成 {len(collected)}/{target}）...")
                time.sleep(cd)

        return {
            "requested_count": target,
            "collected_count": len(collected),
            "collected": collected,
            "skipped": skipped,
            "errors": errors,
            "risk_blocked": risk_blocked,
        }

    def _finalize_project_dir(
        self,
        *,
        dest_dir: str,
        product_name: str,
        sku_id: str,
        product_url: Optional[str],
        added_to_showcase: Optional[bool],
        available_segments: List[str],
        downloaded_clips: List[Dict[str, Any]],
        source_account_tab: str = "主号",
        available_account_tabs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """汇总本目录所有有效 MP4，写入 product_meta.json，并可选抓取商品信息生成 job_spec.json。"""
        meta_path = os.path.join(dest_dir, "product_meta.json")
        existing_meta: Dict[str, Any] = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    existing_meta = json.load(f)
            except Exception:
                existing_meta = {}

        final_url = product_url or existing_meta.get("product_url") or ""
        final_sku = sku_id or existing_meta.get("sku_id") or os.path.basename(dest_dir).replace("jiuyifang_", "")
        final_name = existing_meta.get("product_name") or product_name

        # 扫描目录下所有已校验 mp4（按文件名升序排列，天然保持直播时间顺序）
        all_mp4s = sorted(
            os.path.join(dest_dir, fn)
            for fn in os.listdir(dest_dir)
            if fn.lower().endswith(".mp4") and os.path.getsize(os.path.join(dest_dir, fn)) > 100_000
        )
        abs_dir = os.path.abspath(dest_dir)
        abs_mp4s = [os.path.abspath(p) for p in all_mp4s]

        prev_clips = list(existing_meta.get("downloaded_clips") or [])
        by_local = {str(c.get("local_path") or c.get("filename")): c for c in prev_clips if isinstance(c, dict)}
        for c in downloaded_clips:
            by_local[str(c.get("local_path") or c.get("filename"))] = c
        merged_clips = list(by_local.values())

        meta = dict(existing_meta)
        meta.update(
            {
                "product_name": final_name,
                "sku_id": final_sku,
                "product_url": final_url,
                "source_account_tab": source_account_tab,
                "available_account_tabs": available_account_tabs or existing_meta.get("available_account_tabs") or [source_account_tab],
                "account_evaluation_required": ("主号" not in str(source_account_tab)),
                "available_segments": available_segments or existing_meta.get("available_segments") or [],
                "downloaded_clips": merged_clips,
                "all_local_videos": abs_mp4s,
                "phone_cleaned_count": sum(1 for c in merged_clips if c.get("cleaned_from_phone")),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
        if added_to_showcase is not None:
            meta["added_to_showcase"] = added_to_showcase
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)

        # 生成/更新 job_spec.json（使用绝对路径确保无论从何目录调用 prepare 均能精准定位）
        spec_path = os.path.join(dest_dir, "job_spec.json")
        spec: Dict[str, Any] = {}
        if os.path.isfile(spec_path):
            try:
                with open(spec_path, "r", encoding="utf-8") as f:
                    spec = json.load(f)
            except Exception:
                spec = {}

        spec.setdefault("project_id", os.path.basename(dest_dir))
        spec["raw_video_path"] = abs_dir
        spec["raw_video_paths"] = abs_mp4s
        spec.setdefault("options", {"duration_range": "45-65", "split_strategy": "force_off"})

        fetched_info = None
        if self.fetch_product_info and final_url:
            fetched_path = os.path.join(dest_dir, "product_fetched.json")
            ref_dir = os.path.join(dest_dir, "product_ref")
            if os.path.isfile(fetched_path) and os.path.isdir(ref_dir) and os.listdir(ref_dir):
                with open(fetched_path, "r", encoding="utf-8") as f:
                    fetched_info = json.load(f)
            else:
                try:
                    print(f"  [FETCH] 调用仓库商品抓取器解析链接并下载参考图 -> {ref_dir}")
                    fetched_info = fetch_product_from_url(final_url, download_dir=ref_dir, max_images=6)
                    with open(fetched_path, "w", encoding="utf-8") as f:
                        json.dump(fetched_info, f, ensure_ascii=False, indent=2)
                except ProductFetchBlockedError as e:
                    print(f"  [WARN] 抖音商品页触发验证/登录拦截（已安全跳过）: {e}")
                except Exception as e:
                    print(f"  [WARN] 商品链接解析失败（不影响已下载视频）: {e}")

        if fetched_info:
            spec = merge_product_into_spec(spec, fetched_info, overwrite=False)

        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False, indent=2)

        print(f"\n[DONE] 采集汇总完成 -> {dest_dir}")
        print(f"       视频总数: {len(all_mp4s)} | job_spec: {spec_path}")
        return {
            "dest_dir": dest_dir,
            "meta_path": meta_path,
            "spec_path": spec_path,
            "video_count": len(all_mp4s),
            "videos": all_mp4s,
            "downloaded_clips": downloaded_clips,
        }


# ---------------------------------------------------------------- CLI 入口

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="小米/安卓真机「久一坊」防风控素材与商品链接自动化采集器（支持 Android 11+ 免 USB 无线调试）"
    )
    p.add_argument(
        "--mode",
        choices=("inspect", "doctor", "pair", "full", "clip-editor", "cleanup-phone"),
        default="inspect",
        help=(
            "inspect=查看当前屏幕与OCR；doctor=无线调试全链路健康体检（零点击）；"
            "pair=Android 11+ 无线调试首次配对；full=从工作台采集单商品（主号优先/多账号灵活评估）；"
            "clip-editor=从当前直播剪辑页下载片段；cleanup-phone=核验本地已拷贝后安全清理手机微信临时MP4"
        ),
    )
    p.add_argument("--adb", default=None, help="adb.exe 路径（默认自动探测，并缓存至无线配置）")
    p.add_argument("--serial", default=None, help="无线调试 IP:端口（如 192.168.1.100:37493）或设备序列号")
    p.add_argument(
        "--wireless-only",
        action="store_true",
        help="强制纯无线模式：禁止回退或使用 USB 调试设备（适合脱离电脑日常运行）",
    )
    p.add_argument(
        "--wireless-config",
        default=DEFAULT_WIRELESS_CONFIG,
        help="本地无线端点缓存文件路径（不入库，记录最近成功的 IP:端口 与 adb 路径）",
    )
    p.add_argument("--pair-addr", default=None, help="--mode pair 时的配对地址（IP:配对端口）")
    p.add_argument("--pair-code", default=None, help="--mode pair 时的 6 位无线配对码")
    p.add_argument("--no-auto-wifi", action="store_true", help="禁止从 USB 自动切换至 Wi-Fi ADB")
    p.add_argument("--no-wake", action="store_true", help="跳过采集前自动亮屏/锁屏前置检查")
    p.add_argument("--product-index", type=int, default=0, help="工作台当前屏商品索引（0-based）")
    p.add_argument(
        "--target-sku",
        default=None,
        help="按精确 SKU（如 YR26199）在「工作台 → 有素材」跨屏 OCR 锚定目标商品卡片（优先于 --product-index）",
    )
    p.add_argument("--livestream-index", type=int, default=0, help="直播列表场次索引（0-based）")
    p.add_argument(
        "--account-policy",
        choices=("main_first", "main_only", "all"),
        default="main_first",
        help="素材来源账号策略：main_first=主号优先、主号无场次时评估其他账号；main_only=仅主号；all=直接使用默认全部列表",
    )
    p.add_argument("--account-tab", default=None, help="显式指定要切换的直播账号标签名（如 主号 / 全部 / 矩阵号）")
    p.add_argument("--segments", default="auto", help="要下载的片段：auto(智能优选2-6分中短段) / all / 1-based逗号列表如 1,3,4")
    cleanup_mode = p.add_mutually_exclusive_group()
    cleanup_mode.add_argument("--dry-run", action="store_true", help="仅预览（默认，不删除）")
    cleanup_mode.add_argument("--apply-cleanup", action="store_true", help="显式删除重新核验通过的手机文件")
    p.add_argument(
        "--verify-dir",
        action="append",
        default=None,
        help="cleanup-phone 模式下用于核验本地已拷贝素材的目录（可多次传入，默认自动扫描 workspace/ 与 data/raw_samples/）",
    )
    p.add_argument("--keep-latest", type=int, default=0, help="cleanup-phone 按文件名倒序保留前 N 个文件")
    p.add_argument("--output-dir", default=None, help="clip-editor 模式下的本地输出目录")
    p.add_argument(
        "--output-root",
        default=os.path.join(PROJECT_ROOT, "data", "raw_samples"),
        help="full 模式下的素材根目录",
    )
    p.add_argument("--product-url", default=None, help="clip-editor 模式下可选传入已知商品链接")
    p.add_argument("--delay-min", type=float, default=3.0, help="每步最小停顿秒数（最低 2.0s）")
    p.add_argument("--delay-max", type=float, default=4.6, help="每步最大停顿秒数")
    p.add_argument("--max-segments", type=int, default=4, help="单次最多下载片段数（防风控上限）")
    p.add_argument("--download-timeout", type=int, default=300, help="单视频下载超时秒数")
    p.add_argument("--skip-showcase", action="store_true", help="跳过加橱窗步骤")
    p.add_argument("--no-fetch-product", action="store_true", help="跳过调用 fetch_product_link.py")
    p.add_argument("--clean-phone", action="store_true", help="显式启用采集后清理：仅删除本地视频有效且大小及双端 SHA-256 一致的原文件")
    p.add_argument(
        "--download-mode",
        choices=("auto", "direct", "wechat"),
        default="auto",
        help="视频下载通道：auto=默认 <120MB 走微信相册、≥120MB 或微信超时自动切换官方「复制链接」PC 直链；direct=始终走直链；wechat=仅走微信相册",
    )
    p.add_argument("--ignore-clock-check", action="store_true", help="忽略手机时钟偏差检查")
    p.add_argument(
        "--allow-fake-ip",
        action="store_true",
        help="允许直链下载放行 OpenClash Fake-IP 网段 (198.18.0.0/15)；默认仅自动放行 jyfcm.com 及其子域",
    )
    p.add_argument(
        "--debug-dir",
        default=os.path.join(PROJECT_ROOT, "output", "collector_debug"),
        help="过程截图与风控现场留存目录",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    safety = SafetyConfig(
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        max_segments=args.max_segments,
        download_timeout_sec=args.download_timeout,
        ignore_clock_check=args.ignore_clock_check,
    )
    safety.validate()

    adb_path = resolve_adb_path(args.adb, wireless_config_path=args.wireless_config)
    adb = AdbClient(
        adb_path=adb_path,
        serial=args.serial,
        safety=safety,
        auto_wifi=not args.no_auto_wifi,
        wireless_only=args.wireless_only,
        wireless_config_path=args.wireless_config,
    )

    if args.mode == "pair":
        if not args.pair_addr or not args.pair_code:
            raise WirelessConnectionError("--mode pair 必须同时提供 --pair-addr <IP:配对端口> 与 --pair-code <6位数字>")
        pair_out = adb.pair(args.pair_addr, args.pair_code)
        save_wireless_config(args.wireless_config, {"adb_path": adb_path})
        payload: Dict[str, Any] = {"status": "PAIRED", "detail": pair_out}
        if args.serial:
            serial = adb.connect()
            payload["connected_serial"] = serial
            payload["transport_type"] = adb.transport_type
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    serial = adb.connect()
    if args.mode == "doctor":
        report = adb.wireless_doctor(debug_dir=args.debug_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("overall_ok") else 1

    drift = adb.check_clock_drift()
    print(f"[ADB] 已连接设备 {serial} ({adb.transport_type}, {adb.screen_w}x{adb.screen_h}) | 时钟偏差 {drift:.1f}s")

    collector = JiuyifangCollector(
        adb=adb,
        ocr=ScreenOCR(),
        debug_dir=args.debug_dir,
        clean_phone=args.clean_phone,
        fetch_product_info=not args.no_fetch_product,
        download_mode=args.download_mode,
        allow_fake_ip=args.allow_fake_ip,
    )

    if args.mode == "inspect":
        info = collector.inspect_screen()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if args.mode == "cleanup-phone":
        verify_dirs = args.verify_dir or [
            os.path.join(PROJECT_ROOT, "workspace"),
            os.path.join(PROJECT_ROOT, "data", "raw_samples"),
        ]
        res = collector.cleanup_phone_weixin_mp4s(
            verify_dirs=verify_dirs,
            keep_latest=args.keep_latest,
            dry_run=not args.apply_cleanup,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.no_wake:
        adb.ensure_screen_awake(auto_wakeup=True)

    if args.mode == "clip-editor":
        dest_dir = args.output_dir or os.path.join(
            args.output_root, f"jiuyifang_{time.strftime('%Y%m%d_%H%M%S')}"
        )
        res = collector.collect_from_clip_editor(
            dest_dir=dest_dir,
            segments_spec=args.segments,
            product_url=args.product_url,
            source_account_tab=args.account_tab or "主号",
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    res = collector.collect_from_workbench(
        product_index=args.product_index,
        livestream_index=args.livestream_index,
        segments_spec=args.segments,
        output_root=args.output_root,
        skip_showcase=args.skip_showcase,
        account_policy=args.account_policy,
        account_tab=args.account_tab,
        target_sku=args.target_sku,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
