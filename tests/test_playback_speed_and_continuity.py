# -*- coding: utf-8 -*-
"""
tests/test_playback_speed_and_continuity.py
默认 1.15x 播放倍速与连续口播段无缝合并单元测试（离线、零 FFmpeg 执行）。
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.core.plan_compiler import (
    compile_v3_plan,
    merge_contiguous_clips,
    resolve_playback_speed,
)
from src.core.video_assembler import build_clip_filter
from src.tools import feature_flags as ff


class TestPlaybackSpeedAndContinuity(unittest.TestCase):
    def test_default_speech_rate_is_115(self) -> None:
        res = ff.resolve({"options": {}})
        self.assertEqual(res["values"]["speech_rate"], "1.15")
        derived = ff.apply({}, {"options": {}})
        self.assertAlmostEqual(derived["video"]["playback_speed"], 1.15)
        self.assertAlmostEqual(resolve_playback_speed({}, {}, derived), 1.15)

    def test_build_clip_filter_injects_setpts_for_speedup(self) -> None:
        f10 = build_clip_filter({"zoom": 1.0, "effect": "none"}, {}, playback_speed=1.0)
        self.assertNotIn("/1.0", f10)
        f115 = build_clip_filter({"zoom": 1.0, "effect": "none"}, {}, playback_speed=1.15)
        self.assertIn("setpts=(PTS-STARTPTS)/1.1500,fps=60", f115)

    def test_merge_contiguous_same_source_clips_reduces_seams(self) -> None:
        clips = [
            {
                "id": "c01_fit",
                "candidate_id": "a",
                "source_file": "v1.mp4",
                "st": 134.19,
                "end": 139.92,
                "dur": 5.73,
                "source_start_ms": 134190,
                "source_end_ms": 139920,
                "category": "fit",
                "effect": "none",
                "zoom": 1.0,
                "text": "两个尺码S穿到110斤",
                "sticker_text": "尺码与版型",
            },
            {
                "id": "c02_fit",
                "candidate_id": "b",
                "source_file": "v1.mp4",
                "st": 139.92,
                "end": 144.94,
                "dur": 5.02,
                "source_start_ms": 139920,
                "source_end_ms": 144940,
                "category": "fit",
                "effect": "none",
                "zoom": 1.0,
                "text": "而且它下摆是自带收口的",
                "sticker_text": "尺码与版型",
            },
            {
                "id": "c03_closing",
                "candidate_id": "c",
                "source_file": "v1.mp4",
                "st": 827.55,
                "end": 831.23,
                "dur": 3.68,
                "source_start_ms": 827550,
                "source_end_ms": 831230,
                "category": "decision_closing",
                "effect": "none",
                "zoom": 1.0,
                "text": "这个扣子做的真的恰到好处",
                "sticker_text": "精致肩扣",
            },
        ]
        merged = merge_contiguous_clips(clips, max_gap_sec=1.2)
        self.assertEqual(len(merged), 2)
        self.assertAlmostEqual(merged[0]["st"], 134.19)
        self.assertAlmostEqual(merged[0]["end"], 144.94)
        self.assertAlmostEqual(merged[0]["dur"], 10.75)
        self.assertEqual(merged[0]["merged_candidate_ids"], ["a", "b"])
        self.assertIn("下摆是自带收口", merged[0]["text"])

    def test_compile_v3_plan_scales_total_expected_duration(self) -> None:
        cands = [
            {
                "candidate_id": "c1",
                "source_file": "raw.mp4",
                "source_id": "src_01",
                "source_start_ms": 0,
                "source_end_ms": 34500,
                "text": "开场完整讲解",
                "product_relation": "SAME_SKU",
            },
            {
                "candidate_id": "c2",
                "source_file": "raw.mp4",
                "source_id": "src_01",
                "source_start_ms": 100000,
                "source_end_ms": 134500,
                "text": "结尾完整讲解",
                "product_relation": "SAME_SKU",
            },
        ]
        proposal = {
            "proposal_id": "p1",
            "ordered_candidate_ids": ["c1", "c2"],
            "playback_speed": 1.15,
        }
        plan = compile_v3_plan(
            proposal=proposal,
            candidates=cands,
            scores={"scores": []},
            spec_data={"project_id": "demo", "options": {}},
            constraints={"video": {"playback_speed": 1.15}},
        )
        self.assertAlmostEqual(plan["playback_speed"], 1.15)
        self.assertAlmostEqual(plan["raw_total_duration"], 69.0)
        self.assertAlmostEqual(plan["total_expected_duration"], 60.0)


if __name__ == "__main__":
    unittest.main()
