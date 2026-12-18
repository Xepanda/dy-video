#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
plan_compiler.py - 兼容性入口与 V3.3 导演提案编译器
===================================================
1. 历史 PlanCompiler 委托给 src/tools/build_plan.py 的泛化实现；
2. compile_v3_plan 将经过审计的 v3.2/v3.3 proposal 编译为 VideoAssembler 执行契约，
   支持外部 Agent 精细控制单段切点微调 (cut_adjust_start_ms/end_ms)、特效 (zoom/hflip)、
   经核实贴纸文案 (sticker_text)、Hook 卡与 CTA 覆写。
"""

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from typing import Dict, Any, List, Optional
from src.tools.build_plan import build_plan, build_blocks, is_blacklisted, _derive_hook_text, _derive_cta_text  # noqa: F401
from src.core.category_profile import load_category_profile


DEFAULT_PLAYBACK_SPEED = 1.15
MIN_PLAYBACK_SPEED = 0.8
MAX_PLAYBACK_SPEED = 1.5
VALID_PACKAGING_MODES = ("standard", "clean_highlight", "live_minimal")


def resolve_packaging_config(
    proposal: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """解析 V3.8 画面减法包装模式：
    - standard（默认兼容旧提案）：完整顶栏 + 自动贴纸 + Hook卡 + CTA + MarginV=240；
    - clean_highlight（V3.8 推荐，对标唐小木绵羊毛大衣）：去深色大顶栏与冗余方贴纸，
      字幕抬至 MarginV=420（y≈78%）且每句限 1 个核心黄字高亮，可选 Hook卡/尺码锚点；
    - live_minimal（对标唐小木招财鹅返场）：极致原生无顶栏/无方贴纸/无Hook卡/无CTA，
      仅保留中下安全区克制字幕与可选左侧尺码锚点。
    """
    prop = proposal if isinstance(proposal, dict) else {}
    mode = str(prop.get("packaging_mode") or "standard").strip().lower()
    if mode not in VALID_PACKAGING_MODES:
        mode = "standard"

    hook_ov = prop.get("hook_card_override") if isinstance(prop.get("hook_card_override"), dict) else {}
    cta_ov = prop.get("cta_override") if isinstance(prop.get("cta_override"), dict) else {}

    if mode == "clean_highlight":
        platform_bar_enabled = bool(prop.get("platform_bar_enabled", False))
        suppress_auto_stickers = True
        hook_card_enabled = bool(hook_ov.get("enabled", True))
        cta_enabled = bool(cta_ov.get("enabled", False))
        default_mv = 420
        default_max_hl = 1
        default_font_size = 46
    elif mode == "live_minimal":
        platform_bar_enabled = bool(prop.get("platform_bar_enabled", False))
        suppress_auto_stickers = True
        hook_card_enabled = bool(hook_ov.get("enabled", False))
        cta_enabled = bool(cta_ov.get("enabled", False))
        default_mv = 420
        default_max_hl = 1
        default_font_size = 46
    else:
        platform_bar_enabled = bool(prop.get("platform_bar_enabled", True))
        suppress_auto_stickers = False
        hook_card_enabled = bool(hook_ov.get("enabled", True))
        cta_enabled = bool(cta_ov.get("enabled", True))
        default_mv = 240
        default_max_hl = 0
        default_font_size = 50

    sub_mv = max(220, int(prop.get("subtitle_margin_v") or default_mv))
    max_hl = max(0, int(prop["max_highlights_per_line"])) if prop.get("max_highlights_per_line") is not None else default_max_hl
    sub_fs = max(34, min(64, int(prop.get("subtitle_font_size") or default_font_size)))

    raw_badge = prop.get("model_size_badge")
    badge_cfg: Dict[str, Any] = {"enabled": False, "lines": [], "x": 36, "y": 560}
    if isinstance(raw_badge, list):
        clean_lines = [str(x).strip() for x in raw_badge if str(x or "").strip()][:3]
        if clean_lines:
            badge_cfg = {"enabled": True, "lines": clean_lines, "x": 36, "y": 560}
    elif isinstance(raw_badge, dict):
        raw_lines = raw_badge.get("lines")
        clean_lines = (
            [str(x).strip() for x in raw_lines if str(x or "").strip()][:3]
            if isinstance(raw_lines, list)
            else []
        )
        if clean_lines and raw_badge.get("enabled", True):
            badge_cfg = {
                "enabled": True,
                "lines": clean_lines,
                "x": max(16, min(300, int(raw_badge.get("x", 36) or 36))),
                "y": max(180, min(1100, int(raw_badge.get("y", 560) or 560))),
            }

    return {
        "mode": mode,
        "platform_bar_enabled": platform_bar_enabled,
        "suppress_auto_stickers": suppress_auto_stickers,
        "hook_card_enabled": hook_card_enabled,
        "cta_enabled": cta_enabled,
        "subtitle_margin_v": sub_mv,
        "subtitle_font_size": sub_fs,
        "max_highlights_per_line": max_hl,
        "model_size_badge": badge_cfg,
    }


def resolve_playback_speed(
    proposal: Optional[Dict[str, Any]] = None,
    spec_data: Optional[Dict[str, Any]] = None,
    constraints: Optional[Dict[str, Any]] = None,
) -> float:
    """解析生效播放倍速（优先级：proposal > spec.options.playback_speed/features.speech_rate > constraints.video.playback_speed > 1.15）。"""
    cand_val = None
    if isinstance(proposal, dict) and proposal.get("playback_speed") is not None:
        cand_val = proposal.get("playback_speed")
    if cand_val is None and isinstance(spec_data, dict):
        opts = spec_data.get("options") or {}
        if opts.get("playback_speed") is not None:
            cand_val = opts.get("playback_speed")
        else:
            feats = opts.get("features") or {}
            if isinstance(feats, dict) and feats.get("speech_rate") is not None:
                cand_val = feats.get("speech_rate")
    if cand_val is None and isinstance(spec_data, dict):
        from src.core.editorial_templates import resolve_template
        cand_val = resolve_template(spec_data)[1].get("playback_speed")
    if cand_val is None and isinstance(constraints, dict):
        v_cfg = constraints.get("video") or {}
        if v_cfg.get("playback_speed") is not None:
            cand_val = v_cfg.get("playback_speed")
        else:
            f_vals = (constraints.get("features") or {}).get("values") or {}
            if f_vals.get("speech_rate") is not None:
                cand_val = f_vals.get("speech_rate")
    try:
        speed = float(cand_val) if cand_val is not None else DEFAULT_PLAYBACK_SPEED
    except (TypeError, ValueError):
        speed = DEFAULT_PLAYBACK_SPEED
    return round(min(MAX_PLAYBACK_SPEED, max(MIN_PLAYBACK_SPEED, speed)), 3)


def merge_contiguous_clips(
    clips: List[Dict[str, Any]],
    max_gap_sec: float = 1.2,
    clip_overrides: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """合并相邻且来自同一源素材、时间连续的切片（gap <= max_gap_sec），消除同段连续口播被硬切打断的突兀感。"""
    if len(clips) <= 1:
        return clips
    overrides = clip_overrides or {}
    merged: List[Dict[str, Any]] = []
    for cur in clips:
        if not merged:
            item = dict(cur)
            item["merged_candidate_ids"] = [cur["candidate_id"]]
            merged.append(item)
            continue
        prev = merged[-1]
        cur_ov = overrides.get(cur["candidate_id"]) if isinstance(overrides.get(cur["candidate_id"]), dict) else {}
        same_src = (
            prev.get("source_file")
            and cur.get("source_file")
            and os.path.normcase(str(prev["source_file"])) == os.path.normcase(str(cur["source_file"]))
        )
        gap = round(float(cur["st"]) - float(prev["end"]), 3)
        # 仅在同一源素材、正向连续（0 <= gap <= max_gap_sec）、无特效切换（如 hflip/split）、无显式独立贴纸覆写时合并
        can_merge = (
            same_src
            and -0.05 <= gap <= max_gap_sec
            and prev.get("effect", "none") == cur.get("effect", "none")
            and prev.get("effect", "none") != "split"
            and abs(float(prev.get("zoom", 1.0)) - float(cur.get("zoom", 1.0))) < 0.01
            and not cur_ov.get("keep_separate")
            and ("sticker_text" not in cur_ov or cur_ov.get("sticker_text") == prev.get("sticker_text"))
        )
        if can_merge:
            prev["end"] = max(float(prev["end"]), float(cur["end"]))
            prev["dur"] = round(float(prev["end"]) - float(prev["st"]), 3)
            prev["source_end_ms"] = max(int(prev.get("source_end_ms", 0)), int(cur.get("source_end_ms", 0)))
            prev_txt = str(prev.get("text", "") or "").strip()
            cur_txt = str(cur.get("text", "") or "").strip()
            if cur_txt and cur_txt not in prev_txt:
                joined = f"{prev_txt} {cur_txt}".strip()
                prev["text"] = joined
                prev["full_text"] = joined
                prev["desc"] = (joined[:24] + "…") if len(joined) > 24 else joined
            prev["merged_candidate_ids"] = list(prev.get("merged_candidate_ids") or [prev["candidate_id"]]) + [cur["candidate_id"]]
            # 合并后保留更长的 evidence_refs 与 matched_selling_points；
            # 尾部截断类风险（INCOMPLETE_SENTENCE/TRUNCATED_WORD/ACTION_BREAK）随内部切点消除，仅以新尾段 cur 为准
            for list_key in ("evidence_refs", "matched_selling_points"):
                comb = list(prev.get(list_key) or [])
                for v in (cur.get(list_key) or []):
                    if v not in comb:
                        comb.append(v)
                prev[list_key] = comb
            _tail_boundary_risks = {"INCOMPLETE_SENTENCE", "TRUNCATED_WORD", "ACTION_BREAK"}
            merged_risks = [r for r in (prev.get("risks") or []) if r not in _tail_boundary_risks]
            for r in (cur.get("risks") or []):
                if r not in merged_risks:
                    merged_risks.append(r)
            prev["risks"] = merged_risks
        else:
            item = dict(cur)
            item["merged_candidate_ids"] = [cur["candidate_id"]]
            merged.append(item)

    # 重编连续的 clip id，并确保末段保持 decision_closing 标记
    for i, c in enumerate(merged, 1):
        cat = c.get("category", "fit")
        if i == 1:
            c["is_hook"] = True
        else:
            c["is_hook"] = False
        c["id"] = f"c{i:02d}_{cat}"
    return merged


def _derive_verified_sticker(
    cat: str,
    role: str,
    idx: int,
    total_clips: int,
    cand: Dict[str, Any],
    product: Dict[str, Any],
    cat_profile: Optional[Dict[str, Any]] = None,
) -> str:
    """根据品类档案、商品档案与候选实际证据生成经证实的贴纸文案，绝不杜撰未经证实的面料或款式词。"""
    c_text = cand.get("text", "")
    sp_refs = cand.get("selling_point_evidence_refs") or []
    prof_sps = product.get("selling_points", []) if isinstance(product, dict) else []
    lex = (cat_profile or load_category_profile()).get("verified_lexicon") or {}

    if cat == "fabric":
        known_fabrics = tuple(lex.get("fabric") or (
            "羊绒", "白鸭绒", "鹅绒", "蚕丝", "真丝", "全棉", "纯棉", "亚麻",
            "德绒", "发热", "保暖", "莫代尔", "三防", "防风", "防泼水", "羊毛", "蕾丝",
        ))
        for fab in known_fabrics:
            if fab in c_text or any(fab in sp for sp in prof_sps):
                return f"{fab}面料"
        if sp_refs:
            return f"{sp_refs[0][:4]}面料"
        return "面料细节"

    # 优先根据当前镜头真实口播语义精准匹配贴纸，杜绝“讲不掉毛却贴版型细节”的图文割裂
    topic_rules = (
        (("不掉毛", "不怎么掉毛", "不算有掉毛", "几乎是不掉"), "不易掉毛"),
        (("贴肤", "贴皮肤", "贴服", "不扎", "板很软", "很软"), "亲肤软糯"),
        (("保暖", "暖和", "鹅绒", "零下"), "锁温保暖"),
        (("显瘦", "不臃肿", "遮肉"), "显瘦版型"),
        (("尺码", "建议穿", "斤"), "尺码参考"),
        (("搭长裙", "配牛仔", "搭配", "百搭"), "百搭实穿"),
    )
    for triggers, label in topic_rules:
        if any(t in c_text for t in triggers):
            return label

    if idx == 1:
        if prof_sps:
            return f"{prof_sps[0][:4]}推荐" if len(prof_sps[0]) >= 2 else "开场精选"
        return "开场精选"

    if idx == total_clips:
        return "品质保障"

    if cat == "fit":
        known_fits = tuple(lex.get("fit") or ("显瘦", "修身", "垂坠", "正肩", "落肩", "宽松", "直筒", "包容", "遮肉"))
        for f in known_fits:
            if f in c_text or any(f in sp for sp in prof_sps):
                return f if "版" in f else f"{f}版型"
        return "版型细节"

    if cat == "styling":
        known_stylings = tuple(lex.get("styling") or ("百搭", "一衣多穿", "叠穿", "气质", "搭配"))
        for st in known_stylings:
            if st in c_text or any(st in sp for sp in prof_sps):
                return st
        return "穿搭展示"

    return "精选细节"


def compile_v3_plan(
    proposal: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    scores: Dict[str, Any],
    spec_data: Dict[str, Any],
    constraints: Optional[Dict[str, Any]] = None,
    raw_video_path: Optional[str] = None,
) -> Dict[str, Any]:
    """将通过审计的 v3.2/v3.3 提案编译为视频组装引擎所需的完整 plan.json 契约。"""
    constraints = constraints or {}
    cand_map = {c["candidate_id"]: c for c in candidates}
    score_map = {s["candidate_id"]: s for s in scores.get("scores", [])}
    product_dict = spec_data.get("product", {}) or {}
    cat_profile = load_category_profile(spec_data)

    zoom_c = (constraints.get("zoom_effect", {}) or {})
    z_target = float(zoom_c.get("zoom", 1.3) or 1.3)
    z_max = float(zoom_c.get("max_zoom", 1.35) or 1.35)
    if z_target > z_max:
        z_target = z_max
    y_anchor_default = float(zoom_c.get("y_anchor", 0.35) or 0.35)

    clip_overrides = proposal.get("clip_overrides") or {}
    packaging_cfg = resolve_packaging_config(proposal)
    has_explicit_effect_override = any(
        isinstance(v, dict) and "effect" in v for v in clip_overrides.values()
    )

    clips = []
    ordered_cids = proposal.get("ordered_candidate_ids", [])
    total_clips = len(ordered_cids)

    for idx, cid in enumerate(ordered_cids, 1):
        if cid not in cand_map:
            raise ValueError(f"提案包含未知候选 ID: {cid}")
        cand = cand_map[cid]
        sc = score_map.get(cid, {})
        c_ov = clip_overrides.get(cid) if isinstance(clip_overrides.get(cid), dict) else {}
        role = str(sc.get("narrative_role", "PROOF")).upper()

        if c_ov.get("category"):
            cat = str(c_ov["category"])
        elif idx == 1:
            cat = "hook"
        elif idx == total_clips:
            cat = "decision_closing"
        elif role == "FABRIC":
            cat = "fabric"
        elif role == "FIT":
            cat = "fit"
        elif role == "STYLING":
            cat = "styling"
        else:
            cat = "styling" if role in ("HOOK", "STYLING") else "fit"

        if "sticker_text" in c_ov and c_ov["sticker_text"] is not None:
            # 显式传入 "" 允许导演关闭该镜次贴纸（双人/拥挤画面防压脸）
            sticker = str(c_ov["sticker_text"]).strip()
        elif packaging_cfg["suppress_auto_stickers"]:
            # V3.8 clean_highlight / live_minimal 默认减法包装：不自动贴大面积方块贴纸遮挡服饰
            sticker = ""
        else:
            sticker = _derive_verified_sticker(cat, role, idx, total_clips, cand, product_dict, cat_profile)

        # 应用已通过门禁审计的 V3.3 单段切点微调
        adj_st_ms = int(c_ov.get("cut_adjust_start_ms", 0) or 0)
        adj_en_ms = int(c_ov.get("cut_adjust_end_ms", 0) or 0)
        eff_st_ms = max(0, int(cand["source_start_ms"]) + adj_st_ms)
        eff_en_ms = max(eff_st_ms + 200, int(cand["source_end_ms"]) + adj_en_ms)

        st_sec = round(eff_st_ms / 1000.0, 3)
        end_sec = round(eff_en_ms / 1000.0, 3)
        dur_sec = round(end_sec - st_sec, 3)

        if "zoom" in c_ov and c_ov["zoom"] is not None:
            zoom = min(z_max, max(1.0, float(c_ov["zoom"])))
        else:
            zoom = z_target if cat == "fabric" else 1.0

        y_anchor = float(c_ov.get("y_anchor", y_anchor_default) or y_anchor_default)
        effect = str(c_ov.get("effect") or "none")

        prod_rel = cand.get("product_relation") or "UNVERIFIABLE"
        rel_conf = cand.get("relation_confidence")
        if rel_conf is None:
            rel_conf = sc.get("composite", 0.8) if prod_rel in ("SAME_SKU", "SAME_SKU_VARIANT", "ACCESSORY_OR_STYLING") else 0.0

        clip_obj = {
            "id": f"c{idx:02d}_{cat}",
            "candidate_id": cid,
            "st": st_sec,
            "end": end_sec,
            "dur": dur_sec,
            "source_start_ms": eff_st_ms,
            "source_end_ms": eff_en_ms,
            "cut_adjust_start_ms": adj_st_ms,
            "cut_adjust_end_ms": adj_en_ms,
            "is_hook": (idx == 1),
            "zoom": zoom,
            "y_anchor": y_anchor,
            "effect": effect,
            "category": cat,
            "desc": (cand["text"][:24] + "…") if len(cand["text"]) > 24 else cand["text"],
            "full_text": cand["text"],
            "text": cand["text"],
            "source_file": cand.get("source_file") or cand.get("source_id") or raw_video_path or "",
            "source_id": cand.get("source_id") or "",
            "source_file_sha256": cand.get("source_file_sha256") or "",
            "source_tag": os.path.basename(str(cand.get("source_id") or "")),
            "duration_in_range": True,
            "sticker_text": sticker,
            "product_relation": prod_rel,
            "relation_confidence": round(float(rel_conf), 2),
            "evidence_refs": cand.get("selling_point_evidence_refs", []) + (cand.get("frame_ids") or []),
            "risks": cand.get("risks", []),
            "matched_selling_points": cand.get("selling_point_evidence_refs", []),
        }
        if cand.get("agent_visual_override"):
            clip_obj["agent_visual_override"] = cand["agent_visual_override"]
        clips.append(clip_obj)

    # 若开启连续口播段合并（默认 True），把同源时间无缝衔接的相邻候选合并为单段自然口播，消除段内硬切割裂
    if proposal.get("merge_contiguous", True):
        max_gap = float(proposal.get("merge_contiguous_max_gap_sec", 1.2) or 1.2)
        clips = merge_contiguous_clips(clips, max_gap_sec=max_gap, clip_overrides=clip_overrides)

    # 若 Agent 未显式指定 effect，保留默认规则：允许 1 处镜像打破站位单一感
    if not has_explicit_effect_override:
        for clip in clips[1:]:
            if clip.get("category") in ("styling", "fit") and clip.get("zoom", 1.0) <= 1.0 and clip.get("effect") == "none":
                clip["effect"] = "hflip"
                clip["effect_reason"] = "打破连续分镜的站位单一感（SKILL 2.1）"
                break

    playback_speed = resolve_playback_speed(proposal, spec_data, constraints)
    for clip in clips:
        clip["playback_speed"] = playback_speed
        clip["output_dur"] = round(float(clip["dur"]) / playback_speed, 3)

    raw_total_dur = round(sum(c["dur"] for c in clips), 3)
    total_dur = round(raw_total_dur / playback_speed, 3)

    sources_in_plan = sorted({c["source_file"] for c in clips if c.get("source_file")})
    primary_video = raw_video_path or (sources_in_plan[0] if sources_in_plan else "")
    options = spec_data.get("options", {}) or {}

    hook_ov = proposal.get("hook_card_override") if isinstance(proposal.get("hook_card_override"), dict) else {}
    cta_ov = proposal.get("cta_override") if isinstance(proposal.get("cta_override"), dict) else {}

    hook_block = {
        "enabled": packaging_cfg["hook_card_enabled"],
        "text": str(hook_ov.get("text") or options.get("hook_card_text") or _derive_hook_text(spec_data)),
        "dur": float(hook_ov.get("dur", 2.5) or 2.5),
        "y": int(hook_ov.get("y", 280) or 280),
    }
    cta_block = {
        "enabled": packaging_cfg["cta_enabled"],
        "text": str(cta_ov.get("text") or options.get("cta_text") or _derive_cta_text(spec_data)),
        "dur": float(cta_ov.get("dur", 2.5) or 2.5),
    }

    meta = {
        "generator": "v33_visual_director",
        "proposal_id": proposal.get("proposal_id"),
        "style": proposal.get("style"),
        "packaging_mode": packaging_cfg["mode"],
        "playback_speed": playback_speed,
        "raw_total_duration": raw_total_dur,
        "total_duration": total_dur,
        "selling_points": proposal.get("selling_point_coverage", []),
        "domain_profile": cat_profile.get("profile_id", "womenswear"),
    }

    # V3.4/V3.8: 支持经过审计的同音错别字字幕精校与口播高亮词扩展
    sub_replacements = proposal.get("subtitle_replacements")
    if not isinstance(sub_replacements, dict):
        sub_replacements = {}
    base_kws = list(options.get("highlight_keywords") or [])
    extra_kws = proposal.get("highlight_keywords_override")
    if isinstance(extra_kws, list):
        for kw in extra_kws:
            k_str = str(kw or "").strip()
            if k_str and k_str not in base_kws:
                base_kws.append(k_str)
    else:
        # 自动补充当前成片口播中真实出现的高频卖点词（避免只高亮标题复合词而漏高亮口播重点）
        joined_speech = " ".join(c.get("text", "") for c in clips)
        for auto_kw in ("真羊毛", "全羊毛", "羊毛", "显瘦", "保暖", "不掉毛", "贴肤", "很软", "洋气", "百搭"):
            if auto_kw in joined_speech and auto_kw not in base_kws:
                base_kws.append(auto_kw)

    plan = {
        "project_id": spec_data.get("project_id", "demo"),
        "raw_video_path": os.path.abspath(primary_video) if primary_video else "",
        "multi_source": len(sources_in_plan) > 1,
        "sources_used": sources_in_plan,
        "playback_speed": playback_speed,
        "raw_total_duration": raw_total_dur,
        "total_expected_duration": total_dur,
        "clips": clips,
        "brand": spec_data.get("brand", {}) or {},
        "packaging": packaging_cfg,
        "hook_card": dict(hook_block),
        "hook": dict(hook_block),
        "cta": dict(cta_block),
        "cta_card": dict(cta_block),
        "boom": {"volume": 0.45, "file": "boom.wav"},
        "subtitles": {
            "keywords": base_kws,
            "replacements": dict(sub_replacements),
            "margin_v": packaging_cfg["subtitle_margin_v"],
            "font_size": packaging_cfg["subtitle_font_size"],
            "max_highlights_per_line": packaging_cfg["max_highlights_per_line"],
        },
        "selection_meta": meta,
        "meta": meta,
        "v3_proposal_meta": proposal,
    }
    return plan


class PlanCompiler:
    """兼容壳：旧接口签名保留，内部委托 build_plan。"""

    def __init__(self, target_duration_min: float = 45.0, target_duration_max: float = 55.0):
        self.target_min = target_duration_min
        self.target_max = target_duration_max

    def compile_plan(self, raw_video_path, segments, spec_data):
        constraints = {
            "video": {
                "duration_range": [self.target_min, self.target_max],
                "funnel": {
                    "hook": {"min": 3, "max": 8},
                    "fabric": {"min": 8, "max": 20},
                    "fit": {"min": 8, "max": 15},
                    "styling": {"min": 15, "max": 30},
                },
            }
        }
        return build_plan(raw_video_path, segments, spec_data, constraints)


if __name__ == "__main__":
    print("plan_compiler 已重构为 build_plan 兼容壳；请使用 src/tools/build_plan.py")
