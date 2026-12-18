#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
import_douyin_exports.py - 抖音官方后台 5 表导出零风控导入器（V4.4）
====================================================================
纯离线解析抖音官方三个后台原生导出的 5 份表格（`.xlsx`，缺省回退 `.csv`）：

  1. 创作者中心 · 单条作品明细（16 列）
  2. 电商罗盘 · 达人版 · 作品列表明细（14+ 列，含可选配置指标列）
  3. 巨量百应 · 联盟订单明细（67 列）
  4. 创作者中心 · 近 7 天短视频日趋势（10 列）
  5. 创作者中心 · 近 7 天粉丝日趋势（6 列）

并可选解析两份纯文本快照（`compass_video_review_text.txt` /
`creator_datacenter_text.txt`），合并去重后输出
`account_analytics_diagnostician.py` 可直接消费的 V4.4 标准 JSON。

CLI:
  python scripts/import_douyin_exports.py --export-dir <dir> --output <json> \
      [--mode ecommerce|ip] [--diagnose-out-md <md>] [--guidance-out <json>]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timezone, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

SCHEMA_VERSION = "v4.4"
OBSERVATION_SCHEMA_VERSION = "v1"

# ---------------------------------------------------------------- 表头别名

CREATOR_VIDEO_FIELDS: Dict[str, Tuple[str, ...]] = {
    "title": ("作品名称", "作品标题", "视频标题", "标题"),
    "published_at": ("发布时间", "发布日期", "发布时间(北京时间)"),
    "genre": ("体裁", "作品类型", "视频类型"),
    "audit_status": ("审核状态", "状态"),
    "plays": ("播放量", "播放次数", "播放"),
    "completion_rate": ("完播率",),
    "completion_5s_rate": ("5s完播率", "5秒完播率"),
    "cover_ctr": ("封面点击率", "封面曝光点击率"),
    "bounce_2s_rate": ("2s跳出率", "2秒跳出率"),
    "avg_watch_sec": ("平均播放时长", "平均观看时长", "平均播放时长(s)"),
    "likes": ("点赞量", "点赞数"),
    "shares": ("分享量", "分享数", "转发量"),
    "comments": ("评论量", "评论数"),
    "saves": ("收藏量", "收藏数"),
    "profile_visits": ("主页访问量", "主页访问次数"),
    "net_fans": ("粉丝增量", "涨粉量", "净增粉"),
}

COMPASS_VIDEO_FIELDS: Dict[str, Tuple[str, ...]] = {
    "title": ("作品标题", "作品名称", "视频标题"),
    "video_id": ("作品ID", "视频ID", "item_id"),
    "play_url": ("播放链接", "作品链接"),
    "published_at": ("发布时间", "发布日期"),
    "work_type": ("作品类型", "体裁"),
    "author_nickname": ("达人昵称", "作者昵称", "昵称"),
    "author_douyin_id": ("达人抖音号", "抖音号"),
    "duration_sec": ("作品时长", "视频时长", "时长"),
    "direct_gmv": ("直接成交金额", "直接成交额"),
    "direct_orders": ("成交订单数", "成交订单量"),
    "drainage_gmv": ("引流成交金额", "引流成交额"),
    "compass_views": ("观看次数", "观看量"),
    "live_drainage_gmv": ("引流直播间成交金额",),
    "live_drainage_views": ("引流直播间观看次数",),
    "product_exposure": ("商品曝光次数",),
    "product_clicks": ("商品点击次数",),
    "product_ctr": ("商品点击率", "商品曝光点击率"),
    "click_to_pay_cvr": ("商品点击支付转化率", "点击支付转化率"),
    "conversion_rate": ("成交转化率",),
    "gpm": ("GPM", "千次观看成交金额"),
}

BUYIN_ORDER_FIELDS: Dict[str, Tuple[str, ...]] = {
    "sub_order_id": ("子订单id", "子订单号", "子单号", "子单id", "子订单编号", "订单明细id"),
    "order_id": ("订单id", "订单号", "主订单号", "父订单号"),
    "product_id": ("商品id", "商品编号"),
    "title": ("商品名称", "商品标题"),
    "status_raw": ("订单状态",),
    "status_updated_at": ("状态更新时间", "订单状态更新时间", "退款时间", "售后完成时间"),
    "author_nickname": ("达人昵称",),
    "author_douyin_id": ("达人抖音号",),
    "gmv": ("成交金额", "计佣金额"),
    "actual_paid_amount": ("实付金额", "实际支付金额", "订单实付金额"),
    "commission_rate": ("佣金率",),
    "commission": ("预估总佣金收入", "总佣金", "预估佣金收入"),
    "agency_commission": ("预估佣金收入-机构",),
    "talent_commission": ("预估佣金收入-达人(税前)",),
    "settle_amount": ("结算金额",),
    "personal_settled_commission": ("个人已结算佣金", "已结算佣金"),
    "paid_at": ("订单支付时间", "付款时间", "订单时间"),
    "traffic_sub_source": ("流量细分来源", "流量细分渠道"),
    "traffic_source": ("流量来源", "流量渠道"),
    "order_type": ("订单类型",),
    "platform_subsidy": ("平台补贴",),
    "pay_subsidy": ("支付补贴",),
    "product_quantity": ("商品数量",),
}

WORKS_7D_FIELDS: Dict[str, Tuple[str, ...]] = {
    "date": ("日期",),
    "publish_count": ("投稿量", "发布量"),
    "total_plays": ("总播放量",),
    "total_likes": ("总点赞量",),
    "total_shares": ("总分享量",),
    "total_comments": ("总评论量",),
    "completion_5s_rate": ("5秒完播率", "5s完播率"),
    "bounce_2s_rate": ("2秒跳出率", "2s跳出率"),
    "cover_ctr": ("封面点击率",),
    "avg_watch_sec": ("平均播放时长", "平均观看时长"),
}

FANS_7D_FIELDS: Dict[str, Tuple[str, ...]] = {
    "date": ("日期",),
    "total_followers": ("总粉丝量", "粉丝总量"),
    "net_fans": ("粉丝净增", "净增粉丝"),
    "new_fans": ("吸粉量", "新增粉丝"),
    "lost_fans": ("脱粉量", "取关量"),
    "revisit_fans": ("回访粉丝量",),
}

# ---------------------------------------------------------------- 文件嗅探

FILE_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("creator_videos", (r"creator_per_video", r"作品列表导出", r"单条作品")),
    ("compass_videos", (r"compass_videos", r"全部视频")),
    ("buyin_orders", (r"buyin_orders", r"联盟订单")),
    ("creator_works_7d", (r"creator_works_7d", r"短视频全量指标")),
    ("creator_fans_7d", (r"creator_fans_7d", r"粉丝全量指标")),
)

TEXT_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("compass_review_text", (r"^compass_video_review_text\.txt$",)),
    ("creator_overview_text", (r"^creator_datacenter_text\.txt$",)),
)

HEADER_SIGNATURES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("creator_videos", ("作品名称", "播放量", "5s完播率")),
    ("compass_videos", ("作品标题", "作品id", "观看次数")),
    ("buyin_orders", ("订单id", "佣金率", "订单状态")),
    ("creator_works_7d", ("日期", "投稿量", "总播放量")),
    ("creator_fans_7d", ("日期", "总粉丝量", "粉丝净增")),
)

SKU_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,3}\d{4,6})(?![A-Za-z0-9])")
HASHTAG_RE = re.compile(r"#[^\s#]+")

CATEGORY_RULES: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("男装", "男士"), "男装"),
    (("雪地靴",), "雪地靴"),
    (("靴",), "女鞋"),
    (("羽绒服", "鹅绒服", "鸭绒", "羽绒"), "羽绒服"),
    (("大衣",), "大衣"),
    (("打底衫",), "打底衫"),
    (("针织", "毛衣", "开衫"), "针织"),
    (("阔腿裤", "裤"), "裤装"),
    (("外套",), "外套"),
)


# ---------------------------------------------------------------- 基础解析

def _norm_header(value: Any) -> str:
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", "", s).lower()


def _norm_title(value: Any) -> str:
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", " ", s).strip()


def _title_prefix(value: Any, n: int = 16) -> str:
    return _norm_title(value)[:n]


def _titles_compatible(a: Any, b: Any) -> bool:
    ta, tb = _norm_title(a), _norm_title(b)
    if not ta or not tb:
        return True
    if ta == tb:
        return True
    n = min(len(ta), len(tb), 16)
    if n >= 8 and ta[:n] == tb[:n]:
        return True
    return len(ta) >= 12 and len(tb) >= 12 and (ta[:12] in tb or tb[:12] in ta)


def _finite_or_none(value: Any) -> Optional[float]:
    """把任意输入转成有限浮点；NaN/Inf/非数值统一返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def parse_number(value: Any) -> Optional[float]:
    """解析数字/货币/百分数：`¥1,234.5`、`50%`、`1.2万`；占位符返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    s = str(value).strip()
    if not s or s in ("-", "--", "—", "–", "N/A", "n/a", "无", "/"):
        return None
    s = s.replace(",", "").replace("，", "")
    for token in ("¥", "￥", "元", " ", "\u00a0"):
        s = s.replace(token, "")
    scale = 1.0
    if s.endswith("万"):
        scale, s = 10000.0, s[:-1]
    elif s.endswith("亿"):
        scale, s = 1e8, s[:-1]
    pct = s.endswith("%")
    if pct:
        s = s[:-1]
    try:
        num = float(s)
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    if pct:
        num = num / 100.0
    return num * scale


def parse_rate(value: Any) -> Optional[float]:
    """解析比率：小数（`0.500000`）与百分数（`50%`）统一归一到 0~1。"""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s or s in ("-", "--", "—", "–", "N/A", "n/a"):
            return None
        if "%" in s:
            return parse_number(s)
    num = parse_number(value)
    if num is None:
        return None
    if num > 1.0:
        return num / 100.0
    return num


def parse_duration(value: Any) -> Optional[float]:
    """解析时长：`7.3s`、`1:05`、`46`。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    s = str(value).strip().replace(" ", "")
    if not s or s in ("-", "--", "—", "N/A"):
        return None
    s = s.replace("秒", "s").replace("分", ":")
    if s.endswith("s"):
        s = s[:-1]
    if ":" in s:
        try:
            total = 0.0
            for part in s.split(":"):
                total = total * 60.0 + float(part)
            if not math.isfinite(total):
                return None
            return total
        except ValueError:
            return None
    try:
        num = float(s)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def parse_datetime_minute(value: Any) -> Optional[str]:
    """统一到 `YYYY-MM-DD HH:MM`（仅日期时保留 `YYYY-MM-DD`）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    if not s or s in ("-", "--", "—", "N/A"):
        return None
    m = re.match(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2}))?", s)
    if not m:
        return None
    y, mo, d, hh, mm = m.groups()
    base = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
    if hh is None:
        return base
    return f"{base} {int(hh):02d}:{mm}"


def extract_hashtags(title: Any) -> List[str]:
    out: List[str] = []
    for tag in HASHTAG_RE.findall(str(title or "")):
        if tag not in out:
            out.append(tag)
    return out


def extract_sku(text: Any) -> Optional[str]:
    """仅提取标题/商品名称中显式出现的规范 SKU 码（如 `YR26199` / `B0807`）。"""
    matches = SKU_RE.findall(str(text or ""))
    if not matches:
        return None
    return matches[-1].upper()


def coarse_category(title: Any) -> str:
    """仅依据标题中已有的明确品类词归入粗品类，不编造细分材质。"""
    s = str(title or "")
    for keywords, label in CATEGORY_RULES:
        if any(k in s for k in keywords):
            return label
    return ""


def normalize_order_status(raw: Any) -> str:
    """含 退/关闭/取消 → refunded，其余有效付款/收货/结算 → paid。"""
    s = str(raw or "")
    for token in ("退", "关闭", "取消"):
        if token in s:
            return "refunded"
    return "paid"


# ---------------------------------------------------------------- 读表

def _trim_row(row: Sequence[Any]) -> List[Any]:
    cells = list(row)
    while cells and (cells[-1] is None or str(cells[-1]).strip() == ""):
        cells.pop()
    return cells


def _read_xlsx_rows(path: str) -> List[List[Any]]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            if hasattr(ws, "reset_dimensions"):
                ws.reset_dimensions()
            rows = [_trim_row(r) for r in ws.iter_rows(values_only=True)]
            if any(any(c is not None and str(c).strip() for c in r) for r in rows):
                return rows
    finally:
        wb.close()
    return []


def _read_csv_rows(path: str) -> List[List[Any]]:
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            with open(path, "r", encoding=encoding, newline="") as f:
                return [_trim_row(r) for r in csv.reader(f)]
        except (UnicodeDecodeError, OSError):
            continue
    return []


def read_table(path: str) -> Tuple[List[Any], List[List[Any]]]:
    """读取 .xlsx / .csv，返回 (表头, 数据行)。"""
    ext = os.path.splitext(path)[1].lower()
    rows = _read_csv_rows(path) if ext == ".csv" else _read_xlsx_rows(path)
    rows = [r for r in rows if any(c is not None and str(c).strip() for c in r)]
    if not rows:
        return [], []
    header_idx = 0
    best = -1
    for i, r in enumerate(rows[:5]):
        filled = sum(1 for c in r if c is not None and str(c).strip())
        if filled > best:
            best, header_idx = filled, i
    return rows[header_idx], rows[header_idx + 1:]


def build_header_index(headers: Sequence[Any],
                       field_aliases: Dict[str, Tuple[str, ...]]) -> Dict[str, int]:
    """表头 → 规范字段索引：先精确匹配，再按最长别名做模糊包含容错。"""
    norm = [_norm_header(h) for h in headers]
    index: Dict[str, int] = {}
    used = set()
    for field, aliases in field_aliases.items():
        for alias in aliases:
            target = _norm_header(alias)
            for i, h in enumerate(norm):
                if i in used or not h:
                    continue
                if h == target:
                    index[field] = i
                    used.add(i)
                    break
            if field in index:
                break
    for field, aliases in field_aliases.items():
        if field in index:
            continue
        for alias in sorted(aliases, key=len, reverse=True):
            target = _norm_header(alias)
            if len(target) < 2:
                continue
            for i, h in enumerate(norm):
                if i in used or not h:
                    continue
                if target in h or h in target:
                    index[field] = i
                    used.add(i)
                    break
            if field in index:
                break
    return index


def _cell(row: Sequence[Any], idx: Optional[int]) -> Any:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _project(headers: Sequence[Any], rows: Iterable[Sequence[Any]],
             field_aliases: Dict[str, Tuple[str, ...]]) -> List[Dict[str, Any]]:
    index = build_header_index(headers, field_aliases)
    out: List[Dict[str, Any]] = []
    for row in rows:
        item = {field: _cell(row, index.get(field)) for field in field_aliases}
        if all(v is None or str(v).strip() == "" for v in item.values()):
            continue
        out.append(item)
    return out


# ---------------------------------------------------------------- 各表解析

def parse_creator_videos(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> List[Dict[str, Any]]:
    """创作者中心 · 单条作品明细。"""
    videos: List[Dict[str, Any]] = []
    for raw in _project(headers, rows, CREATOR_VIDEO_FIELDS):
        title = str(raw.get("title") or "").strip()
        published = parse_datetime_minute(raw.get("published_at"))
        if not title and not published:
            continue
        videos.append({
            "title": title,
            "published_at": published,
            "genre": str(raw.get("genre") or "").strip() or None,
            "audit_status": str(raw.get("audit_status") or "").strip() or None,
            "plays": parse_number(raw.get("plays")) or 0.0,
            "completion_rate": parse_rate(raw.get("completion_rate")),
            "completion_5s_rate": parse_rate(raw.get("completion_5s_rate")),
            "cover_ctr": parse_rate(raw.get("cover_ctr")),
            "bounce_2s_rate": parse_rate(raw.get("bounce_2s_rate")),
            "avg_watch_sec": parse_duration(raw.get("avg_watch_sec")),
            "likes": parse_number(raw.get("likes")) or 0.0,
            "shares": parse_number(raw.get("shares")) or 0.0,
            "comments": parse_number(raw.get("comments")) or 0.0,
            "saves": parse_number(raw.get("saves")) or 0.0,
            "profile_visits": parse_number(raw.get("profile_visits")) or 0.0,
            "net_fans": parse_number(raw.get("net_fans")) or 0.0,
            "hashtags": extract_hashtags(title),
            "sku": extract_sku(title),
            "category": coarse_category(title),
            "source": "creator_center",
            "snapshot_observations": [{
                "source": "creator_center", "observation_hours": None,
                "audit_status": str(raw.get("audit_status") or "").strip() or None,
                "plays": parse_number(raw.get("plays")),
                "likes": parse_number(raw.get("likes")),
                "shares": parse_number(raw.get("shares")),
                "comments": parse_number(raw.get("comments")),
                "saves": parse_number(raw.get("saves")),
                "profile_visits": parse_number(raw.get("profile_visits")),
                "source_rows": {"creator_center": True},
            }],
        })
    return videos


def parse_compass_videos(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> List[Dict[str, Any]]:
    """电商罗盘 · 达人版 · 作品列表明细。"""
    out: List[Dict[str, Any]] = []
    for raw in _project(headers, rows, COMPASS_VIDEO_FIELDS):
        title = str(raw.get("title") or "").strip()
        published = parse_datetime_minute(raw.get("published_at"))
        video_id = str(raw.get("video_id") or "").strip()
        if not title and not published and not video_id:
            continue
        item: Dict[str, Any] = {
            "title": title,
            "video_id": video_id or None,
            "play_url": str(raw.get("play_url") or "").strip() or None,
            "published_at": published,
            "work_type": str(raw.get("work_type") or "").strip() or None,
            "author_nickname": str(raw.get("author_nickname") or "").strip() or None,
            "author_douyin_id": str(raw.get("author_douyin_id") or "").strip() or None,
            "duration_sec": parse_duration(raw.get("duration_sec")),
            "direct_gmv": parse_number(raw.get("direct_gmv")) or 0.0,
            "direct_orders": parse_number(raw.get("direct_orders")) or 0.0,
            "drainage_gmv": parse_number(raw.get("drainage_gmv")) or 0.0,
            "compass_views": parse_number(raw.get("compass_views")) or 0.0,
            "live_drainage_gmv": parse_number(raw.get("live_drainage_gmv")) or 0.0,
            "live_drainage_views": parse_number(raw.get("live_drainage_views")) or 0.0,
            "source": "compass",
            "snapshot_observations": [{
                "source": "compass", "observation_hours": None,
                "video_id": video_id or None,
                "plays": parse_number(raw.get("compass_views")),
                "product_exposure": parse_number(raw.get("product_exposure")),
                "product_clicks": parse_number(raw.get("product_clicks")),
                "direct_gmv": parse_number(raw.get("direct_gmv")),
                "direct_orders": parse_number(raw.get("direct_orders")),
                "drainage_gmv": parse_number(raw.get("drainage_gmv")),
                "source_rows": {"compass": True},
            }],
        }
        for key in ("product_exposure", "product_clicks"):
            val = parse_number(raw.get(key))
            if val is not None:
                item[key] = val
        for key in ("product_ctr", "click_to_pay_cvr", "conversion_rate"):
            val = parse_rate(raw.get(key))
            if val is not None:
                item[key] = val
        gpm = parse_number(raw.get("gpm"))
        if gpm is not None:
            item["gpm"] = gpm
        out.append(item)
    return out


def parse_buyin_orders(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> List[Dict[str, Any]]:
    """巨量百应 · 联盟订单明细。"""
    out: List[Dict[str, Any]] = []
    seen = {}
    labels = {"合计", "总计", "汇总", "小计"}
    for raw in _project(headers, rows, BUYIN_ORDER_FIELDS):
        child = str(raw.get("sub_order_id") or "").strip()
        order_id = str(raw.get("order_id") or "").strip()
        title = str(raw.get("title") or "").strip()
        if any(v.rstrip("：:") in labels for v in (child, order_id, title, str(raw.get("product_id") or ""))):
            continue
        if not order_id and not child and not title:
            continue
        product_id = str(raw.get("product_id") or "").strip()
        key = child if child else ((order_id, product_id, title) if order_id else None)
        if key is not None and key in seen:
            if seen[key] == raw:
                continue
            if not child:
                raise ValueError(f"联盟订单身份歧义：缺少可靠子订单键 {order_id}")
        elif key is None:
            anonymous_signature = tuple(str(value or "").strip() for value in raw.values())
            if anonymous_signature in seen:
                raise ValueError("联盟订单身份歧义：重复记录缺少可靠订单键")
            seen[anonymous_signature] = raw
        if key is not None:
            seen[key] = raw
        status_raw = str(raw.get("status_raw") or "").strip()
        gmv = parse_number(raw.get("gmv"))
        out.append({
            "order_id": order_id or child or None,
            "sub_order_id": child or None,
            "product_id": str(raw.get("product_id") or "").strip() or None,
            "title": title,
            "sku": extract_sku(title),
            "category": coarse_category(title),
            "status": normalize_order_status(status_raw),
            "raw_status": status_raw or None,
            "gmv": gmv if gmv is not None else 0.0,
            "pay_amount": parse_number(raw.get("actual_paid_amount")),
            "actual_paid_amount": parse_number(raw.get("actual_paid_amount")),
            "price": gmv if gmv is not None else 0.0,
            "commission_rate": parse_rate(raw.get("commission_rate")),
            "commission": parse_number(raw.get("commission")),
            "agency_commission": parse_number(raw.get("agency_commission")),
            "talent_commission": parse_number(raw.get("talent_commission")),
            "settle_amount": parse_number(raw.get("settle_amount")),
            "estimated_settlement_amount": parse_number(raw.get("settle_amount")),
            "estimated_commission": parse_number(raw.get("commission")),
            "personal_settled_commission": parse_number(raw.get("personal_settled_commission")),
            "status_updated_at": parse_datetime_minute(raw.get("status_updated_at")),
            "paid_at": parse_datetime_minute(raw.get("paid_at")),
            "traffic_source": str(raw.get("traffic_source") or "").strip() or None,
            "traffic_sub_source": str(raw.get("traffic_sub_source") or "").strip() or None,
            "order_type": str(raw.get("order_type") or "").strip() or None,
            "platform_subsidy": parse_number(raw.get("platform_subsidy")) or 0.0,
            "pay_subsidy": parse_number(raw.get("pay_subsidy")) or 0.0,
            "product_quantity": parse_number(raw.get("product_quantity")) or 1.0,
            "author_nickname": str(raw.get("author_nickname") or "").strip() or None,
            "author_douyin_id": str(raw.get("author_douyin_id") or "").strip() or None,
            "source": "buyin",
        })
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    passthrough: List[Dict[str, Any]] = []
    for item in out:
        parent, child = str(item.get("order_id") or "").strip(), str(item.get("sub_order_id") or "").strip()
        if child:
            grouped.setdefault(child, []).append(item)
        else:
            passthrough.append(item)
    for versions in grouped.values():
        if len(versions) > 1 and all(not x.get("status_updated_at") for x in versions):
            signatures = {(x.get("gmv"), x.get("commission"), x.get("settle_amount"), x.get("actual_paid_amount")) for x in versions}
            if len(signatures) > 1:
                raise ValueError("联盟订单身份歧义：同一子订单存在冲突快照但无状态时间")
        versions.sort(key=lambda x: (str(x.get("status_updated_at") or ""),
                                     1 if x.get("status") == "refunded" else 0))
        passthrough.append(versions[-1])
    return passthrough


def parse_works_7d(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> List[Dict[str, Any]]:
    """创作者中心 · 近 7 天短视频日趋势。"""
    seen = {}
    for raw in _project(headers, rows, WORKS_7D_FIELDS):
        day = parse_datetime_minute(raw.get("date"))
        if not day or day.rstrip("：:") in {"合计", "总计", "汇总", "小计"}:
            continue
        day = day.split()[0]
        record = {
            "date": day,
            "publish_count": parse_number(raw.get("publish_count")) or 0.0,
            "total_plays": parse_number(raw.get("total_plays")) or 0.0,
            "total_likes": parse_number(raw.get("total_likes")) or 0.0,
            "total_shares": parse_number(raw.get("total_shares")) or 0.0,
            "total_comments": parse_number(raw.get("total_comments")) or 0.0,
            "completion_5s_rate": parse_rate(raw.get("completion_5s_rate")),
            "bounce_2s_rate": parse_rate(raw.get("bounce_2s_rate")),
            "cover_ctr": parse_rate(raw.get("cover_ctr")),
            "avg_watch_sec": parse_duration(raw.get("avg_watch_sec")),
        }
        if day in seen and seen[day] != record:
            raise ValueError(f"作品趋势同日数据冲突 {day}")
        seen[day] = record
    return sorted(seen.values(), key=lambda r: r["date"])


def parse_fans_7d(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> List[Dict[str, Any]]:
    """创作者中心 · 近 7 天粉丝日趋势。"""
    out: List[Dict[str, Any]] = []
    for raw in _project(headers, rows, FANS_7D_FIELDS):
        day = parse_datetime_minute(raw.get("date"))
        if not day:
            continue
        out.append({
            "date": day,
            "total_followers": parse_number(raw.get("total_followers")) or 0.0,
            "net_fans": parse_number(raw.get("net_fans")) or 0.0,
            "new_fans": parse_number(raw.get("new_fans")) or 0.0,
            "lost_fans": parse_number(raw.get("lost_fans")) or 0.0,
            "revisit_fans": parse_number(raw.get("revisit_fans")) or 0.0,
        })
    out.sort(key=lambda r: r["date"])
    return out


# ---------------------------------------------------------------- 5 表合并

def _video_from_compass_only(cv: Dict[str, Any]) -> Dict[str, Any]:
    title = cv.get("title") or ""
    return {
        "title": title,
        "published_at": cv.get("published_at"),
        "genre": cv.get("work_type"),
        "audit_status": None,
        "plays": cv.get("compass_views") or 0.0,
        "completion_rate": None,
        "completion_5s_rate": None,
        "cover_ctr": None,
        "bounce_2s_rate": None,
        "avg_watch_sec": None,
        "likes": 0.0,
        "shares": 0.0,
        "comments": 0.0,
        "saves": 0.0,
        "profile_visits": 0.0,
        "net_fans": 0.0,
        "hashtags": extract_hashtags(title),
        "sku": extract_sku(title),
        "category": coarse_category(title),
        "source": "compass_only",
        "snapshot_observations": cv.get("snapshot_observations", []),
        "video_id": cv.get("video_id"),
        "play_url": cv.get("play_url"),
        "work_type": cv.get("work_type"),
        "author_nickname": cv.get("author_nickname"),
        "author_douyin_id": cv.get("author_douyin_id"),
        "duration_sec": cv.get("duration_sec"),
        "direct_gmv": cv.get("direct_gmv") or 0.0,
        "direct_orders": cv.get("direct_orders") or 0.0,
        "drainage_gmv": cv.get("drainage_gmv") or 0.0,
        "compass_views": cv.get("compass_views") or 0.0,
        "live_drainage_gmv": cv.get("live_drainage_gmv") or 0.0,
        "live_drainage_views": cv.get("live_drainage_views") or 0.0,
    }


_COMPASS_CARRY_FIELDS: Tuple[str, ...] = (
    "video_id", "play_url", "work_type", "author_nickname", "author_douyin_id",
    "duration_sec", "direct_gmv", "direct_orders", "drainage_gmv", "compass_views",
    "live_drainage_gmv", "live_drainage_views", "product_exposure", "product_clicks",
    "product_ctr", "click_to_pay_cvr", "conversion_rate", "gpm",
)


def _apply_compass_fields(video: Dict[str, Any], compass: Dict[str, Any]) -> None:
    for key in _COMPASS_CARRY_FIELDS:
        val = compass.get(key)
        if val is not None:
            video[key] = val
    for key in ("direct_gmv", "direct_orders", "drainage_gmv", "compass_views",
                "live_drainage_gmv", "live_drainage_views"):
        if video.get(key) is None:
            video[key] = 0.0


def _title_bigrams(value: Any) -> set:
    s = _norm_title(value)
    s = HASHTAG_RE.sub(" ", s)
    for token in ("CONCISETXM", "【唐小木】", "唐小木"):
        s = s.replace(token, " ")
    s = re.sub(r"[A-Za-z]+\d+", " ", s)
    s = re.sub(r"\d+(?:\.\d+)?\s*(?:g|cm|斤|码|kg|ml)", " ", s)
    s = re.sub(r"\d+", " ", s)
    s = re.sub(r"[\s\W_]+", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def backfill_video_prices(videos: List[Dict[str, Any]],
                          orders: List[Dict[str, Any]]) -> int:
    """用百应订单的 SKU/强标题匹配回填视频参考单价（仅补缺失，绝不覆盖已有值）。"""
    if not videos or not orders:
        return 0

    sku_prices: Dict[str, float] = {}
    for o in orders:
        sku = str(o.get("sku") or "").strip().upper()
        if not sku:
            continue
        quantity = o.get("product_quantity") or 1
        try:
            unit = float(o.get("gmv") or 0.0) / max(float(quantity), 1.0)
        except (TypeError, ValueError):
            continue
        if unit > 0:
            sku_prices[sku] = max(sku_prices.get(sku, 0.0), unit)

    priced_orders: List[Tuple[set, float]] = []
    category_prices: Dict[str, set] = {}
    for o in orders:
        gmv = o.get("gmv") or 0.0
        grams = _title_bigrams(o.get("title"))
        if gmv and grams:
            priced_orders.append((grams, float(gmv)))
        cat = str(o.get("category") or "")
        if cat and gmv:
            category_prices.setdefault(cat, set()).add(round(float(gmv), 2))

    filled = 0
    for video in videos:
        if video.get("price"):
            continue
        price = None
        sku = str(video.get("sku") or "").strip().upper()
        if sku and sku in sku_prices:
            price = sku_prices[sku]
        elif priced_orders:
            scored = []
            for grams, gmv in priced_orders:
                if not grams:
                    continue
                inter = len(grams & _title_bigrams(video.get("title")))
                scored.append((inter / len(grams), gmv))
            scored.sort(key=lambda x: x[0], reverse=True)
            if scored and scored[0][0] >= 0.6:
                runner_up = scored[1][0] if len(scored) > 1 else 0.0
                if scored[0][0] >= runner_up * 1.5:
                    price = scored[0][1]
        if price is None:
            cat = str(video.get("category") or "")
            candidates = category_prices.get(cat) or set()
            if len(candidates) == 1:
                price = next(iter(candidates))
        if price:
            video["price"] = round(float(price), 2)
            filled += 1
    return filled


def merge_creator_and_compass(creator_videos: List[Dict[str, Any]],
                              compass_videos: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """按「发布时间精确到分钟 + 标题前缀归一化」合并两表，补全罗盘维度字段。"""
    warnings: List[str] = []
    if not creator_videos:
        if compass_videos:
            warnings.append("缺少创作者中心单条作品明细，已改用罗盘作品表作为视频主表")
        return [_video_from_compass_only(cv) for cv in compass_videos], warnings

    index: Dict[Tuple[Optional[str], str], List[int]] = {}
    for pos, cv in enumerate(compass_videos):
        key = (cv.get("published_at"), _title_prefix(cv.get("title")))
        index.setdefault(key, []).append(pos)
    used = set()
    merged: List[Dict[str, Any]] = []
    unmatched_creator = 0
    for video in creator_videos:
        minute = video.get("published_at")
        prefix = _title_prefix(video.get("title"))
        match_pos = None
        for pos in index.get((minute, prefix), []):
            if pos not in used:
                match_pos = pos
                break
        if match_pos is None:
            for pos, cand in enumerate(compass_videos):
                if pos in used or cand.get("published_at") != minute:
                    continue
                if _titles_compatible(video.get("title"), cand.get("title")):
                    match_pos = pos
                    break
        if match_pos is None:
            unmatched_creator += 1
            warnings.append(
                "创作者中心作品未匹配到罗盘明细："
                f"{video.get('published_at') or '-'} {str(video.get('title') or '')[:24]}")
        else:
            used.add(match_pos)
            video["snapshot_observations"].extend(compass_videos[match_pos].get("snapshot_observations", []))
            _apply_compass_fields(video, compass_videos[match_pos])
        merged.append(video)

    unmatched_compass = [cv for pos, cv in enumerate(compass_videos) if pos not in used]
    if unmatched_compass:
        warnings.append(
            f"罗盘作品表有 {len(unmatched_compass)} 行未能按发布时间+标题前缀匹配创作者中心作品，已跳过")
    if unmatched_creator:
        warnings.append(f"创作者中心作品有 {unmatched_creator} 条未匹配到罗盘明细（已保留基础指标）")
    return merged, warnings


# ---------------------------------------------------------------- 文本快照

def _pct_line_after(lines: Sequence[str], label: str) -> Optional[float]:
    for i, line in enumerate(lines):
        if label in line:
            for j in range(i + 1, min(i + 6, len(lines))):
                m = re.match(r"^([\d.]+)\s*%$", lines[j])
                if m:
                    return round(float(m.group(1)) / 100.0, 6)
            return None
    return None


def _num_by_label(text: str, pattern: str) -> Optional[float]:
    m = re.search(pattern, text)
    if not m:
        return None
    return parse_number(m.group(1))


def _rate_by_label(text: str, pattern: str) -> Optional[float]:
    """按百分比口径解析比率字段：捕获的数字统一视为百分数并转 0~1 比率。"""
    m = re.search(pattern, text)
    if not m:
        return None
    raw = m.group(1).strip()
    if not raw.endswith("%"):
        raw = raw + "%"
    return round(parse_rate(raw), 6)


def parse_compass_review_text(text: str) -> Dict[str, Any]:
    """解析电商罗盘「短视频复盘」文本快照（流量转化分析 + 引流价值 + 流量来源）。"""
    if not text:
        return {}
    lines = [ln.strip() for ln in text.splitlines()]
    out: Dict[str, Any] = {}
    out["views"] = _num_by_label(text, r"短视频观看次数\s*[:：]?\s*([\d,]+)")
    out["product_exposure"] = _num_by_label(text, r"商品曝光次数\s*[:：]?\s*([\d,]+)")
    out["product_clicks"] = _num_by_label(text, r"商品点击次数\s*[:：]?\s*([\d,]+)")
    out["orders"] = _num_by_label(text, r"成交订单数\s*[:：]?\s*([\d,]+)")

    ctr = _rate_by_label(
        text, r"(?:商品曝光[-－—]?点击率|曝光[-－—]?点击率)\s*(?:\(CTR\))?\s*[:：]?\s*([\d.]+)\s*%")
    if ctr is None:
        ctr = _pct_line_after(lines, "商品曝光次数")
    out["product_ctr"] = ctr

    cvr = _rate_by_label(
        text, r"(?:点击[-－—]?成交转化率|商品点击支付转化率)\s*(?:\(CVR\))?\s*[:：]?\s*([\d.]+)\s*%")
    if cvr is None:
        cvr = _pct_line_after(lines, "商品点击次数")
    out["click_to_pay_cvr"] = cvr

    out["exposure_to_pay_rate"] = _rate_by_label(
        text, r"(?:曝光[-－—]?成交率|商品曝光成交转化率)\s*[:：]?\s*([\d.]+)\s*%")
    out["direct_gmv"] = _num_by_label(text, r"(?<!引流)(?<!直播间)(?<!橱窗)(?<!其他)直接成交金额\s*[:：]?\s*¥?\s*([\d,]+(?:\.\d+)?)")
    out["settled_gmv"] = _num_by_label(text, r"结算有效成交金额\s*[:：]?\s*¥?\s*([\d,]+(?:\.\d+)?)")
    out["drainage_gmv"] = _num_by_label(text, r"引流成交金额\s*[:：]?\s*¥?\s*([\d,]+(?:\.\d+)?)")
    out["live_drainage_gmv"] = _num_by_label(text, r"引流直播间成交金额\s*[:：]?\s*¥?\s*([\d,]+(?:\.\d+)?)")
    out["window_drainage_gmv"] = _num_by_label(text, r"引流橱窗成交金额\s*[:：]?\s*¥?\s*([\d,]+(?:\.\d+)?)")
    out["other_drainage_gmv"] = _num_by_label(text, r"引流其他成交金额\s*[:：]?\s*¥?\s*([\d,]+(?:\.\d+)?)")
    m = re.search(r"共发布了\s*(\d+)\s*个视频.*?有\s*([\d,]+)\s*人次", text)
    if m:
        out["published_videos"] = parse_number(m.group(1))
        out["total_views"] = parse_number(m.group(2))
    m = re.search(r"共带货\s*(\d+)\s*个商品", text)
    if m:
        out["promoted_products"] = parse_number(m.group(1))
    out["traffic_sources"] = parse_traffic_sources_text(text)
    return out


def parse_traffic_sources_text(text: str) -> List[Dict[str, Any]]:
    """解析罗盘「流量来源分析」表格行：来源 / 观看次数（占比）/ 成交金额 / 成交订单数 / 转化率。"""
    if not text:
        return []
    lines = [ln.strip() for ln in text.splitlines()]
    start = None
    for i, line in enumerate(lines):
        if "流量来源分析" in line:
            start = i
            break
    if start is None:
        return []
    tail = " ".join(lines[start:])
    pattern = re.compile(
        r"([^\s\d%¥]{2,20})\s+([\d,]+)\s*[（(]([\d.]+)%[)）]\s*¥([\d,.]+)\s+([\d,]+)\s+([\d.]+)%")
    out: List[Dict[str, Any]] = []
    for m in pattern.finditer(tail):
        name = m.group(1).strip()
        if any(k in name for k in ("流量来源", "占比", "观看次数", "成交金额", "转化率")):
            continue
        out.append({
            "source": name,
            "views": parse_number(m.group(2)) or 0.0,
            "share": round((parse_number(m.group(3)) or 0.0) / 100.0, 4),
            "gmv": parse_number(m.group(4)) or 0.0,
            "orders": parse_number(m.group(5)) or 0.0,
            "exposure_cvr": round((parse_number(m.group(6)) or 0.0) / 100.0, 6),
        })
    return out


def parse_creator_overview_text(text: str,
                                target_niche: Optional[str] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """解析创作者中心「数据中心」文本快照：年龄分布 / 粉丝兴趣 TopN / 7 日总览。"""
    if not text:
        return {}, {}
    lines = [ln.strip() for ln in text.splitlines()]
    profile: Dict[str, Any] = {}
    summary: Dict[str, Any] = {}

    age: Dict[str, float] = {}
    for i, line in enumerate(lines):
        if line == "年龄分布":
            j = i + 1
            while j + 1 < len(lines):
                name, val = lines[j], lines[j + 1]
                if not re.match(r"^[\d.]+%$", val):
                    break
                age[name] = round(float(val[:-1]) / 100.0, 4)
                j += 2
            break
    if age:
        profile["age_distribution"] = age
        if ">50" in age:
            profile["age_over_50_ratio"] = age[">50"]
        profile["age_24_40_ratio"] = round(age.get("24-30", 0.0) + age.get("31-40", 0.0), 4)

    interests: List[Dict[str, Any]] = []
    for i, line in enumerate(lines):
        if line == "粉丝兴趣":
            j = i + 1
            while j + 2 < len(lines):
                if not re.match(r"^\d+$", lines[j]):
                    break
                name, val = lines[j + 1], lines[j + 2]
                if not re.match(r"^[\d.]+%$", val):
                    break
                interests.append({"name": name, "ratio": round(float(val[:-1]) / 100.0, 4)})
                j += 3
            break
    if interests:
        profile["top_interests"] = interests
        tokens = _niche_tokens(target_niche)
        if tokens:
            profile["target_interest_ratio"] = round(
                sum(it["ratio"] for it in interests if any(t in it["name"] for t in tokens)), 4)
        else:
            profile["target_interest_ratio"] = 0.0
    profile["source"] = "creator_datacenter_text"

    label_map = {
        "播放量": ("total_plays_7d", "num"),
        "总播放量": ("total_plays_7d", "num"),
        "互动率": ("engagement_rate_7d", "rate"),
        "完播率": ("completion_rate_7d", "rate"),
        "5秒完播率": ("completion_5s_rate_7d", "rate"),
        "2秒跳出率": ("bounce_2s_rate_7d", "rate"),
        "封面点击率": ("cover_ctr_7d", "rate"),
        "平均播放时长": ("avg_watch_sec_7d", "duration"),
        "作品数": ("works_count_7d", "num"),
        "投稿量": ("works_count_7d", "num"),
        "粉丝净增": ("net_fans_7d", "num"),
        "总粉丝量": ("total_followers", "num"),
        "吸粉量": ("new_fans_7d", "num"),
        "脱粉量": ("lost_fans_7d", "num"),
        "回访粉丝量": ("revisit_fans_7d", "num"),
        "总点赞量": ("total_likes_7d", "num"),
        "总分享量": ("total_shares_7d", "num"),
        "总评论量": ("total_comments_7d", "num"),
    }
    value_re = re.compile(r"^(-?[\d,.]+)(%|s)?$")
    for i, line in enumerate(lines):
        label, value = None, None
        m = re.match(r"^(\S+)\s+(-?[\d,.]+)(%|s)?$", line)
        if m and m.group(1) in label_map:
            label, value = m.group(1), m.group(2) + (m.group(3) or "")
        elif line in label_map:
            j = i + 1
            while j < len(lines) and not lines[j]:
                j += 1
            if j < len(lines) and value_re.match(lines[j]):
                label, value = line, lines[j]
        if not label:
            continue
        key, kind = label_map[label]
        if kind == "rate":
            parsed = parse_rate(value)
        elif kind == "duration":
            parsed = parse_duration(value)
        else:
            parsed = parse_number(value)
        if parsed is not None:
            summary[key] = parsed

    m = re.search(r"统计周期[:：]\s*(\d{4}-\d{2}-\d{2})\s*至\s*(\d{4}-\d{2}-\d{2})", text)
    if m:
        summary["period"] = f"{m.group(1)} ~ {m.group(2)}"
    return profile, summary


def _niche_tokens(niche: Optional[str]) -> List[str]:
    if not niche:
        return []
    s = str(niche).strip()
    tokens = [t for t in re.split(r"[/\s、,，]+", s) if len(t) >= 2]
    windows = {s[i:i + 2] for i in range(max(0, len(s) - 1))}
    return sorted(set(tokens) | windows)


# ---------------------------------------------------------------- 汇总构建

def _mean_or_none(values: Sequence[Optional[float]]) -> Optional[float]:
    nums = [v for v in (_finite_or_none(x) for x in values) if v is not None]
    if not nums:
        return None
    return round(sum(nums) / len(nums), 6)


def build_account_summary(daily_works: List[Dict[str, Any]],
                          daily_fans: List[Dict[str, Any]],
                          overview_summary: Dict[str, Any]) -> Dict[str, Any]:
    """由 7 日趋势 + 数据中心总览汇总 account_summary（官方总览优先）。"""
    summary: Dict[str, Any] = {}
    if daily_works:
        summary["total_plays_7d"] = round(sum(_finite_or_none(r.get("total_plays")) or 0.0
                                               for r in daily_works), 2)
        summary["works_count_7d"] = round(sum(_finite_or_none(r.get("publish_count")) or 0.0
                                               for r in daily_works), 2)
        summary["total_likes_7d"] = round(sum(_finite_or_none(r.get("total_likes")) or 0.0
                                               for r in daily_works), 2)
        summary["total_shares_7d"] = round(sum(_finite_or_none(r.get("total_shares")) or 0.0
                                                for r in daily_works), 2)
        summary["total_comments_7d"] = round(sum(_finite_or_none(r.get("total_comments")) or 0.0
                                                  for r in daily_works), 2)
        summary["completion_5s_rate_7d"] = _mean_or_none([r.get("completion_5s_rate") for r in daily_works])
        summary["bounce_2s_rate_7d"] = _mean_or_none([r.get("bounce_2s_rate") for r in daily_works])
        summary["cover_ctr_7d"] = _mean_or_none([r.get("cover_ctr") for r in daily_works])
        summary["avg_watch_sec_7d"] = _mean_or_none([r.get("avg_watch_sec") for r in daily_works])
        plays = summary["total_plays_7d"]
        engaged = (summary["total_likes_7d"] + summary["total_comments_7d"]
                   + summary["total_shares_7d"])
        if plays > 0:
            summary["engagement_rate_7d"] = round(engaged / plays, 6)
        summary["period"] = f"{daily_works[0]['date']} ~ {daily_works[-1]['date']}"
    if daily_fans:
        summary["total_followers"] = _finite_or_none(daily_fans[-1].get("total_followers")) or 0.0
        summary["net_fans_7d"] = round(sum(_finite_or_none(r.get("net_fans")) or 0.0
                                            for r in daily_fans), 2)
        summary["new_fans_7d"] = round(sum(_finite_or_none(r.get("new_fans")) or 0.0
                                            for r in daily_fans), 2)
        summary["lost_fans_7d"] = round(sum(_finite_or_none(r.get("lost_fans")) or 0.0
                                             for r in daily_fans), 2)
        summary["revisit_fans_7d"] = round(sum(_finite_or_none(r.get("revisit_fans")) or 0.0
                                                for r in daily_fans), 2)
    for key, val in (overview_summary or {}).items():
        if isinstance(val, float) and not math.isfinite(val):
            continue
        if val is not None:
            summary[key] = val
    return summary


def _orders_drainage_covered(orders: List[Dict[str, Any]]) -> float:
    """百应订单中已计入 net_paid_gmv 的橱窗/直播间引流订单金额，用于避免与引流 GMV 双计。"""
    covered = 0.0
    for o in orders or []:
        if str(o.get("status") or "paid") == "refunded":
            continue
        source = str(o.get("traffic_source") or "")
        if "橱窗" in source or "直播" in source:
            covered += _finite_or_none(o.get("gmv")) or 0.0
    return round(covered, 2)


def build_ecommerce_funnel(videos: List[Dict[str, Any]],
                           orders: List[Dict[str, Any]],
                           review: Dict[str, Any]) -> Dict[str, Any]:
    """汇总电商转化漏斗：曝光→点击→成交→净 GMV→综合 GMV（含引流）。"""
    review = review or {}
    compass_views = sum(_finite_or_none(v.get("compass_views")) or 0.0 for v in videos)
    compass_direct = sum(_finite_or_none(v.get("direct_gmv")) or 0.0 for v in videos)
    compass_drainage = sum(_finite_or_none(v.get("drainage_gmv")) or 0.0 for v in videos)
    compass_live = sum(_finite_or_none(v.get("live_drainage_gmv")) or 0.0 for v in videos)
    compass_orders = sum(_finite_or_none(v.get("direct_orders")) or 0.0 for v in videos)

    views = _finite_or_none(review.get("views"))
    if views is None:
        views = _finite_or_none(review.get("total_views"))
    if views is None:
        views = compass_views

    exposure = _finite_or_none(review.get("product_exposure"))
    clicks = _finite_or_none(review.get("product_clicks"))
    orders_count = _finite_or_none(review.get("orders"))
    if orders_count is None:
        orders_count = compass_orders if compass_orders else float(len(orders))

    product_ctr = _finite_or_none(review.get("product_ctr"))
    if product_ctr is None and exposure and clicks is not None:
        product_ctr = round(clicks / exposure, 6)
    click_to_pay_cvr = _finite_or_none(review.get("click_to_pay_cvr"))
    if click_to_pay_cvr is None and clicks and orders_count is not None:
        click_to_pay_cvr = round(orders_count / clicks, 6)

    direct_gmv = _finite_or_none(review.get("direct_gmv"))
    if direct_gmv is None:
        direct_gmv = compass_direct
    drainage_gmv = _finite_or_none(review.get("drainage_gmv"))
    if drainage_gmv is None:
        drainage_gmv = compass_drainage
    live_drainage_gmv = _finite_or_none(review.get("live_drainage_gmv"))
    if live_drainage_gmv is None:
        live_drainage_gmv = compass_live
    window_drainage_gmv = _finite_or_none(review.get("window_drainage_gmv"))
    other_drainage_gmv = _finite_or_none(review.get("other_drainage_gmv")) or 0.0

    net_paid_gmv = round(sum(_finite_or_none(o.get("gmv")) or 0.0 for o in orders
                             if str(o.get("status") or "paid") != "refunded"), 2)
    refunded_orders = sum(1 for o in orders if str(o.get("status") or "paid") == "refunded")
    total_attributed = round((direct_gmv or 0.0) + (drainage_gmv or 0.0), 2)
    if total_attributed > 0:
        comprehensive_gmv = total_attributed
    else:
        covered = _orders_drainage_covered(orders)
        uncovered = max(0.0, (drainage_gmv or 0.0) - covered)
        comprehensive_gmv = round(net_paid_gmv + uncovered, 2)
    net_gpm = round(net_paid_gmv / views * 1000.0, 2) if views else None
    comprehensive_gpm = round(comprehensive_gmv / views * 1000.0, 2) if views else None

    return {
        "views": views,
        "product_exposure": exposure,
        "product_clicks": clicks,
        "product_ctr": round(product_ctr, 6) if product_ctr is not None else None,
        "orders": orders_count,
        "click_to_pay_cvr": round(click_to_pay_cvr, 6) if click_to_pay_cvr is not None else None,
        "exposure_to_pay_rate": _finite_or_none(review.get("exposure_to_pay_rate")),
        "direct_gmv": round(direct_gmv or 0.0, 2),
        "drainage_gmv": round(drainage_gmv or 0.0, 2),
        "live_drainage_gmv": round(live_drainage_gmv or 0.0, 2),
        "window_drainage_gmv": (round(window_drainage_gmv, 2)
                                if window_drainage_gmv is not None else None),
        "other_drainage_gmv": round(other_drainage_gmv, 2),
        "total_attributed_gmv": total_attributed,
        "net_paid_gmv": net_paid_gmv,
        "refunded_orders": refunded_orders,
        "paid_orders": len(orders) - refunded_orders,
        "net_gpm": net_gpm,
        "comprehensive_gpm": comprehensive_gpm,
        "compass_views": round(compass_views, 2),
        "compass_direct_gmv": round(compass_direct, 2),
        "compass_drainage_gmv": round(compass_drainage, 2),
        "compass_orders": compass_orders,
        "sources": {
            "review_text": bool(review),
            "compass_videos": bool(videos),
            "buyin_orders": bool(orders),
        },
    }


# ---------------------------------------------------------------- 文件发现

def _read_text(path: str) -> str:
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            with open(path, "r", encoding=encoding) as f:
                return f.read()
        except (UnicodeDecodeError, OSError):
            continue
    return ""


def classify_table_by_header(path: str) -> Optional[str]:
    try:
        headers, _rows = read_table(path)
    except Exception:
        return None
    norm = {_norm_header(h) for h in headers if _norm_header(h)}
    for kind, required in HEADER_SIGNATURES:
        if all(_norm_header(k) in norm for k in required):
            return kind
    return None


def sniff_export_dir(export_dir: str) -> Tuple[Dict[str, str], List[str]]:
    """按文件名 + 表头特征嗅探 5 表与 2 份文本快照。"""
    found: Dict[str, str] = {}
    warnings: List[str] = []
    if not export_dir or not os.path.isdir(export_dir):
        return found, [f"导出目录不存在：{export_dir}"] if export_dir else []

    names = sorted(os.listdir(export_dir))
    for kind, patterns in FILE_PATTERNS:
        candidates: List[str] = []
        for ext in (".xlsx", ".csv"):
            for name in names:
                if not name.lower().endswith(ext):
                    continue
                if any(re.search(p, name, re.IGNORECASE) for p in patterns):
                    candidates.append(name)
            if candidates:
                break
        if candidates:
            found[kind] = os.path.join(export_dir, candidates[0])
            if len(candidates) > 1:
                warnings.append(f"{kind} 命中多个文件，取首个：{candidates[0]}（其余 {len(candidates) - 1} 个忽略）")
    for name in names:
        lower = name.lower()
        if not lower.endswith((".xlsx", ".csv")):
            continue
        path = os.path.join(export_dir, name)
        if any(path == p for p in found.values()):
            continue
        kind = classify_table_by_header(path)
        if kind and kind not in found:
            found[kind] = path
            warnings.append(f"按表头特征识别为 {kind}：{name}")
    for kind, patterns in TEXT_PATTERNS:
        for name in names:
            if any(re.search(p, name, re.IGNORECASE) for p in patterns):
                found[kind] = os.path.join(export_dir, name)
                break
    return found, warnings


# ---------------------------------------------------------------- 主构建

_KIND_TABLE_PARSERS = {
    "creator_videos": parse_creator_videos,
    "compass_videos": parse_compass_videos,
    "buyin_orders": parse_buyin_orders,
    "creator_works_7d": parse_works_7d,
    "creator_fans_7d": parse_fans_7d,
}

_KIND_LABELS = {
    "creator_videos": "创作者中心单条作品明细",
    "compass_videos": "电商罗盘作品列表明细",
    "buyin_orders": "巨量百应联盟订单明细",
    "creator_works_7d": "创作者中心近 7 天短视频日趋势",
    "creator_fans_7d": "创作者中心近 7 天粉丝日趋势",
    "compass_review_text": "罗盘短视频复盘文本快照",
    "creator_overview_text": "创作者中心数据中心文本快照",
}


def build_payload(export_dir: Optional[str] = None,
                  explicit: Optional[Dict[str, str]] = None,
                  mode: str = "ecommerce",
                  account_name: Optional[str] = None,
                  target_niche: Optional[str] = None) -> Dict[str, Any]:
    """解析 5 表（+ 可选文本快照）并输出 V4.4 标准 JSON payload。"""
    explicit = {k: v for k, v in (explicit or {}).items() if v}
    files, warnings = sniff_export_dir(export_dir) if export_dir else ({}, [])
    files.update(explicit)

    tables: Dict[str, List[Dict[str, Any]]] = {}
    file_meta: Dict[str, Dict[str, Any]] = {}
    for kind, parser in _KIND_TABLE_PARSERS.items():
        path = files.get(kind)
        if not path:
            warnings.append(f"未发现{_KIND_LABELS[kind]}（{kind}），已跳过")
            continue
        if not os.path.isfile(path):
            warnings.append(f"{_KIND_LABELS[kind]}文件不存在：{path}")
            continue
        headers, rows = read_table(path)
        parsed = parser(headers, rows)
        tables[kind] = parsed
        file_meta[kind] = {"path": path, "rows": len(parsed)}

    creator_videos = tables.get("creator_videos", [])
    compass_videos = tables.get("compass_videos", [])
    orders = tables.get("buyin_orders", [])
    daily_works = tables.get("creator_works_7d", [])
    daily_fans = tables.get("creator_fans_7d", [])

    videos, merge_warnings = merge_creator_and_compass(creator_videos, compass_videos)
    warnings.extend(merge_warnings)
    price_filled = backfill_video_prices(videos, orders)
    if price_filled:
        warnings.append(f"已用百应订单 SKU/标题匹配回填 {price_filled} 条视频参考单价")

    review: Dict[str, Any] = {}
    review_path = files.get("compass_review_text")
    if review_path and os.path.isfile(review_path):
        review = parse_compass_review_text(_read_text(review_path))
        file_meta["compass_review_text"] = {"path": review_path, "rows": 1}
    elif not review_path:
        warnings.append(f"未发现{_KIND_LABELS['compass_review_text']}（compass_review_text），已跳过")

    audience_profile: Dict[str, Any] = {}
    overview_summary: Dict[str, Any] = {}
    overview_path = files.get("creator_overview_text")
    if overview_path and os.path.isfile(overview_path):
        audience_profile, overview_summary = parse_creator_overview_text(
            _read_text(overview_path), target_niche=target_niche)
        file_meta["creator_overview_text"] = {"path": overview_path, "rows": 1}
        for missing in ("female_ratio", "active_heavy_ratio"):
            if missing not in audience_profile:
                warnings.append(f"数据中心文本快照缺少 {missing} 字段，未编造填充")
    elif not overview_path:
        warnings.append(f"未发现{_KIND_LABELS['creator_overview_text']}（creator_overview_text），已跳过")

    account_summary = build_account_summary(daily_works, daily_fans, overview_summary)
    ecommerce_funnel = build_ecommerce_funnel(videos, orders, review)
    traffic_sources = review.get("traffic_sources") or []
    ecommerce_funnel["traffic_sources"] = traffic_sources

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode if mode in ("ecommerce", "ip") else "ecommerce",
        "account_name": account_name or review.get("author_nickname") or None,
        "target_niche": target_niche,
        "period": account_summary.get("period"),
        "account_summary": account_summary,
        "audience_profile": audience_profile,
        "videos": videos,
        "jiuyifang_orders": orders,
        "daily_works_trend": daily_works,
        "daily_fans_trend": daily_fans,
        "ecommerce_funnel": ecommerce_funnel,
        "traffic_sources": traffic_sources,
        "import_meta": {
            "schema_version": SCHEMA_VERSION,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "export_dir": export_dir,
            "mode": payload_mode(mode),
            "files": file_meta,
            "counts": {
                "videos": len(videos),
                "orders": len(orders),
                "daily_works_trend": len(daily_works),
                "daily_fans_trend": len(daily_fans),
                "traffic_sources": len(traffic_sources),
            },
            "warnings": warnings,
        },
    }
    return payload


def payload_mode(mode: Optional[str]) -> str:
    return mode if mode in ("ecommerce", "ip") else "ecommerce"


def _normalize_sku_list(values: Any) -> List[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    seen = set()
    out: List[str] = []
    for item in values:
        if not isinstance(item, str):
            continue
        sku = item.strip().upper()
        if sku and sku not in seen:
            seen.add(sku)
            out.append(sku)
    return out


def merge_previous_guidance(current: Dict[str, Any],
                            previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """合并历史 guidance 的高退款与降权 SKU 黑名单，防止滚动窗口丢失旧高退货款。"""
    merged = dict(current or {})
    if not isinstance(previous, dict):
        return merged

    prev_refund = _normalize_sku_list(previous.get("high_refund_skus"))
    curr_refund = _normalize_sku_list(merged.get("high_refund_skus"))
    all_refund = sorted(set(prev_refund) | set(curr_refund))

    prev_penalize = _normalize_sku_list(previous.get("penalize_skus"))
    curr_penalize = _normalize_sku_list(merged.get("penalize_skus"))
    all_penalize = sorted(set(prev_penalize) | set(curr_penalize) | set(all_refund))

    merged["high_refund_skus"] = all_refund
    merged["penalize_skus"] = all_penalize
    inherited = sorted((set(prev_refund) | set(prev_penalize)) - (set(curr_refund) | set(curr_penalize)))
    if inherited:
        merged["inherited_prev_skus"] = inherited
    return merged


def _write_text_atomic(path: str, text: str) -> None:
    """同目录临时文件 + os.replace 原子写入，防止同路径原地覆写中途异常导致文件截断。"""
    abs_path = os.path.abspath(path)
    out_dir = os.path.dirname(abs_path)
    os.makedirs(out_dir, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def load_snapshot_records(path: str) -> List[Dict[str, Any]]:
    """Read normalized observations from an optional JSON or CSV file."""
    if path.lower().endswith(".csv"):
        with open(path, "r", encoding="utf-8-sig", newline="") as stream:
            records = list(csv.DictReader(stream))
    else:
        with open(path, "r", encoding="utf-8-sig") as stream:
            data = json.load(stream)
        records = data.get("observations", data) if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise ValueError("快照 JSON 须为数组或含 observations 数组的对象")
    out = []
    aliases = {
        "platform": ("平台",), "video_id": ("作品ID", "视频ID"), "category": ("品类", "类目"),
        "source": ("来源", "后台来源"), "audit_status": ("状态", "审核状态"),
        "published_at": ("发布时间", "作品发布时间"), "snapshot_at": ("快照时间", "观察时间", "抓取时间"),
        "observation_hours": ("观察小时", "观察时长小时", "自报观察小时"),
        "plays": ("播放", "播放量", "观看次数"), "recommend_views": ("推荐次数", "推荐播放"),
        "source_counts": ("来源次数", "流量来源次数"), "source_shares": ("来源占比", "流量来源占比"),
        "likes": ("点赞", "点赞量"), "comments": ("评论", "评论量"), "shares": ("分享", "分享量"),
        "saves": ("收藏", "收藏量"), "product_exposure": ("商品曝光", "商品曝光次数"),
        "product_clicks": ("商品点击", "商品点击次数"),
    }
    for raw in records:
        row = dict(raw)
        for key, names in aliases.items():
            if key not in row:
                for name in names:
                    if name in row:
                        row[key] = row[name]
                        break
        row["platform"] = str(row.get("platform") or "douyin")
        row["video_id"] = str(row.get("video_id") or row.get("作品ID") or "").strip()
        row["source"] = str(row.get("source") or row.get("来源") or "unknown")
        row["category"] = str(row.get("category") or "unknown")
        row["snapshot_at"] = str(row.get("snapshot_at") or row.get("observed_at") or "").strip()
        row["published_at"] = str(row.get("published_at") or "").strip() or None
        row["observation_hours"] = parse_number(row.get("observation_hours"))
        if not row["video_id"] or not row["snapshot_at"]:
            raise ValueError("每条快照必须包含 video_id 与 snapshot_at")
        for key in ("plays", "likes", "shares", "comments", "saves", "profile_visits",
                    "product_exposure", "product_clicks", "direct_gmv", "direct_orders",
                    "recommend_views", "home_views", "friend_views", "other_views"):
            if key in row:
                row[key] = parse_number(row[key])
        for key in ("source_counts", "source_shares"):
            if isinstance(row.get(key), str):
                try:
                    row[key] = json.loads(row[key])
                except ValueError:
                    row[key] = None
        is_douyin = row["platform"].strip().lower() in ("douyin", "抖音")
        row["timezone_assumption"] = "Asia/Shanghai (UTC+08:00)" if is_douyin else "UTC"
        row["snapshot_at_utc"] = _normalize_snapshot_time(row["snapshot_at"], assume_beijing=is_douyin)
        row["published_at_utc"] = _normalize_snapshot_time(row["published_at"], assume_beijing=is_douyin) if row["published_at"] else None
        elapsed = None
        if row["snapshot_at_utc"] and row["published_at_utc"]:
            elapsed = (datetime.fromisoformat(row["snapshot_at_utc"]) -
                       datetime.fromisoformat(row["published_at_utc"])).total_seconds() / 3600
        row["elapsed_hours"] = elapsed
        row["hours_basis"] = "calculated" if elapsed is not None else ("self_reported" if row["observation_hours"] is not None else "unknown")
        row["cohort_eligible"] = bool(elapsed is not None and elapsed >= 0 and
                                       (row["observation_hours"] is None or abs(elapsed - row["observation_hours"]) <= 1))
        row["cohort_exclusion"] = ("unknown_elapsed" if elapsed is None and row["observation_hours"] is None else
                                   "self_report_only" if elapsed is None else
                                   "negative_elapsed" if elapsed < 0 else
                                   "reported_elapsed_conflict" if not row["cohort_eligible"] else None)
        canonical = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
        row["observation_id"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]
        out.append(row)
    return out


def _normalize_snapshot_time(value: Optional[str], assume_beijing: bool = False) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)) if assume_beijing else timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def merge_snapshot_history(path: Optional[str], records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    history = []
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8-sig") as stream:
            data = json.load(stream)
        history = data.get("observations", []) if isinstance(data, dict) else data
    by_key = {}
    for row in list(history) + list(records):
        key = (row.get("platform"), row.get("video_id"), row.get("source"),
               row.get("snapshot_at_utc") or row.get("snapshot_at"))
        previous = by_key.get(key, {})
        merged_row = dict(previous)
        merged_row.update({k: v for k, v in row.items() if v is not None})
        by_key[key] = merged_row
    merged = sorted(by_key.values(), key=lambda r: (str(r.get("platform")), str(r.get("video_id")), str(r.get("snapshot_at"))))
    if path:
        _write_text_atomic(path, json.dumps({"schema_version": "observation-v1", "observations": merged},
                                            ensure_ascii=False, indent=2, allow_nan=False))
    return merged


def attach_snapshot_records(payload: Dict[str, Any], records: List[Dict[str, Any]]) -> None:
    works = payload.setdefault("videos", [])
    by_id = {str(w.get("video_id")): w for w in works if w.get("video_id")}
    for row in records:
        work = by_id.get(str(row["video_id"]))
        if work is None:
            work = {"video_id": row["video_id"], "title": row.get("title", ""),
                    "category": row.get("category"), "plays": row.get("plays") or 0,
                    "source": row["source"], "snapshot_observations": []}
            works.append(work)
            by_id[str(row["video_id"])] = work
        observations = work.setdefault("snapshot_observations", [])
        if not any(o.get("observation_id") == row["observation_id"] for o in observations):
            observations.append(row)


def _load_guidance_json(path: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not path:
        return None, None
    if not os.path.isfile(path):
        return None, f"历史 guidance 文件不存在（已忽略合并）：{path}"
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError) as exc:
        return None, f"历史 guidance 文件解析失败（已降级跳过合并，请人工核查）：{path} ({type(exc).__name__})"
    if not isinstance(data, dict):
        return None, f"历史 guidance 文件顶层非 JSON 对象（已降级跳过合并）：{path}"
    return data, None


# ---------------------------------------------------------------- CLI

def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="抖音官方后台 5 表零风控导入器（V4.4）：离线解析 xlsx/csv → V4.4 标准 JSON")
    ap.add_argument("--export-dir", default=None,
                    help="导出目录：自动按文件名 + 表头特征嗅探 5 表与文本快照")
    ap.add_argument("--creator-videos", default=None, help="创作者中心单条作品明细（xlsx/csv）")
    ap.add_argument("--compass-videos", default=None, help="电商罗盘作品列表明细（xlsx/csv）")
    ap.add_argument("--buyin-orders", default=None, help="巨量百应联盟订单明细（xlsx/csv）")
    ap.add_argument("--creator-works-7d", default=None, help="创作者中心近 7 天短视频日趋势")
    ap.add_argument("--creator-fans-7d", default=None, help="创作者中心近 7 天粉丝日趋势")
    ap.add_argument("--compass-review-text", default=None, help="罗盘短视频复盘文本快照")
    ap.add_argument("--creator-overview-text", default=None, help="创作者中心数据中心文本快照")
    ap.add_argument("--output", default=None, help="V4.4 标准 JSON 输出路径")
    ap.add_argument("--mode", choices=("ecommerce", "ip"), default="ecommerce",
                    help="账号模式：ecommerce（默认）| ip")
    ap.add_argument("--account-name", default=None, help="账号名称（可选）")
    ap.add_argument("--target-niche", default=None, help="目标垂类（可选，用于人群兴趣匹配）")
    ap.add_argument("--diagnose-out-md", default=None,
                    help="串联一键出报告：调用 account_analytics_diagnostician 输出 Markdown")
    ap.add_argument("--guidance-out", default=None,
                    help="串联输出 next_batch_guidance.json 路径")
    ap.add_argument("--merge-prev-guidance", default=None,
                    help="可选历史 next_batch_guidance.json 路径：继承滚动窗口外的高退款/降权 SKU（允许与 --guidance-out 同路径）")
    ap.add_argument("--snapshot-input", default=None, help="可选作品快照 JSON/CSV 文件")
    ap.add_argument("--snapshot-history", default=None, help="可选本地快照 JSON 历史文件（独立于导出文件）")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    if not (args.output or args.diagnose_out_md or args.guidance_out):
        ap.error("必须提供 --output，或与 --diagnose-out-md / --guidance-out 搭配")

    explicit = {
        "creator_videos": args.creator_videos,
        "compass_videos": args.compass_videos,
        "buyin_orders": args.buyin_orders,
        "creator_works_7d": args.creator_works_7d,
        "creator_fans_7d": args.creator_fans_7d,
        "compass_review_text": args.compass_review_text,
        "creator_overview_text": args.creator_overview_text,
    }
    payload = build_payload(export_dir=args.export_dir, explicit=explicit,
                            mode=args.mode, account_name=args.account_name,
                            target_niche=args.target_niche)
    if args.snapshot_input:
        records = load_snapshot_records(args.snapshot_input)
        stored = merge_snapshot_history(args.snapshot_history, records) if args.snapshot_history else records
        attach_snapshot_records(payload, stored)
        payload["import_meta"]["snapshot_records"] = len(records)
        payload["import_meta"]["snapshot_history_records"] = len(stored)

    prev_guidance, prev_warning = _load_guidance_json(args.merge_prev_guidance)
    if prev_warning:
        payload["import_meta"]["warnings"].append(prev_warning)
        print(f"[WARN] {prev_warning}", file=sys.stderr)

    if args.output:
        _write_text_atomic(args.output,
                           json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))

    if args.diagnose_out_md or args.guidance_out:
        from src.tools.account_analytics_diagnostician import (
            diagnose_account_performance, render_markdown_report)
        result = diagnose_account_performance(payload, mode=args.mode)
        if prev_guidance is not None:
            result["next_batch_guidance"] = merge_previous_guidance(
                result.get("next_batch_guidance") or {}, prev_guidance)
        if args.diagnose_out_md:
            _write_text_atomic(args.diagnose_out_md, render_markdown_report(result))
        if args.guidance_out:
            _write_text_atomic(
                args.guidance_out,
                json.dumps(result["next_batch_guidance"], ensure_ascii=False, indent=2,
                           allow_nan=False),
            )

    summary = {
        "schema_version": SCHEMA_VERSION,
        "counts": payload["import_meta"]["counts"],
        "warnings": len(payload["import_meta"]["warnings"]),
        "product_ctr": payload["ecommerce_funnel"].get("product_ctr"),
        "click_to_pay_cvr": payload["ecommerce_funnel"].get("click_to_pay_cvr"),
        "drainage_gmv": payload["ecommerce_funnel"].get("drainage_gmv"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
