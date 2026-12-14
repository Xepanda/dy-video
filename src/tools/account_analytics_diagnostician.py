#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
account_analytics_diagnostician.py - 短视频数据分析与反哺诊断引擎（V4.3）
========================================================================
输入抖音作品列表 + 粉丝画像 + 久一坊订单列表，自动计算核心诊断指标，
输出按权重排序（P0/P1/P2）的根因诊断列表，并产出**标准化**
`next_batch_guidance.json`——可直接作为
`src/tools/jiuyifang_product_scorer.py --guidance` 的输入，形成闭环反哺。

核心指标：
  · 零推流压流率（plays < 30 占比）
  · 2s 跳出均值（bounce_2s_rate 均值）
  · 五维互动率（点赞/评论/转发/收藏/净增粉）
  · 按品类 / 价格带的 GPM（千次播放成交额）与退款率
  · 老粉画像错配指数

CLI:
  python -m src.tools.account_analytics_diagnostician \
      --input <json> --out-md <md> --out-guidance <json>
"""

from __future__ import annotations

import argparse
import json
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


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _rate(numerator: float, denominator: float) -> float:
    return (numerator / denominator) if denominator > 0 else 0.0


def _price_band(price: float) -> str:
    for name, lo, hi in PRICE_BANDS:
        if lo <= price <= hi:
            return name
    return "未知"


def _mean(values: List[float]) -> float:
    return (sum(values) / len(values)) if values else 0.0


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
    """只对**显式提供**该字段的作品求均值（缺失不得当 0 稀释）。

    返回 (值列表, 是否有任何作品显式提供)。
    """
    vals = [float(_num(w[field])) for w in works
            if isinstance(w, dict) and w.get(field) is not None]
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

    for o in orders or []:
        if not isinstance(o, dict):
            continue
        sku = str(o.get("sku") or "").strip()
        cat = str(o.get("category") or "未分类")
        price = _order_price(o)
        band = _price_band(price) if price > 0 else "未知"
        status = str(o.get("status") or "paid").lower()
        gmv = _num(o.get("gmv"))
        commission = _num(o.get("commission"))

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
    }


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

    def _gpm_map(gmv_map, plays_map) -> Dict[str, float]:
        keys = set(gmv_map) | set(plays_map)
        return {k: round(_rate(gmv_map.get(k, 0.0), plays_map.get(k, 0.0)) * 1000.0, 2)
                for k in sorted(keys)}

    total_plays = sum(plays_by_cat.values())
    total_gmv = sum(gmv_by_cat.values())
    return {
        "overall_gpm": round(_rate(total_gmv, total_plays) * 1000.0, 2),
        "by_category": _gpm_map(gmv_by_cat, plays_by_cat),
        "by_price_band": _gpm_map(gmv_by_band, plays_by_band),
    }


def compute_fan_mismatch(fan_profile: Dict[str, Any]) -> Dict[str, Any]:
    """老粉画像错配指数（0~1，越高越错配）。

    四个分量等权：
      · 50 岁以上占比（目标人群为 25~45 岁女性）
      · 非女粉占比（1 - female_ratio）
      · 非目标兴趣占比（1 - target_interest_ratio）
      · 非重度活跃占比（1 - active_heavy_ratio）
    """
    fp = fan_profile or {}
    age_over_50 = _num(fp.get("age_over_50_ratio"))
    female = _num(fp.get("female_ratio"))
    interest = _num(fp.get("target_interest_ratio"))
    active = _num(fp.get("active_heavy_ratio"))

    parts = {
        "age_over_50": max(0.0, min(1.0, age_over_50)),
        "non_female": max(0.0, min(1.0, 1.0 - female)),
        "non_target_interest": max(0.0, min(1.0, 1.0 - interest)),
        "non_active_heavy": max(0.0, min(1.0, 1.0 - active)),
    }
    index = sum(parts.values()) / len(parts)
    return {"index": round(index, 4), "components": parts,
            "fan_profile": {k: fp.get(k) for k in
                            ("age_over_50_ratio", "female_ratio",
                             "target_interest_ratio", "active_heavy_ratio")}}


# ---------------------------------------------------------------- 根因诊断

def _diag(priority: str, code: str, title: str, detail: str,
          weight: float, actions: List[str]) -> Dict[str, Any]:
    return {"priority": priority, "code": code, "title": title,
            "detail": detail, "weight": round(float(weight), 4),
            "actions": actions}


def build_diagnoses(metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按权重产出 P0/P1/P2 根因诊断列表。"""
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
    if 0 < c5 < COMPLETION_5S_WARN:
        out.append(_diag(
            "P1", "COMPLETION_5S", "5 秒完播偏低",
            f"5s 完播均值 {c5:.1%}（告警 {COMPLETION_5S_WARN:.0%}）",
            1.0 - c5,
            ["前 5 秒给出明确利益点（版型/显瘦/保暖）",
             "L-cut 提前切入下一句，避免句间冷场"]))

    cr = _num(wm.get("completion_rate_avg"))
    if 0 < cr < COMPLETION_WARN:
        out.append(_diag(
            "P2", "COMPLETION", "整体完播偏低",
            f"完播均值 {cr:.1%}（告警 {COMPLETION_WARN:.0%}）",
            1.0 - cr,
            ["尾段加决策收口（尺码/颜色怎么选）",
             "中段留一个核心论证长镜，避免平铺直叙"]))

    rr = _num(om.get("refund_rate"))
    if rr >= REFUND_RATE_WARN:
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
    if 0 < og < GPM_WARN:
        out.append(_diag(
            "P1", "LOW_GPM", "千次播放成交额偏低",
            f"整体 GPM {og:.2f} 元（告警 {GPM_WARN:g}）",
            (GPM_WARN - og) / GPM_WARN,
            ["优先主推高 GPM 品类与价格带",
             "低 GPM 品类降权或暂停"]))

    eng = (wm.get("engagement_rates") or {})
    weak = [k for k, v in eng.items() if _num(v) < 0.005]
    if weak:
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

    return {
        "boost_categories": sorted(set(boost_categories)),
        "penalize_skus": sorted(set(penalize_skus)),
        "high_refund_skus": sorted(set(high_refund_skus)),
        "recommended_price_band": recommended_price_band,
        "recommended_cover_style": cover_style,
        "recommended_cover_style_reason": cover_style_reason,
        "hook_directives": hook_directives,
        "tagging_directives": tagging_directives,
        "source_metrics": {
            "zero_push_rate": wm.get("zero_push_rate"),
            "bounce_2s_rate_avg": wm.get("bounce_2s_rate_avg"),
            "refund_rate": om.get("refund_rate"),
            "overall_gpm": gpm.get("overall_gpm"),
            "fan_mismatch_index": (metrics.get("fan") or {}).get("index"),
        },
    }


# ---------------------------------------------------------------- 主入口

def diagnose_account_performance(payload: Dict[str, Any]) -> Dict[str, Any]:
    """短视频账号表现诊断主入口。

    payload 支持键：works / fan_profile / orders（均容错缺失），并兼容实盘
    schema 别名：works ← videos | douyin_videos；orders ← jiuyifang_orders；
    fan_profile ← audience_profile；可选 account_summary（账号 7 日均值兜底）。
    返回：metrics + diagnoses（P0/P1/P2）+ next_batch_guidance。
    """
    payload = payload or {}
    works = _pick(payload, WORKS_KEY_ALIASES) or []
    orders = _pick(payload, ORDERS_KEY_ALIASES) or []
    fan_profile = _pick(payload, FAN_KEY_ALIASES) or {}
    account_summary = payload.get("account_summary") or {}

    metrics = {
        "works": compute_works_metrics(works, account_summary),
        "orders": compute_order_metrics(orders),
        "gpm": compute_gpm(works, orders),
        "fan": compute_fan_mismatch(fan_profile),
    }
    if account_summary:
        metrics["account_summary"] = account_summary
    diagnoses = build_diagnoses(metrics)
    guidance = build_next_batch_guidance(metrics, diagnoses)
    return {
        "metrics": metrics,
        "diagnoses": diagnoses,
        "next_batch_guidance": guidance,
    }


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
    lines.append("# 短视频账号数据分析与反哺诊断报告（V4.3）")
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
    lines.append(f"| 老粉画像错配指数 | {_num(fan.get('index')):.2f} |")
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
            lines.append(f"| {key} | {stat.get('orders', 0)} | "
                         f"{_num(stat.get('gmv')):.2f} | "
                         f"{_num(stat.get('refund_rate')):.1%} | "
                         f"{_num(gmap.get(key)):.2f} |")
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
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="短视频数据分析与反哺诊断引擎（V4.3）")
    ap.add_argument("--input", required=True,
                    help="输入 JSON（works / fan_profile / orders）")
    ap.add_argument("--out-md", default=None, help="Markdown 报告输出路径")
    ap.add_argument("--out-guidance", default=None,
                    help="next_batch_guidance.json 输出路径")
    args = ap.parse_args(argv)

    with open(args.input, "r", encoding="utf-8") as f:
        payload = json.load(f)
    result = diagnose_account_performance(payload)

    if args.out_md:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_md)), exist_ok=True)
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(render_markdown_report(result))
    if args.out_guidance:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_guidance)), exist_ok=True)
        with open(args.out_guidance, "w", encoding="utf-8") as f:
            json.dump(result["next_batch_guidance"], f, ensure_ascii=False, indent=2)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
