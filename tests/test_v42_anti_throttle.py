# -*- coding: utf-8 -*-
"""V4.2 解除抖音机审压流外科止血补丁 —— 单元测试。

覆盖：
  1. fade_effect.fade_in_sec 归零 + 装配器 fade 注入逻辑（fade_in <= 0 不注入 fade=t=in）
  2. 响度目标不再硬编码 -14：audio.loudness_lufs / audio_style.target_lufs 统一 -10.5，
     且渲染链与 QC 均从 constraints 读取
  3. dedup_profile 轻去重滤镜链：默认开启、可一键关闭、确定性种子、微缩放裁切回 1080x1920
     （P1 修正：底图阶段注入、setsar=1、zoom<1.0 钳位、关闭时同步关 strip_metadata）
  4. 封面 A/B：cover_style=clean_natural 输出 1080x1440 纯净自然帧，默认 gold_template 不变
  5. BGM 口径统一：competitor_analyzer ↔ cut_style_rules 软放行联动 + NaN/缺值拒绝
  6. P1-A 频带测量唯一实现：verify_cut_style 与 competitor_analyzer 注入同一合成
     3s 16kHz PCM（125Hz@0.02 + 1000Hz@0.2），两入口低频电平 / 低中频比 / 软放行
     结论必须完全一致（此前 verify 侧取未归一化 FFT 值，得出 +5.53/-9.81 dB 拒绝放行）

运行：pytest tests/test_v42_anti_throttle.py -q
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile

import numpy as np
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
    # P1-1：scale 之后必须归一像素宽高比，否则 overlay 会因非方形像素偏移
    assert "setsar=1" in vf, f"scale 后必须补 setsar=1: {vf}"
    assert vf.index("scale=") < vf.index("setsar=1") < vf.index("crop="), \
        f"顺序必须 scale → setsar → crop: {vf}"


def test_dedup_zoom_below_one_is_clamped():
    """P1-1：自定义 micro_zoom < 1.0 必须安全钳位到 >= 1.0（否则 crop 报错）。"""
    from src.core.video_assembler import (
        DEDUP_MIN_ZOOM, build_dedup_filter, pick_micro_zoom, resolve_dedup_profile)

    assert DEDUP_MIN_ZOOM == 1.0
    c = _cons()
    c["dedup_profile"]["micro_zoom_range"] = [0.80, 0.90]
    prof = resolve_dedup_profile(c)
    assert prof["micro_zoom_min"] >= 1.0, f"下限必须钳位到 >=1.0: {prof['micro_zoom_min']}"
    assert prof["micro_zoom_max"] >= 1.0, f"上限必须钳位到 >=1.0: {prof['micro_zoom_max']}"

    for seed in ("a", "b", "c", ""):
        z = pick_micro_zoom(prof, seed=seed)
        assert z >= 1.0, f"钳位后倍率不得 < 1.0: {z}"
        vf = build_dedup_filter(prof, seed=seed)
        # 滤镜链里不得出现小于 1.0 的缩放系数
        m = re.search(r"iw\*([0-9.]+)/2", vf)
        assert m and float(m.group(1)) >= 1.0, f"滤镜倍率不得 < 1.0: {vf}"

    # 反向：直接传 <1.0 的 profile 也必须被 build_dedup_filter 钳位
    vf_raw = build_dedup_filter({"micro_zoom_min": 0.5, "micro_zoom_max": 0.6}, seed="x")
    m2 = re.search(r"iw\*([0-9.]+)/2", vf_raw)
    assert m2 and float(m2.group(1)) >= 1.0, f"裸 profile 也必须钳位: {vf_raw}"


def test_dedup_can_be_disabled():
    from src.core.video_assembler import resolve_dedup_profile
    c = _cons()
    c["dedup_profile"]["enabled"] = False
    prof = resolve_dedup_profile(c)
    assert prof["enabled"] is False
    # P1-1：一键关闭必须彻底关闭——不再擦容器指纹
    assert prof["strip_metadata"] is False, \
        "enabled=false 时 strip_metadata 必须同步关闭（不再加 -map_metadata -1）"
    # 显式打开 strip_metadata 也不能在关闭态生效
    c["dedup_profile"]["strip_metadata"] = True
    assert resolve_dedup_profile(c)["strip_metadata"] is False


def test_assembler_emits_map_metadata_and_dedup_stage():
    src = open(os.path.join(ROOT, "src", "core", "video_assembler.py"),
               encoding="utf-8").read()
    assert '"-map_metadata", "-1"' in src, "输出必须带 -map_metadata -1 擦除容器指纹"
    # P1-1：开关一致性——-map_metadata -1 必须受 dedup["strip_metadata"] 控制
    assert 'if dedup["strip_metadata"] else []' in src, \
        "-map_metadata -1 必须由 strip_metadata 开关控制"
    assert 'fc.append(f"[{cur_v}]{dedup_filter}[vdedup]")' in src, \
        "应插入轻去重滤镜链"


def test_dedup_stage_precedes_subtitles_and_overlays():
    """P1-1：dedup 必须落在底图阶段——早于 subtitles 与全部 overlay。

    否则微缩放/裁切会连字幕与角标一起变换，导致文字坐标与 qc_auditor
    的 meta 断言不一致（且边缘被裁）。
    """
    src = open(os.path.join(ROOT, "src", "core", "video_assembler.py"),
               encoding="utf-8").read()
    # 只在 assemble_final_video 函数体内比较先后（文件其它位置也有 overlay）
    fn_at = src.index("def assemble_final_video(")
    body = src[fn_at:]
    dedup_at = body.index('[vdedup]')
    for marker in ('subtitles={ass_rel}[vsub]', 'overlay={sx}:{st_y}',
                   'overlay=0:0:alpha=premultiplied[{nxt}]', '[vhook]', '[vcta]'):
        at = body.index(marker)
        assert dedup_at < at, f"dedup 必须早于叠加层 {marker!r}（{dedup_at} vs {at}）"
    # 且必须在转场链之后（cur_v 已有内容）
    assert body.index('build_transition_chain(') < dedup_at, \
        "dedup 必须在转场链之后注入（依赖 cur_v）"
    # 元数据记录阶段标记，便于事后追溯
    assert '"stage": "base_frame"' in src, "dedup meta 应记录注入阶段"


# ---------------------------------------------------------------- 3b. BGM 口径统一

def test_bgm_thresholds_are_consistent_and_soft_allow_reachable():
    """P1-2：检出阈值必须严格低于软放行上限，否则"极轻 BGM"链路不可命中。"""
    from src.tools.cut_style_rules import resolve_bgm_detection_threshold

    th = resolve_bgm_detection_threshold(_cons())
    assert th["detect_low_mid_ratio_db"] < th["subtle_low_mid_ratio_db"], \
        f"检出阈值必须低于软放行上限，否则软放行永远不可能命中: {th}"
    assert th["allow_subtle_bgm"] is True
    # 落在 (detect, subtle] 区间内的低中频比 → 检出 BGM 且软放行命中
    mid = (th["detect_low_mid_ratio_db"] + th["subtle_low_mid_ratio_db"]) / 2.0

    from src.tools.cut_style_rules import check_audio_style, is_bgm_detected
    assert is_bgm_detected(mid, _cons()) is True, f"{mid} 应判为检出 BGM"
    rep = check_audio_style(_cons(), {
        "integrated_lufs": -10.4, "lra": 1.5, "speech_ratio": 0.95,
        "boom_present": False, "bgm_present": True,
        "low_mid_ratio_db": mid, "bgm_level_db": th["subtle_max_level_db"] - 4.0,
    })
    assert rep["passed"], f"极轻氛围 BGM 应软放行: {rep}"
    assert "极轻" in rep["detail"]


def test_is_bgm_detected_rejects_non_finite():
    """P1-2：NaN / Inf / None / 非数值一律视为未检出。"""
    from src.tools.cut_style_rules import is_bgm_detected
    c = _cons()
    for bad in (None, float("nan"), float("inf"), float("-inf"), "abc", object()):
        assert is_bgm_detected(bad, c) is False, f"{bad!r} 不应判为检出 BGM"
    assert is_bgm_detected(-40.0, c) is False, "纯人声级别不应判为检出 BGM"


def test_subtle_bgm_rejects_nan_and_missing_fields():
    """P1-2：软放行必须同时要求两个字段均为有限数值，缺一不可。"""
    from src.tools.cut_style_rules import check_audio_style

    base = {"integrated_lufs": -10.4, "lra": 1.5, "speech_ratio": 0.95,
            "boom_present": False, "bgm_present": True}
    # 1) NaN 电平 → 拒绝软放行（必须 FAIL）
    nan_level = dict(base, low_mid_ratio_db=-20.0, bgm_level_db=float("nan"))
    assert not check_audio_style(_cons(), nan_level)["passed"], "NaN 电平不得软放行"
    # 2) NaN 比值 → 拒绝
    nan_ratio = dict(base, low_mid_ratio_db=float("nan"), bgm_level_db=-34.0)
    assert not check_audio_style(_cons(), nan_ratio)["passed"], "NaN 比值不得软放行"
    # 3) Inf → 拒绝
    inf_ratio = dict(base, low_mid_ratio_db=float("inf"), bgm_level_db=-34.0)
    assert not check_audio_style(_cons(), inf_ratio)["passed"], "Inf 不得软放行"
    # 4) 只给比值、缺电平 → 拒绝（单字段不足以证明"极轻"）
    only_ratio = dict(base, low_mid_ratio_db=-20.0)
    assert not check_audio_style(_cons(), only_ratio)["passed"], "缺电平不得软放行"
    # 5) 只给电平、缺比值 → 拒绝
    only_level = dict(base, bgm_level_db=-34.0)
    assert not check_audio_style(_cons(), only_level)["passed"], "缺比值不得软放行"


def test_competitor_audio_feeds_cut_style_soft_allow():
    """P1-2 联动：competitor_analyzer 产出的字段必须能驱动 R8 软放行。"""
    from src.tools import competitor_analyzer as ca
    from src.tools.cut_style_rules import (
        check_audio_style, is_bgm_detected, resolve_bgm_detection_threshold)

    c = _cons()
    th = resolve_bgm_detection_threshold(c)
    mid = (th["detect_low_mid_ratio_db"] + th["subtle_low_mid_ratio_db"]) / 2.0
    # 模拟 competitor_analyzer._probe_audio_style 的产出结构
    aud_style = {
        "has_audio": True,
        "integrated_lufs": -10.4,
        "lra": 1.5,
        "true_peak": -1.2,
        "low_mid_ratio_db": mid,
        "bgm_level_db": th["subtle_max_level_db"] - 5.0,
        "bgm_likely": is_bgm_detected(mid, c),
    }
    assert aud_style["bgm_likely"] is True, "统一口径下该比值应判为检出 BGM"

    rep = check_audio_style(c, {
        "integrated_lufs": aud_style["integrated_lufs"],
        "lra": aud_style["lra"],
        "speech_ratio": 0.95,
        "boom_present": False,
        "bgm_present": aud_style["bgm_likely"],
        "low_mid_ratio_db": aud_style["low_mid_ratio_db"],
        "bgm_level_db": aud_style["bgm_level_db"],
    })
    assert rep["passed"], f"competitor 链路应命中软放行: {rep}"

    # 反向：真正的音乐床（比值高 + 电平高）必须 FAIL
    loud = dict(aud_style, low_mid_ratio_db=-8.0, bgm_level_db=-18.0)
    rep_bad = check_audio_style(c, {
        "integrated_lufs": -10.4, "lra": 1.5, "speech_ratio": 0.95,
        "boom_present": False,
        "bgm_present": is_bgm_detected(loud["low_mid_ratio_db"], c),
        "low_mid_ratio_db": loud["low_mid_ratio_db"],
        "bgm_level_db": loud["bgm_level_db"],
    })
    assert not rep_bad["passed"], f"明显音乐床必须 FAIL: {rep_bad}"


def test_competitor_probe_reports_unified_thresholds():
    """P1-2：_probe_audio_style 的输出必须带统一阈值与低频电平字段。"""
    src = open(os.path.join(ROOT, "src", "tools", "competitor_analyzer.py"),
               encoding="utf-8").read()
    assert "is_bgm_detected(" in src, "competitor_analyzer 必须复用统一 BGM 判定"
    assert "resolve_bgm_detection_threshold(" in src, "必须复用统一阈值解析"
    assert '"bgm_level_db": low_band_db' in src, "必须输出低频段电平供软放行使用"
    assert "low_mid > -15.0" not in src, "旧的 -15.0 硬编码阈值必须移除"


def _fake_probe_subprocess(monkeypatch, ca, tmp_path, low_amp: float, mid_amp: float):
    """用合成 PCM 替身驱动 _probe_audio_style（不落盘、不依赖 ffmpeg 读文件）。

    返回 (probe_result, constraints)，用于验证 probe → R8 的真实联动口径。
    """
    from src.tools import competitor_analyzer as ca_mod

    sr = 16000
    dur = 2.0
    t = np.arange(int(sr * dur)) / sr
    # 低频 100Hz（BGM 铺底） + 中频 1000Hz（人声区）
    sig = (low_amp * np.sin(2 * np.pi * 100.0 * t)
           + mid_amp * np.sin(2 * np.pi * 1000.0 * t))
    pcm = np.clip(sig, -1.0, 1.0)
    raw = (pcm * 32767.0).astype(np.int16).tobytes()

    class _Res:
        def __init__(self, stdout=b"", stderr=""):
            self.stdout = stdout
            self.stderr = stderr

    calls = {"n": 0}

    def fake_run(cmd, *a, **kw):
        calls["n"] += 1
        if any("ebur128" in str(x) for x in cmd):
            return _Res(stderr="  I: -10.4 LUFS\n  LRA: 1.5 LU\n  Peak: -1.2 dBFS\n")
        return _Res(stdout=raw)

    monkeypatch.setattr(ca_mod.subprocess, "run", fake_run)
    return ca_mod, ca_mod._probe_audio_style("dummy.mp4", ca), calls


def test_probe_audio_style_soft_bgm_hits_r8_soft_allow(monkeypatch, tmp_path):
    """P1-2 真实联动：极轻氛围 BGM 经 probe → R8 必须命中软放行。"""
    from src.tools.cut_style_rules import check_audio_style, is_bgm_detected

    ca = _cons()
    # 低频比中频低约 20dB（落在 检出阈值 -21 与 软放行上限 -18 之间）
    low_amp, mid_amp = 0.03, 0.30
    ca_mod, probe, calls = _fake_probe_subprocess(
        monkeypatch, ca, tmp_path, low_amp, mid_amp)

    assert probe["has_audio"] is True
    assert calls["n"] >= 2, "应同时调用 ebur128 与 PCM 抽取两次 ffmpeg"
    assert isinstance(probe["bgm_level_db"], float), \
        f"必须输出低频段电平: {probe.get('bgm_level_db')}"
    assert probe["low_mid_ratio_db"] is not None

    # 口径一致性：probe 的 bgm_likely 必须等于统一判定的结果
    assert probe["bgm_likely"] == is_bgm_detected(probe["low_mid_ratio_db"], ca), \
        f"probe 判定必须与统一口径一致: {probe['bgm_likely']} vs {probe['low_mid_ratio_db']}"
    assert probe["bgm_likely"] is True, \
        f"约 -20dB 的低中频比应判为检出 BGM: {probe['low_mid_ratio_db']}"
    assert probe["bgm_level_db"] <= -30.0, \
        f"该合成低频电平应属极轻: {probe['bgm_level_db']}"

    # 把 probe 产出原样喂给 R8 → 软放行命中
    rep = check_audio_style(ca, {
        "integrated_lufs": probe["integrated_lufs"],
        "lra": probe["lra"],
        "speech_ratio": 0.95,
        "boom_present": probe["boom_present"],
        "bgm_present": probe["bgm_likely"],
        "low_mid_ratio_db": probe["low_mid_ratio_db"],
        "bgm_level_db": probe["bgm_level_db"],
    })
    assert rep["passed"], f"probe→R8 应命中软放行: {rep}"
    assert "极轻" in rep["detail"]


def test_probe_audio_style_pure_voice_not_flagged(monkeypatch, tmp_path):
    """P1-2 反向：纯人声（无低频铺底）不得判为检出 BGM。"""
    ca = _cons()
    ca_mod, probe, _ = _fake_probe_subprocess(monkeypatch, ca, tmp_path, 0.0, 0.30)
    assert probe["has_audio"] is True
    assert probe["bgm_likely"] is False, \
        f"纯人声不应判为 BGM: {probe['low_mid_ratio_db']}"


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


# ---------------------------------------------------------------- 5b. P1-A 频带测量唯一实现

#: 评审给定的复现信号：3s / 16kHz / 单声道，125Hz 振幅 0.02 + 1000Hz 振幅 0.2
P1A_SR = 16000
P1A_DUR_SEC = 3.0
P1A_LOW_HZ, P1A_LOW_AMP = 125.0, 0.02
P1A_MID_HZ, P1A_MID_AMP = 1000.0, 0.2


def _p1a_pcm() -> np.ndarray:
    t = np.arange(int(P1A_SR * P1A_DUR_SEC)) / P1A_SR
    return (P1A_LOW_AMP * np.sin(2 * np.pi * P1A_LOW_HZ * t)
            + P1A_MID_AMP * np.sin(2 * np.pi * P1A_MID_HZ * t))


def _p1a_raw_s16le() -> bytes:
    return (np.clip(_p1a_pcm(), -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


class _P1AResult:
    def __init__(self, stdout=b"", stderr=""):
        self.stdout = stdout
        self.stderr = stderr


def _p1a_patch_ffmpeg(monkeypatch):
    """让两个入口的 ffmpeg 调用都返回同一份合成 PCM（不落盘、不碰真机）。

    `verify_cut_style._probe_audio` 在函数体内 `import subprocess`，两入口共用
    同一个 stdlib 模块对象，因此直接 patch `subprocess.run` 即可同时生效。
    """
    import subprocess as _subprocess

    raw = _p1a_raw_s16le()

    def fake_run(cmd, *a, **kw):
        if any("ebur128" in str(x) for x in cmd):
            return _P1AResult(stderr="  I: -10.4 LUFS\n  LRA: 1.5 LU\n  Peak: -1.2 dBFS\n")
        return _P1AResult(stdout=raw)

    monkeypatch.setattr(_subprocess, "run", fake_run)


def _p1a_soft_allow(cons: dict, low_mid, low_band) -> dict:
    """两入口共用的 R8 软放行判定入口（唯一口径）。"""
    from src.tools.cut_style_rules import check_audio_style, is_bgm_detected

    return check_audio_style(cons, {
        "integrated_lufs": -10.4,
        "lra": 1.5,
        "speech_ratio": 0.95,
        "boom_present": False,
        "bgm_present": is_bgm_detected(low_mid, cons),
        "low_mid_ratio_db": low_mid,
        "bgm_level_db": low_band,
    })


def test_band_measurement_shared_implementation_is_single_source():
    """P1-A：两个入口都只允许 import 公共实现，不得再各自写一份 FFT 频带算法。"""
    from src.tools.cut_style_rules import measure_band_levels_dbfs

    verify_src = open(os.path.join(ROOT, "scripts", "verify_cut_style.py"),
                      encoding="utf-8").read()
    comp_src = open(os.path.join(ROOT, "src", "tools", "competitor_analyzer.py"),
                    encoding="utf-8").read()

    assert "measure_band_levels_dbfs" in verify_src, "verify_cut_style 必须复用公共频带测量"
    assert "measure_band_levels_dbfs" in comp_src, "competitor_analyzer 必须复用公共频带测量"
    # 两入口都必须**实际调用**公共实现（`measure_band_levels_dbfs(` 带括号 = 调用点）
    assert verify_src.count("measure_band_levels_dbfs(") >= 1, "verify 侧应实际调用公共实现"
    assert comp_src.count("measure_band_levels_dbfs(") >= 1, "competitor 侧应实际调用公共实现"
    # 且不得再各自内联一份**频带电平**算法（Boom 窄带检测是另一套判据，不在此列）
    assert "def band(" not in verify_src, "verify 侧不得再内联 band() 频带实现"
    assert "S[:, m] ** 2" not in verify_src, "verify 侧不得再内联未归一化频带能量"
    assert "_band_dbfs" not in comp_src, "competitor 侧不得再内联频带实现"
    # 公共实现本身必须做 Parseval + 窗增益归一（不能是裸 FFT 幅值）
    import inspect
    src_fn = inspect.getsource(measure_band_levels_dbfs)
    assert "win_energy" in src_fn, "公共实现必须做窗增益归一"
    assert "log10" in src_fn, "公共实现必须换算成 dB"


def test_verify_and_competitor_band_levels_are_identical(monkeypatch):
    """P1-A：同一合成 3s/16kHz PCM 注入两入口，低频电平/低中频比/软放行结论必须完全一致。

    复现评审数据：125Hz@0.02 + 1000Hz@0.2 → 低频约 -36.99 dBFS、低中频比约 -20.00 dB。
    修复前 verify_cut_style 取未归一化 FFT 幅值，同一音频得出 +5.53 / -9.81 dB 并拒绝放行。
    """
    import importlib.util

    from src.tools import competitor_analyzer as ca_mod

    spec = importlib.util.spec_from_file_location(
        "verify_cut_style_p1a",
        os.path.join(ROOT, "scripts", "verify_cut_style.py"))
    verify_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verify_mod)

    _p1a_patch_ffmpeg(monkeypatch)

    cons = _cons()
    comp = ca_mod._probe_audio_style("dummy.mp4", cons)
    ver = verify_mod._probe_audio("dummy.mp4")

    comp_low = comp["bgm_level_db"]
    ver_low = ver["low_band_db"]
    comp_ratio = comp["low_mid_ratio_db"]
    ver_ratio = ver["low_mid_ratio_db"]

    assert comp_low is not None and ver_low is not None
    assert comp_ratio is not None and ver_ratio is not None
    assert ver_low == comp_low, f"低频电平必须完全一致: verify={ver_low} competitor={comp_low}"
    assert ver_ratio == comp_ratio, \
        f"低中频比必须完全一致: verify={ver_ratio} competitor={comp_ratio}"

    # 评审给定的归一化结果：低频 ≈ -36.99 dBFS，低中频比 ≈ -20.00 dB
    assert abs(comp_low - (-36.99)) < 0.05, f"低频电平应约 -36.99 dBFS: {comp_low}"
    assert abs(comp_ratio - (-20.00)) < 0.05, f"低中频比应约 -20.00 dB: {comp_ratio}"

    # 软放行结论必须一致：两入口都是「检出 BGM 且极轻 → 放行」
    assert comp["bgm_likely"] is True, f"该比值应判为检出 BGM: {comp_ratio}"
    rep_comp = _p1a_soft_allow(cons, comp_ratio, comp_low)
    rep_ver = _p1a_soft_allow(cons, ver_ratio, ver_low)
    assert rep_comp["passed"] is True, f"competitor 侧应软放行: {rep_comp}"
    assert rep_ver["passed"] is True, f"verify 侧应软放行: {rep_ver}"
    assert rep_ver["passed"] == rep_comp["passed"], "两入口软放行结论必须一致"
    assert rep_ver["detail"] == rep_comp["detail"], "两入口判定明细必须一致"
    assert "极轻" in rep_ver["detail"]


def test_shared_band_measure_rejects_unnormalized_fft_magnitude():
    """P1-A 反向：公共实现输出的必须是 dBFS 电平，不能是随 N/窗缩放的裸 FFT 幅值。"""
    from src.tools.cut_style_rules import measure_band_levels_dbfs

    pcm = _p1a_pcm()
    out = measure_band_levels_dbfs(pcm, sr=P1A_SR)
    # 未归一化的 |X_k| 在此信号下约 20*log10(5.3) ≈ +5.53 dB（>0），dBFS 必然 < 0
    assert out["low_band_db"] < 0.0, f"低频必须是负的 dBFS 电平: {out}"
    assert out["mid_band_db"] < 0.0, f"中频必须是负的 dBFS 电平: {out}"
    # 幅度加倍 → 电平精确 +6.02 dB（线性幅度域归一的判据）
    doubled = measure_band_levels_dbfs(pcm * 2.0, sr=P1A_SR)
    assert abs((doubled["low_band_db"] - out["low_band_db"]) - 6.02) < 0.01, \
        f"幅度加倍应精确 +6.02dB（证明是幅度归一而非裸 FFT）: {out} vs {doubled}"
    # 比值与幅度无关
    assert abs(doubled["low_mid_ratio_db"] - out["low_mid_ratio_db"]) < 0.01
    # PCM 过短时三电平字段全为 None（保守失败）
    short = measure_band_levels_dbfs(pcm[:256], sr=P1A_SR)
    assert short["low_band_db"] is None and short["low_mid_ratio_db"] is None
    assert short["frame_count"] == 0


def test_band_measure_frame_count_boundary():
    """PR #24 P2：分帧终点 `x.size - n_fft + 1`，边界采样点数不得漏掉最后一帧。

    n_fft=1024 / hop=512：1024 采样点 → 1 帧（修复前 0 帧），
    1536 采样点 → 2 帧（修复前 1 帧）；不足一帧仍为 0 帧。
    """
    from src.tools.cut_style_rules import measure_band_levels_dbfs

    pcm = _p1a_pcm()
    assert measure_band_levels_dbfs(pcm[:1024], sr=P1A_SR)["frame_count"] == 1, \
        "恰好 1024 采样点应得到 1 个完整帧"
    assert measure_band_levels_dbfs(pcm[:1536], sr=P1A_SR)["frame_count"] == 2, \
        "1536 采样点应得到 2 个完整帧（1024 + 1 个 hop 帧）"
    assert measure_band_levels_dbfs(pcm[:2048], sr=P1A_SR)["frame_count"] == 3
    assert measure_band_levels_dbfs(pcm[:1023], sr=P1A_SR)["frame_count"] == 0, \
        "不足一帧仍应保守返回 0 帧"
    # 恰好一帧时仍能给出有效电平（不得因漏帧退化为 None）
    one = measure_band_levels_dbfs(pcm[:1024], sr=P1A_SR)
    assert one["low_band_db"] is not None and one["mid_band_db"] is not None
