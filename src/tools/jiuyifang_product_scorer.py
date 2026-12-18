#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
jiuyifang_product_scorer.py - 久一坊专属选品评分器（V4.3）
========================================================
严格限定**久一坊现有商品池**，融合官方《选品技巧》与久一坊实盘约束，
按 5 维加权总分 100 分输出按得分降序的推荐列表：

  1. 应季趋势与官方扶持标（25 分）
  2. 客单价决策门槛与佣金合规（25 分）
  3. 账号人群匹配度（20 分）
  4. 历史转化与退货反馈（15 分）
  5. 素材清晰度与上身展示力（15 分）

`guidance` 参数直接消费 `account_analytics_diagnostician.py` 产出的
`next_batch_guidance.json`（boost_categories / penalize_skus /
high_refund_skus / recommended_price_band），实现"数据反哺选品"闭环。

CLI:
  python -m src.tools.jiuyifang_product_scorer --candidates <json> \
      [--guidance <json>] [--out <json>]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# ---------------------------------------------------------------- 权重常量

WEIGHT_SEASON = 25.0
WEIGHT_PRICE = 25.0
WEIGHT_AUDIENCE = 20.0
WEIGHT_HISTORY = 15.0
WEIGHT_MATERIAL = 15.0

#: 官方扶持标（命中任一加分）
BOOST_TAGS: Tuple[str, ...] = ("traffic_boost", "coupon_promo", "trend_activity")

#: 反季信号词（命中扣分）
OFF_SEASON_KEYWORDS: Tuple[str, ...] = (
    "夏款", "夏季", "夏装", "短袖", "冰丝", "清凉", "薄款", "防晒衣",
)

#: 当季信号词（命中给应季基础分）
IN_SEASON_KEYWORDS: Tuple[str, ...] = (
    "冬", "羽绒", "鹅绒", "鸭绒", "大衣", "毛衣", "针织", "加绒", "加厚",
    "雪地靴", "短靴", "长靴", "马丁靴", "保暖", "羊绒", "羊毛", "皮草",
)

#: 账号人群高匹配品类（唐小木女装 / 冬季女鞋）
AUDIENCE_HIGH_KEYWORDS: Tuple[str, ...] = (
    "女装", "大衣", "羽绒服", "羽绒", "毛衣", "针织", "连衣裙", "半身裙",
    "外套", "打底衫", "裤", "女鞋", "靴",
)

#: 冷启动期强拦截品类（账号女粉为主，男装转化极差）
AUDIENCE_COLD_BLOCK_KEYWORDS: Tuple[str, ...] = ("男装", "男士", "男裤", "男鞋", "男款")

#: 佣金合规区间
COMMISSION_OK_MIN = 8.0
COMMISSION_OK_MAX = 30.0

#: 客单价档位
PRICE_BAND_LOW = (80.0, 299.0)
PRICE_BAND_MID = (300.0, 599.0)


def _text_of(candidate: Dict[str, Any]) -> str:
    """把候选的可读字段拼成检索文本。"""
    keys = ("title", "name", "product_name", "category", "tags", "selling_points")
    parts: List[str] = []
    for k in keys:
        v = candidate.get(k)
        if isinstance(v, (list, tuple)):
            parts.extend(str(x) for x in v)
        elif v:
            parts.append(str(v))
    return " ".join(parts)


def _hits(text: str, keywords) -> List[str]:
    return sorted({k for k in keywords if k and k in text})


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(score: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, score))


# ---------------------------------------------------------------- 维度 1

def score_season_trend(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """应季趋势与官方扶持标（25 分）。"""
    text = _text_of(candidate)
    tags = [t for t in BOOST_TAGS if bool(candidate.get(t))]
    in_season = _hits(text, IN_SEASON_KEYWORDS)
    off_season = _hits(text, OFF_SEASON_KEYWORDS)

    score = 8.0                                   # 无任何信号的基础分
    if in_season:
        score += 7.0
    if tags:
        score += 5.0 * len(tags)
    if off_season:
        score -= 8.0 * len(off_season)

    score = _clamp(score, 0.0, WEIGHT_SEASON)
    reasons: List[str] = []
    if in_season:
        reasons.append(f"应季信号：{in_season}")
    if tags:
        reasons.append(f"官方扶持标：{tags}")
    if off_season:
        reasons.append(f"反季品扣分：{off_season}")
    if not reasons:
        reasons.append("未检出应季/扶持信号，按基础分计")
    return {"score": round(score, 2), "max": WEIGHT_SEASON,
            "reasons": reasons, "boost_tags": tags,
            "in_season": in_season, "off_season": off_season}


# ---------------------------------------------------------------- 维度 2

def score_price_commission(candidate: Dict[str, Any],
                           guidance: Dict[str, Any] = None) -> Dict[str, Any]:
    """客单价决策门槛与佣金合规（25 分）。"""
    guidance = guidance or {}
    price = _num(candidate.get("price"), 0.0)
    commission = _num(candidate.get("commission_rate"), 0.0)
    hist_orders = _num(candidate.get("historical_orders"), 0.0)

    reasons: List[str] = []
    score = 0.0

    # —— 客单价档位（15 分）——
    if PRICE_BAND_LOW[0] <= price <= PRICE_BAND_LOW[1]:
        price_score = 15.0
        reasons.append(f"客单价 ¥{price:g} 落在 ¥80–¥299 低客单破冰款，满档")
    elif PRICE_BAND_MID[0] <= price <= PRICE_BAND_MID[1]:
        price_score = 10.0
        reasons.append(f"客单价 ¥{price:g} 落在 ¥300–¥599 次档")
    elif price >= 600.0:
        if hist_orders > 0:
            price_score = 7.0
            reasons.append(f"客单价 ¥{price:g} ≥ ¥600，有历史出单 {hist_orders:g} 支撑")
        else:
            price_score = 0.0
            reasons.append(f"客单价 ¥{price:g} ≥ ¥600 且无历史出单支撑，决策门槛高，拦截")
    elif price > 0:
        price_score = 5.0
        reasons.append(f"客单价 ¥{price:g} 低于破冰区间，利润空间薄")
    else:
        price_score = 0.0
        reasons.append("客单价缺失，无法判定决策门槛")
    score += price_score

    # —— 推荐价格带（guidance 加/扣 3 分）——
    band = guidance.get("recommended_price_band") or {}
    lo = _num(band.get("min"), 0.0)
    hi = _num(band.get("max"), 0.0)
    if lo and hi:
        if lo <= price <= hi:
            score += 3.0
            reasons.append(f"命中数据反哺推荐价格带 ¥{lo:g}–¥{hi:g}")
        else:
            score -= 3.0
            reasons.append(f"偏离推荐价格带 ¥{lo:g}–¥{hi:g}")

    # —— 佣金合规（10 分）——
    if COMMISSION_OK_MIN <= commission <= COMMISSION_OK_MAX:
        comm_score = 10.0
        reasons.append(f"佣金 {commission:g}% 在 8%–30% 合规区间")
    elif commission > COMMISSION_OK_MAX:
        comm_score = 4.0
        reasons.append(f"佣金 {commission:g}% > 30%，提示品质/退货风险，扣分")
    elif commission > 0:
        comm_score = 5.0
        reasons.append(f"佣金 {commission:g}% 低于 8%，收益薄")
    else:
        comm_score = 0.0
        reasons.append("佣金缺失，无法评估收益")
    score += comm_score

    score = _clamp(score, 0.0, WEIGHT_PRICE)
    return {"score": round(score, 2), "max": WEIGHT_PRICE, "reasons": reasons,
            "price": price, "commission_rate": commission}


# ---------------------------------------------------------------- 维度 3

def score_audience_match(candidate: Dict[str, Any],
                         cold_start: bool = True) -> Dict[str, Any]:
    """账号人群匹配度（20 分）。

    cold_start=True 时男装标记 cold_start_blocked=True 并强降权拦截。
    """
    text = _text_of(candidate)
    high = _hits(text, AUDIENCE_HIGH_KEYWORDS)
    male = _hits(text, AUDIENCE_COLD_BLOCK_KEYWORDS)

    reasons: List[str] = []
    cold_start_blocked = False
    if male:
        if cold_start:
            score = 0.0
            cold_start_blocked = True
            reasons.append(f"冷启动期男装命中 {male}，与唐小木女装/女鞋人群错配，强降权拦截")
        else:
            score = 4.0
            reasons.append(f"男装信号 {male}，与账号人群弱匹配")
    elif high:
        score = 20.0 if len(high) >= 2 else 16.0
        reasons.append(f"命中账号高匹配品类词 {high}")
    else:
        score = 8.0
        reasons.append("未检出明确人群匹配信号")

    return {"score": round(_clamp(score, 0.0, WEIGHT_AUDIENCE), 2),
            "max": WEIGHT_AUDIENCE, "reasons": reasons,
            "cold_start_blocked": cold_start_blocked,
            "high_match": high, "male_signals": male}


# ---------------------------------------------------------------- 维度 4

def score_history_feedback(candidate: Dict[str, Any],
                           guidance: Dict[str, Any] = None) -> Dict[str, Any]:
    """历史转化与退货反馈（15 分，结合 guidance 动态加减分）。"""
    guidance = guidance or {}
    sku = str(candidate.get("sku") or candidate.get("sku_id") or "").strip()
    sku_norm = sku.upper()
    text = _text_of(candidate)
    reasons: List[str] = []

    score = 8.0
    conversion = _num(candidate.get("conversion_rate"), 0.0)
    refund = _num(candidate.get("refund_rate"), 0.0)
    if conversion > 0:
        score += min(4.0, conversion * 100.0 * 0.4)
        reasons.append(f"历史转化率 {conversion:.2%}")
    if refund > 0:
        score -= min(5.0, refund * 10.0)
        reasons.append(f"历史退款率 {refund:.2%} 扣分")

    boost_categories = [str(c) for c in (guidance.get("boost_categories") or [])]
    penalize_skus = {str(s).strip().upper() for s in (guidance.get("penalize_skus") or []) if str(s).strip()}
    high_refund_skus = {str(s).strip().upper() for s in (guidance.get("high_refund_skus") or []) if str(s).strip()}

    boosted = [c for c in boost_categories if c and c in text]
    if boosted:
        score += 3.0
        reasons.append(f"命中数据反哺 boost_categories：{boosted}")

    if sku_norm and sku_norm in penalize_skus:
        score -= 6.0
        reasons.append(f"SKU {sku} 在 penalize_skus 中，扣分")

    if sku_norm and sku_norm in high_refund_skus:
        score -= 5.0
        reasons.append(f"SKU {sku} 在 high_refund_skus 中（高退款），扣分")

    if not reasons:
        reasons.append("无历史转化/退货反馈，按基础分计")

    return {"score": round(_clamp(score, 0.0, WEIGHT_HISTORY), 2),
            "max": WEIGHT_HISTORY, "reasons": reasons,
            "boosted_categories": boosted}


# ---------------------------------------------------------------- 维度 5

def score_material_quality(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """素材清晰度与上身展示力（15 分）。"""
    reasons: List[str] = []
    score = 0.0

    res = str(candidate.get("resolution") or candidate.get("material_resolution") or "")
    res_low = res.lower()
    if "1080" in res_low or "2160" in res_low or "4k" in res_low:
        score += 8.0
        reasons.append(f"素材清晰度 {res}（1080p+）")
    elif "720" in res_low:
        score += 4.0
        reasons.append(f"素材清晰度 {res}（720p）")
    elif res:
        score += 2.0
        reasons.append(f"素材清晰度 {res}（低于 720p）")
    else:
        reasons.append("素材清晰度未知")

    if bool(candidate.get("has_tryon")) or bool(candidate.get("has_real_shot")) \
            or "实拍" in _text_of(candidate) or "上身" in _text_of(candidate):
        score += 7.0
        reasons.append("有实拍上身展示，加分")
    else:
        reasons.append("无实拍上身展示")

    return {"score": round(_clamp(score, 0.0, WEIGHT_MATERIAL), 2),
            "max": WEIGHT_MATERIAL, "reasons": reasons}


# ---------------------------------------------------------------- 主入口

def score_jiuyifang_candidates(candidates: List[Dict[str, Any]],
                               guidance: Dict[str, Any] = None,
                               cold_start: bool = True) -> List[Dict[str, Any]]:
    """对久一坊现有商品池候选打分，返回按总分降序的推荐列表。

    每项输出：sku / title / total_score / max_score / breakdown（五维明细）/
    recommend（是否推荐）/ block_reasons / reasons（中文推荐或拦截理由）。
    """
    guidance = guidance or {}
    results: List[Dict[str, Any]] = []

    for cand in candidates or []:
        if not isinstance(cand, dict):
            continue
        d1 = score_season_trend(cand)
        d2 = score_price_commission(cand, guidance)
        d3 = score_audience_match(cand, cold_start=cold_start)
        d4 = score_history_feedback(cand, guidance)
        d5 = score_material_quality(cand)

        total = d1["score"] + d2["score"] + d3["score"] + d4["score"] + d5["score"]
        breakdown = {
            "season_trend": d1,
            "price_commission": d2,
            "audience_match": d3,
            "history_feedback": d4,
            "material_quality": d5,
        }

        block_reasons: List[str] = []
        if d3["cold_start_blocked"]:
            block_reasons.append("冷启动期男装人群错配，强拦截")
        if d2["price"] >= 600.0 and _num(cand.get("historical_orders"), 0.0) <= 0:
            block_reasons.append("¥600+ 高客单且无历史出单支撑，拦截")
        sku = str(cand.get("sku") or cand.get("sku_id") or "").strip()
        high_refund_set = {str(s).strip().upper() for s in (guidance.get("high_refund_skus") or []) if str(s).strip()}
        if sku and sku.upper() in high_refund_set:
            block_reasons.append(f"SKU {sku} 高退款，拦截")
        block_reasons.extend(cand.get("eligibility_evidence_reasons") or [])

        recommend = (not block_reasons) and total >= 60.0

        reasons: List[str] = []
        for key, dim in breakdown.items():
            for r in dim.get("reasons", []):
                reasons.append(f"[{key}] {r}")
        reasons.extend(f"[拦截] {b}" for b in block_reasons)

        results.append({
            "sku": sku,
            "title": str(cand.get("title") or cand.get("name")
                         or cand.get("product_name") or ""),
            "category": str(cand.get("category") or ""),
            "price": d2["price"],
            "total_score": round(total, 2),
            "max_score": (WEIGHT_SEASON + WEIGHT_PRICE + WEIGHT_AUDIENCE
                          + WEIGHT_HISTORY + WEIGHT_MATERIAL),
            "breakdown": breakdown,
            "recommend": bool(recommend),
            "cold_start_blocked": bool(d3["cold_start_blocked"]),
            "in_stock": cand.get("in_stock") if isinstance(cand.get("in_stock"), bool) else None,
            "authorized_material": cand.get("authorized_material") if isinstance(cand.get("authorized_material"), bool) else None,
            "stock_evidence_ref": str(cand.get("stock_evidence_ref") or ""),
            "authorization_evidence_ref": str(cand.get("authorization_evidence_ref") or ""),
            "reviewer": cand.get("reviewer", ""),
            "verified_at": cand.get("verified_at", ""),
            "eligibility_evidence_reasons": list(cand.get("eligibility_evidence_reasons") or []),
            "block_reasons": block_reasons,
            "reasons": reasons,
        })

    results.sort(key=lambda r: r["total_score"], reverse=True)
    return results


def select_daily_price_pair(scored: List[Dict[str, Any]], target_date: str,
                            occupied: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """为目标日从合格商品中选出动态低/高档配对，缺档时只返回可补档位。"""
    occupied = occupied or []
    by_sku = {str(x.get("sku") or x.get("sku_id") or "").strip(): x for x in scored
              if str(x.get("sku") or x.get("sku_id") or "").strip()}
    norm = lambda s: "".join(ch for ch in str(s or "").upper() if ch.isalnum())
    used = {norm(x.get("sku_id") or x.get("sku")) for x in occupied}
    eligible = [x for x in scored if x.get("recommend") and x.get("in_stock") is True
                and x.get("authorized_material") is True
                and isinstance(x.get("price"), (int, float)) and x.get("price", 0) > 0]
    candidates = [x for x in eligible if norm(x.get("sku") or x.get("sku_id")) not in used]
    if not eligible:
        reasons = sorted({reason for row in scored for reason in row.get("eligibility_evidence_reasons", [])})
        return {"pair": [], "gaps": ["low", "high"], "reason": "、".join(reasons) or "无合格且可核价库存候选"}
    prices = sorted({float(x["price"]) for x in eligible})
    if len(prices) < 2:
        return {"pair": [], "gaps": ["low", "high"], "reason": "候选价格同价，无法形成异档"}
    cut = (prices[(len(prices) - 1) // 2] + prices[len(prices) // 2]) / 2
    low = sorted((x for x in candidates if float(x["price"]) <= cut),
                 key=lambda x: (-float(x.get("total_score", 0)), str(x.get("sku") or x.get("sku_id"))))
    high = sorted((x for x in candidates if float(x["price"]) > cut),
                  key=lambda x: (-float(x.get("total_score", 0)), str(x.get("sku") or x.get("sku_id"))))
    occupied_tiers = set()
    for item in occupied:
        price = item.get("price")
        if isinstance(price, (int, float)):
            occupied_tiers.add("low" if float(price) <= cut else "high")
        else:
            sku = str(item.get("sku_id") or item.get("sku") or "").strip()
            matches = [v for k, v in by_sku.items() if norm(k) == norm(sku)]
            old = next((v for v in matches if isinstance(v.get("price"), (int, float))
                        and v.get("price", 0) > 0), None)
            if old and isinstance(old.get("price"), (int, float)) and old.get("price", 0) > 0:
                occupied_tiers.add("low" if old["price"] <= cut else "high")
            else:
                return {"pair": [], "gaps": ["low", "high"], "reason": f"已占 SKU {sku or '?'} 价格档未知"}
    gaps = [tier for tier in ("low", "high") if tier not in occupied_tiers]
    day_parity = int(target_date[-2:]) % 2 if target_date[-2:].isdigit() else 0
    # 日期奇偶切换档位与午晚对应关系，保持同日结果确定。
    tier_order = ("high", "low") if day_parity else ("low", "high")
    picks = []
    for tier in tier_order:
        if tier not in gaps:
            continue
        pool = low if tier == "low" else high
        if pool:
            picks.append({"tier": tier, **pool[0]})
    return {"pair": picks, "gaps": [g for g in gaps if not any(p["tier"] == g for p in picks)],
            "price_cut": cut, "reason": "" if picks else "缺少可核价的不同价格档候选"}


# ---------------------------------------------------------------- CLI

def _load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def validate_eligibility_evidence(proof: Any) -> Tuple[bool, List[str]]:
    reasons = []
    if not isinstance(proof, dict):
        return False, ["缺少资格核验证据"]
    if proof.get("in_stock") is not True:
        reasons.append("库存未核验为在库")
    if not isinstance(proof.get("stock_evidence_ref"), str) or not proof["stock_evidence_ref"].strip():
        reasons.append("缺少有效库存证据引用")
    if proof.get("authorized_material") is not True:
        reasons.append("素材授权未核验")
    if not isinstance(proof.get("authorization_evidence_ref"), str) or not proof["authorization_evidence_ref"].strip():
        reasons.append("缺少有效授权证据引用")
    for field, label in (("reviewer", "核验人"), ("verified_at", "核验时间")):
        if not isinstance(proof.get(field), str) or not proof[field].strip():
            reasons.append(f"缺少{label}")
    return not reasons, reasons


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="久一坊专属选品评分器（V4.3）")
    ap.add_argument("--candidates", required=True, help="候选商品 JSON 列表路径")
    ap.add_argument("--guidance", default=None,
                    help="next_batch_guidance.json（数据反哺）路径")
    ap.add_argument("--eligibility-evidence", default=None,
                    help="人工核验 JSON：SKU->in_stock/authorized_material；授权须含 evidence_ref、reviewer、verified_at，不可由试穿/有视频推断")
    ap.add_argument("--out", default=None, help="结果 JSON 输出路径")
    ap.add_argument("--no-cold-start", action="store_true",
                    help="关闭冷启动强拦截（账号度过冷启动期后使用）")
    args = ap.parse_args(argv)

    candidates = _load_json(args.candidates)
    if isinstance(candidates, dict):
        candidates = candidates.get("candidates") or candidates.get("items") or []
    records = {}
    if args.eligibility_evidence:
        evidence = _load_json(args.eligibility_evidence)
        records = evidence.get("items", evidence) if isinstance(evidence, dict) else {}
    by_sku = {"".join(ch for ch in str(k).upper() if ch.isalnum()): v
              for k, v in records.items() if isinstance(v, dict)}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        key = "".join(ch for ch in str(candidate.get("sku") or candidate.get("sku_id") or "").upper() if ch.isalnum())
        proof = by_sku.get(key, {})
        eligible, evidence_reasons = validate_eligibility_evidence(proof)
        candidate["in_stock"] = eligible
        candidate["authorized_material"] = eligible
        candidate["stock_evidence_ref"] = proof.get("stock_evidence_ref") if eligible else ""
        candidate["authorization_evidence_ref"] = proof.get("authorization_evidence_ref") if eligible else ""
        candidate["reviewer"] = proof.get("reviewer", "") if eligible else ""
        candidate["verified_at"] = proof.get("verified_at", "") if eligible else ""
        candidate["eligibility_evidence_reasons"] = evidence_reasons
    guidance = _load_json(args.guidance) if args.guidance else None

    ranked = score_jiuyifang_candidates(
        candidates, guidance=guidance, cold_start=not args.no_cold_start)

    payload = {
        "cold_start": not args.no_cold_start,
        "guidance_used": bool(guidance),
        "count": len(ranked),
        "recommended": [r for r in ranked if r["recommend"]],
        "ranked": ranked,
    }
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
