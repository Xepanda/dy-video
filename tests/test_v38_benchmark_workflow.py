#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
test_v38_benchmark_workflow.py - V3.8 竞品共同底层成功逻辑工作流单测
==================================================================
覆盖：
  1. `ass_subtitles.py`：动态 MarginV=420、最长词优先不重叠高亮、单行高亮上限 max_highlights_per_line=1；
  2. `video_overlays.py`：`generate_model_size_badge` 极简尺码角标生成与尺寸输出；
  3. `plan_compiler.py`：`packaging_mode=clean_highlight` / `live_minimal` / `standard` 兼容与显式贴纸覆写；
  4. `check_overlay_face_safety.py`：动态 `subtitles.margin_v`、`applied=False` 跳过与 `model_size_badge` 纳入压脸审计；
  5. `EditorialQcAuditor`：`PacingBreathingGate` 长短镜呼吸节奏与结尾决策推手审计；
  6. `competitor_playbooks.yaml` & `director_digest.py`：4 条标杆样本与 V3.8 预设自动匹配。
"""

import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.core.director_digest import load_competitor_guidelines, load_competitor_presets, match_competitor_preset
from src.core.plan_compiler import compile_v3_plan, resolve_packaging_config
from src.graphics.ass_subtitles import ASS_HL_YELLOW, generate_ass_subtitles, highlight_keywords_in_text
from src.graphics.video_overlays import generate_model_size_badge
from src.qc.editorial_qc import EditorialQcAuditor
from src.tools.check_overlay_face_safety import _collect_overlay_boxes


class TestV38BenchmarkWorkflow(unittest.TestCase):
    def test_ass_subtitles_longest_first_and_single_highlight_restraint(self):
        # 最长词优先，防止 "羊毛" 破坏 "100%绵羊毛" 的 ASS 标签
        txt = "这件是100%绵羊毛显瘦大衣，非常保暖"
        hl_one = highlight_keywords_in_text(txt, ["羊毛", "100%绵羊毛", "显瘦", "保暖"], max_highlights=1)
        self.assertEqual(hl_one.count(ASS_HL_YELLOW), 1)
        self.assertIn(f"{{\\c{ASS_HL_YELLOW}}}100%绵羊毛{{\\c&H00FFFFFF&}}", hl_one)

        with tempfile.TemporaryDirectory() as td:
            ass_p = os.path.join(td, "sub.ass")
            generate_ass_subtitles(
                [{"t_start": 0.0, "t_end": 2.0, "text": txt}],
                ass_p,
                keywords=["羊毛", "100%绵羊毛", "显瘦"],
                margin_v=420,
                font_size=46,
                max_highlights_per_line=1,
            )
            with open(ass_p, "r", encoding="utf-8-sig") as f:
                content = f.read()
            self.assertIn(",48,48,420,1", content)
            self.assertIn("Microsoft YaHei,46,", content)
            self.assertEqual(content.count(ASS_HL_YELLOW), 1)

    def test_model_size_badge_render_and_face_safety_boxes(self):
        with tempfile.TemporaryDirectory() as td:
            out_png = os.path.join(td, "badge.png")
            path, w, h = generate_model_size_badge(["试穿参考", "161CM/100斤", "试穿S码"], out_png)
            self.assertTrue(os.path.isfile(path))
            self.assertGreaterEqual(w, 140)
            self.assertGreaterEqual(h, 64)

        meta = {
            "platform_bar": {"applied": False, "suppressed_by_packaging": True},
            "hook_card": {"applied": False},
            "cta_badge": {"applied": False},
            "model_size_badge": {"applied": True, "x": 36, "y": 560, "w": 200, "h": 110},
            "subtitles": {"margin_v": 420},
            "sticker_events": [],
            "magnifier_events": [],
        }
        boxes = _collect_overlay_boxes(meta, 55.0)
        kinds = [b["kind"] for b in boxes]
        self.assertIn("model_size_badge", kinds)
        self.assertIn("subtitle_band", kinds)
        self.assertNotIn("hook_card", kinds)
        self.assertNotIn("cta", kinds)
        self.assertNotIn("platform_bar", kinds)
        sub_box = next(b["box"] for b in boxes if b["kind"] == "subtitle_band")
        self.assertEqual(sub_box[3], 1920 - 420 + 16)

    def test_plan_compiler_clean_highlight_and_legacy_standard(self):
        cands = [
            {
                "candidate_id": "c1",
                "source_id": "src_1",
                "source_file": "raw.mp4",
                "source_start_ms": 0,
                "source_end_ms": 3000,
                "text": "这件大衣版型非常显瘦。",
                "product_relation": "SAME_SKU",
            },
            {
                "candidate_id": "c2",
                "source_id": "src_1",
                "source_file": "raw.mp4",
                "source_start_ms": 10000,
                "source_end_ms": 18000,
                "text": "全羊毛面料软糯贴肤，小个子闭眼入。",
                "product_relation": "SAME_SKU",
            },
        ]
        scores = {"scores": [{"candidate_id": "c1", "narrative_role": "HOOK"}, {"candidate_id": "c2", "narrative_role": "FABRIC"}]}
        spec = {"project_id": "test", "product": {"name": "冬至一字口袋大衣"}, "options": {"highlight_keywords": ["羊毛"]}}

        # 1) clean_highlight 模式
        prop_clean = {
            "packaging_mode": "clean_highlight",
            "ordered_candidate_ids": ["c1", "c2"],
            "model_size_badge": ["试穿参考", "161CM/100斤", "试穿S码"],
            "clip_overrides": {"c2": {"sticker_text": "全羊毛"}},
        }
        plan_clean = compile_v3_plan(prop_clean, cands, scores, spec)
        self.assertEqual(plan_clean["packaging"]["mode"], "clean_highlight")
        self.assertFalse(plan_clean["packaging"]["platform_bar_enabled"])
        self.assertEqual(plan_clean["subtitles"]["margin_v"], 420)
        self.assertEqual(plan_clean["subtitles"]["max_highlights_per_line"], 1)
        self.assertEqual(plan_clean["clips"][0]["sticker_text"], "")
        self.assertEqual(plan_clean["clips"][1]["sticker_text"], "全羊毛")
        self.assertTrue(plan_clean["packaging"]["model_size_badge"]["enabled"])

        # 2) 旧提案缺省保持 standard 兼容
        prop_std = {"ordered_candidate_ids": ["c1", "c2"]}
        plan_std = compile_v3_plan(prop_std, cands, scores, spec)
        self.assertEqual(plan_std["packaging"]["mode"], "standard")
        self.assertTrue(plan_std["packaging"]["platform_bar_enabled"])
        self.assertEqual(plan_std["subtitles"]["margin_v"], 240)
        self.assertEqual(plan_std["subtitles"]["max_highlights_per_line"], 0)
        self.assertNotEqual(plan_std["clips"][0]["sticker_text"], "")

        # 3) 非法 mode 兜底为 standard
        self.assertEqual(resolve_packaging_config({"packaging_mode": "unknown_xyz"})["mode"], "standard")

    def test_editorial_qc_pacing_breathing_gate(self):
        auditor = EditorialQcAuditor(policy="strict")
        profile = {"sku_id": "DY26358", "selling_points": ["羊毛"]}

        # 哑铃式呼吸节奏 + 尺码/人群收口 -> PASS
        good_plan = {
            "clips": [
                {"id": "c01", "dur": 2.2, "product_relation": "SAME_SKU", "text": "全羊毛显瘦大衣上身绝了。"},
                {"id": "c02", "dur": 2.5, "product_relation": "SAME_SKU", "text": "正面侧面都非常轻盈。"},
                {"id": "c03", "dur": 9.8, "product_relation": "SAME_SKU", "text": "看一下肩线和后背非常皮贴骨，完全不显壮。"},
                {"id": "c04", "dur": 3.4, "product_relation": "SAME_SKU", "text": "黄黑皮和小个子闭眼入，S码穿到110斤。"},
            ],
            "subtitles": {"replacements": {}},
        }
        rep_good = auditor.audit_editorial_quality(good_plan, profile)
        gate_good = next(c for c in rep_good["checks"] if c["gate"] == "PacingBreathingGate")
        self.assertEqual(gate_good["status"], "AUTOMATED_PASS")

        # 均质平铺 + 无决策收口 -> WARN（不误判 BLOCK）
        flat_plan = {
            "clips": [
                {"id": f"c0{i}", "dur": 4.0, "product_relation": "SAME_SKU", "text": "全羊毛面料质感很好。"}
                for i in range(1, 6)
            ],
            "subtitles": {"replacements": {}},
        }
        rep_flat = auditor.audit_editorial_quality(flat_plan, profile)
        self.assertTrue(rep_flat["passed"])
        gate_flat = next(c for c in rep_flat["checks"] if c["gate"] == "PacingBreathingGate")
        self.assertEqual(gate_flat["status"], "WARN")
        self.assertIn("均质平铺", gate_flat["detail"])

    def test_playbooks_and_preset_matching(self):
        presets = load_competitor_presets()
        self.assertIn("lcut_atmosphere_highlight", presets)
        self.assertIn("live_hardcut_multicolor_proof", presets)
        guidelines = load_competitor_guidelines()
        self.assertGreaterEqual(len(guidelines), 6)

        coat_match = match_competitor_preset({"name": "冬至一字口袋大衣", "category": "女装/大衣外套", "material": "绵羊毛"})
        self.assertIsNotNone(coat_match)
        self.assertEqual(coat_match["preset_id"], "lcut_atmosphere_highlight")

        down_match = match_competitor_preset({"name": "招财鹅95白鹅绒羽绒服", "category": "女装/羽绒服"})
        self.assertIsNotNone(down_match)
        self.assertEqual(down_match["preset_id"], "live_hardcut_multicolor_proof")

    def test_p1_p2_review_hardening_cases(self):
        from src.agent.decision_gateway import DecisionGateway

        # 1. validate_hook_card 放行 enabled=False（即使 y 越界也不报错）
        gw = DecisionGateway()
        ok_dis, viols_dis = gw.validate_hook_card({"hook_card": {"enabled": False, "y": 999}})
        self.assertTrue(ok_dis)
        self.assertEqual(viols_dis, [])

        # 2. ASS 特殊字符清理（防换行和花括号标签注入）
        san = highlight_keywords_in_text("这件{\\b1}羊毛\n大衣很显瘦", ["羊毛"], max_highlights=1)
        self.assertNotIn("\n", san)
        self.assertNotIn("\\b1", san)
        self.assertEqual(san.count(ASS_HL_YELLOW), 1)

        # 3. model_size_badge 非列表 lines 绝不逐字拆开；长文本自动缩字号不报错
        cfg_bad = resolve_packaging_config({"packaging_mode": "live_minimal", "model_size_badge": {"lines": "S码"}})
        self.assertFalse(cfg_bad["model_size_badge"]["enabled"])
        with tempfile.TemporaryDirectory() as td:
            p, w, h = generate_model_size_badge(["试穿参考身高体重说明十六字长文案"], os.path.join(td, "long.png"))
            self.assertTrue(os.path.isfile(p))
            self.assertLessEqual(w, 320)

        # 4. PacingBreathingGate 消费 subtitle_replacements（必演入 -> 闭眼入）
        auditor = EditorialQcAuditor(policy="strict")
        plan_repl = {
            "clips": [
                {"id": "c01", "dur": 2.0, "product_relation": "SAME_SKU", "text": "全羊毛大衣上身非常轻。"},
                {"id": "c02", "dur": 8.5, "product_relation": "SAME_SKU", "text": "肩线皮贴骨完全不臃肿。"},
                {"id": "c03", "dur": 2.5, "product_relation": "SAME_SKU", "text": "姐妹们放心必演入。"},
            ],
            "subtitles": {"replacements": {"必演入": "闭眼入"}},
        }
        rep = auditor.audit_editorial_quality(plan_repl, {"sku_id": "T1", "selling_points": ["羊毛"]})
        pg = next(c for c in rep["checks"] if c["gate"] == "PacingBreathingGate")
        self.assertEqual(pg["status"], "AUTOMATED_PASS")
        self.assertTrue(pg["metrics"]["has_closing_cue"])

        # 5. plain 模式关闭文字层时不校验 subtitle_band
        boxes_plain = _collect_overlay_boxes({"text_layers_enabled": False, "hook_card": {"applied": False}, "cta_badge": {"applied": False}}, 50.0)
        self.assertEqual(boxes_plain, [])


if __name__ == "__main__":
    unittest.main()
