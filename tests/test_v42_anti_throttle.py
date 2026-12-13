# -*- coding: utf-8 -*-
"""V4.2 解除抖音机审压流外科止血补丁 —— 单元测试。

覆盖：
  1. fade_effect.fade_in_sec 归零 + 装配器 fade 注入逻辑（fade_in <= 0 不注入 fade=t=in）
  2. 响度目标不再硬编码 -14：audio.loudness_lufs / audio_style.target_lufs 统一 -10.5，
     且渲染链与 QC 均从 constraints 读取
  3. dedup_profile 轻去重滤镜链：默认开启、可一键关闭、确定性种子、微缩放裁切回 1080x1920
  4. 封面 A/B：cover_style=clean_natural 输出 1080x1440 纯净自然帧，默认 gold_template 不变

运行：pytest tests/test_v42_anti_throttle.py -q
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile

import numpy as np
import pytest
import yaml
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

CONSTRAINTS_PATH = os.path.join(ROOT, "contracts", "constraints.yaml")


def _cons() -> dict:
    with open(CONSTRAINTS_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ---------------------------------------------------------------- 1. 首帧不黑屏

def test_fade_in_zero_keeps_fade_out():
    """contracts: 片头淡入归零，片尾淡出保留 0.3。"""
    c = _cons()
    fade = c["fade_effect"]
    assert float(fade["fade_in_sec"]) == 0.0, "V4.2 片头淡入必须为 0（消灭第 0 帧黑屏）"
    assert float(fade["fade_out_sec"]) == 0.3, "片尾淡出必须保留 0.3"
    assert fade["enabled"] is True


def test_assembler_skips_fade_in_filter_when_zero():
    """装配器：fade_in <= 0 时不注入 fade=t=in 滤镜，只保留片尾淡出。"""
    src = open(os.path.join(ROOT, "src", "core", "video_assembler.py"),
               encoding="utf-8").read()
    assert "fade_c.get(\"fade_in_sec\"" in src, "装配器应读取 fade_effect.fade_in_sec"
    # 注入逻辑必须由 `if fade_in > 0:` 守卫，而不是无条件 append
    assert re.search(r"if fade_in > 0:\s*\n\s*fades\.append\(f?\"fade=t=in", src), \
        "fade_in 必须被 >0 守卫，否则 0 值仍会注入黑屏淡入"
    assert "if fade_out > 0:" in src, "fade_out 仍需独立守卫"
    # 直接跑一遍注入逻辑，确认 0 值不产生 fade=t=in
    fade_in = float(_cons()["fade_effect"]["fade_in_sec"] or 0.0)
    fade_out = float(_cons()["fade_effect"]["fade_out_sec"] or 0.0)
    fades = []
    if fade_in > 0:
        fades.append(f"fade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        fades.append("fade=t=out")
    assert not any("t=in" in f for f in fades), f"不应出现淡入滤镜: {fades}"
    assert any("t=out" in f for f in fades), f"应保留淡出滤镜: {fades}"


# ---------------------------------------------------------------- 2. 响度统一 -10.5

def test_loudness_targets_unified_10_5():
    """两处响度目标口径一致，避免 qc 与 cut_style 互相打架。"""
    c = _cons()
    assert float(c["audio"]["loudness_lufs"]) == -10.5
    assert float(c["slicing_rules"]["audio_style"]["target_lufs"]) == -10.5
    assert float(c["audio"]["true_peak_max_dbtp"]) == -0.5
    assert c["slicing_rules"]["audio_style"]["allow_subtle_bgm"] is True


def test_assembler_reads_loudness_from_constraints():
    """渲染链不得硬编码 -14；_measure_loudness 与主链都读 audio 段。"""
    src = open(os.path.join(ROOT, "src", "core", "video_assembler.py"),
               encoding="utf-8").read()
    assert "I=-14" not in src, "装配器仍存在 -14 硬编码"
    assert "-14.0 - float(measured" not in src, "增益计算仍硬编码 -14.0"
    assert 'audio_c.get("loudness_lufs", -10.5)' in src
    assert 'audio_c.get("true_peak_max_dbtp", -0.5)' in src


def test_qc_auditor_reads_loudness_from_constraints():
    src = open(os.path.join(ROOT, "src", "qc", "qc_auditor.py"), encoding="utf-8").read()
    assert 'audio_c.get("loudness_lufs", -10.5)' in src, \
        "QC 响度目标缺省应同步为 -10.5"


# ---------------------------------------------------------------- 3. 轻去重滤镜链

def test_dedup_profile_defaults_enabled():
    c = _cons()
    d = c["dedup_profile"]
    assert d["enabled"] is True, "轻去重默认开启"
    assert d["strip_metadata"] is True
    assert list(d["micro_zoom_range"]) == [1.03, 1.05]
    assert d["eq_perturb"] is True


def test_resolve_dedup_profile_and_filter():
    from src.core.video_assembler import (
        build_dedup_filter, pick_micro_zoom, resolve_dedup_profile)

    prof = resolve_dedup_profile(_cons())
    assert prof["enabled"] and prof["strip_metadata"] and prof["eq_perturb"]
    assert prof["micro_zoom_min"] == 1.03 and prof["micro_zoom_max"] == 1.05

    z = pick_micro_zoom(prof, seed="clipA|12.34")
    assert 1.03 <= z <= 1.05, f"微缩放倍率越界: {z}"
    assert z == pick_micro_zoom(prof, seed="clipA|12.34"), "同种子必须确定性一致"
    assert z != pick_micro_zoom(prof, seed="clipB|99.99"), "不同输入应产生不同微扰"

    vf = build_dedup_filter(prof, seed="clipA|12.34")
    assert f"scale=trunc(iw*{z}/2)*2" in vf, f"应注入微缩放: {vf}"
    assert "crop=1080:1920" in vf, f"必须居中裁切回精确 1080x1920: {vf}"
    assert "eq=brightness=0.01:contrast=1.02:saturation=1.03" in vf, \
        f"应注入极轻 eq 微扰: {vf}"


def test_dedup_can_be_disabled():
    from src.core.video_assembler import resolve_dedup_profile
    c = _cons()
    c["dedup_profile"]["enabled"] = False
    assert resolve_dedup_profile(c)["enabled"] is False


def test_assembler_emits_map_metadata_and_dedup_stage():
    src = open(os.path.join(ROOT, "src", "core", "video_assembler.py"),
               encoding="utf-8").read()
    assert '"-map_metadata", "-1"' in src, "输出必须带 -map_metadata -1 擦除容器指纹"
    assert 'fc.append(f"[{cur_v}]{dedup_filter}[vdedup]")' in src, \
        "最终输出前应插入轻去重滤镜链"


# ---------------------------------------------------------------- 4. 封面 A/B

def _noise_frame(path: str, size=(1920, 1080)) -> None:
    rng = np.random.default_rng(2026)
    arr = rng.integers(70, 210, size=(size[0], size[1], 3), dtype=np.uint8)
    Image.fromarray(arr).save(path)


def test_cover_clean_natural_style_outputs_3x4():
    from src.graphics.cover_renderer import MixCityCoverRenderer

    with tempfile.TemporaryDirectory() as tmp:
        bg = os.path.join(tmp, "bg.jpg")
        _noise_frame(bg)
        out = os.path.join(tmp, "cover_clean.jpg")
        meta_path = os.path.join(tmp, "cover_clean_meta.json")
        r = MixCityCoverRenderer()
        _, meta = r.render_cover_with_meta(
            base_frame_path=bg,
            brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
            product_info={"title_line1": "半高领针织打底衫秋冬内搭上衣",
                          "title_line2": "", "item_images": []},
            output_path=out,
            meta_output_path=meta_path,
            cover_style="clean_natural",
        )
        with Image.open(out) as im:
            assert im.size == (1080, 1440), "自然帧封面必须 3:4 1080x1440"
        assert meta["cover_style"] == "clean_natural"
        assert meta["elements"]["brand_en"]["plain"] is True, "自然帧不叠品牌大字"
        prod = meta["elements"]["product_name"]
        assert prod.get("minimal") is True
        assert len(prod["line1"]) <= 6, f"极简标题不得超过 6 字: {prod['line1']}"
        assert prod["bottom_y"] <= 1440 - 80, "标题不得压到底部留白安全区"
        assert "sticker_1" not in meta["elements"], "自然帧默认不贴商品图"

        # QC 几何 + 视觉健康在自然帧模式下仍应通过；金色色相应按 A/B 预期 SKIP
        from src.qc.qc_auditor import QcAuditor
        auditor = QcAuditor()
        auditor._audit_cover_visual_health(out, auditor.constraints.get("cover", {}))
        auditor._audit_cover_geometry(meta_path)
        assert auditor.report["all_passed"], auditor.report["checks"]
        auditor._audit_cover_hue(out, meta_path, auditor.constraints.get("text", {}))
        hue = [c for c in auditor.report["checks"]
               if c["name"] == "封面商品名金色色相"]
        assert hue and hue[0]["status"] == "SKIP", \
            f"clean_natural 的金色色相应记 SKIP 而非 FAIL: {hue}"


def test_cover_clean_natural_zero_text_mode():
    from src.graphics.cover_renderer import MixCityCoverRenderer

    with tempfile.TemporaryDirectory() as tmp:
        bg = os.path.join(tmp, "bg.jpg")
        _noise_frame(bg)
        out = os.path.join(tmp, "cover_clean0.jpg")
        meta_path = os.path.join(tmp, "cover_clean0_meta.json")
        cons = _cons()
        cons["cover"]["clean_natural"]["max_title_chars"] = 0
        r = MixCityCoverRenderer(cons)
        _, meta = r.render_cover_with_meta(
            base_frame_path=bg,
            brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
            product_info={"title_line1": "半高领针织打底衫", "item_images": []},
            output_path=out,
            meta_output_path=meta_path,
            cover_style="clean_natural",
        )
        prod = meta["elements"]["product_name"]
        assert prod.get("no_text") is True and prod["line1"] == ""
        with open(meta_path, "r", encoding="utf-8") as f:
            assert json.load(f)["cover_style"] == "clean_natural"


def test_cover_default_gold_template_unchanged():
    """默认路径（gold_template）行为不变：仍叠品牌字与金色商品名。"""
    from src.graphics.cover_renderer import MixCityCoverRenderer

    with tempfile.TemporaryDirectory() as tmp:
        bg = os.path.join(tmp, "bg.jpg")
        _noise_frame(bg)
        out = os.path.join(tmp, "cover_gold.jpg")
        meta_path = os.path.join(tmp, "cover_gold_meta.json")
        r = MixCityCoverRenderer()
        _, meta = r.render_cover_with_meta(
            base_frame_path=bg,
            brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
            product_info={"title_line1": "半高领针织打底衫", "title_line2": "秋冬内搭上衣",
                          "item_images": []},
            output_path=out,
            meta_output_path=meta_path,
        )
        assert meta.get("cover_style") != "clean_natural"
        assert meta["elements"]["brand_en"]["lines"], "默认路径应叠品牌大字"
        assert meta["elements"]["product_name"]["line1"] == "半高领针织打底衫"
        with Image.open(out) as im:
            assert im.size == (1080, 1440)
        # QC 几何与视觉健康仍应通过（不破坏既有默认烫金封面）
        from src.qc.qc_auditor import QcAuditor
        auditor = QcAuditor()
        auditor._audit_cover_visual_health(out, auditor.constraints.get("cover", {}))
        auditor._audit_cover_geometry(meta_path)
        assert auditor.report["all_passed"], auditor.report["checks"]


def test_cover_style_config_key_wired():
    c = _cons()
    assert c["cover"]["cover_style"] == "gold_template", "默认仍为烫金模板"
    assert "clean_natural" in c["cover"], "需登记 clean_natural 子配置"
