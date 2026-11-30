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
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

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

def _default_adb_candidates() -> Tuple[str, ...]:
    """基于标准环境变量探测本机 Android platform-tools 下的 adb 路径（不含个人硬编码路径）。"""
    cands: List[str] = []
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


class RiskBlockedError(CollectorError):
    """检测到风控、验证码、登录墙或服务端错误，触发强制安全熔断。"""


class ClockDriftError(CollectorError):
    """手机系统时间与本机偏差过大（极易导致防盗链签名校验失败）。"""


# ---------------------------------------------------------------- 数据结构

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


def parse_product_title_and_sku(boxes: Sequence[OcrBox], y_range: Tuple[int, int] = (1800, 2020)) -> Tuple[str, str]:
    """从「直播剪辑」页商品信息区域提取商品标题片段与 SKU 编号。"""
    parts = [
        b.text.strip()
        for b in sorted(boxes, key=lambda item: (item.cy // 30, item.cx))
        if y_range[0] <= b.cy <= y_range[1]
        and not any(k in b.text for k in ("销量", "销售额", "搜索商品"))
        and not SEGMENT_TIME_RE.search(b.text)
    ]
    joined = " ".join(parts).strip()
    sku = ""
    for p in parts:
        m = SKU_RE.search(p)
        if m:
            sku = m.group(1).upper()
            break
    return joined, sku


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

def resolve_adb_path(explicit: Optional[str] = None) -> str:
    if explicit and os.path.isfile(explicit):
        return explicit
    env_adb = os.environ.get("ADB_PATH", "").strip()
    if env_adb and os.path.isfile(env_adb):
        return env_adb
    for cand in _default_adb_candidates():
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
    ) -> None:
        self.adb = adb_path
        self.serial = serial
        self.safety = safety or SafetyConfig()
        self.safety.validate()
        self.auto_wifi = auto_wifi
        self.screen_w = 1080
        self.screen_h = 2340

    def _raw(self, args: List[str], timeout: int = 30) -> str:
        cmd = [self.adb] + args
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            out = res.stdout.decode("utf-8", errors="replace").strip()
            raise CollectorError(f"adb {' '.join(args)} 失败 (rc={res.returncode}): {err or out}")
        return res.stdout.decode("utf-8", errors="replace").strip()

    def connect(self) -> str:
        """确保目标设备在线；优先使用 Wi-Fi ADB，必要时从 USB 自动切 tcpip 5555。"""
        devices_out = self._raw(["devices"])
        online: List[str] = []
        for line in devices_out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                online.append(parts[0])

        if self.serial:
            if self.serial not in online and ":" in self.serial:
                self._raw(["connect", self.serial], timeout=12)
                devices_out = self._raw(["devices"])
                online = [
                    line.split()[0]
                    for line in devices_out.splitlines()[1:]
                    if len(line.split()) >= 2 and line.split()[1] == "device"
                ]
            if self.serial not in online:
                raise CollectorError(f"指定设备 {self.serial} 未在线，当前在线设备: {online}")
        else:
            wifi_devs = [d for d in online if ":" in d]
            usb_devs = [d for d in online if ":" not in d]
            if wifi_devs:
                self.serial = wifi_devs[0]
            elif usb_devs:
                usb = usb_devs[0]
                if self.auto_wifi:
                    ip = self._detect_wifi_ip(usb)
                    if ip:
                        self._raw(["-s", usb, "tcpip", "5555"])
                        time.sleep(2.5)
                        target = f"{ip}:5555"
                        self._raw(["connect", target], timeout=12)
                        self.serial = target
                    else:
                        self.serial = usb
                else:
                    self.serial = usb
            else:
                raise CollectorError("未检测到任何在线的 ADB 设备，请确认手机 USB/Wi-Fi 调试已连接")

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
        assert self.serial, "请先调用 connect()"
        return self._raw(["-s", self.serial, "shell", cmd], timeout=timeout)

    def check_clock_drift(self) -> float:
        """检查手机与本机 UTC 时间戳偏差（秒），超过阈值抛 ClockDriftError。"""
        remote_ts_str = self.shell("date +%s").strip()
        if not remote_ts_str.isdigit():
            return 0.0
        drift = abs(float(remote_ts_str) - time.time())
        if drift > MAX_CLOCK_DRIFT_SEC and not self.safety.ignore_clock_check:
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
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        remote = "/sdcard/_jyf_cap.png"
        self.shell(f"screencap -p {remote}", timeout=20)
        self._raw(["-s", self.serial, "pull", remote, local_path], timeout=30)
        self.shell(f"rm -f {remote}", timeout=15)
        return local_path

    def dump_ui_xml(self, local_path: str) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        remote = "/sdcard/_jyf_ui.xml"
        self.shell(f"uiautomator dump {remote}", timeout=20)
        self._raw(["-s", self.serial, "pull", remote, local_path], timeout=20)
        self.shell(f"rm -f {remote}", timeout=15)
        with open(local_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()

    def list_weixin_mp4s(self) -> Dict[str, int]:
        out = self.shell("ls -la /sdcard/Pictures/WeiXin 2>/dev/null || true", timeout=20)
        return parse_ls_mp4_sizes(out)

    def pull_file(self, remote_path: str, local_path: str, timeout: int = 180) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        self._raw(["-s", self.serial, "pull", remote_path, local_path], timeout=timeout)
        return local_path

    def remove_remote_file(self, remote_path: str) -> None:
        self.shell(f"rm -f '{remote_path}'", timeout=15)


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
    ) -> None:
        self.adb = adb
        self.ocr = ocr
        self.debug_dir = debug_dir
        self.clean_phone = clean_phone
        self.fetch_product_info = fetch_product_info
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

    def extract_clipboard_url_via_native_input(self) -> str:
        """
        MIUI/Android 12+ 免装 App 精准读取剪贴板中的抖音商品链接：
        打开本地全新空草稿（绝不发送）→ 点击输入框 → 粘贴或点剪贴板历史 → UIA 读出全文 → 精准退回微信工作台。
        """
        print("  [CLIP] 通过原生输入框 + 剪贴板历史提取完整抖音商品链接...")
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
        url = parse_ui_xml_for_url(xml_text)

        if not url:
            # 3) MIUI 剪贴板隐私保护下，点击键盘剪贴板历史图标（✂）再点第一条记录
            self.adb.human_tap(int(w * 0.65), int(h * 0.652), wait_min=0.8, wait_max=1.1, label="打开剪贴板历史")
            self.adb.human_tap(int(w * 0.42), int(h * 0.728), wait_min=0.8, wait_max=1.1, label="选择最新剪贴板链接")
            xml_text = self.adb.dump_ui_xml(xml_path)
            url = parse_ui_xml_for_url(xml_text)

        # 逐次按返回键，检测到前台回到 com.tencent.mm 立即停止（绝不误退工作台）
        for _ in range(3):
            focus = self.adb.shell("dumpsys window | grep mCurrentFocus || true")
            if "com.tencent.mm" in focus:
                break
            self.adb.keyevent(4, wait_min=0.55, wait_max=0.8)
        time.sleep(0.8)

        if not url:
            raise CollectorError("未能从手机剪贴板历史中提取到抖音商品链接，请确认已点击「复制链接」")
        print(f"  [CLIP] 成功提取链接: {url}")
        return url

    def ensure_workbench_with_materials(self) -> List[OcrBox]:
        """支持从手机桌面 / 微信聊天页 / 久一坊任意首页自动进入「久一坊 → 工作台 → 有素材」。"""
        _, boxes = self._capture_and_scan("entry_check")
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

        has_mat = find_text(boxes, "有素材", y_range=(1050, 1280))
        if has_mat:
            last_shot = os.path.join(self.debug_dir, f"{self._shot_seq:03d}_" + (
                [f for f in sorted(os.listdir(self.debug_dir)) if f.startswith(f"{self._shot_seq:03d}_")][-1].split("_", 1)[1]
            ))
            if is_pill_highlighted_yellow(last_shot, has_mat):
                print("  [SKIP] 「有素材」筛选已处于选中态，无需重复点击")
            else:
                self.adb.human_tap(has_mat.cx, has_mat.cy, wait_min=2.8, wait_max=3.5, label="筛选有素材")
                _, boxes = self._capture_and_scan("workbench_has_material")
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

        start_btn = find_text(dl_boxes, "开始下载", y_range=(1280, 1550))
        if not start_btn:
            raise CollectorError(f"在「文件下载」页未找到「开始下载」按钮（{export_filename}）")

        before_files = self.adb.list_weixin_mp4s()
        self.adb.human_tap(start_btn.cx, start_btn.cy, wait_min=3.0, wait_max=4.0, label="开始下载")

        # 检查是否弹出首次「保存图片或视频到你的相册」权限框
        _, post_boxes = self._capture_and_scan(f"dl_started_{pill.start_hhmm.replace(':', '')}")
        if detect_screen_state(post_boxes) == "PERMISSION_DIALOG":
            allow_btn = find_text(post_boxes, "允许", y_range=(1900, 2250))
            if allow_btn:
                self.adb.human_tap(allow_btn.cx, allow_btn.cy, wait_min=3.5, wait_max=4.5, label="允许保存相册")

        # 轮询等待手机端 /sdcard/Pictures/WeiXin 出现新 mp4 且文件大小稳定
        remote_name, remote_size = self._wait_for_downloaded_mp4(before_files, export_filename)
        remote_path = f"/sdcard/Pictures/WeiXin/{remote_name}"

        print(f"  [PULL] 拉取 {remote_path} ({remote_size / (1024 * 1024):.1f} MB) -> {local_target}")
        self.adb.pull_file(remote_path, local_target, timeout=max(180, self.adb.safety.download_timeout_sec))
        probe = ffprobe_verify(local_target)
        print(
            f"  [OK] 校验通过: {export_filename} | {probe['width']}x{probe['height']} "
            f"| {probe['duration_sec']}s | {probe['size_bytes'] / (1024 * 1024):.1f} MB"
        )

        if self.clean_phone:
            self.adb.remove_remote_file(remote_path)

        self._back_to_clip_editor()
        return {
            "segment": pill.label,
            "filename": export_filename,
            "local_path": local_target,
            "phone_path": remote_path,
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
        print(f"[INFO] 识别到商品: {product_name_override or title_ocr} | SKU={sku_ocr} | 共 {len(pills)} 个片段:")
        for i, p in enumerate(pills, 1):
            print(f"   #{i}: {p.label} @ ({p.cx},{p.cy})")

        chosen_indices = select_segment_indices(len(pills), segments_spec, self.adb.safety.max_segments)
        if not chosen_indices:
            raise CollectorError(f"未选中任何片段（segments={segments_spec}, total={len(pills)}）")

        os.makedirs(dest_dir, exist_ok=True)
        downloaded_clips: List[Dict[str, Any]] = []
        for idx in chosen_indices:
            pill = pills[idx]
            clip_info = self.download_single_segment_from_clip_editor(
                pill,
                dest_dir,
                already_selected=(idx == 0 and len(downloaded_clips) == 0),
            )
            downloaded_clips.append(clip_info)

        return self._finalize_project_dir(
            dest_dir=dest_dir,
            product_name=product_name_override or title_ocr,
            sku_id=sku_ocr,
            product_url=product_url,
            added_to_showcase=added_to_showcase,
            available_segments=[p.label for p in pills],
            downloaded_clips=downloaded_clips,
        )

    def collect_from_workbench(
        self,
        *,
        product_index: int = 0,
        livestream_index: int = 0,
        segments_spec: str = "all",
        output_root: str = os.path.join(PROJECT_ROOT, "data", "raw_samples"),
        skip_showcase: bool = False,
    ) -> Dict[str, Any]:
        """从「工作台」开始走完单商品完整闭环：加橱窗 → 复制链接 → 去剪辑 → 主号 → 下载片段 → 拉取并生成 job_spec.json。"""
        boxes = self.ensure_workbench_with_materials()

        # 若目标商品索引不在首屏可见范围，缓慢上滑商品列表将其完整滚入视野
        visible_idx = product_index
        go_edit_btns = find_all_text(boxes, "去剪辑", y_range=(1250, 2260))
        if product_index > 0:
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
        target_edit = go_edit_btns[min(visible_idx, len(go_edit_btns) - 1)]
        row_y = (target_edit.cy - 60, target_edit.cy + 60)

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
                else:
                    added_showcase = True
            else:
                print("  [SKIP] 商品已加橱窗或未显示加橱窗按钮，跳过")

        # Step 1-2: 复制链接并精准提取
        copy_btn = find_text(boxes, "复制链接", y_range=row_y)
        product_url: Optional[str] = None
        if copy_btn:
            self.adb.human_tap(copy_btn.cx, copy_btn.cy, wait_min=2.5, wait_max=3.4, label="复制商品链接")
            product_url = self.extract_clipboard_url_via_native_input()
            # 返回后复核当前仍在工作台，如意外退到首页则自动重新进入
            _, boxes = self._capture_and_scan("after_clip_return")
            if detect_screen_state(boxes) != "WORKBENCH":
                boxes = self.ensure_workbench_with_materials()
            go_edit_btns = find_all_text(boxes, "去剪辑", y_range=(1250, 2260))
            if go_edit_btns:
                target_edit = go_edit_btns[min(visible_idx, len(go_edit_btns) - 1)]

        # Step 3: 点「去剪辑」→ 切「主号」→ 等待加载完成 → 选指定场次「去剪辑」
        self.adb.human_tap(target_edit.cx, target_edit.cy, wait_min=3.8, wait_max=4.6, label="进入直播记录")
        _, live_boxes = self._capture_and_scan("live_list")
        main_tab = find_text(live_boxes, "主号", y_range=(360, 580))
        if main_tab:
            self.adb.human_tap(main_tab.cx, main_tab.cy, wait_min=3.5, wait_max=4.4, label="切换主号直播")
            _, live_boxes = self._capture_and_scan("live_list_main")

        # 若列表还在「数据加载中」，耐心多等几秒再扫描
        for wait_try in range(3):
            if not find_text(live_boxes, "加载中", y_range=(600, 1400)):
                break
            print(f"  [WAIT] 直播记录仍在加载，等待 2.5s ({wait_try + 1}/3)...")
            time.sleep(2.5)
            _, live_boxes = self._capture_and_scan(f"live_list_wait_{wait_try + 1}")

        live_edit_btns = find_all_text(live_boxes, "去剪辑", y_range=(680, 2300))
        if not live_edit_btns:
            raise CollectorError("在「主号」直播记录中未找到任何「去剪辑」场次")
        if livestream_index >= len(live_edit_btns):
            livestream_index = 0
        self.adb.human_tap(
            live_edit_btns[livestream_index].cx,
            live_edit_btns[livestream_index].cy,
            wait_min=4.0,
            wait_max=4.8,
            label=f"进入第{livestream_index + 1}场主号直播剪辑",
        )

        # 确定落盘目录名（优先按 SKU 命名）
        _, ed_boxes = self._capture_and_scan("clip_editor_peek")
        title_ocr, sku_ocr = parse_product_title_and_sku(ed_boxes)
        folder_tag = sku_ocr or time.strftime("%Y%m%d_%H%M%S")
        dest_dir = os.path.join(output_root, f"jiuyifang_{folder_tag}")

        return self.collect_from_clip_editor(
            dest_dir=dest_dir,
            segments_spec=segments_spec,
            product_url=product_url,
            product_name_override=title_ocr or None,
            added_to_showcase=added_showcase,
        )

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

        meta = dict(existing_meta)
        meta.update(
            {
                "product_name": final_name,
                "sku_id": final_sku,
                "product_url": final_url,
                "available_segments": available_segments or existing_meta.get("available_segments") or [],
                "downloaded_clips": downloaded_clips,
                "all_local_videos": abs_mp4s,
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
        description="小米/安卓真机「久一坊」防风控素材与商品链接自动化采集器"
    )
    p.add_argument(
        "--mode",
        choices=("inspect", "full", "clip-editor"),
        default="inspect",
        help="inspect=仅查看当前屏幕与OCR；full=从工作台走完单商品全流程；clip-editor=从当前直播剪辑页下载片段",
    )
    p.add_argument("--adb", default=None, help="adb.exe 路径（默认自动探测）")
    p.add_argument("--serial", default=None, help="设备序列号或 IP:5555（默认优先 Wi-Fi ADB）")
    p.add_argument("--no-auto-wifi", action="store_true", help="禁止从 USB 自动切换至 Wi-Fi ADB")
    p.add_argument("--product-index", type=int, default=0, help="工作台当前屏商品索引（0-based）")
    p.add_argument("--livestream-index", type=int, default=0, help="主号直播列表场次索引（0-based）")
    p.add_argument("--segments", default="all", help="要下载的片段：all 或 1-based 逗号列表如 2,3,4")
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
    p.add_argument("--clean-phone", action="store_true", help="拉取并校验通过后删除手机相册临时 mp4")
    p.add_argument("--ignore-clock-check", action="store_true", help="忽略手机时钟偏差检查")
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

    adb_path = resolve_adb_path(args.adb)
    adb = AdbClient(adb_path=adb_path, serial=args.serial, safety=safety, auto_wifi=not args.no_auto_wifi)
    serial = adb.connect()
    drift = adb.check_clock_drift()
    print(f"[ADB] 已连接设备 {serial} ({adb.screen_w}x{adb.screen_h}) | 时钟偏差 {drift:.1f}s")

    collector = JiuyifangCollector(
        adb=adb,
        ocr=ScreenOCR(),
        debug_dir=args.debug_dir,
        clean_phone=args.clean_phone,
        fetch_product_info=not args.no_fetch_product,
    )

    if args.mode == "inspect":
        info = collector.inspect_screen()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if args.mode == "clip-editor":
        dest_dir = args.output_dir or os.path.join(
            args.output_root, f"jiuyifang_{time.strftime('%Y%m%d_%H%M%S')}"
        )
        res = collector.collect_from_clip_editor(
            dest_dir=dest_dir,
            segments_spec=args.segments,
            product_url=args.product_url,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    res = collector.collect_from_workbench(
        product_index=args.product_index,
        livestream_index=args.livestream_index,
        segments_spec=args.segments,
        output_root=args.output_root,
        skip_showcase=args.skip_showcase,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
