# -*- coding: utf-8 -*-
"""V4.3 过夜全链路品控升级与数据分析引擎 —— 单元测试。

覆盖：
  模块 A  片头首帧/前 3 秒黑屏硬门禁（合成黑帧视频 / 正常视频 / 约束接线 / 渲染熔断）
  模块 B  封面白边根治（trim_uniform_sidebars）+ 封面白边硬门禁（inspect_cover_white_borders）
  模块 C  久一坊选品评分器 + guidance 联动 / 合规置顶评论 / 五维标签一致性审计 / SKILL.md 追加
  模块 D  账号数据分析与反哺诊断引擎（含与选品评分器的闭环反馈）

运行：pytest tests/test_v43_overnight_upgrade.py -q
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

import numpy as np
import pytest
import yaml
from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

CONSTRAINTS_PATH = os.path.join(ROOT, "contracts", "constraints.yaml")


def _cons() -> dict:
    with open(CONSTRAINTS_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ================================================================ 合成素材工具

def _write_video(path: str, frame_fn, n_frames: int = 90,
                 size=(320, 240), fps: float = 30.0) -> str:
    """用 cv2 写一段合成视频（frame_fn(i) -> BGR uint8 数组）。"""
    import cv2
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    assert writer.isOpened(), f"cv2.VideoWriter 无法写入: {path}"
    for i in range(n_frames):
        writer.write(frame_fn(i))
    writer.release()
    return path


def _flat_frame(value: int, size=(320, 240)):
    return np.full((size[1], size[0], 3), value, dtype=np.uint8)


def _make_product_with_sidebars(path: str) -> str:
    """合成久一坊风格 1000×1000 商品图：左右 + 上下预烤纯白柱边。"""
    img = Image.new("RGB", (1000, 1000), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([120, 60, 880, 940], fill=(60, 90, 160))
    d.ellipse([300, 220, 700, 700], fill=(220, 180, 90))
    img.save(path)
    return path


# ================================================================ 模块 A

def test_constraints_opening_black_screen_block_present():
    """contracts: video.opening_black_screen 段存在且阈值与规范一致。"""
    obs = _cons()["video"]["opening_black_screen"]
    assert obs["enabled"] is True
    assert obs["sample_times_sec"] == [0.0, 0.05, 0.15, 0.30, 0.50, 1.0, 2.0, 3.0]
    assert float(obs["min_mean_luma"]) == 28.0
    assert float(obs["max_dark_pixel_ratio"]) == 0.70
    assert int(obs["dark_pixel_threshold"]) == 16
    assert float(obs["min_p95_luma"]) == 50.0


def test_opening_black_screen_passes_normal_video():
    """正常亮度视频：8 个采样点全部达标。"""
    from src.qc.qc_auditor import inspect_opening_black_screen
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_video(os.path.join(tmp, "ok.mp4"),
                         lambda i: _flat_frame(140))
        res = inspect_opening_black_screen(p, _cons()["video"]["opening_black_screen"])
        assert res["passed"] is True, res
        assert len(res["samples"]) == 8
        assert all(s["mean_luma"] > 100 for s in res["samples"])


def test_opening_black_screen_blocks_black_opening():
    """片头黑屏（前 0.5s 全黑）必须被判定为黑屏。"""
    from src.qc.qc_auditor import inspect_opening_black_screen
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_video(
            os.path.join(tmp, "black.mp4"),
            lambda i: _flat_frame(2 if i < 15 else 140))
        res = inspect_opening_black_screen(p, _cons()["video"]["opening_black_screen"])
        assert res["passed"] is False, res
        assert res["violations"], "必须给出具体违规原因"
        assert res["samples"][0]["dark_ratio"] > 0.70


def test_opening_black_screen_ignores_samples_beyond_duration():
    """超出视频总时长的采样点自动忽略，但至少采样第 0 帧。"""
    from src.qc.qc_auditor import inspect_opening_black_screen
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_video(os.path.join(tmp, "short.mp4"),
                         lambda i: _flat_frame(150), n_frames=15, fps=30.0)
        res = inspect_opening_black_screen(
            p, {"sample_times_sec": [0.0, 0.05, 1.0, 2.0, 3.0, 10.0],
                "min_mean_luma": 28.0, "max_dark_pixel_ratio": 0.70,
                "dark_pixel_threshold": 16, "min_p95_luma": 50.0})
        assert res["passed"] is True, res
        assert res["samples"], "至少采样第 0 帧"
        assert all(s["t_sec"] <= 0.5 for s in res["samples"])


def test_opening_black_screen_fails_closed_on_unreadable_video():
    """视频无法打开 → fail-closed（passed=False），不放行。"""
    from src.qc.qc_auditor import inspect_opening_black_screen
    with tempfile.TemporaryDirectory() as tmp:
        res = inspect_opening_black_screen(os.path.join(tmp, "nope.mp4"), {})
        assert res["passed"] is False
        assert res["error"]


def test_opening_black_screen_disabled_skips():
    """enabled=false 时跳过（不误判）。"""
    from src.qc.qc_auditor import inspect_opening_black_screen
    res = inspect_opening_black_screen("nonexistent.mp4", {"enabled": False})
    assert res["skipped"] is True


def test_qc_auditor_opening_black_screen_block_level():
    """QC 审核方法：黑屏 → BLOCK FAIL；正常 → PASS。"""
    from src.qc.qc_auditor import QcAuditor
    with tempfile.TemporaryDirectory() as tmp:
        ok = _write_video(os.path.join(tmp, "ok.mp4"), lambda i: _flat_frame(140))
        bad = _write_video(os.path.join(tmp, "bad.mp4"),
                           lambda i: _flat_frame(2 if i < 15 else 140))
        a = QcAuditor()
        a._audit_opening_black_screen(ok, a.constraints.get("video", {}))
        chk = [c for c in a.report["checks"] if c["name"] == "片头首帧/前3秒无黑屏"]
        assert chk and chk[0]["status"] == "PASS"
        assert chk[0]["metric_key"] == "video.opening_black_screen"

        b = QcAuditor()
        b._audit_opening_black_screen(bad, b.constraints.get("video", {}))
        chk2 = [c for c in b.report["checks"] if c["name"] == "片头首帧/前3秒无黑屏"]
        assert chk2 and chk2[0]["status"] == "FAIL"
        assert chk2[0]["level"] == "BLOCK"
        assert b.report["all_passed"] is False


def test_render_stage_wires_opening_black_screen_fuse():
    """render 阶段出口消费 inspect_opening_black_screen 并含自动重渲染熔断。"""
    src = open(os.path.join(ROOT, "src", "runtime", "stages", "render.py"),
               encoding="utf-8").read()
    assert "inspect_opening_black_screen" in src, "渲染出口必须复测片头黑屏"
    assert 'opening_black_screen' in src
    assert '["fade_in_sec"] = 0.0' in src, "命中黑屏须强制 fade_in_sec=0 重渲染"
    assert "RENDER_OPENING_BLACK_SCREEN_RETRY" in src
    assert "RENDER_OPENING_BLACK_SCREEN_BLOCKED" in src, "复测仍失败必须阻断交付"
    # 探针无法读取成片时不得在渲染阶段误阻断（QC 阶段仍 fail-closed 兜底）
    assert "RENDER_OPENING_BLACK_SCREEN_UNVERIFIABLE" in src
    assert 'opening_probe.get("violations")' in src, \
        "熔断只应基于实测黑屏违规，不应被读取失败误触发"


def test_render_stage_fuse_retries_once_then_blocks():
    """熔断口径：合成黑屏视频首测/复测均命中违规 → 渲染阶段必须阻断。"""
    from src.qc.qc_auditor import inspect_opening_black_screen
    cfg = _cons()["video"]["opening_black_screen"]
    with tempfile.TemporaryDirectory() as tmp:
        black = os.path.join(tmp, "black.mp4")
        _write_video(black, lambda i: _flat_frame(2))
        assert inspect_opening_black_screen(black, cfg)["violations"], \
            "首测命中 → 触发 fade_in_sec=0 重渲染"
        assert inspect_opening_black_screen(black, cfg)["violations"], \
            "复测仍命中 → 渲染阶段必须阻断交付"

        ok = os.path.join(tmp, "ok.mp4")
        _write_video(ok, lambda i: _flat_frame(150))
        assert inspect_opening_black_screen(ok, cfg)["violations"] == [], \
            "正常成片不得触发熔断"


def test_opening_black_screen_keys_not_dead():
    """新增约束键必须有真实消费者（不得成为死键）。"""
    from src.tools.audit_requirements import (
        SourceIndex, constraint_segments, find_dead_keys, load_constraints)
    constraints = load_constraints()
    index = SourceIndex(valid_segments=constraint_segments(constraints))
    dead = {d["key"] for d in find_dead_keys(index, constraints)}
    for k in ("video.opening_black_screen.enabled",
              "video.opening_black_screen.sample_times_sec",
              "video.opening_black_screen.min_mean_luma",
              "video.opening_black_screen.max_dark_pixel_ratio",
              "video.opening_black_screen.dark_pixel_threshold",
              "video.opening_black_screen.min_p95_luma"):
        assert k not in dead, f"{k} 是死键（yaml 声明但代码无消费者）"


# ================================================================ 模块 B

def test_trim_uniform_sidebars_crops_white_pillars():
    """1000×1000 预烤白柱边商品图：四边白柱被精准裁除。"""
    from src.graphics.product_image_adapter import ProductImageAdapter
    with tempfile.TemporaryDirectory() as tmp:
        img = Image.open(_make_product_with_sidebars(os.path.join(tmp, "p.jpg")))
        cropped, meta = ProductImageAdapter.trim_uniform_sidebars(img)
        assert meta["trimmed_any"] is True
        assert meta["trimmed_left"] >= 100 and meta["trimmed_right"] >= 100
        assert meta["trimmed_top"] >= 40 and meta["trimmed_bottom"] >= 40
        assert cropped.size == (1000 - meta["trimmed_left"] - meta["trimmed_right"],
                                1000 - meta["trimmed_top"] - meta["trimmed_bottom"])
        # 安全底线：裁切后宽高均不低于原图 min_keep_ratio
        assert cropped.width >= 1000 * 0.45
        assert cropped.height >= 1000 * 0.45


def test_trim_uniform_sidebars_respects_min_keep_ratio():
    """主体很小的白底图：裁切不得低于 min_keep_ratio。"""
    from src.graphics.product_image_adapter import ProductImageAdapter
    img = Image.new("RGB", (1000, 1000), (255, 255, 255))
    ImageDraw.Draw(img).rectangle([450, 450, 550, 550], fill=(30, 30, 30))
    cropped, meta = ProductImageAdapter.trim_uniform_sidebars(img, min_keep_ratio=0.45)
    assert cropped.width >= 450 and cropped.height >= 450


def test_trim_uniform_sidebars_noop_for_full_bleed_image():
    """无白边的满铺图：不做任何裁切。"""
    from src.graphics.product_image_adapter import ProductImageAdapter
    img = Image.new("RGB", (1000, 1000), (40, 60, 120))
    cropped, meta = ProductImageAdapter.trim_uniform_sidebars(img)
    assert meta["trimmed_any"] is False
    assert cropped.size == (1000, 1000)


def test_trim_uniform_sidebars_keeps_pure_white_image():
    """整图纯白（无主体）：不得裁切，避免把白底商品主体裁没。"""
    from src.graphics.product_image_adapter import ProductImageAdapter
    img = Image.new("RGB", (1000, 1000), (255, 255, 255))
    cropped, meta = ProductImageAdapter.trim_uniform_sidebars(img)
    assert meta["trimmed_any"] is False
    assert cropped.size == (1000, 1000)


def test_cover_renderer_records_sidebar_trim_and_fits_card():
    """封面贴图路径：先裁白边再 ImageOps.fit 铺满，meta 记录 sidebar_trim。"""
    from src.graphics.cover_renderer import MixCityCoverRenderer
    with tempfile.TemporaryDirectory() as tmp:
        rng = np.random.default_rng(11)
        bg = os.path.join(tmp, "bg.jpg")
        Image.fromarray(rng.integers(60, 200, size=(1920, 1080, 3),
                                     dtype=np.uint8)).save(bg)
        prod = _make_product_with_sidebars(os.path.join(tmp, "prod.jpg"))
        cons = _cons()
        cons.setdefault("sticker", {})["sticker_style"] = "card"
        renderer = MixCityCoverRenderer(cons)
        out = os.path.join(tmp, "cover.jpg")
        meta_path = os.path.join(tmp, "cover_meta.json")
        _, meta = renderer.render_cover_with_meta(
            base_frame_path=bg,
            brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
            product_info={"title_line1": "白鸭绒短款羽绒服",
                          "title_line2": "冬季保暖",
                          "item_images": [prod]},
            output_path=out, meta_output_path=meta_path)
        st = meta["elements"]["sticker_1"]
        assert st["style"] == "card"
        assert st["sidebar_trim"]["trimmed_any"] is True
        assert st["sidebar_trim"]["trimmed_left"] >= 100
        with Image.open(out) as im:
            assert im.size == (1080, 1440)


def test_clean_natural_title_bottom_margin_at_least_180px():
    """clean_natural 底部极简标题距底留白 >= 180px（避让播放数角标）。"""
    from src.graphics.cover_renderer import MixCityCoverRenderer
    with tempfile.TemporaryDirectory() as tmp:
        rng = np.random.default_rng(5)
        bg = os.path.join(tmp, "bg.jpg")
        Image.fromarray(rng.integers(60, 200, size=(1920, 1080, 3),
                                     dtype=np.uint8)).save(bg)
        r = MixCityCoverRenderer()
        _, meta = r.render_cover_with_meta(
            base_frame_path=bg,
            brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
            product_info={"title_line1": "半高领针织打底衫", "item_images": []},
            output_path=os.path.join(tmp, "clean.jpg"),
            cover_style="clean_natural")
        prod = meta["elements"]["product_name"]
        assert 1440 - prod["bottom_y"] >= 180, f"底部留白不足: {prod}"


def test_inspect_cover_white_borders_blocks_full_cover_pillars():
    """全封面左右柱状白边必须被拦截。"""
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.full((1440, 1080, 3), 90, dtype=np.uint8)
        arr[:, :60] = 255
        arr[:, -60:] = 255
        p = os.path.join(tmp, "c.jpg")
        Image.fromarray(arr).save(p)
        res = inspect_cover_white_borders(p, {}, _cons()["cover"]["white_border"])
        assert res["passed"] is False, res
        assert any("柱状白边" in v for v in res["violations"])


def test_inspect_cover_white_borders_blocks_sticker_side_bars():
    """贴图卡片内部左右白条必须被拦截。"""
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.random.default_rng(2).integers(40, 200, size=(1440, 1080, 3),
                                                dtype=np.uint8)
        arr[400:640, 800:1040] = 255
        arr[400:640, 830:1010] = np.random.default_rng(3).integers(
            40, 200, size=(240, 180, 3), dtype=np.uint8)
        p = os.path.join(tmp, "c2.jpg")
        Image.fromarray(arr).save(p)
        meta = {"elements": {"sticker_1": {"box": [800, 400, 1040, 640]}}}
        res = inspect_cover_white_borders(p, meta, _cons()["cover"]["white_border"])
        assert res["passed"] is False, res
        assert any("白柱边" in v for v in res["violations"])


def test_inspect_cover_white_borders_passes_normal_cover():
    """正常封面（无白边）必须放行。"""
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.random.default_rng(1).integers(40, 200, size=(1440, 1080, 3),
                                                dtype=np.uint8)
        p = os.path.join(tmp, "c3.jpg")
        Image.fromarray(arr).save(p)
        res = inspect_cover_white_borders(p, {}, _cons()["cover"]["white_border"])
        assert res["passed"] is True, res


def test_inspect_cover_white_borders_natural_white_exception():
    """纯白自然背景卡片属于例外，不拦截。"""
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.random.default_rng(4).integers(40, 200, size=(1440, 1080, 3),
                                                dtype=np.uint8)
        arr[400:640, 800:1040] = 255      # 整张卡片近白
        p = os.path.join(tmp, "c4.jpg")
        Image.fromarray(arr).save(p)
        meta = {"elements": {"sticker_1": {"box": [800, 400, 1040, 640]}}}
        res = inspect_cover_white_borders(p, meta, _cons()["cover"]["white_border"])
        assert res["passed"] is True, res
        assert res["stickers"][0]["natural_white_background"] is True


def test_qc_audit_cover_enables_white_border_gate():
    """audit_cover 入口必须启用白边硬门禁。"""
    from src.qc.qc_auditor import QcAuditor
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.full((1440, 1080, 3), 90, dtype=np.uint8)
        arr[:, :60] = 255
        arr[:, -60:] = 255
        p = os.path.join(tmp, "c5.jpg")
        Image.fromarray(arr).save(p)
        a = QcAuditor()
        a.audit_cover(p, None)
        chk = [c for c in a.report["checks"] if c["name"] == "封面白边门禁"]
        assert chk and chk[0]["status"] == "FAIL"
        assert a.report["all_passed"] is False


# ---- 实盘收口：阈值收紧 + BGR 亮度权重 + 外缘羽化内移条带 ----

def test_white_border_threshold_tightened_to_035():
    """实盘漏检后 max_sticker_white_ratio 由 0.65 收紧为 0.35（yaml 与代码同口径）。"""
    from src.qc.qc_auditor import COVER_WHITE_BORDER_DEFAULTS
    assert float(_cons()["cover"]["white_border"]["max_sticker_white_ratio"]) == 0.35
    assert float(COVER_WHITE_BORDER_DEFAULTS["max_sticker_white_ratio"]) == 0.35


def test_white_mask_uses_bgr_channel_weights():
    """cv2_imread 返回 BGR：亮度权重必须是 0.0722*B + 0.7152*G + 0.2126*R。

    判据用一对**权重敏感**的近白像素（sat = max-min = 19 < 20）：
      · 暖白 RGB=(249,237,230) → 正确 luma≈239.1（>238，近白成立）；
      · 冷白 RGB=(230,237,249) → 正确 luma≈236.4（<238，近白不成立）。
    若把 B 当 R（旧 RGB 权重），两者结论会**完全互换**。
    """
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _cons()["cover"]["white_border"]
        x0, y0, cw = 800, 400, 240
        meta = {"elements": {"sticker_1": {"box": [x0, y0, x0 + cw, y0 + cw]}}}

        def _card_ratio(rgb, name):
            arr = np.random.default_rng(41).integers(
                40, 160, size=(1440, 1080, 3), dtype=np.uint8)
            # PIL 按 RGB 写盘；cv2_imread 读回时通道顺序为 BGR
            arr[y0:y0 + cw, x0:x0 + cw] = np.array(rgb, dtype=np.uint8)
            p = os.path.join(tmp, name)
            Image.fromarray(arr).save(p)      # PNG：无 JPEG 色偏
            res = inspect_cover_white_borders(p, meta, cfg)
            return res["stickers"][0]["card_white_ratio"]

        warm = _card_ratio((249, 237, 230), "warm.png")
        cool = _card_ratio((230, 237, 249), "cool.png")
        assert warm > 0.9, f"暖白应判为近白（BGR 权重正确）: {warm}"
        assert cool < 0.1, f"冷白不应判为近白（BGR 权重错误时会误判）: {cool}"


def test_feathered_sticker_side_bars_are_blocked():
    """带外缘羽化的白柱边卡片必须被 BLOCK（内移条带兜底，防羽化稀释漏检）。"""
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.random.default_rng(21).integers(40, 160, size=(1440, 1080, 3),
                                                 dtype=np.uint8)
        # 卡片 240x240：外缘 10px 羽化（半透明灰，非近白），其内 20px 纯白柱边
        x0, y0, cw = 800, 400, 240
        card = arr[y0:y0 + cw, x0:x0 + cw]
        card[:, :] = np.random.default_rng(22).integers(
            40, 160, size=(cw, cw, 3), dtype=np.uint8)
        feather = 10
        card[:, :feather] = 150           # 羽化带：灰阶，非近白
        card[:, cw - feather:] = 150
        card[:, feather:feather + 20] = 255
        card[:, cw - feather - 20:cw - feather] = 255
        arr[y0:y0 + cw, x0:x0 + cw] = card
        p = os.path.join(tmp, "feathered.jpg")
        Image.fromarray(arr).save(p)
        meta = {"elements": {"sticker_1": {"box": [x0, y0, x0 + cw, y0 + cw]}}}
        res = inspect_cover_white_borders(p, meta, _cons()["cover"]["white_border"])
        assert res["passed"] is False, f"羽化白柱边漏检: {res}"
        assert any("白柱边" in v for v in res["violations"])
        st = res["stickers"][0]
        assert st["pad_px"] >= 2, "宽卡片必须启用内移条带"
        assert st["left_inner_white_ratio"] > st["left_outer_white_ratio"], \
            f"内移条带应高于被羽化稀释的外侧条带: {st}"


def test_full_bleed_trimmed_sticker_card_passes():
    """V4.3 裁白边后的全幅铺满卡片必须 PASS（无白柱边）。"""
    from src.qc.qc_auditor import inspect_cover_white_borders
    with tempfile.TemporaryDirectory() as tmp:
        arr = np.random.default_rng(31).integers(40, 160, size=(1440, 1080, 3),
                                                 dtype=np.uint8)
        x0, y0, cw = 800, 400, 240
        arr[y0:y0 + cw, x0:x0 + cw] = np.random.default_rng(32).integers(
            40, 160, size=(cw, cw, 3), dtype=np.uint8)
        p = os.path.join(tmp, "fullbleed.jpg")
        Image.fromarray(arr).save(p)
        meta = {"elements": {"sticker_1": {"box": [x0, y0, x0 + cw, y0 + cw]}}}
        res = inspect_cover_white_borders(p, meta, _cons()["cover"]["white_border"])
        assert res["passed"] is True, f"全幅裁切卡片不应被误拦: {res}"
        st = res["stickers"][0]
        assert st["left_white_ratio"] <= 0.35
        assert st["right_white_ratio"] <= 0.35


# ================================================================ 模块 C

def test_scorer_ranks_seasonal_low_ticket_first():
    """应季 + 低客单破冰款 + 官方扶持标 → 排第一且推荐。"""
    from src.tools.jiuyifang_product_scorer import score_jiuyifang_candidates
    cands = [
        {"sku": "A1", "title": "唐小木白鸭绒短款羽绒服", "category": "女装",
         "price": 199, "commission_rate": 20, "traffic_boost": True,
         "has_tryon": True, "resolution": "1080p", "conversion_rate": 0.04},
        {"sku": "B2", "title": "夏季短袖连衣裙", "category": "女装",
         "price": 899, "commission_rate": 35, "resolution": "720p"},
    ]
    ranked = score_jiuyifang_candidates(cands)
    assert ranked[0]["sku"] == "A1"
    assert ranked[0]["recommend"] is True
    assert ranked[0]["total_score"] > ranked[1]["total_score"]
    assert ranked[0]["max_score"] == 100


def test_scorer_cold_start_blocks_menswear():
    """冷启动期男装强降权拦截。"""
    from src.tools.jiuyifang_product_scorer import score_jiuyifang_candidates
    ranked = score_jiuyifang_candidates(
        [{"sku": "M1", "title": "男士加绒外套", "category": "男装",
          "price": 199, "commission_rate": 20, "resolution": "1080p"}],
        cold_start=True)
    assert ranked[0]["cold_start_blocked"] is True
    assert ranked[0]["recommend"] is False
    assert any("男装" in b for b in ranked[0]["block_reasons"])
    # 关闭冷启动后不再强拦截
    ranked2 = score_jiuyifang_candidates(
        [{"sku": "M1", "title": "男士加绒外套", "category": "男装",
          "price": 199, "commission_rate": 20, "resolution": "1080p"}],
        cold_start=False)
    assert ranked2[0]["cold_start_blocked"] is False


def test_scorer_blocks_high_price_without_history():
    """¥600+ 且无历史出单 → 拦截。"""
    from src.tools.jiuyifang_product_scorer import score_jiuyifang_candidates
    ranked = score_jiuyifang_candidates(
        [{"sku": "H1", "title": "双面羊绒大衣", "category": "女装",
          "price": 899, "commission_rate": 15, "resolution": "1080p"}])
    assert ranked[0]["recommend"] is False
    assert any("¥600+" in b for b in ranked[0]["block_reasons"])


def test_scorer_commission_over_30_penalized():
    """佣金 > 30% 提示品质/退货风险并扣分。"""
    from src.tools.jiuyifang_product_scorer import score_price_commission
    high = score_price_commission({"price": 199, "commission_rate": 45})
    ok = score_price_commission({"price": 199, "commission_rate": 20})
    assert high["score"] < ok["score"]
    assert any("30%" in r for r in high["reasons"])


def test_scorer_guidance_feedback_changes_ranking():
    """guidance（数据反哺）真实影响得分与拦截。"""
    from src.tools.jiuyifang_product_scorer import score_jiuyifang_candidates
    cands = [
        {"sku": "S1", "title": "白鸭绒短款羽绒服", "category": "女装",
         "price": 199, "commission_rate": 20, "resolution": "1080p"},
        {"sku": "S2", "title": "羊毛针织毛衣", "category": "女装",
         "price": 199, "commission_rate": 20, "resolution": "1080p"},
    ]
    base = {r["sku"]: r["total_score"] for r in score_jiuyifang_candidates(cands)}
    guided = score_jiuyifang_candidates(
        cands, guidance={"boost_categories": ["毛衣"],
                         "penalize_skus": ["S1"],
                         "high_refund_skus": ["S1"],
                         "recommended_price_band": {"min": 80, "max": 299}})
    by_sku = {r["sku"]: r for r in guided}
    assert by_sku["S2"]["total_score"] > base["S2"], "boost_categories 应加分"
    assert by_sku["S1"]["total_score"] < base["S1"], "penalize/high_refund 应扣分"
    assert by_sku["S1"]["recommend"] is False
    assert guided[0]["sku"] == "S2"


def test_scorer_cli_writes_output():
    """CLI：--candidates / --guidance / --out。"""
    from src.tools.jiuyifang_product_scorer import main
    with tempfile.TemporaryDirectory() as tmp:
        cand_path = os.path.join(tmp, "cands.json")
        with open(cand_path, "w", encoding="utf-8") as f:
            json.dump([{"sku": "A", "title": "白鸭绒羽绒服", "category": "女装",
                        "price": 199, "commission_rate": 20,
                        "resolution": "1080p"}], f, ensure_ascii=False)
        out_path = os.path.join(tmp, "out.json")
        assert main(["--candidates", cand_path, "--out", out_path]) == 0
        with open(out_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        assert payload["count"] == 1
        assert payload["ranked"][0]["sku"] == "A"


def test_pinned_comment_has_no_forbidden_tokens():
    """置顶评论：零站外导流 / 零利益诱导词，且含尺码/颜色提问。"""
    from scripts.douyin_scheduled_publisher import (
        PINNED_COMMENT_FORBIDDEN_TOKENS, generate_pinned_comment)
    text = generate_pinned_comment("白鸭绒短款羽绒服", "羽绒服", ["米白", "黑色"])
    for tok in PINNED_COMMENT_FORBIDDEN_TOKENS:
        assert tok not in text, f"置顶评论命中违禁词: {tok}"
    assert "身高" in text and "体重" in text
    assert "颜色" in text or "色" in text


def test_pinned_comment_sanitizes_dirty_input():
    """入参自带违禁词 → 降级为安全话术（fail-closed）。"""
    from scripts.douyin_scheduled_publisher import (
        PINNED_COMMENT_FORBIDDEN_TOKENS, generate_pinned_comment)
    text = generate_pinned_comment("白鸭绒羽绒服", "羽绒服", ["米白"],
                                   size_tips="加微信领福利送运费险")
    for tok in PINNED_COMMENT_FORBIDDEN_TOKENS:
        assert tok not in text, f"降级后仍命中违禁词: {tok}"


def test_pinned_comment_compliance_assert_raises():
    """内置断言：违禁词直接抛 AssertionError。"""
    from scripts.douyin_scheduled_publisher import _assert_pinned_comment_compliant
    with pytest.raises(AssertionError):
        _assert_pinned_comment_compliant("加微信领福利")
    with pytest.raises(AssertionError):
        _assert_pinned_comment_compliant("私信我送运费险")


def test_pinned_comment_display_cleaning():
    """实盘收口：置顶话术去机械前缀，读起来像真人口语。"""
    from scripts.douyin_scheduled_publisher import (
        PINNED_COMMENT_FORBIDDEN_TOKENS,
        _clean_display_category, _clean_display_title, generate_pinned_comment)

    # a) 品类层级串取末级
    assert _clean_display_category("女鞋/雪地靴") == "雪地靴"
    assert _clean_display_category("女装>鹅绒服") == "鹅绒服"
    assert _clean_display_category("女装") == "女装"
    assert _clean_display_category("") == ""

    # b) 标题去前导英文品牌码 / 括号前缀 / 前导 SKU 码
    assert _clean_display_title("CONCISETXM【唐小木】雪地靴 YR26199") == "雪地靴 YR26199"
    assert _clean_display_title("[唐小木] B0807 羊毛毛衣") == "羊毛毛衣"
    assert _clean_display_title("雪地靴") == "雪地靴"

    # c) 端到端：话术不含分隔符与机械前缀
    text = generate_pinned_comment("CONCISETXM【唐小木】雪地靴 YR26199",
                                   "女鞋/雪地靴", ["米白"])
    assert "/" not in text, f"层级分隔符未清洗: {text}"
    assert "CONCISETXM" not in text, f"英文品牌码未清洗: {text}"
    assert "【唐小木】" not in text, f"括号前缀未清洗: {text}"
    assert text.startswith("姐妹们挑雪地靴别纠结～"), f"开场白不自然: {text}"
    for tok in PINNED_COMMENT_FORBIDDEN_TOKENS:
        assert tok not in text, f"清洗后命中违禁词: {tok}"


def test_five_dim_audit_vertical_consistent():
    """五维全命中 → 高分且判定垂直一致。"""
    from scripts.douyin_scheduled_publisher import audit_five_dim_tag_consistency
    r = audit_five_dim_tag_consistency(
        asr_text="今天这件羽绒服穿搭显瘦又保暖，版型和面料都很赞",
        ocr_text="米白羽绒服 上身效果 显瘦",
        title="冬季羽绒服穿搭",
        hashtags=["#羽绒服穿搭", "#女装穿搭", "#显瘦穿搭", "#唐小木"],
        publish_time="11:45")
    assert r["max_score"] == 100
    assert r["total_score"] >= 70
    assert r["is_vertical"] is True
    assert r["suggestions"] == []


def test_five_dim_audit_off_topic_gets_suggestions():
    """跑偏内容 → 判定不垂直并给出纠偏建议。"""
    from scripts.douyin_scheduled_publisher import audit_five_dim_tag_consistency
    r = audit_five_dim_tag_consistency(
        asr_text="今天天气不错", ocr_text="风景", title="旅行vlog",
        hashtags=["#旅游攻略", "#自驾游", "#露营"], publish_time="03:00")
    assert r["is_vertical"] is False
    assert len(r["suggestions"]) >= 3
    dims = {d["name"]: d for d in r["dimensions"]}
    assert dims["发布时段"]["passed"] is False
    assert dims["垂类话题"]["passed"] is False


def test_five_dim_audit_rejects_wrong_tag_count():
    """话题数必须落在 3~5 个。"""
    from scripts.douyin_scheduled_publisher import audit_five_dim_tag_consistency
    r = audit_five_dim_tag_consistency(
        asr_text="女装穿搭显瘦", ocr_text="女装穿搭", title="女装穿搭",
        hashtags=["#女装穿搭"], publish_time="12:00")
    dims = {d["name"]: d for d in r["dimensions"]}
    assert dims["垂类话题"]["passed"] is False


def test_skill_md_has_v43_section():
    """SKILL.md 末尾增量追加 V4.3 规范，且既有章节保留。"""
    p = os.path.join(ROOT, ".agents", "skills", "live-ecommerce-video-editor", "SKILL.md")
    text = open(p, encoding="utf-8").read()
    assert "Mandatory Safeguards" in text, "既有章节不得删除"
    assert "V4.3 抖音官方教学与防压流品控补充规范" in text
    for kw in ("30 秒官方三段式公式", "黄金前 3 秒", "L-cut",
               "小黄车", "站外", "违规红线",
               "首帧黑屏", "封面白边", "180px"):
        assert kw in text, f"SKILL.md 缺少 V4.3 关键条款: {kw}"


# ================================================================ 模块 D

def _sample_payload() -> dict:
    return {
        "works": [
            {"title": "白鸭绒短款羽绒服", "sku": "S1", "category": "羽绒服",
             "price": 199, "plays": 12, "bounce_2s_rate": 0.70,
             "completion_5s_rate": 0.20, "completion_rate": 0.10,
             "avg_watch_sec": 2.0, "likes": 1, "comments": 0, "shares": 0,
             "saves": 0, "net_fans": 0},
            {"title": "羊毛针织毛衣", "sku": "S2", "category": "毛衣",
             "price": 259, "plays": 5000, "bounce_2s_rate": 0.40,
             "completion_5s_rate": 0.40, "completion_rate": 0.25,
             "avg_watch_sec": 12.0, "likes": 100, "comments": 20,
             "shares": 10, "saves": 30, "net_fans": 5},
        ],
        "fan_profile": {"age_over_50_ratio": 0.5, "female_ratio": 0.55,
                        "target_interest_ratio": 0.3, "active_heavy_ratio": 0.3},
        "orders": [
            {"sku": "S1", "category": "羽绒服", "price": 199, "gmv": 199,
             "commission": 40, "status": "paid"},
            {"sku": "S3", "category": "女鞋", "price": 259, "gmv": 0,
             "commission": 0, "status": "refunded"},
            {"sku": "S3", "category": "女鞋", "price": 259, "gmv": 0,
             "commission": 0, "status": "refunded"},
        ],
    }


def test_diagnose_metrics_core_indicators():
    """核心诊断指标：零推流率 / 2s 跳出 / 互动率 / GPM / 退款率 / 错配指数。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    r = diagnose_account_performance(_sample_payload())
    wm = r["metrics"]["works"]
    om = r["metrics"]["orders"]
    gpm = r["metrics"]["gpm"]
    fan = r["metrics"]["fan"]

    assert wm["zero_push_rate"] == pytest.approx(0.5)
    assert wm["bounce_2s_rate_avg"] == pytest.approx(0.55)
    assert set(wm["engagement_rates"]) == {"like_rate", "comment_rate",
                                           "share_rate", "save_rate", "net_fan_rate"}
    assert om["refund_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert "羽绒服" in gpm["by_category"]
    assert "¥80-299" in gpm["by_price_band"]
    assert 0.0 <= fan["index"] <= 1.0


def test_diagnose_sorted_by_priority_and_weight():
    """诊断列表按 P0/P1/P2 与权重排序。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    r = diagnose_account_performance(_sample_payload())
    diags = r["diagnoses"]
    assert diags, "必须产出根因诊断"
    rank = {"P0": 0, "P1": 1, "P2": 2}
    keys = [(rank[d["priority"]], -d["weight"]) for d in diags]
    assert keys == sorted(keys), f"诊断未按优先级/权重排序: {keys}"
    codes = {d["code"] for d in diags}
    assert "ZERO_PUSH" in codes and "REFUND" in codes and "FAN_MISMATCH" in codes


def test_next_batch_guidance_schema():
    """next_batch_guidance 结构标准化，字段齐全。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    g = diagnose_account_performance(_sample_payload())["next_batch_guidance"]
    for key in ("boost_categories", "penalize_skus", "high_refund_skus",
                "recommended_price_band", "recommended_cover_style",
                "hook_directives", "tagging_directives"):
        assert key in g, f"guidance 缺少字段 {key}"
    assert "S3" in g["high_refund_skus"]
    assert g["recommended_price_band"]["min"] >= 0
    assert g["hook_directives"], "必须给出钩子规范"


def test_guidance_feeds_scorer_closed_loop():
    """闭环：诊断产出的 guidance 直接作为选品评分器输入并改变排序。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    from src.tools.jiuyifang_product_scorer import score_jiuyifang_candidates

    guidance = diagnose_account_performance(_sample_payload())["next_batch_guidance"]
    assert "S3" in guidance["high_refund_skus"]
    cands = [
        {"sku": "S1", "title": "白鸭绒短款羽绒服", "category": "羽绒服",
         "price": 199, "commission_rate": 20, "resolution": "1080p"},
        {"sku": "S3", "title": "加绒短靴", "category": "女鞋",
         "price": 259, "commission_rate": 20, "resolution": "1080p"},
    ]
    ranked = score_jiuyifang_candidates(cands, guidance=guidance)
    by_sku = {r["sku"]: r for r in ranked}
    assert by_sku["S3"]["recommend"] is False, "高退款 SKU 必须被拦截"
    assert any("高退款" in b for b in by_sku["S3"]["block_reasons"])
    assert ranked[0]["sku"] == "S1", "反哺加码品类应排第一"


def test_render_markdown_report_sections():
    """Markdown 报告含核心指标 / 根因诊断 / 反哺建议三段。"""
    from src.tools.account_analytics_diagnostician import (
        diagnose_account_performance, render_markdown_report)
    md = render_markdown_report(diagnose_account_performance(_sample_payload()))
    assert "核心指标" in md and "根因诊断" in md and "next_batch_guidance" in md
    assert "零推流压流率" in md


def test_diagnostician_cli_writes_md_and_guidance():
    """CLI：--input / --out-md / --out-guidance。"""
    from src.tools.account_analytics_diagnostician import main
    with tempfile.TemporaryDirectory() as tmp:
        in_path = os.path.join(tmp, "in.json")
        with open(in_path, "w", encoding="utf-8") as f:
            json.dump(_sample_payload(), f, ensure_ascii=False)
        md_path = os.path.join(tmp, "report.md")
        g_path = os.path.join(tmp, "guidance.json")
        assert main(["--input", in_path, "--out-md", md_path,
                     "--out-guidance", g_path]) == 0
        assert os.path.isfile(md_path) and os.path.isfile(g_path)
        with open(g_path, "r", encoding="utf-8") as f:
            g = json.load(f)
        assert "boost_categories" in g


def test_diagnose_handles_empty_payload():
    """空输入不崩，指标全 0。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    r = diagnose_account_performance({})
    assert r["metrics"]["works"]["works_count"] == 0
    assert r["metrics"]["orders"]["orders_count"] == 0
    assert isinstance(r["diagnoses"], list)


# ---- 实盘收口：真实 schema 键名别名 + account_summary 兜底 + 订单价格回退 ----

def _real_world_payload() -> dict:
    """实盘 `2026-12-13_tangxiaomu_input.json` 风格：videos / jiuyifang_orders /
    audience_profile / account_summary，订单行无 `price` 字段。"""
    return {
        "videos": [
            {"title": "白鸭绒短款羽绒服", "sku": "S1", "category": "羽绒服",
             "plays": 12, "likes": 1, "comments": 0, "shares": 0,
             "saves": 0, "net_fans": 0},
            {"title": "羊毛针织毛衣", "sku": "S2", "category": "毛衣",
             "plays": 5000, "likes": 100, "comments": 20, "shares": 10,
             "saves": 30, "net_fans": 5},
        ],
        "jiuyifang_orders": [
            {"sku": "S1", "category": "羽绒服", "gmv": 199,
             "commission": 40, "status": "paid"},
            {"sku": "S3", "category": "女鞋", "pay_amount": 259,
             "commission": 0, "status": "refunded"},
            {"sku": "S3", "category": "女鞋", "pay_amount": 259,
             "commission": 0, "status": "refunded"},
        ],
        "audience_profile": {"age_over_50_ratio": 0.5, "female_ratio": 0.55,
                             "target_interest_ratio": 0.3,
                             "active_heavy_ratio": 0.3},
        "account_summary": {"bounce_2s_rate_7d": 0.55,
                            "completion_5s_rate_7d": 0.30,
                            "completion_rate_7d": 0.18,
                            "avg_watch_sec_7d": 7.5,
                            "engagement_rate_7d": 0.032},
    }


def test_diagnose_accepts_real_world_key_aliases():
    """实盘 schema 别名：videos / jiuyifang_orders / audience_profile 均被消费。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    r = diagnose_account_performance(_real_world_payload())
    wm = r["metrics"]["works"]
    om = r["metrics"]["orders"]
    assert wm["works_count"] == 2
    assert wm["zero_push_rate"] == pytest.approx(0.5)
    assert om["orders_count"] == 3
    assert om["refund_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert r["metrics"]["gpm"]["overall_gpm"] > 0
    assert r["metrics"]["fan"]["index"] > 0


def test_diagnose_account_summary_fallback_without_dilution():
    """逐作品缺失比率字段时回退 account_summary；部分提供时不被 0 稀释。"""
    from src.tools.account_analytics_diagnostician import (
        compute_works_metrics, diagnose_account_performance)

    # 全部缺失 → 回退 7 日均值
    r = diagnose_account_performance(_real_world_payload())
    wm = r["metrics"]["works"]
    assert wm["bounce_2s_rate_avg"] == pytest.approx(0.55)
    assert wm["completion_5s_rate_avg"] == pytest.approx(0.30)
    assert wm["completion_rate_avg"] == pytest.approx(0.18)
    assert wm["avg_watch_sec_avg"] == pytest.approx(7.5)

    # 部分作品提供 → 只对显式提供的求均值（不被缺失的 0 稀释）
    works = [{"plays": 100, "bounce_2s_rate": 0.6},
             {"plays": 100}]
    out = compute_works_metrics(works, {"bounce_2s_rate_7d": 0.2})
    assert out["bounce_2s_rate_avg"] == pytest.approx(0.6), \
        f"缺失字段不得被当 0 稀释: {out}"

    # 逐作品互动率合计全 0 → 保留账号级参考字段（不得覆盖已有结构）
    no_eng = [{"plays": 100}, {"plays": 200}]
    out2 = compute_works_metrics(no_eng, {"engagement_rate_7d": 0.032})
    assert all(v == 0 for v in out2["engagement_rates"].values())
    assert out2["account_engagement_rate"] == pytest.approx(0.032)
    # 逐作品互动率非 0 时不写参考字段（避免误导）
    with_eng = [{"plays": 100, "likes": 5}]
    assert "account_engagement_rate" not in compute_works_metrics(
        with_eng, {"engagement_rate_7d": 0.032})


def test_order_price_fallback_gmv_and_pay_amount():
    """订单无 `price` 时回退 gmv / pay_amount，价格带统计准确。"""
    from src.tools.account_analytics_diagnostician import (
        compute_gpm, compute_order_metrics)

    orders = _real_world_payload()["jiuyifang_orders"]
    om = compute_order_metrics(orders)
    assert "未知" not in om["by_price_band"], f"价格带不得全落未知: {om['by_price_band']}"
    assert "¥80-299" in om["by_price_band"]
    assert om["by_price_band"]["¥80-299"]["orders"] == 3

    gpm = compute_gpm(_real_world_payload()["videos"], orders)
    assert gpm["overall_gpm"] > 0
    # 订单侧价格带来自回退单价（作品侧无 price → 其播放量落「未知」带）
    assert "¥80-299" in gpm["by_price_band"], \
        f"订单侧价格带未按回退单价归类: {gpm['by_price_band']}"


def test_real_world_payload_guidance_closed_loop():
    """实盘 schema 产出的 guidance 字段正确（加码品类 / 高退款 SKU / 自然帧封面）。"""
    from src.tools.account_analytics_diagnostician import diagnose_account_performance
    g = diagnose_account_performance(_real_world_payload())["next_batch_guidance"]
    assert "羽绒服" in g["boost_categories"], f"高 GPM 品类应被加码: {g}"
    assert "S3" in g["high_refund_skus"], f"高退款 SKU 应被标记: {g}"
    assert g["recommended_cover_style"] == "clean_natural", \
        f"零推流命中应推荐自然帧封面: {g['recommended_cover_style']}"
    assert g["recommended_price_band"]["label"] == "¥80-299"
    assert g["hook_directives"] and g["tagging_directives"]


def test_verify_publish_copy_wires_five_dim_audit_and_pinned_comment():
    """publish 链路校验入口实际调用五维标签审计与置顶评论生成，违禁词 fail-closed 阻断。"""
    from scripts.douyin_scheduled_publisher import DouyinScheduledPublisher

    pub = DouyinScheduledPublisher.__new__(DouyinScheduledPublisher)
    pub.read_edittext_text = lambda: (
        "冬季上身版型显瘦又保暖，日常穿搭超省心 "
        "#唐小木 #雪地靴 #秋冬女生的年度风格穿搭 #女鞋穿搭"
    )
    rep = pub.verify_publish_copy_on_screen(
        min_hashtags=4,
        product_hint="CONCISETXM【唐小木】冬季长款厚底雪地靴",
        publish_time="11:45",
    )
    assert rep["passed"] is True
    assert rep["five_dim_audit"]["total_score"] >= 80
    assert "CONCISETXM" not in rep["pinned_comment"]
    assert "【唐小木】" not in rep["pinned_comment"]
    assert "身高+体重" in rep["pinned_comment"]

    # 违禁词（站外导流）注入 product_hint → fail-closed 阻断
    bad_rep = pub.verify_publish_copy_on_screen(
        min_hashtags=4,
        product_hint="雪地靴加微信领福利",
        publish_time="11:45",
    )
    assert bad_rep["passed"] is False
    assert bad_rep["pinned_comment"] == ""
    assert any("违禁词" in p for p in bad_rep["problems"])


def test_publish_assist_blocks_forbidden_pinned_comment(tmp_path, monkeypatch):
    """publish_assist 集成测试：命中置顶评论违禁词时 fail-closed 阻断并返回明确状态。"""
    from scripts.douyin_scheduled_publisher import DouyinScheduledPublisher

    pub = DouyinScheduledPublisher.__new__(DouyinScheduledPublisher)
    pub.serial = "mock-serial"
    pub.backend = "mock"
    pub.user_id = 999
    pub._backend = type("_B", (), {"close": lambda self: None})()
    pub.launch_cloned_douyin = lambda: None
    pub.check_quota_limit_on_screen = lambda _xml: None
    pub.dump_xml = lambda _name: "<hierarchy></hierarchy>"
    pub.read_edittext_text = lambda: ""
    pub.screencap = lambda out_png: str(out_png)
    pub.set_short_title = lambda _t: {"accepted": True, "violations": []}

    import subprocess

    video = tmp_path / "fixture.mp4"
    video.write_bytes(b"fixture")
    probe = subprocess.CompletedProcess(["ffprobe"], 0, '{"format":{"duration":"52"}}', "")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: probe)
    res_ok = pub.publish_assist(
        video=str(video),
        sku_id="",
        short_title="",
        product_title="CONCISETXM【唐小木】冬季长款厚底雪地靴",
        publish_mode="now",
        hashtag_count=0,
        auto_navigate=False,
        ignore_local_quota=True,
    )
    assert res_ok["status"] == "AWAITING_FINAL_CONFIRM"
    assert res_ok["five_dim_audit"]["total_score"] >= 0
    assert "身高+体重" in res_ok["pinned_comment"]
    assert "CONCISETXM" not in res_ok["pinned_comment"]

    res_bad = pub.publish_assist(
        video=str(video),
        sku_id="",
        short_title="",
        product_title="雪地靴加微信领福利",
        publish_mode="now",
        hashtag_count=0,
        auto_navigate=False,
        ignore_local_quota=True,
    )
    assert res_bad["status"] == "PINNED_COMMENT_FORBIDDEN"
    assert res_bad["final_publish_clicked"] is False


def test_jiuyifang_product_scorer_loads_utf8_bom_json(tmp_path):
    """Windows PowerShell 5.1 默认写入的 UTF-8 BOM JSON 文件可被 jiuyifang_product_scorer 正常加载。"""
    import json
    from src.tools import jiuyifang_product_scorer as scorer

    cand_path = tmp_path / "candidates_bom.json"
    guid_path = tmp_path / "guidance_bom.json"
    out_path = tmp_path / "scored_out.json"
    cand_path.write_text(
        json.dumps([{"sku": "YR26199", "title": "冬季加厚羽绒服", "price": 199}], ensure_ascii=False),
        encoding="utf-8-sig",
    )
    guid_path.write_text(
        json.dumps({"boost_categories": ["羽绒服"]}, ensure_ascii=False),
        encoding="utf-8-sig",
    )
    loaded = scorer._load_json(str(cand_path))
    assert isinstance(loaded, list) and loaded[0]["sku"] == "YR26199"
    rc = scorer.main([
        "--candidates", str(cand_path),
        "--guidance", str(guid_path),
        "--out", str(out_path),
    ])
    assert rc == 0
    assert out_path.exists()
