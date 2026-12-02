#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
test_v36_agent_workflow_upgrades.py - V3.6 Agent 主导工作流原子工具与硬门禁单测
=============================================================================
覆盖：
  1. `asr_subtitle_auditor.py`：同音错字拦截、过场废话拦截、悬空句末检测、校对后放行；
  2. `EditorialQcAuditor`：`SubtitleProofreadGate` (BLOCK) 与 `LanguageIntegrityGate` (悬空尾词)；
  3. `_derive_hook_text`：防商品标题半词截断（≤16 字完整保留）；
  4. `jiuyifang_collector.py`：多账号标签识别、OCR 空格拆断 SKU 修复、`--segments auto`、拷贝后手机安全清理校验；
  5. `daily_excel_ledger.py`：Excel 台账自动创建、幂等更新、同 SKU 多条视频独立成行与历史查询。
"""

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from scripts.jiuyifang_collector import (
    OcrBox,
    SegmentPill,
    detect_live_account_tabs,
    parse_product_title_and_sku,
    select_segments_for_pills,
    verify_copied_phone_files,
)
from src.qc.editorial_qc import EditorialQcAuditor
from src.tools.asr_subtitle_auditor import audit_clips_speech_and_subtitles, audit_run_subtitles
from src.tools.build_plan import _derive_hook_text
from src.tools.daily_excel_ledger import (
    append_product_record,
    query_ledger_records,
)


class TestV36AgentWorkflowUpgrades(unittest.TestCase):
    def test_asr_auditor_catches_real_typos_fillers_and_dangling_tails(self):
        bad_clips = [
            {"id": "c01", "text": "而且我的泪里非常软，多天的外套都要穿它"},
            {"id": "c02", "text": "拉茫茫明天，宝贝们都是奥毛的"},
            {"id": "c03", "text": "我们就过了，把那个外套拿下吧"},
            {"id": "c04", "text": "这件版型非常显瘦但是"},
        ]
        res = audit_clips_speech_and_subtitles(bad_clips, strict_completeness=True)
        self.assertFalse(res["passed"])
        types = {b["type"] for b in res["block_issues"]}
        self.assertIn("ASR_TYPO_UNPROOFREAD", types)
        self.assertIn("OFF_PRODUCT_FILLER", types)
        self.assertIn("DANGLING_SENTENCE_TAIL", types)
        self.assertEqual(res["suggested_subtitle_replacements"].get("泪里"), "内里")
        self.assertEqual(res["suggested_subtitle_replacements"].get("奥毛"), "澳毛")
        self.assertEqual(res["suggested_subtitle_replacements"].get("多天的"), "冬天的")

    def test_asr_auditor_passes_after_agent_proofreading(self):
        clips = [
            {"id": "c01", "text": "而且我的泪里非常软，多天的外套都要穿它。"},
            {"id": "c02", "text": "宝贝们都是奥毛的，版型很显瘦。"},
        ]
        repls = {"泪里": "内里", "多天的": "冬天的", "奥毛": "澳毛"}
        res = audit_clips_speech_and_subtitles(clips, subtitle_replacements=repls, strict_completeness=True)
        self.assertTrue(res["passed"])
        self.assertEqual(res["block_count"], 0)
        self.assertEqual(res["warn_count"], 0)

        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                audit_run_subtitles(td, proposal_path=os.path.join(td, "missing_proposal.json"))

    def test_editorial_qc_blocks_unproofread_typos_and_passes_after_fix(self):
        auditor = EditorialQcAuditor(policy="strict")
        profile = {"sku_id": "W26710", "selling_points": ["保暖"]}
        bad_plan = {
            "clips": [
                {"id": "c01", "product_relation": "SAME_SKU", "text": "这件外套内里保暖，但是多天的穿毛帽外套很好看"},
            ],
            "subtitles": {"replacements": {}},
        }
        rep_bad = auditor.audit_editorial_quality(bad_plan, profile)
        self.assertFalse(rep_bad["passed"])
        sub_gate = next(c for c in rep_bad["checks"] if c["gate"] == "SubtitleProofreadGate")
        self.assertEqual(sub_gate["status"], "BLOCK")

        good_plan = {
            "clips": bad_plan["clips"],
            "subtitles": {"replacements": {"多天的": "冬天的", "毛帽外套": "毛毛外套"}},
        }
        rep_good = auditor.audit_editorial_quality(good_plan, profile)
        self.assertTrue(rep_good["passed"])
        sub_gate_ok = next(c for c in rep_good["checks"] if c["gate"] == "SubtitleProofreadGate")
        self.assertEqual(sub_gate_ok["status"], "AUTOMATED_PASS")

    def test_derive_hook_text_preserves_full_title_without_midword_truncation(self):
        spec = {
            "product": {
                "title_line1": "舒芙蕾秋冬款休闲保",
                "title_line2": "暖立领外套",
            }
        }
        self.assertEqual(_derive_hook_text(spec), "舒芙蕾秋冬款休闲保暖立领外套")

    def test_collector_multi_account_sku_auto_segments_and_verified_phone_cleanup(self):
        # 1. 多账号标签识别
        tab_boxes = [
            OcrBox(text="全部", cx=180, cy=480, x1=140, y1=460, x2=220, y2=500, score=0.99),
            OcrBox(text="主号", cx=540, cy=480, x1=500, y1=460, x2=580, y2=500, score=0.99),
            OcrBox(text="矩阵号", cx=880, cy=480, x1=820, y1=460, x2=940, y2=500, score=0.98),
        ]
        tabs = detect_live_account_tabs(tab_boxes)
        self.assertEqual([t.text for t in tabs], ["全部", "主号", "矩阵号"])

        # 2. OCR 空格拆断 SKU 修复
        sku_boxes = [
            OcrBox(text="【唐小木】蜜熊手工钉钻半高领针织衫 S265 76", cx=500, cy=1880, x1=100, y1=1860, x2=900, y2=1900, score=0.98),
        ]
        _, sku = parse_product_title_and_sku(sku_boxes)
        self.assertEqual(sku, "S26576")

        # 3. auto 片段优选 2~6 分钟中短段
        pills = [
            SegmentPill(label="13:36 ~ 13:50", start_hhmm="13:36", end_hhmm="13:50", cx=100, cy=2100),  # 14m
            SegmentPill(label="14:24 ~ 14:26", start_hhmm="14:24", end_hhmm="14:26", cx=300, cy=2100),  # 2m
            SegmentPill(label="14:30 ~ 14:33", start_hhmm="14:30", end_hhmm="14:33", cx=500, cy=2100),  # 3m
        ]
        self.assertEqual(select_segments_for_pills(pills, "auto", hard_cap=4), [1, 2])

        # 4. 更大的零填充文件不是有效备份，不能用于手机清理。
        with tempfile.TemporaryDirectory() as td:
            sku_dir = os.path.join(td, "W26710")
            os.makedirs(sku_dir, exist_ok=True)
            local_ok = os.path.join(sku_dir, "clip_ok.mp4")
            with open(local_ok, "wb") as f:
                f.write(b"\x00" * 300_000)
            with open(os.path.join(sku_dir, "product_meta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "sku_id": "W26710",
                        "downloaded_clips": [
                            {"phone_path": "/sdcard/Pictures/WeiXin/mmexport_ok.mp4", "local_path": local_ok},
                            {"phone_path": "/sdcard/Pictures/WeiXin/mmexport_missing.mp4", "local_path": os.path.join(sku_dir, "missing.mp4")},
                        ],
                    },
                    f,
                )
            phone_files = {
                "mmexport_ok.mp4": 250_000,
                "mmexport_missing.mp4": 250_000,
                "mmexport_other.mp4": 500_000,
            }
            verified = verify_copied_phone_files(phone_files, [td], lambda _path, _size: None)
            self.assertNotIn("mmexport_ok.mp4", verified)
            self.assertNotIn("mmexport_missing.mp4", verified)
            self.assertNotIn("mmexport_other.mp4", verified)

    def test_daily_excel_ledger_append_upsert_and_multi_video_per_sku(self):
        with tempfile.TemporaryDirectory() as td:
            xlsx = os.path.join(td, "daily_production_ledger.xlsx")
            r1 = append_product_record(
                {
                    "date": "2026-12-01",
                    "sku_id": "W26710",
                    "product_name": "舒芙蕾保暖立领外套",
                    "source_account": "主号",
                    "video_filename": "2026-12-01_W26710_v1.mp4",
                    "video_duration_sec": 54.0,
                    "playback_speed": 1.15,
                    "cover_filename": "2026-12-01_W26710_v1_cover.jpg",
                    "technical_qc": "PASS",
                    "editorial_qc": "PASS",
                    "phone_cleaned": "已清理(2段)",
                },
                excel_path=xlsx,
            )
            self.assertEqual(r1["status"], "APPENDED")
            self.assertEqual(r1["total_rows"], 1)

            # 同日同 SKU 同成片重跑应幂等更新
            r1_upd = append_product_record(
                {
                    "date": "2026-12-01",
                    "sku_id": "W26710",
                    "product_name": "舒芙蕾保暖立领外套",
                    "source_account": "主号",
                    "video_filename": "2026-12-01_W26710_v1.mp4",
                    "video_duration_sec": 55.2,
                    "technical_qc": "PASS",
                    "editorial_qc": "PASS",
                },
                excel_path=xlsx,
            )
            self.assertEqual(r1_upd["status"], "UPDATED")
            self.assertEqual(r1_upd["total_rows"], 1)

            # 素材充足时同款派生第 2 条不同版本视频应独立成行
            r2 = append_product_record(
                {
                    "date": "2026-12-01",
                    "sku_id": "W26710",
                    "product_name": "舒芙蕾保暖立领外套",
                    "source_account": "主号+矩阵号",
                    "video_filename": "2026-12-01_W26710_v2.mp4",
                    "video_duration_sec": 49.5,
                    "technical_qc": "PASS",
                    "editorial_qc": "PASS",
                },
                excel_path=xlsx,
            )
            self.assertEqual(r2["status"], "APPENDED")
            self.assertEqual(r2["total_rows"], 2)

            q = query_ledger_records(excel_path=xlsx, sku_filter="W26710")
            self.assertEqual(q["total_rows"], 2)
            self.assertEqual(q["skus"], ["W26710"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
