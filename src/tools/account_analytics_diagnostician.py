#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
account_analytics_diagnostician.py - 短视频数据分析与反哺诊断引擎（V4.4）
========================================================================
输入抖音作品列表 + 粉丝画像 + 久一坊/百应订单列表（+ 可选 7 日趋势、
罗盘漏斗、流量来源），自动计算核心诊断指标，输出按权重排序（P0/P1/P2）
的根因诊断列表，并产出**标准化** `next_batch_guidance.json`——可直接作为
`src/tools/jiuyifang_product_scorer.py --guidance` 的输入，形成闭环反哺。

核心指标：
  · 零推流压流率（plays < 30 占比）
  · 2s 跳出均值（bounce_2s_rate 均值）
  · 五维互动率（点赞/评论/转发/收藏/净增粉）
  · 按品类 / 价格带的 GPM（千次播放成交额）与退款率
  · 老粉画像错配指数
  · 电商转化漏斗（CTR / CVR / 净 GPM / 引流 GMV）
  · 涨粉效率、留存趋势、流量来源与四维体检卡

CLI:
  python -m src.tools.account_analytics_diagnostician \
      --input <json> --out-md <md> --out-guidance <json> [--mode ecommerce|ip]
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# ---------------------------------------------------------------- 阈值常量

#: 零推流判定：播放量低于此值视为被压流
ZERO_PUSH_PLAYS = 30

#: 2s 跳出率告警阈值
BOUNCE_2S_WARN = 0.45
BOUNCE_2S_BLOCK = 0.60

#: 5s 完播率告警阈值
COMPLETION_5S_WARN = 0.35

#: 整体完播率告警阈值
COMPLETION_WARN = 0.20

#: 退款率告警阈值
REFUND_RATE_WARN = 0.20
REFUND_RATE_BLOCK = 0.35

#: 老粉画像错配指数告警阈值
FAN_MISMATCH_WARN = 0.40
FAN_MISMATCH_BLOCK = 0.60

#: GPM 告警阈值（元/千次播放）
GPM_WARN = 20.0

#: 电商漏斗阈值
PRODUCT_CTR_HIGH = 0.05
PRODUCT_CTR_LOW = 0.03
CLICK_TO_PAY_CVR_LOW = 0.03

#: IP 模式阈值
IP_NEW_FANS_PER_1K_LOW = 5.0
IP_SEARCH_SHARE_LOW = 0.15
IP_SAVE_RATE_LOW = 0.005
IP_COMMENT_RATE_LOW = 0.002

#: 价格带划分
PRICE_BANDS: Tuple[Tuple[str, float, float], ...] = (
    ("¥0-79", 0.0, 79.99),
    ("¥80-299", 80.0, 299.99),
    ("¥300-599", 300.0, 599.99),
    ("¥600+", 600.0, 1e12),
)

#: 五维互动字段（作品维度）
ENGAGEMENT_DIMS: Tuple[Tuple[str, str], ...] = (
    ("like_rate", "likes"),
    ("comment_rate", "comments"),
    ("share_rate", "shares"),
    ("save_rate", "saves"),
    ("net_fan_rate", "net_fans"),
)


def _opt_num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _num(value: Any, default: float = 0.0) -> float:
    v = _opt_num(value)
    return default if v is None else v


def _rate(numerator: float, denominator: float) -> float:
    num = _num(numerator)
    den = _num(denominator)
    if den <= 0:
        return 0.0
    value = num / den
    return value if math.isfinite(value) else 0.0


def _sanitize_numbers(value: Any) -> Any:
    """递归把非有限浮点替换为 None，保证诊断结果可严格 JSON 序列化。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_numbers(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_numbers(v) for v in value)
    return value


def _price_band(price: float) -> str:
    for name, lo, hi in PRICE_BANDS:
        if lo <= price <= hi:
            return name
    return "未知"


def _mean(values: List[float]) -> float:
    return (sum(values) / len(values)) if values else 0.0


def _fmt_opt_pct(value: Any) -> str:
    return "-" if value is None else f"{_num(value):.2%}"


def _fmt_opt_num(value: Any) -> str:
    return "-" if value is None else f"{_num(value):.2f}"


def _fmt_signed(value: Any, pct: bool = False) -> str:
    if value is None:
        return "-"
    v = _num(value)
    return f"{v:+.2%}" if pct else f"{v:+.2f}"


#: 实盘 schema 的键名别名（`2026-12-13_tangxiaomu_input.json` 用 videos / jiuyifang_orders / audience_profile）
WORKS_KEY_ALIASES: Tuple[str, ...] = ("works", "videos", "douyin_videos")
ORDERS_KEY_ALIASES: Tuple[str, ...] = ("orders", "jiuyifang_orders")
FAN_KEY_ALIASES: Tuple[str, ...] = ("fan_profile", "audience_profile")

#: 逐作品缺失时回退到 account_summary 的 7 日均值字段
SUMMARY_FALLBACK_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("completion_5s_rate", "completion_5s_rate_7d"),
    ("avg_watch_sec", "avg_watch_sec_7d"),
    ("bounce_2s_rate", "bounce_2s_rate_7d"),
    ("completion_rate", "completion_rate_7d"),
)


def _pick(payload: Dict[str, Any], aliases) -> Any:
    """按别名顺序取第一个非空值。"""
    for key in aliases:
        v = payload.get(key)
        if v:
            return v
    return None


def _present_mean(works: List[Dict[str, Any]], field: str) -> Tuple[List[float], bool]:
    """只对**显式提供且为有限数值**的作品求均值（缺失或非有限值不得当 0 稀释）。

    返回 (值列表, 是否有任何作品显式提供有效有限值)。
    """
    vals: List[float] = []
    for w in works:
        if not isinstance(w, dict):
            continue
        v = _opt_num(w.get(field))
        if v is not None:
            vals.append(v)
    return vals, bool(vals)


def _order_price(order: Dict[str, Any]) -> float:
    """订单单价：`price` 缺失或 <= 0 时依次回退 `gmv` / `pay_amount`。

    实盘订单行常只有 `gmv` / `pay_amount` 而无 `price`，不回退会让
    价格带全部落到「未知」，GPM 与推荐价格带失真。
    """
    price = _num(order.get("price"))
    if price > 0:
        return price
    for key in ("gmv", "pay_amount"):
        v = _num(order.get(key))
        if v > 0:
            return v
    return 0.0


# ---------------------------------------------------------------- 指标计算

def compute_works_metrics(works: List[Dict[str, Any]],
                          account_summary: Dict[str, Any] = None) -> Dict[str, Any]:
    """作品维度指标：零推流压流率 / 2s 跳出 / 完播 / 五维互动率。

    `account_summary` 可选（实盘 schema 提供的账号 7 日均值）：
      · 各比率字段只对**显式提供**该字段的作品求均值，避免缺失被当 0 稀释；
      · 逐作品均未提供时回退读取 `account_summary` 的 `*_7d` 字段；
      · 逐作品互动率合计全 0 时保留 `account_engagement_rate` 参考字段。
    """
    summary = account_summary or {}
    n = len(works)
    plays_list = [_num(w.get("plays")) for w in works]
    zero_push = [w for w, p in zip(works, plays_list) if p < ZERO_PUSH_PLAYS]
    total_plays = sum(plays_list)

    def _avg(field: str, summary_key: str) -> float:
        vals, has = _present_mean(works, field)
        if has:
            return _mean(vals)
        return _num(summary.get(summary_key)) if summary else 0.0

    bounce_avg = _avg("bounce_2s_rate", "bounce_2s_rate_7d")
    comp5_avg = _avg("completion_5s_rate", "completion_5s_rate_7d")
    comp_avg = _avg("completion_rate", "completion_rate_7d")
    watch_avg = _avg("avg_watch_sec", "avg_watch_sec_7d")

    engagement: Dict[str, float] = {}
    engagement_totals: Dict[str, float] = {}
    for key, field in ENGAGEMENT_DIMS:
        total = sum(_num(w.get(field)) for w in works)
        engagement_totals[key] = total
        engagement[key] = _rate(total, total_plays)

    out: Dict[str, Any] = {
        "works_count": n,
        "total_plays": total_plays,
        "zero_push_count": len(zero_push),
        "zero_push_rate": _rate(len(zero_push), n),
        "zero_push_titles": [str(w.get("title") or "") for w in zero_push][:10],
        "bounce_2s_rate_avg": bounce_avg,
        "completion_5s_rate_avg": comp5_avg,
        "completion_rate_avg": comp_avg,
        "avg_watch_sec_avg": watch_avg,
        "engagement_rates": engagement,
        "engagement_totals": engagement_totals,
    }
    if summary and not any(v > 0 for v in engagement.values()):
        acct_eng = summary.get("engagement_rate_7d")
        if acct_eng is not None:
            out["account_engagement_rate"] = _num(acct_eng)
    return out


def compute_order_metrics(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    """订单维度指标：按品类 / 价格带的 GPM 与退款率。"""
    by_category: Dict[str, Dict[str, float]] = {}
    by_band: Dict[str, Dict[str, float]] = {}
    sku_stats: Dict[str, Dict[str, float]] = {}

    total_gmv = 0.0
    total_paid = 0
    total_refunded = 0
    settlement_total = Decimal("0.00")
    commission_total = Decimal("0.00")
    effective_commission = Decimal("0.00")
    effective_paid = Decimal("0.00")
    personal_settled = Decimal("0.00")
    personal_known = True
    settlement_known = True
    commission_known = True
    effective_commission_known = True
    effective_paid_known = True
    unique_orders = _dedupe_order_snapshots(orders or [])

    for o in unique_orders:
        if not isinstance(o, dict):
            continue
        sku = str(o.get("sku") or "").strip()
        cat = str(o.get("category") or "未分类")
        price = _order_price(o)
        band = _price_band(price) if price > 0 else "未知"
        status = str(o.get("status") or "paid").lower()
        gmv = _num(o.get("gmv"))
        commission = _num(o.get("commission"))
        settle_raw = o.get("estimated_settlement_amount", o.get("settle_amount"))
        commission_raw = o.get("estimated_commission", o.get("commission"))
        settled_raw = o.get("personal_settled_commission")
        refunded = status == "refunded"
        settle_value = _money(settle_raw)
        commission_value = _money(commission_raw)
        if settle_value is not None:
            settlement_total += settle_value
        else:
            settlement_known = False
        if commission_value is not None:
            commission_total += commission_value
            if not refunded:
                effective_commission += commission_value
        else:
            commission_known = False
            if not refunded:
                effective_commission_known = False
        paid_amount = o.get("actual_paid_amount", o.get("pay_amount"))
        if not refunded:
            paid_value = _money(paid_amount)
            if paid_value is not None:
                effective_paid += paid_value
            else:
                effective_paid_known = False
        settled_value = _money(settled_raw)
        if settled_value is None:
            personal_known = False
        else:
            personal_settled += settled_value

        for bucket, key in ((by_category, cat), (by_band, band)):
            slot = bucket.setdefault(key, {"gmv": 0.0, "commission": 0.0,
                                          "paid": 0.0, "refunded": 0.0})
            if status == "refunded":
                slot["refunded"] += 1.0
            else:
                slot["paid"] += 1.0
                slot["gmv"] += gmv
                slot["commission"] += commission

        if sku:
            s = sku_stats.setdefault(sku, {"gmv": 0.0, "paid": 0.0,
                                           "refunded": 0.0,
                                           "category": cat, "price": price})
            if status == "refunded":
                s["refunded"] += 1.0
            else:
                s["paid"] += 1.0
                s["gmv"] += gmv

        if status == "refunded":
            total_refunded += 1
        else:
            total_paid += 1
            total_gmv += gmv

    def _finalize(bucket: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, v in bucket.items():
            n = v["paid"] + v["refunded"]
            out[key] = {
                "orders": n,
                "gmv": round(v["gmv"], 2),
                "commission": round(v["commission"], 2),
                "refund_rate": round(_rate(v["refunded"], n), 4),
            }
        return out

    sku_out = {}
    for sku, v in sku_stats.items():
        n = v["paid"] + v["refunded"]
        sku_out[sku] = {
            "orders": n,
            "gmv": round(v["gmv"], 2),
            "refund_rate": round(_rate(v["refunded"], n), 4),
            "category": v["category"],
            "price": v["price"],
        }

    n_all = total_paid + total_refunded
    return {
        "orders_count": n_all,
        "total_gmv": round(total_gmv, 2),
        "refund_rate": round(_rate(total_refunded, n_all), 4),
        "by_category": _finalize(by_category),
        "by_price_band": _finalize(by_band),
        "by_sku": sku_out,
        "order_financials": {
            "estimated_settlement_amount": _money_out(settlement_total) if settlement_known else None,
            "estimated_commission": _money_out(commission_total) if commission_known else None,
            "effective_commission_after_refunds": _money_out(effective_commission) if effective_commission_known else None,
            "effective_paid_amount": _money_out(effective_paid) if effective_paid_known else None,
            "personal_settled_commission": _money_out(personal_settled) if personal_known else None,
        },
    }


def _money(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            return None
        return result.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _money_out(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _dedupe_order_snapshots(orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    latest: Dict[str, Dict[str, Any]] = {}
    anonymous: List[Dict[str, Any]] = []
    for order in orders:
        if not isinstance(order, dict):
            continue
        parent = str(order.get("order_id") or "").strip()
        child = str(order.get("sub_order_id") or "").strip()
        source = str(order.get("source") or "jiuyifang").strip()
        if not child:
            anonymous.append(order)
            continue
        key = child
        previous = latest.get(key)
        stamp = str(order.get("status_updated_at") or order.get("updated_at") or "")
        old_stamp = str((previous or {}).get("status_updated_at") or (previous or {}).get("updated_at") or "")
        status = str(order.get("status") or "").lower()
        old_status = str((previous or {}).get("status") or "").lower()
        if previous is None or (stamp, status == "refunded", source == "buyin") > (
                old_stamp, old_status == "refunded",
                str(previous.get("source") or "jiuyifang").strip() == "buyin"):
            latest[key] = order
    return anonymous + list(latest.values())


def compute_gpm(works: List[Dict[str, Any]],
                orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    """GPM（千次播放成交额）：按品类与价格带分别计算。"""
    plays_by_cat: Dict[str, float] = {}
    plays_by_band: Dict[str, float] = {}
    for w in works or []:
        plays = _num(w.get("plays"))
        cat = str(w.get("category") or "未分类")
        price = _num(w.get("price"))
        plays_by_cat[cat] = plays_by_cat.get(cat, 0.0) + plays
        band = _price_band(price) if price > 0 else "未知"
        plays_by_band[band] = plays_by_band.get(band, 0.0) + plays

    gmv_by_cat: Dict[str, float] = {}
    gmv_by_band: Dict[str, float] = {}
    for o in orders or []:
        if str(o.get("status") or "paid").lower() == "refunded":
            continue
        gmv = _num(o.get("gmv"))
        cat = str(o.get("category") or "未分类")
        price = _order_price(o)
        gmv_by_cat[cat] = gmv_by_cat.get(cat, 0.0) + gmv
        band = _price_band(price) if price > 0 else "未知"
        gmv_by_band[band] = gmv_by_band.get(band, 0.0) + gmv

    def _gpm_map(gmv_map, plays_map) -> Dict[str, Optional[float]]:
        keys = set(gmv_map) | set(plays_map)
        out: Dict[str, Optional[float]] = {}
        for k in sorted(keys):
            plays = plays_map.get(k, 0.0)
            out[k] = round(_rate(gmv_map.get(k, 0.0), plays) * 1000.0, 2) if plays > 0 else None
        return out

    total_plays = sum(plays_by_cat.values())
    total_gmv = sum(gmv_by_cat.values())
    return {
        "overall_gpm": round(_rate(total_gmv, total_plays) * 1000.0, 2),
        "by_category": _gpm_map(gmv_by_cat, plays_by_cat),
        "by_price_band": _gpm_map(gmv_by_band, plays_by_band),
    }


def compute_growth_metrics(works: List[Dict[str, Any]],
                           account_summary: Dict[str, Any] = None) -> Dict[str, Any]:
    """涨粉效率：千次播放净涨粉 / 千次播放吸粉 / 主页访问率（同周期配对，不跨周期混算）。"""
    summary = account_summary or {}
    works_plays = sum(_num(w.get("plays")) for w in works or [])
    works_net_fans = sum(_num(w.get("net_fans")) for w in works or [])
    works_new_vals = [_opt_num(w.get("new_fans")) for w in works or []]
    works_new_vals = [v for v in works_new_vals if v is not None]
    works_new_fans = sum(works_new_vals) if works_new_vals else None
    works_profile_visits = sum(_num(w.get("profile_visits")) for w in works or [])

    plays_7d = _opt_num(summary.get("total_plays_7d"))
    net_7d = _opt_num(summary.get("net_fans_7d"))
    new_7d = _opt_num(summary.get("new_fans_7d"))
    use_7d = plays_7d is not None and plays_7d > 0 and (net_7d is not None or new_7d is not None)
    if use_7d:
        period = "7d"
        total_plays = plays_7d
        net_fans = net_7d
        new_fans = new_7d
    else:
        period = "works"
        total_plays = works_plays
        net_fans = works_net_fans
        new_fans = works_new_fans

    net_per_1k = (round(net_fans / total_plays * 1000.0, 4)
                  if net_fans is not None and total_plays > 0 else None)
    new_per_1k = (round(new_fans / total_plays * 1000.0, 4)
                  if new_fans is not None and total_plays > 0 else None)
    if net_per_1k is not None and new_per_1k is not None and net_per_1k > new_per_1k:
        net_per_1k = new_per_1k
    profile_visit_rate = (round(works_profile_visits / works_plays, 6)
                          if works_plays > 0 else None)
    return {
        "period": period,
        "total_plays": total_plays,
        "net_fans_total": net_fans,
        "new_fans_total": new_fans,
        "profile_visits_total": works_profile_visits,
        "net_fans_per_1k_plays": net_per_1k,
        "new_fans_per_1k_plays": new_per_1k,
        "profile_visit_rate": profile_visit_rate,
    }


def compute_retention_trend(daily_works: List[Dict[str, Any]]) -> Dict[str, Any]:
    """留存趋势：首 2 日 vs 末 2 日的 5s 完播 / 2s 跳出 / 平均播放时长变化量。"""
    rows = [r for r in (daily_works or []) if isinstance(r, dict) and r.get("date")]
    rows.sort(key=lambda r: str(r.get("date")))
    if not rows:
        return {"days": 0, "direction": "unknown", "early": {}, "late": {}, "delta": {}}
    if len(rows) <= 2:
        early_rows, late_rows = rows[:1], rows[-1:]
    else:
        early_rows, late_rows = rows[:2], rows[-2:]

    def _avg(part: List[Dict[str, Any]], field: str) -> Optional[float]:
        vals = [v for r in part for v in (_opt_num(r.get(field)),) if v is not None]
        return _mean(vals) if vals else None

    fields = ("completion_5s_rate", "bounce_2s_rate", "avg_watch_sec")
    early = {f: _avg(early_rows, f) for f in fields}
    late = {f: _avg(late_rows, f) for f in fields}
    delta: Dict[str, Optional[float]] = {}
    for f in fields:
        if early.get(f) is not None and late.get(f) is not None:
            delta[f] = round(late[f] - early[f], 6)
        else:
            delta[f] = None

    positive = 0
    negative = 0
    if delta["completion_5s_rate"] is not None:
        if delta["completion_5s_rate"] > 0.01:
            positive += 1
        elif delta["completion_5s_rate"] < -0.01:
            negative += 1
    if delta["bounce_2s_rate"] is not None:
        if delta["bounce_2s_rate"] < -0.01:
            positive += 1
        elif delta["bounce_2s_rate"] > 0.01:
            negative += 1
    if delta["avg_watch_sec"] is not None:
        if delta["avg_watch_sec"] > 0.3:
            positive += 1
        elif delta["avg_watch_sec"] < -0.3:
            negative += 1
    if positive >= 2 and positive > negative:
        direction = "improving"
    elif negative >= 2 and negative > positive:
        direction = "deteriorating"
    else:
        direction = "flat"
    return {
        "days": len(rows),
        "early_dates": [str(r.get("date")) for r in early_rows],
        "late_dates": [str(r.get("date")) for r in late_rows],
        "early": early,
        "late": late,
        "delta": delta,
        "direction": direction,
    }


def compute_traffic_sources(traffic_sources: Any) -> Dict[str, Any]:
    """流量来源占比（推荐 / 搜索 / 关注）。"""
    items: List[Dict[str, Any]] = []
    if isinstance(traffic_sources, dict):
        for name, share in traffic_sources.items():
            items.append({"source": str(name), "share": _num(share)})
    elif isinstance(traffic_sources, list):
        for row in traffic_sources:
            if isinstance(row, dict):
                items.append(_sanitize_numbers(dict(row)))
    if not items:
        return {}
    total_share = sum(_num(i.get("share")) for i in items)
    if total_share > 1.0 + 1e-6:
        for i in items:
            i["share"] = round(_num(i.get("share")) / total_share, 6)

    def _share(token: str) -> Optional[float]:
        hit = [i for i in items if token in str(i.get("source") or "")]
        if not hit:
            return None
        return round(sum(_num(i.get("share")) for i in hit), 6)

    return {
        "items": items,
        "recommend_share": _share("推荐"),
        "search_share": _share("搜索"),
        "follow_share": _share("关注"),
    }


def compute_ecommerce_funnel(works: List[Dict[str, Any]],
                             orders: List[Dict[str, Any]],
                             funnel_input: Dict[str, Any] = None) -> Dict[str, Any]:
    """电商转化漏斗：CTR / CVR / 直接与引流 GMV / 净 GMV / 净 GPM / 综合 GPM。"""
    fi = funnel_input or {}
    exposure = fi.get("product_exposure")
    clicks = fi.get("product_clicks")
    if exposure is None:
        exposure = sum(_num(w.get("product_exposure")) for w in works or []
                       if w.get("product_exposure") is not None)
    if clicks is None:
        clicks = sum(_num(w.get("product_clicks")) for w in works or []
                     if w.get("product_clicks") is not None)
    exposure = _num(exposure) if exposure is not None else 0.0
    clicks = _num(clicks) if clicks is not None else 0.0

    product_ctr = _opt_num(fi.get("product_ctr"))
    if product_ctr is None:
        if exposure > 0 and clicks > 0:
            product_ctr = _rate(clicks, exposure)
        else:
            vals, has = _present_mean(works, "product_ctr")
            product_ctr = _mean(vals) if has else None

    paid_count = sum(1 for o in orders or []
                     if str(o.get("status") or "paid").lower() != "refunded")
    click_to_pay_cvr = _opt_num(fi.get("click_to_pay_cvr"))
    if click_to_pay_cvr is None:
        if clicks > 0 and orders:
            click_to_pay_cvr = _rate(paid_count, clicks)
        else:
            vals, has = _present_mean(works, "click_to_pay_cvr")
            click_to_pay_cvr = _mean(vals) if has else None

    direct_gmv = fi.get("direct_gmv")
    if direct_gmv is None:
        direct_gmv = sum(_num(w.get("direct_gmv")) for w in works or [])
    drainage_gmv = fi.get("drainage_gmv")
    if drainage_gmv is None:
        drainage_gmv = sum(_num(w.get("drainage_gmv")) for w in works or [])
    live_drainage_gmv = fi.get("live_drainage_gmv")
    if live_drainage_gmv is None:
        live_drainage_gmv = sum(_num(w.get("live_drainage_gmv")) for w in works or [])
    direct_gmv = _num(direct_gmv)
    drainage_gmv = _num(drainage_gmv)
    live_drainage_gmv = _num(live_drainage_gmv)

    total_plays = _num(fi.get("views"))
    if total_plays <= 0:
        total_plays = sum(_num(w.get("plays")) for w in works or [])

    net_paid_gmv = sum(_num(o.get("gmv")) for o in orders or []
                       if str(o.get("status") or "paid").lower() != "refunded")
    if not orders and fi.get("net_paid_gmv") is not None:
        net_paid_gmv = _num(fi.get("net_paid_gmv"))

    total_attributed = round(direct_gmv + drainage_gmv, 2)
    if total_attributed > 0:
        comprehensive_gmv = total_attributed
    else:
        covered = 0.0
        for o in orders or []:
            if str(o.get("status") or "paid").lower() == "refunded":
                continue
            source = str(o.get("traffic_source") or "")
            if "橱窗" in source or "直播" in source:
                covered += _num(o.get("gmv"))
        uncovered = max(0.0, drainage_gmv - covered)
        comprehensive_gmv = round(net_paid_gmv + uncovered, 2)

    net_gpm = round(_rate(net_paid_gmv, total_plays) * 1000.0, 2)
    comprehensive_gpm = round(_rate(comprehensive_gmv, total_plays) * 1000.0, 2)
    fi_net_gpm = _opt_num(fi.get("net_gpm"))
    if fi_net_gpm is not None:
        net_gpm = round(fi_net_gpm, 2)
    fi_comp_gpm = _opt_num(fi.get("comprehensive_gpm"))
    if fi_comp_gpm is not None:
        comprehensive_gpm = round(fi_comp_gpm, 2)
    exp_to_pay = _opt_num(fi.get("exposure_to_pay_rate"))

    hero_videos = []
    for w in works or []:
        if _num(w.get("drainage_gmv")) > 0:
            hero_videos.append({
                "title": str(w.get("title") or ""),
                "video_id": w.get("video_id"),
                "published_at": w.get("published_at"),
                "drainage_gmv": round(_num(w.get("drainage_gmv")), 2),
                "direct_gmv": round(_num(w.get("direct_gmv")), 2),
                "plays": _num(w.get("plays")),
            })
    hero_videos.sort(key=lambda v: -v["drainage_gmv"])

    return {
        "views": round(total_plays, 2),
        "product_exposure": round(exposure, 2),
        "product_clicks": round(clicks, 2),
        "product_ctr": round(product_ctr, 6) if product_ctr is not None else None,
        "click_to_pay_cvr": (round(click_to_pay_cvr, 6)
                             if click_to_pay_cvr is not None else None),
        "exposure_to_pay_rate": (round(exp_to_pay, 6)
                                 if exp_to_pay is not None else None),
        "direct_gmv": round(direct_gmv, 2),
        "drainage_gmv": round(drainage_gmv, 2),
        "live_drainage_gmv": round(live_drainage_gmv, 2),
        "total_attributed_gmv": round(direct_gmv + drainage_gmv, 2),
        "net_paid_gmv": round(net_paid_gmv, 2),
        "net_gpm": net_gpm,
        "comprehensive_gpm": comprehensive_gpm,
        "drainage_gmv_total": round(drainage_gmv, 2),
        "drainage_hero_videos": hero_videos,
    }


def compute_fan_mismatch(fan_profile: Dict[str, Any]) -> Dict[str, Any]:
    """老粉画像错配指数（0~1，越高越错配）。

    仅对实际提供的维度求均值（缺失维度不参与归一化，避免把缺失当 0 虚高错配）：
      · 50 岁以上占比（目标人群为 25~45 岁女性）
      · 非女粉占比（1 - female_ratio）
      · 非目标兴趣占比（1 - target_interest_ratio）
      · 非重度活跃占比（1 - active_heavy_ratio）
    """
    fp = fan_profile or {}

    def _present(key: str) -> Optional[float]:
        val = fp.get(key)
        if val is None:
            return None
        num = _opt_num(val)
        if num is None:
            return None
        return max(0.0, min(1.0, num))

    age_over_50 = _present("age_over_50_ratio")
    female = _present("female_ratio")
    interest = _present("target_interest_ratio")
    active = _present("active_heavy_ratio")

    parts: Dict[str, float] = {}
    if age_over_50 is not None:
        parts["age_over_50"] = age_over_50
    if female is not None:
        parts["non_female"] = max(0.0, min(1.0, 1.0 - female))
    if interest is not None:
        parts["non_target_interest"] = max(0.0, min(1.0, 1.0 - interest))
    if active is not None:
        parts["non_active_heavy"] = max(0.0, min(1.0, 1.0 - active))

    index = (sum(parts.values()) / len(parts)) if parts else 0.0
    return {"index": round(index, 4), "components": parts,
            "dimensions_used": sorted(parts.keys()),
            "fan_profile": {k: _opt_num(fp.get(k)) for k in
                            ("age_over_50_ratio", "female_ratio",
                             "target_interest_ratio", "active_heavy_ratio")}}


# ---------------------------------------------------------------- 根因诊断

def _diag(priority: str, code: str, title: str, detail: str,
          weight: float, actions: List[str]) -> Dict[str, Any]:
    return {"priority": priority, "code": code, "title": title,
            "detail": detail, "weight": round(float(weight), 4),
            "actions": actions}


def _funnel_diagnoses(metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    """电商漏斗分支：高点击低转化 / 低商品点击 / 引流爆品。"""
    fm = metrics.get("ecommerce_funnel") or {}
    out: List[Dict[str, Any]] = []
    ctr = fm.get("product_ctr")
    cvr = fm.get("click_to_pay_cvr")
    if ctr is not None and cvr is not None:
        ctr, cvr = _num(ctr), _num(cvr)
        if ctr >= PRODUCT_CTR_HIGH and cvr < CLICK_TO_PAY_CVR_LOW:
            out.append(_diag(
                "P1", "HIGH_CTR_LOW_CVR",
                "商品点击高但支付转化偏低（客单/信任承接瓶颈）",
                f"商品点击率 {ctr:.2%}（≥{PRODUCT_CTR_HIGH:.0%}）但点击支付转化率 "
                f"{cvr:.2%}（<{CLICK_TO_PAY_CVR_LOW:.0%}）",
                max(0.0, 1.0 - cvr / max(CLICK_TO_PAY_CVR_LOW, 1e-6)),
                ["用低客单刚需款引流进橱窗承接，再导流高客单主推款",
                 "口播前置尺码/版型真话，降低下单顾虑与退款"]))
    if ctr is not None and _num(ctr) < PRODUCT_CTR_LOW:
        ctr = _num(ctr)
        out.append(_diag(
            "P1", "LOW_PRODUCT_CTR", "商品点击率偏低（内容种草与商品脱节）",
            f"商品点击率 {ctr:.2%}（告警 {PRODUCT_CTR_LOW:.0%}）",
            max(0.0, (PRODUCT_CTR_LOW - ctr) / PRODUCT_CTR_LOW),
            ["前 10s 强化上身对比与细节特写",
             "画面加商品锚点引导（挂车贴片/口播指路小黄车）"]))
    heroes = fm.get("drainage_hero_videos") or []
    if _num(fm.get("drainage_gmv_total")) > 0 and heroes:
        out.append(_diag(
            "P2", "DRAINAGE_HERO",
            "存在引流爆品视频（短视频引流成交）",
            f"引流成交金额 {_num(fm.get('drainage_gmv_total')):.2f} 元，"
            f"共 {len(heroes)} 条视频引流成交，TOP1：{heroes[0].get('title', '')[:24]}",
            0.2,
            ["肯定“低客单引流进橱窗收割高客单”路径，复用该视频结构",
             "在标题/口播中保留引流款的低门槛锚点"]))
    return out


def _ip_diagnoses(metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    """IP 模式分支：千次吸粉率 / 收藏率 / 评论率 / 搜索占比 / 整体完播。"""
    gm = metrics.get("growth") or {}
    wm = metrics.get("works") or {}
    ts = metrics.get("traffic") or {}
    out: List[Dict[str, Any]] = []
    fans_1k = gm.get("new_fans_per_1k_plays")
    if gm.get("total_plays") and fans_1k is not None and _num(fans_1k) < IP_NEW_FANS_PER_1K_LOW:
        fans_1k = _num(fans_1k)
        out.append(_diag(
            "P1", "LOW_FANS_PER_1K", "千次播放吸粉率偏低",
            f"千次播放吸粉 {fans_1k:.2f}（告警 {IP_NEW_FANS_PER_1K_LOW:g}）",
            max(0.0, (IP_NEW_FANS_PER_1K_LOW - fans_1k) / IP_NEW_FANS_PER_1K_LOW),
            ["结尾加关注理由与系列预告，形成追更动机",
             "账号主页/置顶作品补足人设与作品导航"]))
    eng = wm.get("engagement_rates") or {}
    save_rate = _num(eng.get("save_rate"))
    comment_rate = _num(eng.get("comment_rate"))
    if wm.get("works_count") and save_rate < IP_SAVE_RATE_LOW:
        out.append(_diag(
            "P1", "LOW_SAVE_RATE", "收藏率偏低",
            f"收藏率 {save_rate:.2%}（告警 {IP_SAVE_RATE_LOW:.1%}）",
            max(0.0, (IP_SAVE_RATE_LOW - save_rate) / IP_SAVE_RATE_LOW),
            ["把方法论/清单做成可截图收藏的干货卡点",
             "口播明确提示“先收藏再看”"]))
    if wm.get("works_count") and comment_rate < IP_COMMENT_RATE_LOW:
        out.append(_diag(
            "P2", "LOW_COMMENT_RATE", "评论率偏低",
            f"评论率 {comment_rate:.2%}（告警 {IP_COMMENT_RATE_LOW:.1%}）",
            max(0.0, (IP_COMMENT_RATE_LOW - comment_rate) / IP_COMMENT_RATE_LOW),
            ["结尾抛一个有争议/可回答的问题",
             "置顶评论补充延伸资料并引导讨论"]))
    search_share = ts.get("search_share")
    if search_share is not None and _num(search_share) < IP_SEARCH_SHARE_LOW:
        search_share = _num(search_share)
        out.append(_diag(
            "P1", "LOW_SEARCH_SHARE", "搜索流量占比偏低",
            f"搜索流量占比 {search_share:.1%}（告警 {IP_SEARCH_SHARE_LOW:.0%}）",
            max(0.0, (IP_SEARCH_SHARE_LOW - search_share) / IP_SEARCH_SHARE_LOW),
            ["标题/字幕嵌入垂类高频搜索词与型号关键词",
             "做同名系列合集，累积搜索权重"]))
    cr = _num(wm.get("completion_rate_avg"))
    if 0 < cr < COMPLETION_WARN:
        out.append(_diag(
            "P1", "IP_COMPLETION", "整体完播率偏低",
            f"完播均值 {cr:.1%}（告警 {COMPLETION_WARN:.0%}）",
            1.0 - cr,
            ["压缩到 30~60s，删掉无效铺垫",
             "每 5~8s 设一个信息钩子/转折"]))
    return out


def build_diagnoses(metrics: Dict[str, Any],
                    mode: str = "ecommerce") -> List[Dict[str, Any]]:
    """按权重产出 P0/P1/P2 根因诊断列表（支持 ecommerce / ip 双模式）。"""
    mode = mode if mode in ("ecommerce", "ip") else "ecommerce"
    wm = metrics.get("works") or {}
    om = metrics.get("orders") or {}
    fm = metrics.get("fan") or {}
    gpm = metrics.get("gpm") or {}
    out: List[Dict[str, Any]] = []

    zr = _num(wm.get("zero_push_rate"))
    if zr > 0:
        pri = "P0" if zr >= 0.30 else "P1"
        out.append(_diag(
            pri, "ZERO_PUSH", "零推流压流",
            f"播放量 < {ZERO_PUSH_PLAYS} 的作品占比 {zr:.1%}"
            f"（{wm.get('zero_push_count')}/{wm.get('works_count')}）",
            zr,
            ["核查片头首帧是否黑屏、封面是否白边/低质",
             "核查标题话题是否精准垂类、是否含站外导流或极限词",
             "核查素材是否与历史成片高度重复（查重压流）"]))

    b2 = _num(wm.get("bounce_2s_rate_avg"))
    if b2 >= BOUNCE_2S_WARN:
        pri = "P0" if b2 >= BOUNCE_2S_BLOCK else "P1"
        out.append(_diag(
            pri, "BOUNCE_2S", "前 2 秒跳出过高",
            f"2s 跳出均值 {b2:.1%}（告警 {BOUNCE_2S_WARN:.0%}）",
            b2,
            ["重写黄金前 3 秒钩子：首句直给上身效果/痛点",
             "去掉片头空镜与寒暄，第 0 帧即正片",
             "压缩气口，前 3 秒内至少 2 个切点"]))

    c5 = _num(wm.get("completion_5s_rate_avg"))
    if mode == "ecommerce" and 0 < c5 < COMPLETION_5S_WARN:
        out.append(_diag(
            "P1", "COMPLETION_5S", "5 秒完播偏低",
            f"5s 完播均值 {c5:.1%}（告警 {COMPLETION_5S_WARN:.0%}）",
            1.0 - c5,
            ["前 5 秒给出明确利益点（版型/显瘦/保暖）",
             "L-cut 提前切入下一句，避免句间冷场"]))

    cr = _num(wm.get("completion_rate_avg"))
    if mode == "ecommerce" and 0 < cr < COMPLETION_WARN:
        out.append(_diag(
            "P2", "COMPLETION", "整体完播偏低",
            f"完播均值 {cr:.1%}（告警 {COMPLETION_WARN:.0%}）",
            1.0 - cr,
            ["尾段加决策收口（尺码/颜色怎么选）",
             "中段留一个核心论证长镜，避免平铺直叙"]))

    rr = _num(om.get("refund_rate"))
    if mode == "ecommerce" and rr >= REFUND_RATE_WARN:
        pri = "P0" if rr >= REFUND_RATE_BLOCK else "P1"
        out.append(_diag(
            pri, "REFUND", "退款率偏高",
            f"整体退款率 {rr:.1%}（告警 {REFUND_RATE_WARN:.0%}）",
            rr,
            ["高退款 SKU 进入 high_refund_skus，暂停选品",
             "口播与画面必须与商品实际属性一致（防货不对板）",
             "尺码建议前置，减少尺码不合退款"]))

    mi = _num(fm.get("index"))
    if mi >= FAN_MISMATCH_WARN:
        pri = "P0" if mi >= FAN_MISMATCH_BLOCK else "P1"
        out.append(_diag(
            pri, "FAN_MISMATCH", "老粉画像错配",
            f"错配指数 {mi:.2f}（告警 {FAN_MISMATCH_WARN:.2f}）",
            mi,
            ["选品向账号既有女粉人群（女装/冬季女鞋）收敛",
             "话题与标题向目标垂类收敛，减少泛流量拉偏人群"]))

    og = _num(gpm.get("overall_gpm"))
    if mode == "ecommerce" and 0 < og < GPM_WARN:
        out.append(_diag(
            "P1", "LOW_GPM", "千次播放成交额偏低",
            f"整体 GPM {og:.2f} 元（告警 {GPM_WARN:g}）",
            (GPM_WARN - og) / GPM_WARN,
            ["优先主推高 GPM 品类与价格带",
             "低 GPM 品类降权或暂停"]))

    if mode == "ecommerce":
        out.extend(_funnel_diagnoses(metrics))
    else:
        out.extend(_ip_diagnoses(metrics))

    trend = metrics.get("retention_trend") or {}
    if trend.get("direction") == "deteriorating":
        out.append(_diag(
            "P1", "RETENTION_DETERIORATING", "留存趋势恶化",
            f"首 2 日 → 末 2 日：5s 完播 {trend['delta'].get('completion_5s_rate')}，"
            f"2s 跳出 {trend['delta'].get('bounce_2s_rate')}，"
            f"平均播放时长 {trend['delta'].get('avg_watch_sec')}",
            0.5,
            ["回看近期变差视频的片头与前 5s 结构差异",
             "恢复上一版有效钩子结构并做 A/B"]))

    eng = (wm.get("engagement_rates") or {})
    weak = [k for k, v in eng.items() if _num(v) < 0.005]
    if weak and wm.get("works_count"):
        out.append(_diag(
            "P2", "WEAK_ENGAGEMENT", "互动率偏弱",
            "低于 0.5% 的互动维度：" + ", ".join(sorted(weak)),
            0.2,
            ["评论区置顶尺码/颜色提问，拉升评论率",
             "引导收藏（尺码对照/穿搭公式）"]))

    pri_rank = {"P0": 0, "P1": 1, "P2": 2}
    out.sort(key=lambda d: (pri_rank.get(d["priority"], 3), -d["weight"]))
    return out


# ---------------------------------------------------------------- 反哺 guidance

def build_next_batch_guidance(metrics: Dict[str, Any],
                              diagnoses: List[Dict[str, Any]]) -> Dict[str, Any]:
    """产出标准化 next_batch_guidance.json（可直接喂给选品评分器）。"""
    om = metrics.get("orders") or {}
    gpm = metrics.get("gpm") or {}
    wm = metrics.get("works") or {}

    by_cat = om.get("by_category") or {}
    cat_gpm = gpm.get("by_category") or {}

    boost_categories: List[str] = []
    penalize_skus: List[str] = []
    high_refund_skus: List[str] = []

    for cat, stat in by_cat.items():
        if _num(stat.get("refund_rate")) >= REFUND_RATE_WARN:
            continue
        if _num(cat_gpm.get(cat)) >= GPM_WARN or _num(stat.get("gmv")) > 0:
            if _num(cat_gpm.get(cat)) >= GPM_WARN:
                boost_categories.append(cat)
    if not boost_categories:
        # 无 GPM 证据时退化为"有成交且退款可控"的品类
        boost_categories = [c for c, s in by_cat.items()
                            if _num(s.get("gmv")) > 0
                            and _num(s.get("refund_rate")) < REFUND_RATE_WARN]

    for sku, stat in (om.get("by_sku") or {}).items():
        if _num(stat.get("refund_rate")) >= REFUND_RATE_WARN:
            high_refund_skus.append(sku)
            penalize_skus.append(sku)
        elif _num(stat.get("orders")) > 0 and _num(stat.get("gmv")) <= 0:
            penalize_skus.append(sku)

    # 推荐价格带：取 GPM 最高的非高退款价格带
    band_gpm = gpm.get("by_price_band") or {}
    band_refund = {k: _num(v.get("refund_rate")) for k, v in
                   (om.get("by_price_band") or {}).items()}
    best_band = ""
    best_score = -1.0
    for name, _lo, _hi in PRICE_BANDS:
        g = _num(band_gpm.get(name))
        r = band_refund.get(name, 0.0)
        if g <= 0 or r >= REFUND_RATE_WARN:
            continue
        if g > best_score:
            best_score = g
            best_band = name
    band_bounds = {name: (lo, hi) for name, lo, hi in PRICE_BANDS}
    if best_band:
        lo, hi = band_bounds[best_band]
        recommended_price_band = {"label": best_band, "min": lo,
                                  "max": min(hi, 9999.0)}
    else:
        recommended_price_band = {"label": "¥80-299", "min": 80.0, "max": 299.99}

    codes = {d["code"] for d in diagnoses}
    hook_directives: List[str] = []
    if "BOUNCE_2S" in codes or "ZERO_PUSH" in codes:
        hook_directives.append("第 0 帧即正片，首帧零黑屏零白边")
        hook_directives.append("前 3 秒首句直给上身效果或痛点，删掉寒暄")
        hook_directives.append("前 10 秒保持 2~5 个切点")
    if "COMPLETION_5S" in codes:
        hook_directives.append("前 5 秒给出明确利益点（版型/显瘦/保暖）")
    if "COMPLETION" in codes:
        hook_directives.append("尾段加决策收口：尺码/颜色怎么选")
    if not hook_directives:
        hook_directives.append("维持现有钩子结构，持续 A/B 首句")

    tagging_directives: List[str] = [
        "标题与话题只用 3~5 个精准垂类词，剔除旅游/泛生活等跑偏词",
        "严禁站外导流与利益诱导词（微信/小程序/私信领福利等）",
    ]
    if "FAN_MISMATCH" in codes:
        tagging_directives.append("话题向账号既有女粉垂类收敛，避免泛流量拉偏人群")
    if "WEAK_ENGAGEMENT" in codes:
        tagging_directives.append("评论区置顶尺码/颜色提问，拉升评论率")

    cover_style = "clean_natural" if "ZERO_PUSH" in codes else "gold_template"
    if "ZERO_PUSH" in codes:
        cover_style_reason = "零推流压流命中：优先纯净自然高清帧封面（零大字、零白边）"
    else:
        cover_style_reason = "无压流迹象：维持烫金模板封面"

    funnel = metrics.get("ecommerce_funnel") or {}
    drainage_heroes = funnel.get("drainage_hero_videos") or []
    if "DRAINAGE_HERO" in codes:
        hook_directives.append("复用引流爆品视频结构：低客单引流款锚点前置，导流橱窗高客单")
    if "HIGH_CTR_LOW_CVR" in codes:
        hook_directives.append("口播前置尺码/版型真话，降低下单顾虑")
    if "LOW_PRODUCT_CTR" in codes:
        hook_directives.append("前 10s 强化上身对比、细节特写与商品锚点引导")

    return {
        "boost_categories": sorted(set(boost_categories)),
        "penalize_skus": sorted(set(penalize_skus)),
        "high_refund_skus": sorted(set(high_refund_skus)),
        "recommended_price_band": recommended_price_band,
        "recommended_cover_style": cover_style,
        "recommended_cover_style_reason": cover_style_reason,
        "hook_directives": hook_directives,
        "tagging_directives": tagging_directives,
        "drainage_hero_videos": drainage_heroes,
        "drainage_gmv_total": funnel.get("drainage_gmv_total", 0.0),
        "source_metrics": {
            "zero_push_rate": wm.get("zero_push_rate"),
            "bounce_2s_rate_avg": wm.get("bounce_2s_rate_avg"),
            "refund_rate": om.get("refund_rate"),
            "overall_gpm": gpm.get("overall_gpm"),
            "fan_mismatch_index": (metrics.get("fan") or {}).get("index"),
            "product_ctr": funnel.get("product_ctr"),
            "click_to_pay_cvr": funnel.get("click_to_pay_cvr"),
            "net_gpm": funnel.get("net_gpm"),
            "comprehensive_gpm": funnel.get("comprehensive_gpm"),
            "new_fans_per_1k_plays": (metrics.get("growth") or {}).get("new_fans_per_1k_plays"),
        },
    }


# ---------------------------------------------------------------- 四维体检卡

def _health(dimension: str, status: str, value: str, detail: str) -> Dict[str, Any]:
    return {"dimension": dimension, "status": status, "value": value, "detail": detail}


def build_health_card(metrics: Dict[str, Any], mode: str = "ecommerce") -> List[Dict[str, Any]]:
    """四维体检卡：曝光度 / 播放量 / 粉丝增长 / 销量变现。"""
    mode = mode if mode in ("ecommerce", "ip") else "ecommerce"
    wm = metrics.get("works") or {}
    om = metrics.get("orders") or {}
    fm = metrics.get("ecommerce_funnel") or {}
    gm = metrics.get("growth") or {}
    ts = metrics.get("traffic") or {}
    acct = metrics.get("account_summary") or {}
    card: List[Dict[str, Any]] = []

    if mode == "ecommerce":
        ctr = fm.get("product_ctr")
        if ctr is None:
            card.append(_health("曝光度", "观察", "无数据", "缺少商品曝光/点击数据"))
        else:
            ctr = _num(ctr)
            status = ("达标" if ctr >= PRODUCT_CTR_HIGH
                      else "观察" if ctr >= PRODUCT_CTR_LOW else "告警")
            detail = "商品曝光点击率"
            if ts.get("search_share") is not None:
                detail += f"；搜索流量占比 {_num(ts.get('search_share')):.1%}"
            card.append(_health("曝光度", status, f"{ctr:.2%}", detail))
    else:
        search = ts.get("search_share")
        if search is None:
            search = acct.get("cover_ctr_7d")
            label = "封面点击率（搜索占比缺失）"
        else:
            label = "搜索流量占比"
        if search is None:
            card.append(_health("曝光度", "观察", "无数据", "缺少流量来源数据"))
        else:
            search = _num(search)
            status = ("达标" if search >= IP_SEARCH_SHARE_LOW
                      else "观察" if search >= IP_SEARCH_SHARE_LOW / 2 else "告警")
            card.append(_health("曝光度", status, f"{search:.1%}", label))

    zr = _num(wm.get("zero_push_rate"))
    plays = _num(wm.get("total_plays"))
    if not wm.get("works_count"):
        card.append(_health("播放量", "观察", "无数据", "缺少作品数据"))
    else:
        status = "达标" if zr < 0.10 else "观察" if zr < 0.30 else "告警"
        card.append(_health("播放量", status, f"{plays:.0f}",
                            f"零推流率 {zr:.1%}"))

    if mode == "ip":
        fans_1k = gm.get("new_fans_per_1k_plays")
        if fans_1k is None:
            card.append(_health("粉丝增长", "观察", "无数据", "缺少吸粉数据"))
        else:
            fans_1k = _num(fans_1k)
            status = ("达标" if fans_1k >= IP_NEW_FANS_PER_1K_LOW
                      else "观察" if fans_1k >= IP_NEW_FANS_PER_1K_LOW / 2 else "告警")
            card.append(_health("粉丝增长", status, f"{fans_1k:.2f}",
                                "千次播放吸粉率"))
    else:
        net_1k = gm.get("net_fans_per_1k_plays")
        if net_1k is None:
            card.append(_health("粉丝增长", "观察", "无数据", "缺少涨粉数据"))
        else:
            net_1k = _num(net_1k)
            status = "达标" if net_1k >= 2.0 else "观察" if net_1k >= 0.0 else "告警"
            card.append(_health("粉丝增长", status, f"{net_1k:.2f}",
                                f"千次播放净涨粉（口径 {gm.get('period', '-')}）"))

    if mode == "ip":
        eng = wm.get("engagement_rates") or {}
        save_rate = _num(eng.get("save_rate"))
        status = "达标" if save_rate >= IP_SAVE_RATE_LOW else "告警" if wm.get("works_count") else "观察"
        card.append(_health("销量变现", "观察", f"收藏率 {save_rate:.2%}",
                            "IP 模式不考核电商 GPM，改看内容沉淀"))
    else:
        net_gpm = _num(fm.get("net_gpm"))
        status = "达标" if net_gpm >= GPM_WARN else "观察" if net_gpm > 0 else "告警"
        card.append(_health("销量变现", status, f"{net_gpm:.2f}",
                            f"净 GPM（净 GMV {_num(fm.get('net_paid_gmv')):.2f} 元，"
                            f"退款率 {_num(om.get('refund_rate')):.1%}）"))
    return card


# ---------------------------------------------------------------- 主入口

def diagnose_account_performance(payload: Dict[str, Any],
                                 mode: str = "ecommerce") -> Dict[str, Any]:
    """短视频账号表现诊断主入口（V4.4）。

    payload 支持键：works / fan_profile / orders（均容错缺失），并兼容实盘
    schema 别名：works ← videos | douyin_videos；orders ← jiuyifang_orders；
    fan_profile ← audience_profile；可选 account_summary（账号 7 日均值兜底）、
    daily_works_trend、daily_fans_trend、ecommerce_funnel、traffic_sources。
    mode：ecommerce（默认）| ip。
    返回：metrics + diagnoses（P0/P1/P2）+ next_batch_guidance + health_card。
    """
    payload = payload or {}
    mode = mode if mode in ("ecommerce", "ip") else "ecommerce"
    works = _pick(payload, WORKS_KEY_ALIASES) or []
    orders = _dedupe_order_snapshots(_pick(payload, ORDERS_KEY_ALIASES) or [])
    fan_profile = _pick(payload, FAN_KEY_ALIASES) or {}
    account_summary = payload.get("account_summary") or {}
    daily_works = payload.get("daily_works_trend") or []
    funnel_input = payload.get("ecommerce_funnel") or {}

    metrics = {
        "mode": mode,
        "works": compute_works_metrics(works, account_summary),
        "orders": compute_order_metrics(orders),
        "gpm": compute_gpm(works, orders),
        "fan": compute_fan_mismatch(fan_profile),
        "growth": compute_growth_metrics(works, account_summary),
        "retention_trend": compute_retention_trend(daily_works),
        "traffic": compute_traffic_sources(payload.get("traffic_sources")),
        "ecommerce_funnel": compute_ecommerce_funnel(works, orders, funnel_input),
    }
    metrics["observation_review"] = build_observation_review(payload)
    if account_summary:
        metrics["account_summary"] = _sanitize_numbers(account_summary)
    diagnoses = build_diagnoses(metrics, mode=mode)
    guidance = build_next_batch_guidance(metrics, diagnoses)
    return _sanitize_numbers({
        "mode": mode,
        "metrics": metrics,
        "diagnoses": diagnoses,
        "next_batch_guidance": guidance,
        "health_card": build_health_card(metrics, mode=mode),
    })


def build_observation_review(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Summarize per-source snapshots without treating absent rows as zero."""
    works = payload.get("videos") or payload.get("works") or []
    rows = []
    source_counts: Dict[str, int] = {}
    for work in works:
        if not isinstance(work, dict):
            continue
        for obs in work.get("snapshot_observations") or []:
            if not isinstance(obs, dict):
                continue
            source = str(obs.get("source") or "unknown")
            source_counts[source] = source_counts.get(source, 0) + 1
            rows.append({"video_id": work.get("video_id") or obs.get("video_id"),
                         "title": work.get("title"), "category": work.get("category"),
                         **obs})
    recommend_known = [r for r in rows if isinstance(r.get("recommend_views"), (int, float))]
    recommend_total = sum(r["recommend_views"] for r in recommend_known)
    notes = []
    if not recommend_known:
        notes.append("罗盘推荐来源数据缺失；未列出的来源不代表数值为零")
    elif recommend_total == 0:
        notes.append("观察快照中推荐来源显式为零；样本不足以判断分发原因")
    if len(works) < 5:
        notes.append(f"作品样本较小（{len(works)} 条），不据此判断处罚或算法原因")
    by_age = {}
    for target in (24, 72):
        lower, upper = ((23, 25) if target == 24 else (71, 73))
        selected = [r for r in rows if r.get("cohort_eligible") and
                    isinstance(r.get("elapsed_hours"), (int, float)) and
                    lower <= r["elapsed_hours"] < upper]
        groups = {}
        for row in selected:
            key = (row.get("platform"), row.get("category"))
            groups.setdefault(key, []).append(row)
        summaries = []
        for key, group in groups.items():
            by_work = {}
            for row in group:
                by_work.setdefault(row.get("video_id"), []).append(row)
            work_rows = []
            for video_id, observations in by_work.items():
                primary = sorted(observations, key=lambda x: str(x.get("source")))[0]
                plays = [x.get("plays") for x in observations if isinstance(x.get("plays"), (int, float))]
                recs = [x.get("recommend_views") for x in observations if isinstance(x.get("recommend_views"), (int, float))]
                work_rows.append({"video_id": video_id, "plays": max(plays) if plays else None,
                                  "recommend_views": max(recs) if recs else None,
                                  "source_counts": {x.get("source"): x.get("source_counts") for x in observations},
                                  "product_exposure": primary.get("product_exposure"),
                                  "product_clicks": primary.get("product_clicks")})
            play_values = sorted(x["plays"] for x in work_rows if x["plays"] is not None)
            known_rec_works = [x for x in work_rows if x["recommend_views"] is not None and x["plays"] is not None]
            median = (play_values[len(play_values)//2] if len(play_values)%2 else
                      (play_values[len(play_values)//2-1] + play_values[len(play_values)//2])/2) if play_values else None
            rec_play_sum = sum(x["plays"] for x in known_rec_works)
            summaries.append({"platform": key[0], "category": key[1], "window_hours": [lower, upper],
                              "distinct_works": len(by_work), "play_median": median,
                              "recommend_known_works": len(known_rec_works),
                              "recommend_views": sum(x["recommend_views"] for x in known_rec_works) if known_rec_works else None,
                              "recommend_play_share": sum(x["recommend_views"] for x in known_rec_works) / rec_play_sum if rec_play_sum else None,
                              "recommend_denominator_plays": rec_play_sum if known_rec_works else None,
                              "works": work_rows})
        by_age[str(target)] = summaries or None
        if not selected:
            by_age[str(target)] = None
    return {"works_count": len(works), "source_counts": source_counts,
            "observations": rows, "recommend_views": recommend_total if recommend_known else None,
            "recommend_observed_rows": len(recommend_known), "notes": notes,
            "comparison": "按作品发布时间与快照时间统一到 UTC 计算经过时长；24小时窗为[23,25)，72小时窗为[71,73)。跨来源每平台作品品类每窗每作品只计一次播放；占比不反推次数。自报小时仅标注，不进入同龄统计。",
            "follow_up": by_age}


def render_markdown_report(result: Dict[str, Any]) -> str:
    """把诊断结果渲染成 Markdown 报告。"""
    result = result or {}
    metrics = result.get("metrics") or {}
    wm = metrics.get("works") or {}
    om = metrics.get("orders") or {}
    gpm = metrics.get("gpm") or {}
    fan = metrics.get("fan") or {}
    guidance = result.get("next_batch_guidance") or {}
    diagnoses = result.get("diagnoses") or []

    lines: List[str] = []
    lines.append("# 短视频账号数据分析与反哺诊断报告（V4.4）")
    lines.append("")
    review = metrics.get("observation_review") or {}
    if review:
        lines.extend(["## 单作品来源与复盘", "", review.get("comparison", "")])
        lines.extend(["", f"作品数：{review.get('works_count', 0)}；推荐观看：" +
                      (str(review.get("recommend_views")) if review.get("recommend_views") is not None else "缺失")])
        lines.extend(["", f"24 小时同平台/品类分组：{json.dumps((review.get('follow_up') or {}).get('24'), ensure_ascii=False) if (review.get('follow_up') or {}).get('24') is not None else '缺数据'}",
                      f"72 小时同平台/品类分组：{json.dumps((review.get('follow_up') or {}).get('72'), ensure_ascii=False) if (review.get('follow_up') or {}).get('72') is not None else '缺数据'}"])
        lines.extend(["", *[f"- {n}" for n in review.get("notes", [])], ""])
    card = result.get("health_card") or build_health_card(
        metrics, result.get("mode") or metrics.get("mode") or "ecommerce")
    if card:
        lines.append("## 四维体检卡（曝光度 / 播放量 / 粉丝增长 / 销量变现）")
        lines.append("")
        lines.append("| 维度 | 状态 | 实测 | 说明 |")
        lines.append("| --- | --- | --- | --- |")
        for item in card:
            lines.append(f"| {item.get('dimension')} | {item.get('status')} | "
                         f"{item.get('value')} | {item.get('detail')} |")
        lines.append("")
    lines.append("## 一、核心指标")
    lines.append("")
    lines.append("| 指标 | 实测 |")
    lines.append("| --- | --- |")
    lines.append(f"| 作品数 | {wm.get('works_count', 0)} |")
    lines.append(f"| 总播放量 | {wm.get('total_plays', 0):.0f} |")
    lines.append(f"| 零推流压流率（plays < {ZERO_PUSH_PLAYS}） | "
                 f"{_num(wm.get('zero_push_rate')):.1%} |")
    lines.append(f"| 2s 跳出均值 | {_num(wm.get('bounce_2s_rate_avg')):.1%} |")
    lines.append(f"| 5s 完播均值 | {_num(wm.get('completion_5s_rate_avg')):.1%} |")
    lines.append(f"| 整体完播均值 | {_num(wm.get('completion_rate_avg')):.1%} |")
    lines.append(f"| 平均观看时长 | {_num(wm.get('avg_watch_sec_avg')):.2f}s |")
    lines.append(f"| 整体 GPM | {_num(gpm.get('overall_gpm')):.2f} 元/千次播放 |")
    lines.append(f"| 订单数 | {om.get('orders_count', 0)} |")
    lines.append(f"| 总 GMV | {_num(om.get('total_gmv')):.2f} 元 |")
    lines.append(f"| 整体退款率 | {_num(om.get('refund_rate')):.1%} |")
    order_financials = om.get("order_financials") or {}
    lines.append(f"| 订单预估结算额 | {_fmt_opt_num(order_financials.get('estimated_settlement_amount'))} 元 |")
    lines.append(f"| 订单预估佣金 | {_fmt_opt_num(order_financials.get('estimated_commission'))} 元 |")
    lines.append(f"| 退款后有效佣金 | {_fmt_opt_num(order_financials.get('effective_commission_after_refunds'))} 元 |")
    lines.append(f"| 有效订单实付 | {_fmt_opt_num(order_financials.get('effective_paid_amount'))} 元 |")
    lines.append(f"| 个人已结算佣金 | {_fmt_opt_num(order_financials.get('personal_settled_commission'))} 元 |")
    lines.append(f"| 老粉画像错配指数 | {_num(fan.get('index')):.2f} |")
    lines.append("")

    fm = metrics.get("ecommerce_funnel") or {}
    gm = metrics.get("growth") or {}
    ts = metrics.get("traffic") or {}
    trend = metrics.get("retention_trend") or {}
    if fm or gm or ts or trend.get("days"):
        lines.append("### V4.4 漏斗 / 涨粉 / 留存 / 流量来源")
        lines.append("")
        lines.append("| 指标 | 实测 |")
        lines.append("| --- | --- |")
        lines.append(f"| 商品点击率（CTR） | {_fmt_opt_pct(fm.get('product_ctr'))} |")
        lines.append(f"| 点击支付转化率（CVR） | {_fmt_opt_pct(fm.get('click_to_pay_cvr'))} |")
        lines.append(f"| 直接成交 GMV | {_num(fm.get('direct_gmv')):.2f} 元 |")
        lines.append(f"| 引流成交 GMV | {_num(fm.get('drainage_gmv')):.2f} 元 |")
        lines.append(f"| 归因总 GMV | {_num(fm.get('total_attributed_gmv')):.2f} 元 |")
        lines.append(f"| 净成交 GMV（剔除退款） | {_num(fm.get('net_paid_gmv')):.2f} 元 |")
        lines.append(f"| 净 GPM | {_num(fm.get('net_gpm')):.2f} 元/千次播放 |")
        lines.append(f"| 综合 GPM（含引流） | {_num(fm.get('comprehensive_gpm')):.2f} 元/千次播放 |")
        lines.append(f"| 千次播放净涨粉 | {_num(gm.get('net_fans_per_1k_plays')):.2f} |")
        lines.append(f"| 千次播放吸粉 | {_num(gm.get('new_fans_per_1k_plays')):.2f} |")
        lines.append(f"| 主页访问率 | {_num(gm.get('profile_visit_rate')):.2%} |")
        lines.append(f"| 留存趋势方向 | {trend.get('direction', 'unknown')} |")
        if ts:
            lines.append(f"| 推荐流量占比 | {_fmt_opt_pct(ts.get('recommend_share'))} |")
            lines.append(f"| 搜索流量占比 | {_fmt_opt_pct(ts.get('search_share'))} |")
            lines.append(f"| 关注流量占比 | {_fmt_opt_pct(ts.get('follow_share'))} |")
        lines.append("")

    if trend.get("delta"):
        lines.append("### 留存趋势（首 2 日 → 末 2 日）")
        lines.append("")
        lines.append("| 指标 | 早期 | 末期 | 变化 |")
        lines.append("| --- | --- | --- | --- |")
        early, late, delta = trend.get("early") or {}, trend.get("late") or {}, trend["delta"]
        for key, label, pct in (("completion_5s_rate", "5s 完播率", True),
                                ("bounce_2s_rate", "2s 跳出率", True),
                                ("avg_watch_sec", "平均播放时长", False)):
            e, l, d = early.get(key), late.get(key), delta.get(key)
            if e is None and l is None:
                continue
            if pct:
                lines.append(f"| {label} | {_fmt_opt_pct(e)} | {_fmt_opt_pct(l)} | "
                             f"{_fmt_signed(d, pct=True)} |")
            else:
                lines.append(f"| {label} | {_fmt_opt_num(e)} | {_fmt_opt_num(l)} | "
                             f"{_fmt_signed(d, pct=False)} |")
        lines.append("")

    heroes = fm.get("drainage_hero_videos") or []
    if heroes:
        lines.append("### 引流爆品视频（短视频引流成交）")
        lines.append("")
        lines.append("| 视频 | 引流成交 GMV | 直接成交 GMV | 播放量 |")
        lines.append("| --- | --- | --- | --- |")
        for h in heroes[:5]:
            lines.append(f"| {str(h.get('title') or '')[:28]} | "
                         f"{_num(h.get('drainage_gmv')):.2f} | "
                         f"{_num(h.get('direct_gmv')):.2f} | "
                         f"{_num(h.get('plays')):.0f} |")
        lines.append("")

    eng = wm.get("engagement_rates") or {}
    if eng:
        lines.append("### 五维互动率")
        lines.append("")
        lines.append("| 维度 | 比率 |")
        lines.append("| --- | --- |")
        for key, _field in ENGAGEMENT_DIMS:
            lines.append(f"| {key} | {_num(eng.get(key)):.3%} |")
        lines.append("")

    for title, bucket in (("按品类", om.get("by_category")),
                          ("按价格带", om.get("by_price_band"))):
        if not bucket:
            continue
        lines.append(f"### {title}成交与退款")
        lines.append("")
        lines.append("| 维度 | 订单数 | GMV | 退款率 | GPM |")
        lines.append("| --- | --- | --- | --- | --- |")
        gmap = (gpm.get("by_category") if title == "按品类"
                else gpm.get("by_price_band")) or {}
        for key in sorted(bucket):
            stat = bucket[key]
            gpm_val = gmap.get(key)
            gpm_text = "-" if gpm_val is None else f"{_num(gpm_val):.2f}"
            lines.append(f"| {key} | {stat.get('orders', 0)} | "
                         f"{_num(stat.get('gmv')):.2f} | "
                         f"{_num(stat.get('refund_rate')):.1%} | "
                         f"{gpm_text} |")
        lines.append("")

    lines.append("## 二、根因诊断（按权重排序）")
    lines.append("")
    if not diagnoses:
        lines.append("未检出显著根因，各项指标在阈值内。")
    else:
        for d in diagnoses:
            lines.append(f"### [{d['priority']}] {d['title']}（权重 {d['weight']}）")
            lines.append("")
            lines.append(f"- 现象：{d['detail']}")
            for act in d.get("actions", []):
                lines.append(f"- 动作：{act}")
            lines.append("")

    lines.append("## 三、下一批反哺建议（next_batch_guidance）")
    lines.append("")
    lines.append(f"- 推荐加码品类：{guidance.get('boost_categories') or '无'}")
    lines.append(f"- 降权 SKU：{guidance.get('penalize_skus') or '无'}")
    lines.append(f"- 高退款 SKU：{guidance.get('high_refund_skus') or '无'}")
    if guidance.get("inherited_prev_skus"):
        lines.append(f"- 历史继承黑名单 SKU：{guidance.get('inherited_prev_skus')}")
    band = guidance.get("recommended_price_band") or {}
    lines.append(f"- 推荐价格带：{band.get('label')} "
                 f"（¥{band.get('min')}–¥{band.get('max')}）")
    lines.append(f"- 推荐封面风格：{guidance.get('recommended_cover_style')}"
                 f"（{guidance.get('recommended_cover_style_reason')}）")
    lines.append("- 钩子规范：")
    for h in guidance.get("hook_directives") or []:
        lines.append(f"  - {h}")
    lines.append("- 话题/标签规范：")
    for t in guidance.get("tagging_directives") or []:
        lines.append(f"  - {t}")
    if guidance.get("drainage_hero_videos"):
        lines.append(f"- 引流爆品视频：{len(guidance['drainage_hero_videos'])} 条，"
                     f"引流成交合计 ¥{_num(guidance.get('drainage_gmv_total')):.2f}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="短视频数据分析与反哺诊断引擎（V4.4）")
    ap.add_argument("--input", required=True,
                    help="输入 JSON（works / fan_profile / orders）")
    ap.add_argument("--out-md", default=None, help="Markdown 报告输出路径")
    ap.add_argument("--out-guidance", default=None,
                    help="next_batch_guidance.json 输出路径")
    ap.add_argument("--mode", choices=("ecommerce", "ip"), default=None,
                    help="账号模式：ecommerce | ip（缺省沿用 payload.mode，默认 ecommerce）")
    args = ap.parse_args(argv)

    with open(args.input, "r", encoding="utf-8") as f:
        payload = json.load(f)
    mode = args.mode or payload.get("mode") or "ecommerce"
    result = diagnose_account_performance(payload, mode=mode)

    if args.out_md:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_md)), exist_ok=True)
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(render_markdown_report(result))
    if args.out_guidance:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_guidance)), exist_ok=True)
        with open(args.out_guidance, "w", encoding="utf-8") as f:
            json.dump(result["next_batch_guidance"], f, ensure_ascii=False, indent=2)

    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
