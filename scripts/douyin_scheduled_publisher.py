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
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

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

# 合规校验：润色后正文禁止出现价格数字或典型广告法极限词
PROHIBITED_COPY_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"[¥￥]\s*\d+", "含人民币价格符号"),
    (r"\d+(?:\.\d+)?\s*(?:元|块|折|米)", "含明确价格/折扣表述"),
    (r"(?:全网最|史上最|第一名|顶级|极致|绝对|100%|百分百|秒杀全网|包治|永久)", "含广告法极限/绝对化用语"),
)

def _default_adb_candidates() -> Tuple[str, ...]:
    env_adb = (os.environ.get("ADB_PATH") or "").strip()
    cands: List[str] = []
    if env_adb:
        cands.append(env_adb)
    which_adb = shutil.which("adb")
    if which_adb:
        cands.append(which_adb)
    home = Path.home()
    cands.extend(
        [
            str(home / "Downloads" / "Mobile Devices" / "one-sku-study" / "one-sku-study" / "platform-tools" / "adb.exe"),
            str(home / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / "adb.exe"),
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
    """生成次日（明天）错峰发布时间槽列表。"""
    if count <= 0:
        raise ValueError("count 必须 >= 1")
    slots = list(custom_slots) if custom_slots else list(RECOMMENDED_STAGGERED_SLOTS)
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


def find_exact_sku_node_in_xml(xml_text: str, sku_id: str) -> Optional[Dict[str, object]]:
    """在抖音「我的橱窗 / 选品车」UI 树中严格匹配精确 SKU（拒绝模糊错挂）。

    返回匹配到的商品节点信息（含标题、bounds 及左侧复选框点击坐标），未命中返回 None。
    """
    target_sku = normalize_sku_token(sku_id)
    if not target_sku:
        return None
    root = ET.fromstring(xml_text)
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip()
        if not txt or len(txt) < 4:
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if not b or (b[2] - b[0] <= 0 or b[3] - b[1] <= 0):
            continue
        norm_txt = normalize_sku_token(txt)
        # 严格边界匹配：避免 S265 误匹配 S26576
        if re.search(rf"(?<![A-Z0-9]){re.escape(target_sku)}(?![A-Z0-9])", norm_txt):
            x1, y1, x2, y2 = b
            # 商品卡片标题在右侧 [396..1058]，左侧单选圆圈中心位于 x≈70, y≈标题中心+100
            return {
                "title": txt,
                "bounds": [x1, y1, x2, y2],
                "checkbox_xy": [70, y1 + 125],
            }
    return None


def audit_publish_copy_compliance(title: str, desc: str) -> List[str]:
    """对抖音发布标题与润色后正文进行合规审计（禁止价格数字与极限词）。"""
    violations: List[str] = []
    combined = f"{title or ''}\n{desc or ''}"
    for pattern, label in PROHIBITED_COPY_PATTERNS:
        m = re.search(pattern, combined)
        if m:
            violations.append(f"{label}: 命中 {m.group(0)!r}")
    return violations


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


# ── ADB 实机控制器 ─────────────────────────────────────────────────────────────
class DouyinScheduledPublisher:
    """通过无线 ADB 驱动分身抖音完成定时发布或存草稿。"""

    def __init__(
        self,
        adb_path: str,
        serial: str,
        user_id: int = DEFAULT_DUAL_USER_ID,
        debug_dir: str = "output/douyin_schedule_debug",
    ) -> None:
        self.adb_path = adb_path
        self.serial = serial
        self.user_id = user_id
        self.debug_dir = Path(debug_dir)
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        self._ocr = None

    def _get_ocr(self):
        if self._ocr is None:
            from rapidocr_onnxruntime import RapidOCR

            self._ocr = RapidOCR()
        return self._ocr

    def adb(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.adb_path, "-s", self.serial, *args]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=check)

    def tap(self, x: int, y: int, wait: float = 1.5) -> None:
        self.adb("shell", "input", "tap", str(x), str(y))
        if wait > 0:
            time.sleep(wait)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350, wait: float = 0.8) -> None:
        self.adb("shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms))
        if wait > 0:
            time.sleep(wait)

    def screencap(self, filename: str) -> Path:
        local = self.debug_dir / filename
        # 写入 /data/local/tmp 而非 /sdcard，避免被 Android MediaStore 索引污染系统相册首位
        remote = "/data/local/tmp/_dy_pub_scr.png"
        self.adb("shell", "screencap", "-p", remote)
        self.adb("pull", remote, str(local))
        self.adb("shell", "rm", "-f", remote, check=False)
        return local

    def dump_xml(self, filename: str) -> str:
        local = self.debug_dir / filename
        remote = "/data/local/tmp/_dy_pub_ui.xml"
        self.adb("shell", "uiautomator", "dump", remote, check=False)
        res = self.adb("pull", remote, str(local), check=False)
        self.adb("shell", "rm", "-f", remote, check=False)
        if res.returncode != 0 or not local.exists():
            return ""
        return local.read_text(encoding="utf-8", errors="replace")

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
        self.adb("shell", cmd)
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

    def dial_schedule_picker(self, target_dt: _dt.datetime, out_png: str) -> Dict[str, object]:
        """在已打开的「发布时间（北京时区）」滚轮弹窗上闭环拨轮至精确目标时间并确认。"""
        import numpy as np
        from PIL import Image

        target_date = format_douyin_picker_date(target_dt)
        target_day = target_dt.day
        target_h = target_dt.hour
        target_m = target_dt.minute
        ocr = self._get_ocr()

        def read_once() -> Tuple[str, Optional[int], Optional[int]]:
            shot = self.screencap("_picker_step.png")
            im = Image.open(shot).convert("RGB")
            res, _ = ocr(np.array(im.crop((0, 1520, 1080, 2140))))
            return parse_picker_ocr_boxes(res or [], crop_y_offset=1520)

        def nudge(x: int, cur: int, tgt: int) -> None:
            diff = tgt - cur
            if diff == 0:
                return
            rows = min(abs(diff), 4)
            dy = int(rows * 128)
            if diff > 0:
                self.swipe(x, 2050, x, 2050 - dy, duration_ms=650, wait=0.6)
            else:
                self.swipe(x, 1630, x, 1630 + dy, duration_ms=650, wait=0.6)

        matched = False
        last_seen: Tuple[str, Optional[int], Optional[int]] = ("", None, None)
        for _ in range(20):
            d, h, m = read_once()
            last_seen = (d, h, m)
            if d and h is not None and m is not None:
                if target_date in d and h == target_h and m == target_m:
                    matched = True
                    break
                m_day = re.search(r"(\d+)日", d)
                if m_day and int(m_day.group(1)) != target_day:
                    nudge(240, int(m_day.group(1)), target_day)
                    continue
                if h != target_h:
                    nudge(540, h, target_h)
                if m != target_m:
                    nudge(840, m, target_m)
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


def resolve_adb_binary(explicit: str = "") -> str:
    if explicit and Path(explicit).exists():
        return explicit
    for cand in _default_adb_candidates():
        if cand == "adb" or Path(cand).exists():
            return cand
    return "adb"


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="分身抖音（User 999）定时发布 / 草稿箱原子工具")
    p.add_argument("--plan-slots", type=int, default=0, help="仅打印次日错峰发布时间槽 JSON（例如 3）")
    p.add_argument("--slots", type=str, default="", help="自定义逗号分隔时间槽，默认 11:45,17:35,20:20")
    p.add_argument("--adb", type=str, default="", help="adb.exe 路径")
    p.add_argument("--serial", type=str, default="", help="目标无线 ADB 序列号（如 192.168.1.100:5555）")
    p.add_argument("--user", type=int, default=DEFAULT_DUAL_USER_ID, help="Android 用户 ID（MIUI 软件分身默认 999）")
    p.add_argument("--action", choices=("plan", "push-media", "dial-picker", "cleanup-media", "launch"), default="plan")
    p.add_argument("--video", type=str, default="", help="本地成片 .mp4 路径")
    p.add_argument("--cover", type=str, default="", help="本地 3:4 封面 .jpg 路径")
    p.add_argument("--tag", type=str, default="video", help="手机中转文件 ASCII 前缀")
    p.add_argument("--batch-id", default="", help="cleanup-media 必填：本次 push-media 返回的 batch_id")
    p.add_argument("--schedule-date", type=str, default="tomorrow", help="定时日期（tomorrow / YYYY-MM-DD / M月D日）")
    p.add_argument("--schedule-time", type=str, default="11:45", help="定时时间（HH:MM 北京时间）")
    p.add_argument("--out-png", type=str, default="scheduled_ready.png", help="确认截屏文件名")
    p.add_argument("--debug-dir", type=str, default="output/douyin_schedule_debug", help="调试截屏输出目录")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    custom_slots = [s.strip() for s in args.slots.split(",") if s.strip()] if args.slots else None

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
    )

    if args.action == "launch":
        pub.launch_cloned_douyin()
        print(json.dumps({"status": "OK", "action": "launch", "user_id": args.user}, ensure_ascii=False))
        return 0

    if args.action == "push-media":
        batch_id, rv, rc = pub.push_and_scan_media(Path(args.video), Path(args.cover), tag=args.tag)
        print(json.dumps({"status": "OK", "batch_id": batch_id, "remote_video": rv, "remote_cover": rc}, ensure_ascii=False))
        return 0

    if args.action == "dial-picker":
        dt = resolve_schedule_datetime(args.schedule_date, args.schedule_time)
        res = pub.dial_schedule_picker(dt, out_png=args.out_png)
        print(json.dumps({"status": "OK", **res}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "cleanup-media":
        paths = pub.cleanup_remote_batch(args.batch_id)
        print(json.dumps({"status": "OK", "batch_id": args.batch_id, "cleaned_files": paths}, ensure_ascii=False))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
