# -*- coding: utf-8 -*-
"""
competitor_analyzer.py - 竞品短视频风格、节奏、切片与封面深度拆解引擎 (V3.5)
=============================================================================
职责：
  面向抖音女装带货竞品视频（支持抖音链接下载视频或本地 .mp4），零外部付费 API，
  结合本仓库确定性视觉/声学/ASR/OCR 底座，自动完成 5 大维度深度拆解并沉淀可复用规律：
    1. 视频规格与整体风格（分辨率/帧率/音频响度/BGM与Boom检测/包装形态 raw_cut vs branded/段间调色一致性）
    2. 剪辑节奏与切片处理（双判据切点检测 Δ帧差+Δα / 硬切vs叠化 R7 / 三级时长梯队 / 开场0~3s与0~10s切点密度 / 语速与句长收紧曲线 R10 / L-Cut 与句末对齐 R1）
    3. 叙事漏斗结构（基于品类词表对每镜标注 HOOK / FABRIC / FIT / STYLING / COLOR / CLOSING）
    4. 封面特征分析（官方封面 + 首帧：比例/清晰度/亮度/色温/人脸构图/RapidOCR 封面文案布局与占比）
    5. 视觉审片联系表（storyboard.jpg + cover_analysis.jpg）与规则沉淀（contracts/competitor_playbooks.yaml）
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from src.tools.cut_style_rules import (
    evaluate_style_plan,
    is_bgm_detected,
    measure_color_stats,
    measure_pacing,
    resolve_bgm_detection_threshold,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_CONSTRAINTS_PATH = os.path.join(PROJECT_ROOT, "contracts", "constraints.yaml")
DEFAULT_PROFILE_PATH = os.path.join(PROJECT_ROOT, "contracts", "profiles", "womenswear.yaml")
DEFAULT_PLAYBOOK_PATH = os.path.join(PROJECT_ROOT, "contracts", "competitor_playbooks.yaml")


def _load_bgm_threshold_constraints() -> Dict[str, Any]:
    """读取 constraints.audio_style（BGM 检测/软放行的唯一事实源）。

    读取失败时返回空字典，交由 `resolve_bgm_detection_threshold` 走缺省口径。
    """
    try:
        with open(DEFAULT_CONSTRAINTS_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


#: 模块级只读快照（供 `_probe_audio_style` 单测可直接 monkeypatch 覆盖）
_BGM_THRESHOLD_CONSTRAINTS: Dict[str, Any] = _load_bgm_threshold_constraints()


# ---------------------------------------------------------------- 纯函数工具（可离线单测）

def classify_aspect_ratio(width: int, height: int) -> str:
    """将像素宽高归类为常见短视频/封面比例标签。"""
    if width <= 0 or height <= 0:
        return "unknown"
    ratio = width / float(height)
    candidates = [
        ("9:16", 9.0 / 16.0),
        ("3:4", 3.0 / 4.0),
        ("4:5", 4.0 / 5.0),
        ("1:1", 1.0),
        ("4:3", 4.0 / 3.0),
        ("16:9", 16.0 / 9.0),
    ]
    best_label, best_diff = min(((lbl, abs(ratio - val)) for lbl, val in candidates), key=lambda x: x[1])
    if best_diff <= 0.045:
        return best_label
    return f"{ratio:.2f}:1"


def classify_shot_tier(duration_sec: float) -> str:
    """将单镜时长归类为三级节奏梯队：punch(<3.0s) / standard(3.0~8.0s) / deep_proof(>8.0s)。"""
    d = float(duration_sec)
    if d < 3.0:
        return "punch"
    if d <= 8.0:
        return "standard"
    return "deep_proof"


def classify_packaging_mode(overlay_summary: Dict[str, Any]) -> str:
    """基于多帧 OCR 区域占比，判定视频包装形态：raw_cut / subtitle_only / branded_packaged。"""
    has_sub = bool(overlay_summary.get("bottom_subtitle_ratio", 0.0) >= 0.35)
    has_top = bool(overlay_summary.get("top_banner_ratio", 0.0) >= 0.30)
    has_mid = bool(overlay_summary.get("mid_sticker_ratio", 0.0) >= 0.25)
    if has_top or (has_sub and has_mid):
        return "branded_packaged"
    if has_sub or has_mid:
        return "subtitle_only"
    return "raw_cut"


def tag_narrative_role(text: str, role_keywords: Optional[Dict[str, Sequence[str]]] = None) -> str:
    """基于品类关键词表为单镜口播标注带货叙事漏斗角色。"""
    s = (text or "").strip()
    if not s:
        return "VISUAL_ONLY"
    kw_map = role_keywords or {
        "HOOK": ("你看", "姐妹", "宠粉", "福利", "人手一件", "绝美", "闭眼入", "不用担心", "显瘦", "肚子", "胯"),
        "FABRIC": ("面料", "蕾丝", "重工", "羊毛", "羊绒", "真丝", "棉", "手感", "软糯", "亲肤", "弹性", "垂坠", "做工"),
        "FIT": ("版型", "显瘦", "遮肉", "显高", "比例", "小个子", "收腰", "领口", "袖口", "不挑人", "正肩", "修身"),
        "STYLING": ("搭配", "内搭", "大衣", "皮草", "羽绒服", "通勤", "约会", "一套", "穿法", "叠穿", "半身裙", "裤子"),
        "COLOR": ("颜色", "白色", "黑色", "米色", "驼色", "卡其", "显白", "色系", "选色"),
        "CLOSING": ("小黄车", "左下角", "链接", "下单", "带回家", "抓紧", "推荐", "闭眼冲", "必入", "安排"),
    }
    scores: Dict[str, int] = {}
    for role, kws in kw_map.items():
        hit = sum(1 for kw in kws if kw in s)
        if hit > 0:
            scores[role] = hit
    if not scores:
        return "PROOF"
    # 优先级打破平局
    priority = ("CLOSING", "FABRIC", "FIT", "STYLING", "COLOR", "HOOK")
    best_role = max(scores.keys(), key=lambda r: (scores[r], -priority.index(r) if r in priority else -99))
    return best_role


def compute_cut_sentence_alignment(cuts: Sequence[float], segments: Sequence[Dict[str, Any]], tol_sec: float = 0.45) -> Dict[str, Any]:
    """计算物理切点与 ASR 句末的对齐偏移，以及句内切点（L-Cut）比例（R1 指标）。"""
    valid_cuts = [float(c) for c in cuts if float(c) > 0.0]
    valid_segs = [s for s in segments if float(s.get("end", 0)) > float(s.get("start", 0))]
    if not valid_cuts or not valid_segs:
        return {
            "cut_count": len(valid_cuts),
            "aligned_count": 0,
            "l_cut_count": 0,
            "l_cut_ratio": 0.0,
            "median_offset_sec": None,
        }
    ends = [float(s["end"]) for s in valid_segs]
    offsets: List[float] = []
    aligned = 0
    l_cuts = 0
    for c in valid_cuts:
        nearest_end = min(abs(c - e) for e in ends)
        offsets.append(nearest_end)
        if nearest_end <= tol_sec:
            aligned += 1
        else:
            # 切点落在某句持续区间内部（距首尾均 > 0.25s）→ 句内切点（L-Cut）
            inside = any((float(s["start"]) + 0.25) < c < (float(s["end"]) - 0.25) for s in valid_segs)
            if inside:
                l_cuts += 1
    return {
        "cut_count": len(valid_cuts),
        "aligned_count": aligned,
        "aligned_ratio": round(aligned / len(valid_cuts), 3),
        "l_cut_count": l_cuts,
        "l_cut_ratio": round(l_cuts / len(valid_cuts), 3),
        "median_offset_sec": round(statistics.median(offsets), 3),
    }


def detect_cuts_from_diffs(
    frame_times: Sequence[float],
    frame_diffs: Sequence[float],
    *,
    median_mult: float = 4.5,
    min_abs_diff: float = 10.0,
    min_gap_sec: float = 0.60,
) -> List[int]:
    """
    从逐帧差分序列中提取切点候选帧索引（离线可单测）。
    复现 `docs/reference_cut_style_analysis.md §3.4` 的非硬阈值策略：
    采用相对中位倍数（>=4.5x）+ 最小物理间隔去重，避免漏检 5x 弱切点。
    """
    if len(frame_diffs) < 3:
        return []
    # 使用全帧差分中位数（含静止/重复帧，避免静态画面仅剩切点本身拉高中位数）
    valid_diffs = [float(d) for d in frame_diffs[1:]]
    med = statistics.median(valid_diffs) if valid_diffs else 0.0
    thr = max(min_abs_diff, med * median_mult)

    peaks: List[Tuple[int, float]] = []
    for i in range(1, len(frame_diffs) - 1):
        v = float(frame_diffs[i])
        if v >= thr and v >= float(frame_diffs[i - 1]) and v >= float(frame_diffs[i + 1]):
            peaks.append((i, v))

    # 按峰高降序做最小间隔 NMS，防止单次转场或快速走动产生重复切点
    peaks.sort(key=lambda x: x[1], reverse=True)
    chosen: List[int] = []
    for idx, _ in peaks:
        t = float(frame_times[idx])
        if t < 0.35:
            continue
        if all(abs(t - float(frame_times[c])) >= min_gap_sec for c in chosen):
            chosen.append(idx)
    chosen.sort()
    return chosen


_GUIDELINE_PRICE_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:元|块|块钱|折|米)|[¥￥]\s*\d+")
_GUIDELINE_FORBIDDEN_HINTS = (
    "全网最低",
    "最低价",
    "秒杀",
    "最便宜",
    "包退",
    "小三",
    "天花板",
    "全网第一",
    "国家级",
)


def is_safe_guideline_text(rule_txt: str) -> bool:
    """校验待沉淀的导演规则不包含价格数字或违规极限词，严守合规红线。"""
    s = (rule_txt or "").strip()
    if not s:
        return False
    if _GUIDELINE_PRICE_RE.search(s):
        return False
    if any(tok in s for tok in _GUIDELINE_FORBIDDEN_HINTS):
        return False
    return True


def split_cover_poster_vs_subtitle(
    cover_info: Optional[Dict[str, Any]],
    overlay_summary: Optional[Dict[str, Any]],
    asr_segments: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """区分封面/首帧中的「独立海报大字」与「第 0 秒已烧录的底部视频字幕」，避免误判。"""
    if not cover_info or not cover_info.get("valid"):
        return cover_info
    w = max(1, int(cover_info.get("width") or 1))
    h = max(1, int(cover_info.get("height") or 1))
    has_persistent_sub = float((overlay_summary or {}).get("bottom_subtitle_ratio") or 0.0) >= 0.40
    opening_speech = "".join(
        str(seg.get("text") or "")
        for seg in (asr_segments or [])
        if float(seg.get("start") or 0.0) <= 4.0
    )
    opening_norm = re.sub(r"\s+", "", opening_speech)

    poster_texts: List[str] = []
    subtitle_texts: List[str] = []
    poster_area = 0.0
    for ob in cover_info.get("ocr_boxes") or []:
        txt = str(ob.get("text") or "").strip()
        if not txt:
            continue
        bx = ob.get("box") or [0, 0, 0, 0]
        box_area = max(0, int(bx[2]) - int(bx[0])) * max(0, int(bx[3]) - int(bx[1]))
        cy_ratio = ((float(bx[1]) + float(bx[3])) / 2.0) / float(h)
        zone = ob.get("zone") or ("top" if cy_ratio < 0.25 else ("bottom" if cy_ratio > 0.65 else "mid"))
        txt_norm = re.sub(r"\s+", "", txt)
        matches_opening = bool(
            opening_norm and len(txt_norm) >= 4 and (txt_norm in opening_norm or opening_norm[:8] in txt_norm)
        )
        is_burned_sub = (zone == "bottom" and cy_ratio >= 0.68) and (has_persistent_sub or matches_opening)
        if is_burned_sub:
            subtitle_texts.append(txt)
        else:
            poster_texts.append(txt)
            poster_area += box_area

    enriched = dict(cover_info)
    enriched["poster_texts"] = poster_texts
    enriched["subtitle_overlay_texts"] = subtitle_texts
    enriched["poster_text_area_ratio"] = round(poster_area / float(w * h), 4)
    return enriched


def synthesize_reusable_insights(report: Dict[str, Any]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """从量化拆解数据自动提炼「可复用优点」与「工作流规则改进建议」。"""
    strengths: List[str] = []
    recs: List[Dict[str, Any]] = []

    specs = report.get("video_specs") or {}
    rhythm = report.get("editing_rhythm") or {}
    aud_style = report.get("audio_style") or {}
    slicing = report.get("slicing_analysis") or {}
    cover_feats = report.get("cover_features") or {}
    style = report.get("style_profile") or {}
    meta = report.get("source_metadata") or {}

    dur = float(specs.get("duration_sec") or 0.0)
    hard_ratio = float(rhythm.get("hard_cut_ratio") or 0.0)
    cut_count = int(rhythm.get("cut_count") or 0)
    hook_10s = int(rhythm.get("hook_cuts_0_10s") or 0)
    hook_3s = int(rhythm.get("hook_cuts_0_3s") or 0)
    punch_cnt = int(rhythm.get("punch_clips_count") or 0)
    sigma = float(rhythm.get("duration_sigma") or 0.0)
    avg_shot = float(rhythm.get("avg_shot_sec") or 0.0)

    if cut_count > 0 and hard_ratio >= 0.85:
        strengths.append(f"全片以干净利落的物理硬切为主（硬切占比 {hard_ratio:.0%}，共 {cut_count} 处切点），无叠化残影。")
    elif cut_count > 0 and hard_ratio < 0.85:
        strengths.append(f"混合使用硬切与柔和过渡（硬切占比 {hard_ratio:.0%}），适合氛围感穿搭展示。")

    if hook_3s >= 1 or hook_10s >= 2:
        strengths.append(f"开场抓人节奏强：前 3 秒 {hook_3s} 个切点、前 10 秒 {hook_10s} 个切点，迅速切换上身角度/细节稳住完播。")
        recs.append(
            {
                "area": "hook_pacing",
                "rule": f"开场 0~10s 维持 {max(2, hook_10s)} 个以上景别切换（首镜 ≤4s），避免开场单一长镜闷片",
                "target_module": "contracts/constraints.yaml (pacing_curve) & director_brief.md",
            }
        )

    if punch_cnt >= 1 and sigma >= 1.5:
        strengths.append(
            f"长短镜节奏张力明显（平均单镜 {avg_shot:.2f}s，标准差 σ={sigma:.2f}s，含 {punch_cnt} 段 <3s 提神快切）。"
        )
        recs.append(
            {
                "area": "shot_rhythm_tiers",
                "rule": "保持长短镜交错（快切 <3s 做视角提神 + 常规 3~8s 讲卖点 + 核心长镜讲透版型/工艺），避免等长平铺",
                "target_module": "src/core/sequence_optimizer.py & SKILL.md",
            }
        )

    if dur > 0 and dur < 45.0:
        strengths.append(f"成片偏精炼快节奏（总时长 {dur:.1f}s），高度聚焦单一核心卖点与高频上身展示。")
        recs.append(
            {
                "area": "short_punchy_preset",
                "rule": f"针对福利款/氛围感穿搭款，可在标准 45~65s 之外提供 25~40s 精炼快剪预设（当前样本 {dur:.1f}s）",
                "target_module": "contracts/competitor_playbooks.yaml (presets)",
            }
        )

    pkg = style.get("packaging_mode", "unknown")
    if pkg == "raw_cut":
        strengths.append("画面纯净度极高（无多余花字贴纸干扰），完全依靠服装上身质感与灯光构图吸引停留。")
        recs.append(
            {
                "area": "overlay_restraint",
                "rule": "画面本身信息量足或服饰精致（如蕾丝/细节款）时，减少侧边贴纸与顶部遮挡，仅保留克制的高可读字幕与首秒轻 Hook",
                "target_module": "SKILL.md & director_brief.md",
            }
        )
    elif pkg == "subtitle_only":
        strengths.append("采用「轻包装 + 底部精简字幕」策略，既保证静音刷视频可读性，又不压挡服饰主体。")
        recs.append(
            {
                "area": "lightweight_packaging",
                "rule": "优先保持中上部服饰展示区干净（无大面积贴纸），仅通过底部高对比字幕强化核心卖点词",
                "target_module": "SKILL.md & src/graphics/ass_subtitles.py",
            }
        )
    elif pkg == "branded_packaged":
        strengths.append("采用完整图文包装（顶栏/卖点贴纸+字幕），适合强卖点信息密度型带货。")

    if not aud_style.get("has_audio"):
        strengths.append("视频无音轨（纯画面静音素材），仅参考其视觉构图与景别节奏。")
    elif aud_style.get("bgm_likely"):
        lm_txt = f"{aud_style.get('low_mid_ratio_db')} dB" if aud_style.get("low_mid_ratio_db") is not None else "N/A"
        lufs_txt = f"{aud_style.get('integrated_lufs')} LUFS" if aud_style.get("integrated_lufs") is not None else "N/A"
        strengths.append(f"音频含氛围感配乐衬底（低中频比 {lm_txt}，响度 {lufs_txt}），情绪渲染较强。")
    else:
        lm_txt = f"{aud_style.get('low_mid_ratio_db')} dB" if aud_style.get("low_mid_ratio_db") is not None else "N/A"
        boom_txt = f"{aud_style.get('boom_narrowband_ratio')}" if aud_style.get("boom_narrowband_ratio") is not None else "N/A"
        strengths.append(f"人声纯净主导、零低频轰鸣（低中频比 {lm_txt}，Boom 窄带比 {boom_txt}），口播清晰度高。")

    align = slicing.get("cut_sentence_alignment") or {}
    if align.get("l_cut_count", 0) > 0:
        strengths.append(
            f"灵活使用 L-Cut 声画分离跳切（{align['l_cut_count']} 处，占 {align.get('l_cut_ratio', 0):.0%}），人声连续不断而画面已切至细节/换角度。"
        )
        recs.append(
            {
                "area": "l_cut_usage",
                "rule": "在连续口播卖点中适当允许画面提前切换至细节/近景（L-Cut 占比 ≤30%），提升动态观感",
                "target_module": "SKILL.md & src/core/cut_optimizer.py",
            }
        )

    cov_info = cover_feats.get("official_cover") or cover_feats.get("first_frame") or {}
    if cov_info:
        ar = cov_info.get("aspect_ratio_label", "unknown")
        # 优先使用已剥离底部烧录字幕的独立封面海报文案
        if "poster_texts" in cov_info:
            poster_lines = cov_info.get("poster_texts") or []
            sub_lines = cov_info.get("subtitle_overlay_texts") or []
            poster_ratio = float(cov_info.get("poster_text_area_ratio") or 0.0)
        else:
            poster_lines = cov_info.get("ocr_texts") or []
            sub_lines = []
            poster_ratio = float(cov_info.get("text_area_ratio") or 0.0)

        if poster_lines:
            strengths.append(
                f"封面含独立海报文案（{len(poster_lines)} 行，占比 {poster_ratio:.1%}，比例 {ar}）：「{' / '.join(poster_lines[:3])}」。"
            )
            recs.append(
                {
                    "area": "cover_copy_layout",
                    "rule": f"封面大字控制在 1~3 行、文字面积占比 {max(0.03, min(poster_ratio, 0.15)):.0%}~15%，直击单品材质与上身亮点（严禁出现价格数字与夸张极限词）",
                    "target_module": "src/graphics/cover_renderer.py & SKILL.md",
                }
            )
        else:
            sub_note = (
                f"仅首帧底端含视频字幕 {len(sub_lines)} 行、无独立海报大字"
                if sub_lines
                else "无杂乱遮挡文字"
            )
            strengths.append(
                f"封面主打真人上身实拍主体（比例 {ar}，{sub_note}，清晰度 {cov_info.get('sharpness')}），靠服饰主体直接吸睛。"
            )
            recs.append(
                {
                    "area": "cover_subject_purity",
                    "rule": "封面坚持真人清晰正面/微侧上身主体居中、文字精炼不遮主体，延续抖音 3:4 (1080×1440) 无裁切高定封面标准",
                    "target_module": "src/tools/extract_cover_candidates.py & src/graphics/cover_renderer.py",
                }
            )

    stats = meta.get("statistics") or {}
    if stats.get("digg_count", 0) >= 20:
        c_ratio = float(stats.get("collect_to_digg_ratio") or 0.0)
        if c_ratio >= 0.25:
            strengths.append(
                f"高收藏种草特征显著（赞 {stats['digg_count']} / 藏 {stats.get('collect_count', 0)}，藏赞比 {c_ratio:.2f}），具备强穿搭参考价值。"
            )

    return strengths, recs


# ---------------------------------------------------------------- 媒体实测引擎

def _probe_video_specs(video_path: str) -> Dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
        "-of",
        "json",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe 失败 ({video_path}): {res.stderr.strip()}")
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), {})
    aus = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fmt = info.get("format") or {}
    w = int(vs.get("width") or 0)
    h = int(vs.get("height") or 0)
    fps_raw = str(vs.get("r_frame_rate") or "0/1")
    fps_val = 0.0
    if "/" in fps_raw:
        a, b = fps_raw.split("/", 1)
        if float(b or 0) > 0:
            fps_val = round(float(a) / float(b), 2)
    else:
        try:
            fps_val = round(float(fps_raw), 2)
        except Exception:
            fps_val = 0.0
    return {
        "width": w,
        "height": h,
        "aspect_ratio": classify_aspect_ratio(w, h),
        "fps": fps_val,
        "video_codec": str(vs.get("codec_name") or ""),
        "audio_codec": str(aus.get("codec_name") or ""),
        "audio_sample_rate": int(aus.get("sample_rate") or 0),
        "audio_channels": int(aus.get("channels") or 0),
        "duration_sec": round(float(fmt.get("duration") or 0.0), 3),
        "bitrate_kbps": round(float(fmt.get("bit_rate") or 0.0) / 1000.0, 1),
        "size_bytes": int(fmt.get("size") or os.path.getsize(video_path)),
    }


def _detect_shots_and_transitions(video_path: str) -> Dict[str, Any]:
    """双判据切点检测（帧差倍数 + 单帧 Δα）+ α(t) 混合残差硬切/叠化判定。"""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV 无法打开视频: {video_path}")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
    frames: List[Tuple[float, Any]] = []
    diffs: List[float] = []
    times: List[float] = []
    prev_small = None
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        t = idx / fps
        small_u8 = cv2.resize(frame, (135, 240))
        small_f = small_u8.astype(np.float32)
        frames.append((t, small_u8))
        times.append(t)
        if prev_small is None:
            diffs.append(0.0)
        else:
            diffs.append(float(np.abs(small_f - prev_small).mean()))
        prev_small = small_f
        idx += 1
    cap.release()

    total_sec = (len(frames) / fps) if frames else 0.0
    cand_indices = detect_cuts_from_diffs(times, diffs, median_mult=4.5, min_abs_diff=10.0, min_gap_sec=0.60)

    half_frames = max(3, int(round(0.30 * fps)))
    verified_cuts: List[Dict[str, Any]] = []
    n_hard = 0
    n_dissolve = 0

    for ci in cand_indices:
        lo = max(0, ci - half_frames)
        hi = min(len(frames) - 1, ci + half_frames)
        if hi - lo < 4:
            continue
        A = frames[lo][1].astype(np.float32)
        B = frames[hi][1].astype(np.float32)
        e = B - A
        den = float((e * e).sum())
        if den < 1e-6:
            continue
        err_ab = float(np.abs(A - B).mean())
        if err_ab < 8.0:
            continue
        als = []
        dips = 0
        for k in range(lo, hi + 1):
            F = frames[k][1].astype(np.float32)
            # al=0 对应 A，al=1 对应 B，线性混合模型为 F ≈ (1 - al)*A + al*B
            al = float(((F - A) * e).sum() / den)
            als.append(al)
            recon = (1.0 - al) * A + al * B
            if 0.15 < al < 0.85 and float(np.abs(recon - F).mean()) < 0.35 * err_ab:
                dips += 1
        max_step = max(abs(als[j + 1] - als[j]) for j in range(len(als) - 1))
        # 双判据确认：需满足单帧跳变 Δα > 0.35 或明确多帧叠化凹陷（>=2 帧落在内部混合区间）
        is_dissolve = dips >= 2 and max_step < 0.85
        if max_step < 0.35 and not is_dissolve:
            continue
        if is_dissolve:
            n_dissolve += 1
        else:
            n_hard += 1
        verified_cuts.append(
            {
                "time_sec": round(float(times[ci]), 3),
                "frame_idx": int(ci),
                "kind": "dissolve" if is_dissolve else "hard_cut",
                "frame_diff": round(float(diffs[ci]), 2),
                "max_delta_alpha": round(float(max_step), 3),
                "blend_frames": int(dips),
            }
        )

    cut_times = [c["time_sec"] for c in verified_cuts]
    bounds = [0.0] + cut_times + [round(total_sec, 3)]
    shots: List[Dict[str, Any]] = []
    for i in range(len(bounds) - 1):
        s_t, e_t = bounds[i], bounds[i + 1]
        dur = round(max(0.0, e_t - s_t), 3)
        if dur < 0.05:
            continue
        trans_in = "start" if i == 0 else verified_cuts[i - 1]["kind"]
        shots.append(
            {
                "shot_id": len(shots) + 1,
                "start_sec": round(s_t, 3),
                "end_sec": round(e_t, 3),
                "duration_sec": dur,
                "mid_sec": round((s_t + e_t) / 2.0, 3),
                "tier": classify_shot_tier(dur),
                "transition_in": trans_in,
            }
        )

    durs = [s["duration_sec"] for s in shots]
    sigma = round(statistics.pstdev(durs), 2) if len(durs) >= 2 else 0.0
    ratio = round(max(durs) / max(min(durs), 1e-6), 2) if durs else 1.0
    return {
        "total_sec": round(total_sec, 3),
        "cuts": verified_cuts,
        "cut_times": cut_times,
        "shots": shots,
        "summary": {
            "shot_count": len(shots),
            "cut_count": len(verified_cuts),
            "hard_cut_count": n_hard,
            "dissolve_count": n_dissolve,
            "hard_cut_ratio": round(n_hard / len(verified_cuts), 3) if verified_cuts else 1.0,
            "avg_shot_sec": round(sum(durs) / len(durs), 2) if durs else 0.0,
            "median_shot_sec": round(statistics.median(durs), 2) if durs else 0.0,
            "min_shot_sec": round(min(durs), 2) if durs else 0.0,
            "max_shot_sec": round(max(durs), 2) if durs else 0.0,
            "duration_sigma": sigma,
            "duration_ratio": ratio,
            "hook_cuts_0_3s": sum(1 for c in cut_times if 0.0 < c <= 3.0),
            "hook_cuts_0_10s": sum(1 for c in cut_times if 0.0 < c <= 10.0),
            "punch_clips_count": sum(1 for s in shots if s["tier"] == "punch"),
            "standard_clips_count": sum(1 for s in shots if s["tier"] == "standard"),
            "deep_proof_clips_count": sum(1 for s in shots if s["tier"] == "deep_proof"),
        },
    }


def _probe_audio_style(video_path: str,
                       constraints: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """测量响度 (EBU R128)、LRA、真峰值、低中频比（BGM 检测）与 45~90Hz Boom 窄带比。

    `constraints` 用于 BGM 检出阈值——与 R8 软放行共用同一份
    `slicing_rules.audio_style`；缺省时退回模块级快照。
    """
    import numpy as np
    import numpy.fft as fft

    bgm_c = constraints if constraints is not None else _BGM_THRESHOLD_CONSTRAINTS

    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", video_path, "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    err = r.stderr or ""
    lufs = lra = peak = None
    for line in err.splitlines():
        t = line.strip()
        if t.startswith("I:"):
            try:
                lufs = float(t.split()[1])
            except Exception:
                pass
        elif t.startswith("LRA:"):
            try:
                lra = float(t.split()[1])
            except Exception:
                pass
        elif t.startswith("Peak:"):
            try:
                peak = float(t.split()[1])
            except Exception:
                pass

    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", video_path, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        capture_output=True,
        timeout=60,
    ).stdout
    if not raw or len(raw) < 3200:
        return {
            "has_audio": False,
            "integrated_lufs": lufs,
            "lra": lra,
            "true_peak": peak,
            "low_mid_ratio_db": None,
            "bgm_level_db": None,
            "bgm_likely": False,
            "boom_present": False,
            "boom_narrowband_ratio": None,
        }

    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    n_fft, hop = 1024, 512
    spec_frames = [
        np.abs(fft.rfft(x[i : i + n_fft] * np.hanning(n_fft)))
        for i in range(0, max(0, len(x) - n_fft), hop)
    ]
    low_mid = None
    low_band_db = None
    if spec_frames:
        S = np.array(spec_frames)
        freqs = fft.rfftfreq(n_fft, 1.0 / 16000.0)
        # Parseval + 窗增益归一：把频带能量还原成 dBFS 电平。
        # 未归一化的 |X_k| 只是 FFT 幅值（随 FFT 长度 N 与窗函数缩放），既不是
        # dBFS，也无法与 constraints 的 -30dB 软放行阈值比较。
        #   单边谱 Σ|X_k|² = N·Σ|x_n·w_n|²/2，正弦 A 幅度时 Σ|x_n·w_n|² = (A²/2)·Σw²
        #   ⇒ RMS = sqrt(2·Σ|X_k|² / (N·Σw²))
        win = np.hanning(n_fft)
        win_energy = float((win ** 2).sum())

        def _band_dbfs(lo: float, hi: float) -> float:
            mask = (freqs >= lo) & (freqs < hi)
            if not mask.any():
                return -120.0
            band_energy = float((S[:, mask] ** 2).sum(axis=1).mean())
            amp_rms = math.sqrt(max(0.0, 2.0 * band_energy / (n_fft * win_energy)))
            return float(20.0 * math.log10(amp_rms + 1e-12))

        low_band_db = round(_band_dbfs(20.0, 200.0), 2)
        low_mid = round(low_band_db - _band_dbfs(200.0, 2000.0), 2)

    boom_ratio = None
    boom_present = False
    if len(x) > 12288:
        seg0 = x[: 2048 * 6]
        S0 = np.abs(fft.rfft(seg0 * np.hanning(len(seg0))))
        f0 = fft.rfftfreq(len(seg0), 1.0 / 16000.0)

        def _b_rms(lo: float, hi: float) -> float:
            mask = (f0 >= lo) & (f0 < hi)
            return float(np.sqrt((S0[mask] ** 2).mean()) + 1e-12)

        neigh = (_b_rms(20.0, 45.0) + _b_rms(90.0, 150.0)) / 2.0
        boom_ratio = round(_b_rms(45.0, 90.0) / max(neigh, 1e-12), 2)
        boom_present = bool(boom_ratio > 3.0)

    # V4.2：BGM 判定阈值与 R8 软放行口径统一（唯一事实源 = constraints.audio_style）。
    # 检出阈值（默认 -21.0 dB）严格低于软放行上限（默认 -18.0 dB），
    # 保证"检出但极轻"的区间真实存在，软放行可被命中。
    bgm_thresholds = resolve_bgm_detection_threshold(bgm_c)
    bgm_likely = is_bgm_detected(low_mid, bgm_c)
    return {
        "has_audio": True,
        "integrated_lufs": lufs,
        "lra": lra,
        "true_peak": peak,
        "low_mid_ratio_db": low_mid,
        "bgm_level_db": low_band_db,
        "bgm_likely": bgm_likely,
        "bgm_detect_low_mid_ratio_db": bgm_thresholds["detect_low_mid_ratio_db"],
        "bgm_subtle_low_mid_ratio_db": bgm_thresholds["subtle_low_mid_ratio_db"],
        "bgm_subtle_max_level_db": bgm_thresholds["subtle_max_level_db"],
        "boom_present": boom_present,
        "boom_narrowband_ratio": boom_ratio,
    }


def _run_asr_transcription(video_path: str, model_size: str = "small") -> List[Dict[str, Any]]:
    """调用本地 Faster-Whisper 转录竞品口播，并尽量转简体中文。"""
    from faster_whisper import WhisperModel

    try:
        from src.tools.normalize_zh_script import normalize_text
    except Exception:
        normalize_text = lambda s: s  # noqa: E731

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segs_iter, _ = model.transcribe(video_path, language="zh", vad_filter=True)
    results: List[Dict[str, Any]] = []
    for seg in segs_iter:
        raw_t = (seg.text or "").strip()
        if not raw_t:
            continue
        clean_t = normalize_text(raw_t)
        if isinstance(clean_t, tuple):
            clean_t = clean_t[0]
        results.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": str(clean_t).strip(),
            }
        )
    return results


def _analyze_image_features(image_path: str, ocr_engine: Any = None) -> Dict[str, Any]:
    """分析封面图/首帧的几何比例、亮度、清晰度、主色调、人脸构图与 OCR 文案布局。"""
    import cv2
    import numpy as np
    from src.core.path_resolver import cv2_imread

    img = cv2_imread(image_path)
    if img is None:
        return {"path": image_path, "valid": False}
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sharpness = round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 1)
    brightness = round(float(gray.mean()), 1)
    contrast = round(float(gray.std()), 1)
    saturation = round(float(hsv[:, :, 1].mean()) / 255.0, 3)

    b_m, g_m, r_m = float(img[:, :, 0].mean()), float(img[:, :, 1].mean()), float(img[:, :, 2].mean())
    warmth = "warm" if r_m > b_m + 12 else ("cool" if b_m > r_m + 12 else "neutral")

    # 轻量 OpenCV Haar 人脸检测（无需外部模型权重）
    faces_out: List[Dict[str, float]] = []
    try:
        cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        if os.path.isfile(cascade_path):
            clf = cv2.CascadeClassifier(cascade_path)
            faces = clf.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(max(24, w // 18), max(24, w // 18)))
            for (fx, fy, fw, fh) in faces:
                faces_out.append(
                    {
                        "x_ratio": round(fx / float(w), 3),
                        "y_ratio": round(fy / float(h), 3),
                        "w_ratio": round(fw / float(w), 3),
                        "h_ratio": round(fh / float(h), 3),
                        "area_ratio": round((fw * fh) / float(w * h), 4),
                    }
                )
    except Exception:
        pass

    ocr_boxes: List[Dict[str, Any]] = []
    ocr_texts: List[str] = []
    text_area = 0.0
    zones = {"top": 0, "mid": 0, "bottom": 0}
    if ocr_engine is not None:
        try:
            res, _ = ocr_engine(image_path)
            for item in res or []:
                if not item or len(item) < 3:
                    continue
                poly, txt, score = item[0], str(item[1] or "").strip(), float(item[2])
                if not txt or score < 0.45:
                    continue
                xs = [float(p[0]) for p in poly]
                ys = [float(p[1]) for p in poly]
                x1, x2 = int(min(xs)), int(max(xs))
                y1, y2 = int(min(ys)), int(max(ys))
                cy_ratio = ((y1 + y2) / 2.0) / float(h)
                zone = "top" if cy_ratio < 0.25 else ("bottom" if cy_ratio > 0.65 else "mid")
                zones[zone] += 1
                text_area += max(0, x2 - x1) * max(0, y2 - y1)
                ocr_texts.append(txt)
                ocr_boxes.append({"text": txt, "box": [x1, y1, x2, y2], "zone": zone, "score": round(score, 3)})
        except Exception:
            pass

    return {
        "path": os.path.abspath(image_path),
        "valid": True,
        "width": w,
        "height": h,
        "aspect_ratio_label": classify_aspect_ratio(w, h),
        "brightness_mean": brightness,
        "contrast_std": contrast,
        "saturation_mean": saturation,
        "sharpness": sharpness,
        "color_tone": warmth,
        "rgb_mean": [round(r_m, 1), round(g_m, 1), round(b_m, 1)],
        "face_count": len(faces_out),
        "faces": faces_out,
        "ocr_texts": ocr_texts,
        "ocr_boxes": ocr_boxes,
        "ocr_zones": zones,
        "text_area_ratio": round(text_area / max(float(w * h), 1.0), 4),
    }


def _extract_frame_at(video_path: str, sec: float, dest_path: str) -> bool:
    import cv2
    from src.core.path_resolver import cv2_imwrite

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return False
    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(sec)) * 1000.0)
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        return False
    return cv2_imwrite(dest_path, frame)


def _render_storyboard_sheet(shot_frames: List[Tuple[Dict[str, Any], str]], out_path: str) -> Optional[str]:
    """生成 4 列带标注的分镜联系表 storyboard.jpg，供多模态 Agent 视觉复核竞品镜头语言。"""
    if not shot_frames:
        return None
    from PIL import Image, ImageDraw, ImageFont

    def _font(sz: int):
        for fp in ("C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.isfile(fp):
                try:
                    return ImageFont.truetype(fp, size=sz)
                except Exception:
                    continue
        return ImageFont.load_default()

    cols = min(4, max(1, len(shot_frames)))
    rows = math.ceil(len(shot_frames) / float(cols))
    cw, ch = 270, 480
    hdr_h = 72
    pad = 12
    canvas = Image.new("RGB", (cols * (cw + pad) + pad, rows * (ch + hdr_h + pad) + pad), (20, 22, 26))
    draw = ImageDraw.Draw(canvas)
    f_title = _font(17)
    f_sub = _font(14)

    for idx, (shot, fp) in enumerate(shot_frames):
        r, c = divmod(idx, cols)
        x0 = pad + c * (cw + pad)
        y0 = pad + r * (ch + hdr_h + pad)
        try:
            with Image.open(fp) as im:
                im_rgb = im.convert("RGB")
                scale = max(cw / float(im_rgb.width), ch / float(im_rgb.height))
                nw, nh = max(cw, int(im_rgb.width * scale)), max(ch, int(im_rgb.height * scale))
                resized = im_rgb.resize((nw, nh), Image.Resampling.LANCZOS)
                cx = max(0, (nw - cw) // 2)
                cy = max(0, (nh - ch) // 2)
                crop = resized.crop((cx, cy, cx + cw, cy + ch))
                canvas.paste(crop, (x0, y0))
        except Exception:
            draw.rectangle([x0, y0, x0 + cw, y0 + ch], fill=(45, 45, 52))

        line1 = f"#{shot['shot_id']} {shot['start_sec']:.1f}-{shot['end_sec']:.1f}s ({shot['duration_sec']:.1f}s)"
        line2 = f"[{shot.get('narrative_role', 'PROOF')}] {shot['tier']} | {shot['transition_in']}"
        line3 = (shot.get("speech_text") or "")[:18]
        draw.rectangle([x0, y0 + ch, x0 + cw, y0 + ch + hdr_h], fill=(30, 33, 40))
        draw.text((x0 + 6, y0 + ch + 4), line1, fill=(255, 228, 148), font=f_title)
        draw.text((x0 + 6, y0 + ch + 26), line2, fill=(180, 220, 255), font=f_sub)
        if line3:
            draw.text((x0 + 6, y0 + ch + 46), line3, fill=(230, 230, 230), font=f_sub)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    canvas.save(out_path, quality=88)
    return os.path.abspath(out_path)


def _format_cover_panel_titles(lbl: str, info: Dict[str, Any]) -> Tuple[str, str]:
    """格式化封面对比图单栏双行标题，明确区分独立海报大字与底部烧录字幕。"""
    line1 = f"{lbl} | {info['width']}x{info['height']} ({info['aspect_ratio_label']})"
    if "poster_texts" in info:
        poster_n = len(info.get("poster_texts") or [])
        sub_n = len(info.get("subtitle_overlay_texts") or [])
        line2 = f"海报字={poster_n}行 / 字幕={sub_n}行"
    else:
        line2 = f"OCR={len(info.get('ocr_texts') or [])}行"
    return line1, line2


def _render_cover_comparison(cover_entries: List[Tuple[str, Dict[str, Any]]], out_path: str) -> Optional[str]:
    """将官方封面与首帧并排绘制并叠加 OCR 框，输出 cover_analysis.jpg。"""
    valid = [(lbl, info) for lbl, info in cover_entries if info and info.get("valid") and os.path.isfile(info["path"])]
    if not valid:
        return None
    from PIL import Image, ImageDraw, ImageFont

    def _font(sz: int):
        for fp in ("C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.isfile(fp):
                try:
                    return ImageFont.truetype(fp, size=sz)
                except Exception:
                    continue
        return ImageFont.load_default()

    target_h = 640
    panels = []
    for lbl, info in valid:
        with Image.open(info["path"]) as im:
            rgb = im.convert("RGB")
            scale = target_h / float(rgb.height)
            nw = max(240, int(round(rgb.width * scale)))
            resized = rgb.resize((nw, target_h), Image.Resampling.LANCZOS)
            draw = ImageDraw.Draw(resized)
            for ob in info.get("ocr_boxes") or []:
                bx = ob["box"]
                sbx = [int(bx[0] * scale), int(bx[1] * scale), int(bx[2] * scale), int(bx[3] * scale)]
                draw.rectangle(sbx, outline=(255, 210, 60), width=3)
            panels.append((lbl, info, resized))

    pad = 16
    hdr_h = 64
    total_w = sum(p[2].width for p in panels) + pad * (len(panels) + 1)
    canvas = Image.new("RGB", (total_w, target_h + hdr_h + pad), (18, 20, 24))
    draw = ImageDraw.Draw(canvas)
    font_main = _font(17)
    font_sub = _font(15)
    x = pad
    for lbl, info, im_p in panels:
        canvas.paste(im_p, (x, hdr_h))
        line1, line2 = _format_cover_panel_titles(lbl, info)
        draw.text((x, 10), line1, fill=(255, 232, 160), font=font_main)
        draw.text((x, 36), line2, fill=(180, 220, 255), font=font_sub)
        x += im_p.width + pad

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    canvas.save(out_path, quality=90)
    return os.path.abspath(out_path)


# ---------------------------------------------------------------- 主分析入口与报告/规则沉淀

def analyze_competitor_video(
    video_path: str,
    work_dir: str,
    *,
    official_cover_path: Optional[str] = None,
    source_metadata: Optional[Dict[str, Any]] = None,
    constraints_path: str = DEFAULT_CONSTRAINTS_PATH,
    profile_path: str = DEFAULT_PROFILE_PATH,
    skip_asr: bool = False,
    skip_ocr: bool = False,
    whisper_model: str = "small",
) -> Dict[str, Any]:
    """对单条竞品视频执行全维度拆解并产出 JSON、Markdown 报告与视觉审片拼图。"""
    if not os.path.isfile(video_path):
        raise FileNotFoundError(f"竞品视频文件不存在: {video_path}")
    os.makedirs(work_dir, exist_ok=True)
    frames_dir = os.path.join(work_dir, "frames")
    os.makedirs(frames_dir, exist_ok=True)

    with open(constraints_path, "r", encoding="utf-8") as f:
        constraints = yaml.safe_load(f) or {}
    role_keywords = None
    if os.path.isfile(profile_path):
        with open(profile_path, "r", encoding="utf-8") as f:
            prof = yaml.safe_load(f) or {}
            role_keywords = prof.get("narrative_role_keywords")

    # 1. 视频基础技术规格
    specs = _probe_video_specs(video_path)

    # 2. 双判据切点与镜头梯队拆解
    shot_data = _detect_shots_and_transitions(video_path)
    shots = shot_data["shots"]
    cut_times = shot_data["cut_times"]

    # 3. 音频风格与响度检测 (R8)
    aud_style = _probe_audio_style(video_path, constraints)

    # 4. 段间调色一致性 (R9)
    bounds = [(s["start_sec"], s["end_sec"]) for s in shots]
    color_stats = measure_color_stats(video_path, bounds, samples_per_clip=3)

    # 5. ASR 转录、节奏曲线 (R10)、句末对齐 (R1) 与叙事漏斗标注
    asr_segments: List[Dict[str, Any]] = []
    asr_error: Optional[str] = None
    if not skip_asr and aud_style.get("has_audio"):
        try:
            asr_segments = _run_asr_transcription(video_path, model_size=whisper_model)
        except Exception as e:
            asr_error = f"{type(e).__name__}: {e}"

    for s in shots:
        seg_texts = [
            seg["text"]
            for seg in asr_segments
            if float(seg["end"]) > s["start_sec"] + 0.15 and float(seg["start"]) < s["end_sec"] - 0.15
        ]
        joined_txt = " ".join(seg_texts).strip()
        s["speech_text"] = joined_txt
        s["narrative_role"] = tag_narrative_role(joined_txt, role_keywords=role_keywords)

    pacing = measure_pacing(cut_times, asr_segments, specs["duration_sec"], constraints=constraints)
    cut_align = compute_cut_sentence_alignment(cut_times, asr_segments)

    # 6. OCR 包装检测 + 分镜联系表抽帧 + 封面分析
    ocr_engine = None
    if not skip_ocr:
        try:
            from rapidocr_onnxruntime import RapidOCR

            ocr_engine = RapidOCR()
        except Exception:
            ocr_engine = None

    shot_frames: List[Tuple[Dict[str, Any], str]] = []
    top_hits = mid_hits = bottom_hits = 0
    sampled_ocr_samples: List[Dict[str, Any]] = []
    ocr_sample_step = max(1, len(shots) // 8) if shots else 1
    ocr_checked = 0

    for idx, s in enumerate(shots):
        fp = os.path.join(frames_dir, f"shot_{s['shot_id']:02d}_mid.jpg")
        if _extract_frame_at(video_path, s["mid_sec"], fp):
            shot_frames.append((s, fp))
            if ocr_engine is not None and (idx % ocr_sample_step == 0 or idx == 0):
                ocr_checked += 1
                f_info = _analyze_image_features(fp, ocr_engine=ocr_engine)
                z = f_info.get("ocr_zones") or {}
                if z.get("top", 0) > 0:
                    top_hits += 1
                if z.get("mid", 0) > 0:
                    mid_hits += 1
                if z.get("bottom", 0) > 0:
                    bottom_hits += 1
                sampled_ocr_samples.append(
                    {"shot_id": s["shot_id"], "time_sec": s["mid_sec"], "texts": f_info.get("ocr_texts") or [], "zones": z}
                )

    overlay_summary = {
        "frames_checked": ocr_checked,
        "top_banner_ratio": round(top_hits / max(ocr_checked, 1), 3),
        "mid_sticker_ratio": round(mid_hits / max(ocr_checked, 1), 3),
        "bottom_subtitle_ratio": round(bottom_hits / max(ocr_checked, 1), 3),
        "samples": sampled_ocr_samples,
    }
    packaging_mode = classify_packaging_mode(overlay_summary)

    # 封面特征分析（官方封面 + 0.2s 首帧，并区分独立海报大字与第 0 秒底部烧录字幕）
    first_frame_path = os.path.join(frames_dir, "frame_00_opening.jpg")
    _extract_frame_at(video_path, min(0.2, max(0.0, specs["duration_sec"] * 0.05)), first_frame_path)
    first_frame_info = split_cover_poster_vs_subtitle(
        _analyze_image_features(first_frame_path, ocr_engine=ocr_engine),
        overlay_summary,
        asr_segments,
    )
    official_cover_info = (
        split_cover_poster_vs_subtitle(
            _analyze_image_features(official_cover_path, ocr_engine=ocr_engine),
            overlay_summary,
            asr_segments,
        )
        if official_cover_path and os.path.isfile(official_cover_path)
        else None
    )

    storyboard_path = _render_storyboard_sheet(shot_frames, os.path.join(work_dir, "storyboard.jpg"))
    cover_comp_path = _render_cover_comparison(
        [("官方封面", official_cover_info), ("视频首帧", first_frame_info)],
        os.path.join(work_dir, "cover_analysis.jpg"),
    )

    # 7. 对标本仓库 R7~R10 风格基线
    speech_ratio = pacing.get("speech_ratio") if pacing else None
    r7_r10 = evaluate_style_plan(
        constraints,
        {
            "transition": {
                "cut_count": shot_data["summary"]["cut_count"],
                "dissolve_count": shot_data["summary"]["dissolve_count"],
                "audio_gap_count": 0,
            },
            "audio": {
                "integrated_lufs": aud_style.get("integrated_lufs"),
                "lra": aud_style.get("lra"),
                "true_peak": aud_style.get("true_peak"),
                "speech_ratio": speech_ratio,
                "boom_present": aud_style.get("boom_present"),
                "bgm_present": aud_style.get("bgm_likely"),
                "low_mid_ratio_db": aud_style.get("low_mid_ratio_db"),
                # V4.2：把实测低频段电平一并传入，R8 软放行才可能真实命中
                "bgm_level_db": aud_style.get("bgm_level_db"),
            },
            "color": color_stats,
            "pacing": pacing,
        },
    )

    funnel_sequence = [s["narrative_role"] for s in shots]
    report: Dict[str, Any] = {
        "schema_version": "1.0",
        "analyzed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "video_path": os.path.abspath(video_path),
        "source_metadata": source_metadata or {},
        "video_specs": specs,
        "style_profile": {
            "packaging_mode": packaging_mode,
            "overlay_summary": overlay_summary,
            "color_consistency_cv": color_stats.get("cv") or {},
            "dominant_tone": (official_cover_info or first_frame_info or {}).get("color_tone", "neutral"),
        },
        "audio_style": aud_style,
        "editing_rhythm": {
            **shot_data["summary"],
            "pacing_curve": pacing,
        },
        "slicing_analysis": {
            "cuts": shot_data["cuts"],
            "shots": shots,
            "funnel_sequence": funnel_sequence,
            "cut_sentence_alignment": cut_align,
            "asr_segment_count": len(asr_segments),
            "asr_segments": asr_segments,
            "asr_error": asr_error,
        },
        "cover_features": {
            "official_cover": official_cover_info,
            "first_frame": first_frame_info,
        },
        "repo_benchmark_r7_r10": r7_r10,
        "visual_artifacts": {
            "storyboard": storyboard_path,
            "cover_analysis": cover_comp_path,
        },
    }

    strengths, recs = synthesize_reusable_insights(report)
    report["reusable_strengths"] = strengths
    report["workflow_recommendations"] = recs

    # 落盘 JSON 与 Markdown 拆解报告
    json_path = os.path.join(work_dir, "competitor_report.json")
    md_path = os.path.join(work_dir, "competitor_report.md")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(render_competitor_markdown(report))

    report["report_json_path"] = os.path.abspath(json_path)
    report["report_md_path"] = os.path.abspath(md_path)
    return report


def render_competitor_markdown(report: Dict[str, Any]) -> str:
    """生成结构化中文竞品拆解 Markdown（参考 VIDEO.md / dy-note 风格）。"""
    meta = report.get("source_metadata") or {}
    specs = report.get("video_specs") or {}
    style = report.get("style_profile") or {}
    audio = report.get("audio_style") or {}
    rhythm = report.get("editing_rhythm") or {}
    slicing = report.get("slicing_analysis") or {}
    cover_feats = report.get("cover_features") or {}
    bench = report.get("repo_benchmark_r7_r10") or {}

    author_name = (meta.get("author") or {}).get("nickname") or "未知作者"
    desc = meta.get("desc") or os.path.basename(report.get("video_path", ""))
    stats = meta.get("statistics") or {}

    lines = [
        f"# 竞品视频拆解报告：{author_name}",
        "",
        f"> **作品 ID**：`{meta.get('aweme_id', 'local')}` ｜ **分析时间**：{report.get('analyzed_at', '')}",
        f"> **标题文案**：{desc}",
    ]
    if meta.get("share_url"):
        lines.append(f"> **原始链接**：{meta['share_url']}")
    if stats:
        lines.append(
            f"> **公开互动**：赞 {stats.get('digg_count', 0)} ｜ 评论 {stats.get('comment_count', 0)} "
            f"｜ 收藏 {stats.get('collect_count', 0)} ｜ 转发 {stats.get('share_count', 0)} "
            f"（藏赞比 {stats.get('collect_to_digg_ratio', 0):.2f}）"
        )

    lines += [
        "",
        "## 一、视频风格与基础规格",
        "",
        "| 维度 | 实测值 |",
        "| :--- | :--- |",
        f"| 分辨率 / 比例 | `{specs.get('width')}×{specs.get('height')}` ({specs.get('aspect_ratio')}) |",
        f"| 时长 / 帧率 / 码率 | `{specs.get('duration_sec')}s` / `{specs.get('fps')} fps` / `{specs.get('bitrate_kbps')} kbps` |",
        f"| 画面包装形态 | `{style.get('packaging_mode')}`（顶栏命中 {style.get('overlay_summary', {}).get('top_banner_ratio', 0):.0%} / 贴纸 {style.get('overlay_summary', {}).get('mid_sticker_ratio', 0):.0%} / 字幕 {style.get('overlay_summary', {}).get('bottom_subtitle_ratio', 0):.0%}） |",
        f"| 音频质感 | 响度 `{audio.get('integrated_lufs')} LUFS` / LRA `{audio.get('lra')}` / 低中频比 `{audio.get('low_mid_ratio_db')} dB` / BGM=`{audio.get('bgm_likely')}` / Boom=`{audio.get('boom_present')}` |",
        f"| 调色主调 / 段间 CV | `{style.get('dominant_tone')}` / "
        + (", ".join(f"{k}={v:.1f}%" for k, v in (style.get("color_consistency_cv") or {}).items()) or "单镜/无数据")
        + " |",
        "",
        "## 二、剪辑节奏与切片处理",
        "",
        f"- **镜头总数 / 切点数**：`{rhythm.get('shot_count')}` 镜 / `{rhythm.get('cut_count')}` 切点（硬切 `{rhythm.get('hard_cut_count')}`，叠化 `{rhythm.get('dissolve_count')}`，硬切占比 `{rhythm.get('hard_cut_ratio', 0):.0%}`）",
        f"- **单镜时长分布**：均值 `{rhythm.get('avg_shot_sec')}s` ｜ 中位 `{rhythm.get('median_shot_sec')}s` ｜ 最短 `{rhythm.get('min_shot_sec')}s` ｜ 最长 `{rhythm.get('max_shot_sec')}s` ｜ 标准差 σ=`{rhythm.get('duration_sigma')}s` ｜ 极差比 `{rhythm.get('duration_ratio')}`",
        f"- **开场切点密度**：前 3 秒 `{rhythm.get('hook_cuts_0_3s')}` 切 ｜ 前 10 秒 `{rhythm.get('hook_cuts_0_10s')}` 切",
        f"- **三级时长梯队**：快切(<3s) `{rhythm.get('punch_clips_count')}` 段 ｜ 标准(3~8s) `{rhythm.get('standard_clips_count')}` 段 ｜ 深讲(>8s) `{rhythm.get('deep_proof_clips_count')}` 段",
    ]

    pac = rhythm.get("pacing_curve") or {}
    if pac and pac.get("speech_ratio") is not None:
        sr_val = float(pac.get("speech_ratio") or 0.0)
        cpm_val = float(pac.get("speech_rate_cpm") or 0.0)
        slen_val = float(pac.get("sentence_len_median") or 0.0)
        tight_val = float(pac.get("tightening_ratio") or 1.0)
        lines.append(
            f"- **语音节奏曲线**：语音占比 `{sr_val:.0%}` ｜ 语速 `{cpm_val:.0f} 字/分` "
            f"｜ 句长中位 `{slen_val:.2f}s`（收紧比 `{tight_val:.2f}`）"
        )
    align = slicing.get("cut_sentence_alignment") or {}
    if align.get("cut_count"):
        lines.append(
            f"- **切点-句末咬合 (R1)**：句末对齐 `{align.get('aligned_count')}/{align.get('cut_count')}` "
            f"（中位偏移 `{align.get('median_offset_sec')}s`），句内 L-Cut `{align.get('l_cut_count')}` 处（`{align.get('l_cut_ratio', 0):.0%}`）"
        )

    lines += [
        "",
        "### 分镜时空切片表",
        "",
        "| 镜号 | 时间区间 | 时长 | 梯队 | 转场 | 漏斗角色 | 口播台词摘要 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for s in slicing.get("shots") or []:
        txt = (s.get("speech_text") or "（纯画面/音乐）").replace("|", "｜")
        lines.append(
            f"| #{s['shot_id']} | `{s['start_sec']:.2f}s–{s['end_sec']:.2f}s` | {s['duration_sec']:.2f}s "
            f"| {s['tier']} | {s['transition_in']} | `{s.get('narrative_role', 'PROOF')}` | {txt[:48]} |"
        )

    lines += ["", "## 三、封面特征分析", ""]
    for lbl, key in (("官方发布封面", "official_cover"), ("视频首帧", "first_frame")):
        ci = cover_feats.get(key)
        if not ci or not ci.get("valid"):
            continue
        if "poster_texts" in ci:
            poster_str = " / ".join(ci.get("poster_texts") or []) or "无独立海报大字"
            sub_list = ci.get("subtitle_overlay_texts") or []
            sub_str = f" ｜ 底部烧录字幕：`{' / '.join(sub_list)}`" if sub_list else ""
            area_ratio = float(ci.get("poster_text_area_ratio") or 0.0)
            lines.append(
                f"- **{lbl}**：`{ci['width']}×{ci['height']}` ({ci['aspect_ratio_label']}) ｜ "
                f"清晰度 `{ci['sharpness']}` ｜ 亮度 `{ci['brightness_mean']}` ｜ 色调 `{ci['color_tone']}` ｜ "
                f"人脸数 `{ci['face_count']}` ｜ 海报文案占比 `{area_ratio:.1%}` ｜ 海报文案：`{poster_str}`{sub_str}"
            )
        else:
            ocr_str = " / ".join(ci.get("ocr_texts") or []) or "无烧录文案"
            lines.append(
                f"- **{lbl}**：`{ci['width']}×{ci['height']}` ({ci['aspect_ratio_label']}) ｜ "
                f"清晰度 `{ci['sharpness']}` ｜ 亮度 `{ci['brightness_mean']}` ｜ 色调 `{ci['color_tone']}` ｜ "
                f"人脸数 `{ci['face_count']}` ｜ 封面文字占比 `{ci['text_area_ratio']:.1%}` ｜ OCR 文案：`{ocr_str}`"
            )

    lines += ["", "## 四、对标当前工作流（R7~R10 基线体检）", ""]
    for chk in bench.get("checks") or []:
        flag = "PASS" if chk.get("passed") else "DIFF"
        lines.append(f"- `[{flag}]` **{chk.get('id')}**：{chk.get('detail')}")

    lines += ["", "## 五、可复用优点与工作流沉淀建议", ""]
    for item in report.get("reusable_strengths") or []:
        lines.append(f"- **可复用优点**：{item}")
    for rec in report.get("workflow_recommendations") or []:
        lines.append(f"- **沉淀建议 [{rec.get('area')}]**：{rec.get('rule')}（落点：`{rec.get('target_module')}`）")

    vis = report.get("visual_artifacts") or {}
    if vis.get("storyboard") or vis.get("cover_analysis"):
        lines += [
            "",
            "## 六、多模态审片视觉产物",
            f"- 分镜联系表：`{vis.get('storyboard')}`",
            f"- 封面对比图：`{vis.get('cover_analysis')}`",
        ]
    return "\n".join(lines) + "\n"


def persist_playbook_entry(
    report: Dict[str, Any],
    playbook_path: str = DEFAULT_PLAYBOOK_PATH,
    *,
    extra_notes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """将单条竞品拆解结论增量沉淀到 `contracts/competitor_playbooks.yaml`（按 aweme_id 去重更新）。"""
    data: Dict[str, Any] = {}
    if os.path.isfile(playbook_path):
        with open(playbook_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    data.setdefault("schema_version", "1.0")
    data["updated"] = time.strftime("%Y-%m-%d")
    studies: List[Dict[str, Any]] = list(data.get("studied_videos") or [])

    meta = report.get("source_metadata") or {}
    specs = report.get("video_specs") or {}
    rhythm = report.get("editing_rhythm") or {}
    style = report.get("style_profile") or {}
    aud_info = report.get("audio_style") or {}
    cover_feats = report.get("cover_features") or {}
    cov_primary = cover_feats.get("official_cover") or cover_feats.get("first_frame") or {}

    cov_poster_lines = (
        cov_primary.get("poster_texts")
        if "poster_texts" in cov_primary
        else (cov_primary.get("ocr_texts") or [])
    )
    cov_poster_ratio = (
        cov_primary.get("poster_text_area_ratio")
        if "poster_text_area_ratio" in cov_primary
        else cov_primary.get("text_area_ratio")
    )

    study_id = str(meta.get("aweme_id") or os.path.splitext(os.path.basename(report.get("video_path", "sample")))[0])
    entry = {
        "id": study_id,
        "author": (meta.get("author") or {}).get("nickname") or "",
        "title": (meta.get("desc") or "")[:120],
        "share_url": meta.get("share_url") or "",
        "analyzed_at": report.get("analyzed_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "metrics": {
            "duration_sec": specs.get("duration_sec"),
            "resolution": f"{specs.get('width')}x{specs.get('height')}",
            "shot_count": rhythm.get("shot_count"),
            "cut_count": rhythm.get("cut_count"),
            "hard_cut_ratio": rhythm.get("hard_cut_ratio"),
            "avg_shot_sec": rhythm.get("avg_shot_sec"),
            "hook_cuts_0_3s": rhythm.get("hook_cuts_0_3s"),
            "hook_cuts_0_10s": rhythm.get("hook_cuts_0_10s"),
            "duration_sigma": rhythm.get("duration_sigma"),
            "packaging_mode": style.get("packaging_mode"),
            "bgm_likely": aud_info.get("bgm_likely"),
            "boom_present": aud_info.get("boom_present"),
            "integrated_lufs": aud_info.get("integrated_lufs"),
            "cover_aspect": cov_primary.get("aspect_ratio_label"),
            "cover_text_lines": len(cov_poster_lines or []),
            "cover_text_area_ratio": cov_poster_ratio,
        },
        "reusable_strengths": list(report.get("reusable_strengths") or []),
        "workflow_recommendations": list(report.get("workflow_recommendations") or []),
    }
    if extra_notes:
        entry["visual_review_notes"] = list(extra_notes)

    replaced = False
    for i, existing in enumerate(studies):
        if str(existing.get("id")) == study_id:
            # 保留既有的人工/多模态视觉复核笔记，避免重跑脚本误覆盖
            if not extra_notes and existing.get("visual_review_notes"):
                entry["visual_review_notes"] = list(existing["visual_review_notes"])
            studies[i] = entry
            replaced = True
            break
    if not replaced:
        studies.append(entry)
    data["studied_videos"] = studies

    # 聚合可执行的全局导演提示规则（去重保留 + 合规红线过滤，严禁价格/极限词写入）
    guidelines: List[str] = list(data.get("active_director_guidelines") or [])
    for rec in entry["workflow_recommendations"]:
        rule_txt = str(rec.get("rule") or "").strip()
        if rule_txt and is_safe_guideline_text(rule_txt) and rule_txt not in guidelines:
            guidelines.append(rule_txt)
    data["active_director_guidelines"] = guidelines[:12]

    os.makedirs(os.path.dirname(os.path.abspath(playbook_path)), exist_ok=True)
    with open(playbook_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, width=120)
    return data
