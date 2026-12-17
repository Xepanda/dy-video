#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Issue #34 全部日常运行缺陷修复离线回归单测。"""

import os
import sys
from types import SimpleNamespace
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts.douyin_scheduled_publisher import DouyinScheduledPublisher
from scripts.jiuyifang_collector import (
    JiuyifangCollector,
    OcrBox,
    assess_asr_category_alignment,
    pick_preferred_livestream_button,
)
from src.core.video_assembler import build_loudnorm_audio_spec


def test_loudnorm_dynamic_high_tp_adds_prelimiter_and_compensation():
    """Issue #34 Item 3：B0807_v3 高瞬态峰值（I=-15.99, TP=+0.32）触发前置削峰与 +0.5 LU 欠补补偿。"""
    spec = build_loudnorm_audio_spec(
        {"input_i": "-15.99", "input_tp": "0.32", "input_lra": "7.50",
         "input_thresh": "-26.2", "target_offset": "0.1"},
        target_lufs=-10.5,
        tp_max=-0.5,
    )
    assert spec["linear_safe"] is False
    assert spec["pre_filter"].startswith("alimiter=limit=0.794")
    assert spec["effective_target_lufs"] == pytest.approx(-10.0)
    assert "linear=false" in spec["loudnorm_params"]
    assert "measured_TP=" not in spec["loudnorm_params"]

    # 低峰值素材仍保持纯增益 linear=true，不加前置削峰
    lin = build_loudnorm_audio_spec(
        {"input_i": "-14.0", "input_tp": "-5.0", "input_lra": "4.0",
         "input_thresh": "-24.0", "target_offset": "0.0"},
        target_lufs=-10.5,
        tp_max=-0.5,
    )
    assert lin["linear_safe"] is True
    assert lin["pre_filter"] == ""
    assert "linear=true" in lin["loudnorm_params"]


def test_cleanup_remote_batch_uses_android13_flat_per_file_commands():
    """Issue #34 Item 5B：Android 13 mksh 不再使用脆弱嵌套子 shell，改逐文件校验删除。"""
    pub = DouyinScheduledPublisher.__new__(DouyinScheduledPublisher)
    cmds = []

    def fake_adb(*args, **kwargs):
        cmds.append(args)
        return SimpleNamespace(returncode=0, stdout="PRESENT\n", stderr="")

    pub.adb = fake_adb
    video_p, cover_p = pub.cleanup_remote_batch("20261217-0123456789abcdef0123456789abcdef")
    assert video_p.endswith(".mp4") and cover_p.endswith(".jpg")
    shell_cmds = [a[1] for a in cmds if a and a[0] == "shell" and len(a) == 2]
    assert len(shell_cmds) == 3  # 1 dir check + 2 per-file checks
    assert all("(" not in c and ")" not in c for c in shell_cmds)
    assert any(video_p in c and "rm -f --" in c for c in shell_cmds)
    assert any(cover_p in c and "rm -f --" in c for c in shell_cmds)


def test_preview_select_retriggered_when_next_is_greyed_out():
    """Issue #34 Item 1：预览页若「下一步」灰显无效，自动识别左下角 `○ 选择` 先勾选再点下一步。"""
    pub = DouyinScheduledPublisher.__new__(DouyinScheduledPublisher)
    pub.user_id = 999
    tapped = []
    pub.tap = lambda x, y, wait=0.0: tapped.append((x, y))
    pub._human_pause = lambda r: None
    pub.check_human_verification_on_screen = lambda *a, **k: None

    # Frame 0: preview page where XML has no 选择, OCR finds ○ 选择 -> TAP_PREVIEW_SELECT
    # Frame 1: preview page after 选择 -> TAP_UNKNOWN_NEXT
    # Frame 2: lands on PUBLISH_PAGE
    xml_preview = '<hierarchy><node text="下一步" bounds="[860,2180][1040,2260]" /></hierarchy>'
    xml_publish = '<hierarchy><node text="发作品" bounds="[700,2180][1040,2280]" /><node text="添加作品描述" bounds="[40,400][800,500]" /></hierarchy>'
    xmls = [xml_preview, xml_preview, xml_publish]
    idx = {"i": 0}

    def fake_dump(_name):
        i = min(idx["i"], len(xmls) - 1)
        idx["i"] += 1
        return xmls[i]

    def fake_ocr(_shot):
        return [
            ("○ 选择", 0.95, (72, 2190, 172, 2246)),
            ("下一步", 0.98, (860, 2180, 1040, 2260)),
        ]

    pub.dump_xml = fake_dump
    pub._ocr_scan_items = fake_ocr
    res = pub.navigate_to_publish_page(
        entry_mode="home_shoot",
        step_timeout_sec=5.0,
        pause_range=(0.0, 0.0),
    )
    assert res["screen"] == "PUBLISH_PAGE"
    assert res["steps"] == ["TAP_PREVIEW_SELECT", "TAP_UNKNOWN_NEXT"]
    assert (122, 2218) in tapped


def _mk_box(text: str, x1: int, y1: int, x2: int, y2: int, score: float = 0.95) -> OcrBox:
    return OcrBox(
        text=text,
        cx=(x1 + x2) // 2,
        cy=(y1 + y2) // 2,
        x1=x1,
        y1=y1,
        x2=x2,
        y2=y2,
        score=score,
    )


def test_workbench_reset_to_top_recovers_scrolled_sku():
    """Issue #34 Item 2：工作台停在底部时先回顶扫出顶部 SKU，不再直接漏检。"""
    col = JiuyifangCollector.__new__(JiuyifangCollector)
    swipes = []
    col.adb = SimpleNamespace(
        screen_w=1080,
        screen_h=2340,
        human_swipe=lambda x1, y1, x2, y2, **kw: swipes.append((y1, y2, kw.get("label"))),
    )
    bottom_boxes = [
        _mk_box("底部商品 Z99999", 100, 1400, 600, 1460),
        _mk_box("去剪辑", 820, 1520, 980, 1580),
    ]
    top_boxes = [
        _mk_box("搜索商品名称", 100, 280, 600, 340),
        _mk_box("三针绞花毛衣 S26793", 100, 1300, 650, 1360),
        _mk_box("去剪辑", 820, 1420, 980, 1480),
    ]
    col._capture_and_scan = lambda _name: ("shot.png", top_boxes)

    boxes_out, hit = col._reset_workbench_to_top(bottom_boxes, normalized_target="S26793")
    assert swipes, "停在底部时必须执行下滑回顶"
    assert swipes[0][0] < swipes[0][1]  # downward swipe (pull to top)
    assert hit is not None and hit.cy == 1450


def test_preferred_livestream_and_asr_category_alignment_detect_sidekick():
    """Issue #34 Item 5A：优先「推荐剪辑」场次 + 前 60s ASR 串款配角自动预警。"""
    boxes = [
        _mk_box("主号第1场 12-16", 80, 600, 500, 650),
        _mk_box("去下载", 820, 600, 980, 650),
        _mk_box("推荐剪辑", 80, 960, 260, 1010),
        _mk_box("去下载", 820, 980, 980, 1030),
    ]
    btn = pick_preferred_livestream_button(boxes)
    assert btn is not None and btn.cy == 1005

    # 目标是毛衣 S26793，但前 60s 全程在讲粉色羽绒服/鹅绒/毛领 → 判为串款建议切第 2 场
    sidekick_segs = [
        {"start": 5.0, "text": "这件粉色羽绒服充绒超足，95白鹅绒大毛领特别保暖"},
        {"start": 25.0, "text": "羽绒服毛领可以拆卸，里面顺便搭了一件内搭"},
    ]
    chk = assess_asr_category_alignment(sidekick_segs, "三针绞花毛衣 S26793")
    assert chk["target_category"] == "毛衣针织"
    assert chk["aligned"] is False
    assert chk["dominant_other_category"] == "羽绒服"
    assert chk["recommend_next_livestream"] is True

    # 正常主讲毛衣 → 通过
    ok_segs = [
        {"start": 5.0, "text": "这件三针绞花毛衣针织特别软糯，单穿叠穿都好看"},
        {"start": 20.0, "text": "毛衣版型显瘦不扎人，针织走线很密实"},
    ]
    chk_ok = assess_asr_category_alignment(ok_segs, "三针绞花毛衣 S26793")
    assert chk_ok["aligned"] is True
    assert chk_ok["recommend_next_livestream"] is False
