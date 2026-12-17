#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V4.5 封面 VI A+B 赛马、Hook/CTA/ASR 修复与 0-10s 开场门禁离线单测。"""

import json
import os
import sys
import yaml
import pytest
from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.graphics.cover_renderer import (
    MixCityCoverRenderer,
    derive_cover_vi_copy,
    resolve_cover_style_ab,
)
from src.qc.qc_auditor import QcAuditor, inspect_cover_white_borders
from src.tools.build_plan import (
    _derive_cta_text,
    _derive_hook_text,
    enforce_opening_pacing_cuts,
)
from src.tools.render_cover_tool import render_cover_with_meta


def _make_sample_portrait(path: str) -> str:
    im = Image.new("RGB", (1080, 1440), (118, 102, 90))
    d = ImageDraw.Draw(im)
    for y in range(0, 1440, 24):
        shade = 95 + (y * 60) // 1440
        d.rectangle([0, y, 1080, y + 24], fill=(shade + 12, shade, shade - 10))
    d.ellipse([390, 220, 690, 520], fill=(210, 175, 150))
    d.rounded_rectangle([280, 500, 800, 1280], radius=60, fill=(45, 52, 68))
    im.save(path, "JPEG", quality=92)
    return path


def test_cover_vi_editorial_sash_plan_a_renders_and_passes_qc(tmp_path):
    bg = _make_sample_portrait(str(tmp_path / "bg.jpg"))
    out = str(tmp_path / "cover_a.jpg")
    meta_out = str(tmp_path / "cover_a_meta.json")
    renderer = MixCityCoverRenderer()
    path, meta = renderer.render_cover_with_meta(
        bg,
        brand_info={"title_en": "", "subtitle_cn": ""},
        product_info={
            "name": "CONCISETXM【唐小木】招财鹅 95鹅绒服 充绒120g 126g 132g YR26331",
            "title_line1": "招财鹅95鹅绒服",
            "title_line2": "充绒120g 126g 132g",
        },
        output_path=out,
        meta_output_path=meta_out,
        cover_style="editorial_sash",
    )
    assert os.path.isfile(path)
    assert Image.open(path).size == (1080, 1440)
    assert meta["cover_style"] == "editorial_sash"
    assert meta["safe_zone"]["play_count_bottom_left_clear"] is True
    assert meta["safe_zone"]["bottom_margin_px"] >= 180
    assert "120g" not in meta["elements"]["product_name"]["line1"]

    wb = inspect_cover_white_borders(path, meta)
    assert wb["passed"] is True, wb["violations"]

    qc = QcAuditor()
    qc.audit_cover(path, meta_out)
    qc._audit_cover_geometry(meta_out)
    qc._audit_cover_hue(path, meta_out, qc.constraints.get("text", {}))
    failed = [c for c in qc.report["checks"] if c["status"] == "FAIL"]
    assert not failed, failed


def test_cover_vi_clean_frame_card_plan_b_renders_and_passes_qc(tmp_path):
    bg = _make_sample_portrait(str(tmp_path / "bg.jpg"))
    out = str(tmp_path / "cover_b.jpg")
    meta_out = str(tmp_path / "cover_b_meta.json")
    renderer = MixCityCoverRenderer()
    path, meta = renderer.render_cover_with_meta(
        bg,
        brand_info={"title_en": "", "subtitle_cn": ""},
        product_info={
            "name": "冬季长款厚底雪地靴外增高4.5cm B0807",
            "lookbook_no": "NO.016",
        },
        output_path=out,
        meta_output_path=meta_out,
        cover_style="clean_frame_card",
    )
    assert os.path.isfile(path)
    assert Image.open(path).size == (1080, 1440)
    assert meta["cover_style"] == "clean_frame_card"
    assert meta["split_y"] == 1090
    assert meta["safe_zone"]["play_count_bottom_left_clear"] is True
    assert meta["elements"]["product_name"]["line1"] == "增高4.5cm显腿直"

    wb = inspect_cover_white_borders(path, meta)
    assert wb["passed"] is True, wb["violations"]
    assert wb["edge"]["edge_height_px"] == 1090

    qc = QcAuditor()
    qc.audit_cover(path, meta_out)
    qc._audit_cover_geometry(meta_out)
    qc._audit_cover_hue(path, meta_out, qc.constraints.get("text", {}))
    failed = [c for c in qc.report["checks"] if c["status"] == "FAIL"]
    assert not failed, failed


def test_ab_race_alternates_plan_a_and_plan_b_deterministically():
    s0, exp0 = resolve_cover_style_ab("ab_race", date_str="2026-12-18", slot_index=0)
    s1, exp1 = resolve_cover_style_ab("ab_race", date_str="2026-12-18", slot_index=1)
    assert exp0 == "ab_race" and exp1 == "ab_race"
    assert {s0, s1} == {"editorial_sash", "clean_frame_card"}

    d1, _ = resolve_cover_style_ab("ab_race", date_str="2026-12-18", slot_index=0)
    d2, _ = resolve_cover_style_ab("ab_race", date_str="2026-12-19", slot_index=0)
    assert {d1, d2} == {"editorial_sash", "clean_frame_card"}

    fixed, exp_f = resolve_cover_style_ab("editorial_sash", date_str="2026-12-18", slot_index=0)
    assert fixed == "editorial_sash" and exp_f is None


def test_render_cover_tool_respects_options_cover_style_and_ab_race(tmp_path):
    """Issue #34 Item 4：options.cover_style 与顶层 cover_style 均生效。"""
    bg = _make_sample_portrait(str(tmp_path / "bg.jpg"))
    out1 = str(tmp_path / "opt_clean.jpg")
    _, meta1 = render_cover_with_meta(
        bg,
        spec_data={
            "project_id": "W26710",
            "options": {"cover_style": "clean_natural"},
            "product": {"title_line1": "舒芙蕾立领外套"},
        },
        output_path=out1,
    )
    assert meta1["cover_style"] == "clean_natural"

    out2 = str(tmp_path / "opt_ab.jpg")
    _, meta2 = render_cover_with_meta(
        bg,
        spec_data={
            "project_id": "YR26331",
            "options": {
                "cover_style": "ab_race",
                "publish_date": "2026-12-18",
                "slot_index": 1,
            },
            "product": {"name": "招财鹅 95鹅绒服 YR26331"},
        },
        output_path=out2,
    )
    assert meta2["cover_style"] in ("editorial_sash", "clean_frame_card")
    assert meta2["ab_experiment"] == "ab_race"


def test_derive_hook_and_cta_eliminate_garbled_truncation():
    """彻底消除 `看120g12` / `看版羽绒服` / `招财鹅95鹅绒服充绒` 残词截断。"""
    spec_yr26331 = {
        "product": {
            "name": "招财鹅 95鹅绒服 充绒120g 126g 132g YR26331",
            "title_line1": "招财鹅95鹅绒服充绒",
            "title_line2": "120g 126g 132g",
        }
    }
    hook1 = _derive_hook_text(spec_yr26331)
    cta1 = _derive_cta_text(spec_yr26331)
    assert "120g" not in hook1 and not hook1.endswith("充绒") and len(hook1) <= 16
    assert "120g" not in cta1 and cta1.endswith("鹅绒服") and len(cta1) <= 14

    spec_yr26199 = {
        "product": {
            "name": "轻薄款黑天鹅升级版 羽绒服",
            "title_line1": "轻薄款黑天鹅升级",
            "title_line2": "版羽绒服",
        }
    }
    cta2 = _derive_cta_text(spec_yr26199)
    assert "看版羽绒服" not in cta2
    assert cta2.endswith("羽绒服") and len(cta2) <= 14

    spec_b0807 = {
        "product": {
            "name": "冬季长款厚底雪地靴",
            "title_line1": "冬季长款雪地靴",
            "title_line2": "加绒加厚保暖",
        }
    }
    cta3 = _derive_cta_text(spec_b0807)
    assert cta3.endswith("雪地靴") and len(cta3) <= 14


def test_enforce_opening_pacing_cuts_breaks_12s_static_opener():
    """开场首镜 12.2s 零切点会被强制切分为首镜 <=4.5s 且 0-10s >=2 切。"""
    clips = [
        {"id": "c01", "st": 100.0, "end": 112.2, "dur": 12.2, "zoom": 1.0, "category": "hook", "text": "长镜"},
        {"id": "c02", "st": 120.0, "end": 135.0, "dur": 15.0, "zoom": 1.0, "category": "fit", "text": "中段"},
        {"id": "c03", "st": 140.0, "end": 155.0, "dur": 15.0, "zoom": 1.0, "category": "styling", "text": "尾段"},
    ]
    constraints = {
        "slicing_rules": {
            "pacing_curve": {
                "opening_max_first_shot_sec": 4.5,
                "opening_min_cuts_0_10s": 2,
            }
        }
    }
    fixed, notes = enforce_opening_pacing_cuts(clips, constraints)
    assert notes
    assert fixed[0]["dur"] <= 4.5
    acc = 0.0
    cuts_10s = 0
    for c in fixed[:-1]:
        acc += c["dur"]
        if acc <= 10.0:
            cuts_10s += 1
    assert cuts_10s >= 2
    assert round(sum(c["dur"] for c in fixed), 2) == pytest.approx(42.2, abs=0.05)


def test_asr_typo_rules_contains_v45_winter_fashion_typos():
    path = os.path.join(ROOT, "contracts", "asr_typo_rules.yaml")
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    typos = data.get("high_confidence_typos") or {}
    for tok in ("显赎", "毛礼", "俄容", "很难造", "此心扭扣", "不记腰带", "高戈子", "外挣高", "简灵", "蒸毛蒸皮", "随便宜"):
        assert tok in typos, f"缺少 V4.5 冬季高频错词: {tok}"


def test_derive_cover_vi_copy_strips_sku_and_picks_formula():
    c = derive_cover_vi_copy({"name": "CONCISETXM【唐小木】黑天鹅升级版羽绒服 YR26199"})
    assert c["formula"] == "contrast_wear"
    assert "YR26199" not in c["title"] and "YR26199" not in c["subtitle"]
    assert c["highlight"] in c["title"]
