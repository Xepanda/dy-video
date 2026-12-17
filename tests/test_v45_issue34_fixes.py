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

    # 静音素材测量为 -inf 时必须降级单遍模式，不得把 -inf 传进 loudnorm 导致 ffmpeg 报错
    silent = build_loudnorm_audio_spec(
        {"input_i": "-inf", "input_tp": "-inf", "input_lra": "0.0",
         "input_thresh": "-inf", "target_offset": "0.0"},
        target_lufs=-10.5,
        tp_max=-0.5,
    )
    assert silent["measured_valid"] is False
    assert "measured_I=" not in silent["loudnorm_params"]

    # 末端限幅必须留足 AAC 编码过冲余量（-0.5 dBTP 目标 → 实测 limit 0.668）
    assert spec["limiter_limit"] == pytest.approx(0.668, abs=0.002)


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


def test_preview_select_skips_checked_and_enforces_two_axis_bounds():
    """P1 回归：已勾选节点不得返回（防反选），横向越界节点不得返回。"""
    pub = DouyinScheduledPublisher.__new__(DouyinScheduledPublisher)
    pub._ocr_scan_items = lambda _shot: []

    checked_xml = (
        '<hierarchy><node text="选择" checked="true" bounds="[100,2100][200,2200]" /></hierarchy>'
    )
    assert pub._find_preview_select_node(checked_xml, shot_name="t.png") is None

    right_side_xml = (
        '<hierarchy><node text="选择" bounds="[800,2100][900,2200]" /></hierarchy>'
    )
    assert pub._find_preview_select_node(right_side_xml, shot_name="t.png") is None

    ok_xml = '<hierarchy><node text="选择" bounds="[100,2100][200,2200]" /></hierarchy>'
    node = pub._find_preview_select_node(ok_xml, shot_name="t.png")
    assert node is not None and node["center_xy"] == [150, 2150]

    assert pub._preview_selection_state(checked_xml) == "selected"
    assert pub._preview_selection_state(ok_xml) == "unselected"
    assert pub._preview_selection_state("<hierarchy><node text='下一步' bounds='[1,1][2,2]' /></hierarchy>") == "unknown"


def test_preview_unknown_selection_state_stops_safely_after_two_next():
    """P1 回归：勾选状态未知时不得盲点「选择」反选；连续两次「下一步」仍停留必须安全停止。"""
    pub = DouyinScheduledPublisher.__new__(DouyinScheduledPublisher)
    pub.user_id = 999
    tapped = []
    pub.tap = lambda x, y, wait=0.0: tapped.append((x, y))
    pub._human_pause = lambda r: None
    pub.check_human_verification_on_screen = lambda *a, **k: None
    preview_xml = (
        '<hierarchy><node text="剪辑" bounds="[900,400][1000,460]" />'
        '<node text="下一步" bounds="[820,2100][1040,2220]" /></hierarchy>'
    )
    pub.dump_xml = lambda _name: preview_xml
    pub._ocr_scan_items = lambda _shot: []
    with pytest.raises(RuntimeError) as ctx:
        pub.navigate_to_publish_page(
            entry_mode="home_shoot", step_timeout_sec=5.0, pause_range=(0.0, 0.0)
        )
    assert "PREVIEW_SELECT_STATE_UNKNOWN" in str(ctx.value)
    assert sum(1 for _x, y in tapped if y == 2160) == 2, f"只允许点两次「下一步」: {tapped}"
    assert not any(y == 2150 for _x, y in tapped), "状态未知时不得盲点「选择」"


def test_workbench_reset_to_top_does_not_stop_on_fixed_header():
    """P2 回归：固定顶栏文案始终存在，不得据此跳过下拉（此前零次滑动）。"""
    col = JiuyifangCollector.__new__(JiuyifangCollector)
    swipes = []
    col.adb = SimpleNamespace(
        screen_w=1080,
        screen_h=2340,
        human_swipe=lambda x1, y1, x2, y2, **kw: swipes.append((y1, y2)),
    )
    fixed_header_boxes = [
        _mk_box("工作台", 40, 60, 200, 120),
        _mk_box("搜索商品", 100, 250, 400, 310),
        _mk_box("底部商品 Z99999", 100, 1400, 600, 1460),
    ]
    col._capture_and_scan = lambda _name: ("shot.png", fixed_header_boxes)
    col._reset_workbench_to_top(fixed_header_boxes, normalized_target="S26793", max_pulldowns=3)
    assert len(swipes) >= 1, "固定标题不能作为已在顶部的证据"
    assert len(swipes) <= 2, "两屏一致后应判定到顶停止"


def test_ordered_livestream_buttons_dedup_preferred_so_retry_uses_other_scene():
    """P1 回归：推荐场次置首后索引 0/1 指向不同场次，重试不会重复同一场。"""
    col = JiuyifangCollector.__new__(JiuyifangCollector)
    boxes = [
        _mk_box("主号第1场 12-16", 80, 600, 500, 650),
        _mk_box("去剪辑", 820, 600, 980, 650),
        _mk_box("推荐剪辑", 80, 960, 260, 1010),
        _mk_box("去剪辑", 820, 980, 980, 1030),
    ]
    btns = [b for b in boxes if b.text == "去剪辑"]
    ordered = col._ordered_livestream_buttons(boxes, btns)
    assert len(ordered) == 2
    assert (ordered[0].cx, ordered[0].cy) != (ordered[1].cx, ordered[1].cy)
    assert ordered[0].cy == 1005, "推荐场次必须置首"
    assert ordered[1].cy == 625


def test_loudness_closed_loop_reaches_target_within_tolerance(tmp_path):
    """Item 6 回归：高瞬态合成音频经真实 ffmpeg 响度闭环后落入 -10.5±1.5 LUFS 且 TP ≤ -0.5。"""
    import math
    import random
    import struct
    import subprocess
    import wave
    from src.core.video_assembler import (
        build_loudness_correction_filter,
        measure_ebur128_loudness,
    )

    wav = tmp_path / "hi_tp.wav"
    random.seed(7)
    sr, dur = 48000, 6.0
    frames = bytearray()
    for i in range(int(sr * dur)):
        t = i / sr
        env = 0.55 + 0.45 * math.sin(2 * math.pi * 3.1 * t)
        v = random.uniform(-1, 1) * 0.12 * env
        ph = t % 0.37
        if ph < 0.025:
            v += random.uniform(-1, 1) * 0.55 * (1 - ph / 0.025)
        s = int(max(-1.0, min(1.0, v)) * 32767)
        frames += struct.pack("<hh", s, s)
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))

    pre = tmp_path / "pre.wav"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-y", "-i", str(wav), "-filter_complex",
        "[0:a]alimiter=limit=0.794:level=false,"
        "loudnorm=I=-10.0:TP=-0.5:LRA=11:linear=false[aloud];"
        "[aloud]alimiter=limit=0.851:level=false[a]",
        "-map", "[a]", "-c:a", "pcm_s16le", str(pre),
    ], capture_output=True, check=True)
    m0 = measure_ebur128_loudness(str(pre))
    assert m0["integrated_lufs"] is not None and m0["true_peak_dbtp"] is not None

    cur = pre
    for i in range(1, 4):
        m = measure_ebur128_loudness(str(cur))
        delta = -10.5 - float(m["integrated_lufs"])
        if abs(delta) <= 0.5:
            break
        nxt = tmp_path / f"fix{i}.wav"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-y", "-i", str(cur),
            "-af", build_loudness_correction_filter(delta, -0.5),
            "-c:a", "pcm_s16le", str(nxt),
        ], capture_output=True, check=True)
        cur = nxt
    final = measure_ebur128_loudness(str(cur))
    assert abs(final["integrated_lufs"] + 10.5) <= 1.5, f"闭环后响度仍偏离目标: {final}"
    assert final["true_peak_dbtp"] <= -0.5 + 0.05, f"真峰值超上限: {final}"


def test_collect_stops_after_two_mismatched_livestreams():
    from unittest.mock import Mock
    from scripts.jiuyifang_collector import CollectorError

    col = JiuyifangCollector.__new__(JiuyifangCollector)
    col.adb = SimpleNamespace(screen_w=1080, screen_h=2340, human_tap=Mock())
    buttons = [_mk_box("去剪辑", 800, y, 950, y + 60) for y in (1300, 1600, 1900)]
    col.ensure_workbench_with_materials = lambda: buttons
    col._capture_and_scan = lambda tag: (None, buttons)
    col._collect_after_entering_livestream = Mock(side_effect=[{"dest_dir": "one"}, {"dest_dir": "two"}])
    col._run_category_precheck = Mock(return_value={"aligned": False, "recommend_next_livestream": True})
    col._persist_category_check = Mock()
    with pytest.raises(CollectorError, match="品类不一致"):
        col.collect_from_workbench(skip_showcase=True)
    assert [c.kwargs["folder_prefix"] for c in col._collect_after_entering_livestream.call_args_list] == [
        "jiuyifang_", "jiuyifang_L2_"]
    assert [c.args[0] for c in col._persist_category_check.call_args_list] == ["one", "two"]


@pytest.mark.parametrize("existing", [False, True])
def test_assemble_stops_after_three_failed_corrections(tmp_path, monkeypatch, existing):
    import hashlib
    import json
    from src.runtime.stages.render import stage_render
    import subprocess
    from unittest.mock import Mock
    from src.core import video_assembler as va

    src = str(tmp_path / "source.mp4")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=360x640:d=3",
                    "-f", "lavfi", "-i", "sine=duration=3", "-c:v", "libx264", "-c:a", "aac", src],
                   check=True)
    measure = Mock(return_value={"integrated_lufs": -15.0, "true_peak_dbtp": -0.1})
    monkeypatch.setattr(va, "measure_ebur128_loudness", measure)
    plan = {"project_id": "offline", "raw_video_path": src,
            "clips": [{"id": "c01", "st": 0., "end": 3., "dur": 3., "source_file": src,
                       "desc": "测试", "text": "测试", "zoom": 1., "effect": "none"}],
            "subtitles": {"keywords": [], "replacements": {}},
            "packaging": {"hook_card_enabled": False, "cta_enabled": False, "platform_bar_enabled": False}}
    work = tmp_path / "work" / "run_test"
    output = tmp_path / "output" / "run_test"
    work.mkdir(parents=True)
    output.mkdir(parents=True)
    final = output / "final.mp4"
    original = (tmp_path / "source.mp4").read_bytes()
    if existing:
        final.write_bytes(original)
    plan["clips"][0]["source_id"] = "s1"
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    files = {
        "validated_plan": plan,
        "plan_audit": {"audit_status": "APPROVED", "passed": True, "validated_plan_hash": digest},
        "run_context": {"run_id": "run_test", "output_dir": str(output)},
        "spec_snapshot": {"product": {}, "options": {}},
        "input_manifest": {"source_videos": [{"source_id": "s1", "path": src,
                                               "sha256": hashlib.sha256(original).hexdigest()}]},
    }
    for name, data in files.items():
        (work / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RuntimeError, match="FFmpeg 渲染合成失败.*三轮响度校正"):
        stage_render(str(work))
    assert measure.call_count == 4
    assert not list(output.glob("temp_final*"))
    assert not (output / "render_manifest.json").exists()
    assert not (work / "violation_handling_report.json").exists()
    if existing:
        assert final.read_bytes() == original
    else:
        assert not final.exists()


def test_retry_same_sku_uses_only_current_downloads(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from unittest.mock import Mock
    from scripts import jiuyifang_collector as jc
    from src.core.project_context import InputManifest, ProjectPaths

    col = JiuyifangCollector.__new__(JiuyifangCollector)
    col.fetch_product_info = False
    col.adb = Mock()
    col._capture_and_scan = lambda tag: (None, [])
    monkeypatch.setattr(jc, "detect_screen_state", lambda boxes: "CLIP_EDITOR")
    monkeypatch.setattr(jc, "parse_time_segments", lambda boxes: [SimpleNamespace(label="1", cx=1, cy=2)])
    monkeypatch.setattr(jc, "parse_product_title_and_sku", lambda boxes: ("商品", "S12345"))
    monkeypatch.setattr(jc, "select_segments_for_pills", lambda *args: [0])
    monkeypatch.setattr(jc, "ffprobe_verify", lambda path: {})
    engine = Mock()
    engine.transcribe_video.return_value = []
    monkeypatch.setitem(sys.modules, "src.core.asr_engine", SimpleNamespace(AsrEngine=lambda: engine))
    base = tmp_path / "jiuyifang_S12345"
    base.mkdir()
    old = base / "old_wrong.mp4"
    old.write_bytes(b"x" * 100001)
    (base / "asr_first60_cache.json").write_text("old")

    def download(pill, dest_dir, **kwargs):
        current = Path(dest_dir) / "new_current.mp4"
        current.write_bytes(b"y" * 100001)
        (current.parent / "a_unlisted.mp4").write_bytes(b"x" * 100001)
        return {"local_path": str(current)}

    col.download_single_segment_from_clip_editor = download
    attempts = [col.collect_from_clip_editor(str(base)) for _ in range(2)]
    assert len({str(base), *(r["dest_dir"] for r in attempts)}) == 3
    for result in attempts:
        current = str(Path(result["dest_dir"]) / "new_current.mp4")
        assert result["videos"] == [current]
        spec = json.loads(Path(result["spec_path"]).read_text("utf-8"))
        assert spec["raw_video_path"] == current
        assert spec["raw_video_paths"] == [current]
        paths = ProjectPaths(result["dest_dir"], materials_dir=result["dest_dir"])
        manifest = InputManifest(paths).scan_and_resolve(explicit_video_paths=spec["raw_video_paths"])
        assert [video["path"] for video in manifest["source_videos"]] == [current]
        meta = json.loads(Path(result["meta_path"]).read_text("utf-8"))
        assert meta["all_local_videos"] == [current]
        assert [clip["local_path"] for clip in meta["downloaded_clips"]] == [current]
        col._run_category_precheck(result["dest_dir"], "商品", result["downloaded_clips"])
        assert engine.transcribe_video.call_args.args == (current,)
        assert Path(engine.transcribe_video.call_args.kwargs["cache_json_path"]).parent == Path(current).parent
    assert old.read_bytes() == b"x" * 100001


def test_invalid_download_manifest_never_falls_back_to_directory(tmp_path):
    from scripts.jiuyifang_collector import CollectorError

    col = JiuyifangCollector.__new__(JiuyifangCollector)
    col.fetch_product_info = False
    old = tmp_path / "old_wrong.mp4"
    old.write_bytes(b"x" * 100001)
    invalid = tmp_path / "invalid.mp4"
    invalid.write_bytes(b"broken")
    for clips in ([], [{}], [{"local_path": str(invalid)}], [{"local_path": str(tmp_path / "missing.mp4")}],
                  [{"local_path": str(old), "skipped": True}]):
        with pytest.raises(CollectorError):
            col._finalize_project_dir(dest_dir=str(tmp_path), product_name="商品", sku_id="S12345",
                                      product_url=None, added_to_showcase=False, available_segments=[],
                                      downloaded_clips=clips)
    assert not (tmp_path / "job_spec.json").exists()
