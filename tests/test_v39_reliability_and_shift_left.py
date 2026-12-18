#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V3.9 稳定性、门禁左移与实机发布原子化综合单元测试。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import douyin_scheduled_publisher as dsp
from scripts import jiuyifang_collector as jyc
from src.core.director_digest import build_director_digest, evaluate_cover_candidates_for_digest
from src.runtime.stages.common import compute_candidate_pool_hash
from src.runtime.stages.validate_plan import stage_validate_plan
from src.tools import adb_transport as at
from src.tools.verify_final_video_asr import diagnose_final_asr_price_hits


class TestV39ReliabilityAndShiftLeft(unittest.TestCase):
    def setUp(self):
        self.tz_bj = dt.timezone(dt.timedelta(hours=8))
        self.now = dt.datetime(2026, 12, 3, 9, 30, tzinfo=self.tz_bj)

    def test_quota_plan_and_carryover_queue_lifecycle(self):
        # 2 条配额默认取午休 + 晚间黄金双峰 11:45 / 20:20
        slots2 = dsp.plan_next_day_slots(count=2, now=self.now)
        self.assertEqual([s["time_hm"] for s in slots2], ["11:45", "20:20"])

        # 抖音限额弹窗关键词识别
        self.assertIsNotNone(
            dsp.detect_quota_limit_prompt("添加失败：您今日可发布的购物车视频数量已经达到限额，请明日再尝试添加商品到视频中")
        )
        self.assertIsNone(dsp.detect_quota_limit_prompt("添加标签 商品 我的橱窗 选品车"))

        with tempfile.TemporaryDirectory() as td:
            q_path = Path(td) / "publish_queue.json"
            v1 = Path(td) / "X26516.mp4"
            c1 = Path(td) / "X26516_cover.jpg"
            v1.write_bytes(b"mp4")
            c1.write_bytes(b"jpg")

            entry = dsp.enqueue_deferred_video(
                q_path,
                sku_id="x26516",
                video_path=str(v1),
                cover_path=str(c1),
                reason="QUOTA_EXCEEDED",
                now=self.now,
            )
            self.assertEqual(entry["sku_id"], "X26516")
            self.assertEqual(entry["status"], "QUOTA_DEFERRED")

            scored_pool = Path(td) / "scored_pool.json"
            eligible = [
                {"sku": "X26516", "price": 139.9, "total_score": 80,
                 "recommend": True, "in_stock": True, "authorized_material": True},
                {"sku": "Y26517", "price": 299.9, "total_score": 75,
                 "recommend": True, "in_stock": True, "authorized_material": True},
            ]
            for row in eligible:
                row.update(stock_evidence_ref="stock:" + row["sku"], authorization_evidence_ref="auth:" + row["sku"], reviewer="qa", verified_at="2026-12-18T10:00:00+08:00")
            scored_pool.write_text(json.dumps({"ranked": eligible, "recommended": eligible}),
                                   encoding="utf-8")

            alloc = dsp.plan_daily_quota_allocation(
                q_path, daily_quota=2, now=self.now, scored_pool_path=scored_pool)
            self.assertEqual(len(alloc["carryover_assigned"]), 1)
            self.assertEqual(alloc["carryover_assigned"][0]["time_hm"], "11:45")
            self.assertEqual(alloc["carryover_assigned"][0]["item"]["sku_id"], "X26516")
            self.assertEqual(alloc["new_production_needed"], 1)
            self.assertEqual(alloc["new_production_slots"][0]["time_hm"], "20:20")

            # 排期完成后状态转为 SCHEDULED：同日再次规划次日配额应自动扣除已占用的 11:45 槽位，避免重复排期
            self.assertTrue(dsp.mark_queue_item_scheduled(q_path, "X26516", "2026-12-04 11:45", now=self.now))
            alloc_after = dsp.plan_daily_quota_allocation(
                q_path, daily_quota=2, now=self.now, scored_pool_path=scored_pool)
            self.assertEqual(alloc_after["already_scheduled_count"], 1)
            self.assertEqual(alloc_after["remaining_quota"], 1)
            self.assertEqual(len(alloc_after["carryover_assigned"]), 0)
            self.assertEqual(alloc_after["new_production_needed"], 1)
            self.assertEqual([s["time_hm"] for s in alloc_after["new_production_slots"]], ["20:20"])

            # 队列损坏时 strict=True 必须拒绝写入，严禁静默清空已有待排期队列
            q_path.write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                dsp.enqueue_deferred_video(
                    q_path, sku_id="M26367", video_path=str(v1), cover_path=str(c1), now=self.now
                )

    def test_audit_publish_copy_100_percent_fabric_vs_extreme(self):
        # 客观 GB/T 面料成分标注豁免
        ok = dsp.audit_publish_copy_compliance(
            "100%绵羊毛显瘦大衣实穿测评",
            "100%桑蚕丝内衬软糯亲肤 #秋冬穿搭 #羊毛大衣",
        )
        self.assertEqual(ok, [])
        # 功效/营销绝对化 100% 仍严格拦截
        bad = dsp.audit_publish_copy_compliance("冬季大衣", "100%显瘦必买")
        self.assertTrue(any("极限" in v for v in bad))

    def test_collector_file_size_url_extraction_and_title_similarity(self):
        boxes_mb = [jyc.OcrBox("文件大小：142.8MB", 500, 900, 300, 880, 700, 920, 0.99)]
        self.assertEqual(jyc.parse_export_file_size_mb(boxes_mb), 142.8)
        boxes_gb = [jyc.OcrBox("1.2GB", 500, 900, 300, 880, 700, 920, 0.99)]
        self.assertEqual(jyc.parse_export_file_size_mb(boxes_gb), 1228.8)

        # 直链提取优先 .mp4、兼容大写 HTTPS、拒绝 file:// 与商品详情页域名（防止误抓步骤1残留剪贴板链接）
        xml_bad = '<hierarchy><node text="file:///etc/passwd https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id=123" /></hierarchy>'
        self.assertIsNone(jyc.parse_ui_xml_for_any_url(xml_bad))
        xml_good = (
            '<hierarchy>'
            '<node text="HTTPS://oss-cn-hangzhou.aliyuncs.com/clip/20261203.mp4?Expires=1" />'
            '</hierarchy>'
        )
        self.assertEqual(
            jyc.parse_ui_xml_for_any_url(xml_good),
            "HTTPS://oss-cn-hangzhou.aliyuncs.com/clip/20261203.mp4?Expires=1",
        )

        # SSRF 防护：拒绝回环/内网/链路本地/非 HTTP 协议
        for bad_url in (
            "http://127.0.0.1/secret.mp4",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.10/local.mp4",
            "ftp://example.com/a.mp4",
        ):
            with self.assertRaises(jyc.CollectorError):
                jyc._validate_public_http_url(bad_url)

        # 商品详情反查 SKU：优先从含款号的 raw_title 提取，即使 name 已去掉款号且 sku_id 为占位符
        t, sku = jyc.extract_sku_from_product_info(
            {
                "product": {
                    "raw_title": "CONCISETXM【唐小木】珍珠蕾丝T S26888",
                    "name": "珍珠蕾丝T",
                    "sku_id": "SKU_LINK",
                }
            }
        )
        self.assertEqual(sku, "S26888")
        self.assertIn("珍珠蕾丝T", t)
        # Fail-Closed：空标题、纯品牌/英文、过短泛词均必须返回 False
        self.assertFalse(jyc.titles_seem_same_product("", "立领腰带中长大衣"))
        self.assertFalse(jyc.titles_seem_same_product("CONCISETXM【唐小木】", "立领腰带中长大衣"))
        self.assertFalse(jyc.titles_seem_same_product("大衣", "立领腰带中长大衣"))
        self.assertFalse(
            jyc.titles_seem_same_product(
                "CONCISETXM【唐小木】珍珠蕾丝T S2",
                "CONCISETXM【唐小木】百搭半高领针织打底衫 S26776",
            )
        )
        self.assertTrue(
            jyc.titles_seem_same_product(
                "CONCISETXM【唐小木】立领腰带中长大衣",
                "【唐小木】立领腰带中长大衣 DY26651",
            )
        )

    def test_validate_plan_shift_left_fabric_ratio_block_and_pacing_preview(self):
        with tempfile.TemporaryDirectory() as td:
            work_dir = os.path.join(td, "work", "run_v39_test")
            out_dir = os.path.join(td, "output", "run_v39_test")
            an_dir = os.path.join(work_dir, "analysis")
            os.makedirs(an_dir, exist_ok=True)
            os.makedirs(out_dir, exist_ok=True)

            dummy_vid = os.path.join(td, "src_01.mp4")
            with open(dummy_vid, "wb") as f:
                f.write(b"fake_video_bytes")
            vid_sha = hashlib.sha256(b"fake_video_bytes").hexdigest()

            with open(os.path.join(work_dir, "run_context.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "run_id": "run_v39_test",
                        "project_root": td,
                        "work_dir": work_dir,
                        "output_dir": out_dir,
                        "project_id": "p_v39",
                    },
                    f,
                )
            with open(os.path.join(work_dir, "input_manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"source_videos": [{"source_id": "src_01", "path": dummy_vid, "sha256": vid_sha}]}, f)
            with open(os.path.join(work_dir, "spec_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "product": {"name": "立领大衣", "sku_id": "DY26651", "selling_points": ["绵羊毛", "显瘦"]},
                        "options": {"duration_range": "20-65"},
                    },
                    f,
                    ensure_ascii=False,
                )

            # 3 段共 30s，其中面料镜占 12s (40% > 25% 红线) -> validate-plan 必须直接门禁左移拦截
            candidates = [
                {
                    "candidate_id": "c_01",
                    "source_id": "src_01",
                    "source_file": dummy_vid,
                    "source_file_sha256": vid_sha,
                    "source_start_ms": 0,
                    "source_end_ms": 10000,
                    "product_relation": "SAME_SKU",
                    "eligible": True,
                    "text": "这件大衣上身版型特别显瘦大方气质十足",
                },
                {
                    "candidate_id": "c_02",
                    "source_id": "src_01",
                    "source_file": dummy_vid,
                    "source_file_sha256": vid_sha,
                    "source_start_ms": 15000,
                    "source_end_ms": 27000,
                    "product_relation": "SAME_SKU",
                    "eligible": True,
                    "text": "近看绵羊毛面料细腻软糯完全不扎皮肤手感好",
                },
                {
                    "candidate_id": "c_03",
                    "source_id": "src_01",
                    "source_file": dummy_vid,
                    "source_file_sha256": vid_sha,
                    "source_start_ms": 30000,
                    "source_end_ms": 38000,
                    "product_relation": "SAME_SKU",
                    "eligible": True,
                    "text": "这件日常穿起来走路带风特别好看哦",
                },
            ]
            scores = [
                {"candidate_id": "c_01", "eligible": True, "product_relation": "SAME_SKU", "narrative_role": "HOOK"},
                {"candidate_id": "c_02", "eligible": True, "product_relation": "SAME_SKU", "narrative_role": "FABRIC"},
                {"candidate_id": "c_03", "eligible": True, "product_relation": "SAME_SKU", "narrative_role": "FIT"},
            ]
            pool_hash = compute_candidate_pool_hash(candidates)
            with open(os.path.join(an_dir, "candidates.json"), "w", encoding="utf-8") as f:
                json.dump(candidates, f, ensure_ascii=False)
            with open(os.path.join(an_dir, "scores.json"), "w", encoding="utf-8") as f:
                json.dump({"scores": scores}, f, ensure_ascii=False)
            with open(os.path.join(an_dir, "candidate_pool_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump({"candidate_pool_hash": pool_hash}, f)

            prop_bad = os.path.join(work_dir, "prop_bad.json")
            with open(prop_bad, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "run_id": "run_v39_test",
                        "candidate_pool_hash": pool_hash,
                        "ordered_candidate_ids": ["c_01", "c_02", "c_03"],
                        "playback_speed": 1.0,
                    },
                    f,
                )

            with self.assertRaises(ValueError) as ctx:
                stage_validate_plan(work_dir, prop_bad)
            self.assertIn("面料/做工", str(ctx.exception))
            self.assertIn("25%", str(ctx.exception))

            # 若 spec.options.features.fabric_ratio == "loose"，门禁左移应与 qc_auditor 同口径降级为 WARN 放行
            with open(os.path.join(work_dir, "spec_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "product": {"name": "立领大衣", "sku_id": "DY26651", "selling_points": ["绵羊毛", "显瘦"]},
                        "options": {"duration_range": "20-65", "features": {"fabric_ratio": "loose"}},
                    },
                    f,
                    ensure_ascii=False,
                )
            res_loose = stage_validate_plan(work_dir, prop_bad)
            self.assertEqual(res_loose["status"], "PLAN_VALIDATED")
            self.assertTrue(any("面料/做工" in w for w in res_loose.get("warnings", [])))

            # 恢复 strict 模式：改用不含超标面料镜的 3 段 -> 通过 validate-plan 但前置输出 PacingBreathingGate 警告
            with open(os.path.join(work_dir, "spec_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "product": {"name": "立领大衣", "sku_id": "DY26651", "selling_points": ["绵羊毛", "显瘦"]},
                        "options": {"duration_range": "20-65"},
                    },
                    f,
                    ensure_ascii=False,
                )
            candidates[1]["source_end_ms"] = 20000  # 5s / 23s = 21.7% <= 25%
            pool_hash_ok = compute_candidate_pool_hash(candidates)
            with open(os.path.join(an_dir, "candidates.json"), "w", encoding="utf-8") as f:
                json.dump(candidates, f, ensure_ascii=False)
            with open(os.path.join(an_dir, "candidate_pool_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump({"candidate_pool_hash": pool_hash_ok}, f)

            prop_ok = os.path.join(work_dir, "prop_ok.json")
            with open(prop_ok, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "run_id": "run_v39_test",
                        "candidate_pool_hash": pool_hash_ok,
                        "ordered_candidate_ids": ["c_01", "c_02", "c_03"],
                        "playback_speed": 1.0,
                    },
                    f,
                )
            res = stage_validate_plan(work_dir, prop_ok)
            self.assertEqual(res["status"], "PLAN_VALIDATED")
            self.assertTrue(any("PacingBreathingGate" in w for w in res.get("warnings", [])))

    def test_director_digest_cover_pass_fail_badges_and_low_topic_alert(self):
        with tempfile.TemporaryDirectory() as td:
            cands = [
                {
                    "candidate_id": "c_01",
                    "source_id": "src_01",
                    "source_start_ms": 0,
                    "source_end_ms": 15000,
                    "product_relation": "SAME_SKU",
                    "eligible": True,
                    "composite_score": 88.0,
                    "text": "这条牛仔裤微喇版型特别显腿长",
                }
            ]
            scores = [{"candidate_id": "c_01", "eligible": True, "product_relation": "SAME_SKU", "narrative_role": "FIT"}]
            covers = [
                {
                    "id": "cand_03_narrow",
                    "frontal_score": 85.0,
                    "face": {"yaw_deg": 4.0, "ear": 0.28, "mar": 0.12, "face_sharpness": 300.0, "face_area_ratio": 0.02},
                    "framing": {"knees_visible": True, "post_scale_sharpness": 350.0, "achieved_width_ratio": 0.32, "scale": 1.0},
                },
                {
                    "id": "cand_05_good",
                    "frontal_score": 90.0,
                    "face": {"yaw_deg": 3.0, "ear": 0.30, "mar": 0.10, "face_sharpness": 320.0, "face_area_ratio": 0.02},
                    "framing": {"knees_visible": True, "post_scale_sharpness": 420.0, "achieved_width_ratio": 0.72, "scale": 1.0},
                },
            ]
            # 封面门禁预检遇异常字段（如 yaw_deg=None）必须 Fail-Closed 记为 False，严禁标绿 PASS
            bad_gate = evaluate_cover_candidates_for_digest(
                [{"id": "cand_malformed", "face": {"yaw_deg": None}, "framing": {"knees_visible": True}}]
            )
            self.assertFalse(bad_gate["cand_malformed"]["passed"])

            gate_map = evaluate_cover_candidates_for_digest(covers)
            self.assertFalse(gate_map["cand_03_narrow"]["passed"])
            self.assertTrue(gate_map["cand_05_good"]["passed"])

            digest = build_director_digest(
                work_dir=td,
                candidates=cands,
                scores=scores,
                cover_candidates=covers,
                product_profile={"name": "微喇加绒牛仔裤"},
            )
            self.assertEqual(digest["valid_cover_ids"], ["cand_05_good"])
            self.assertEqual(len(digest["rejected_covers"]), 1)
            self.assertEqual(digest["eligible_total_dur_s"], 15.0)
            self.assertTrue(digest["low_topic_coverage"])
            md = Path(digest["director_brief_md"]).read_text(encoding="utf-8")
            self.assertIn("LOW_ON_TOPIC_COVERAGE", md)
            self.assertIn("cand_05_good", md)
            self.assertIn("cand_03_narrow", md)

    def test_final_asr_bare_digit_hallucination_diagnostic(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "timeline.json"), "w", encoding="utf-8") as f:
                json.dump({"c11_closing": {"start": 47.0, "dur": 5.0}}, f)
            with open(os.path.join(td, "validated_plan.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {"clips": [{"id": "c11_closing", "text": "一百二十斤以内闭眼拍M码"}]},
                    f,
                    ensure_ascii=False,
                )
            segs = [{"start": 48.2, "end": 50.1, "text": "穿起来一溜1660闭眼入"}]
            p_hits = [{"rule": "R1_digit_sequence", "span": [5, 9], "text": "1660"}]
            diag = diagnose_final_asr_price_hits(
                segs, p_hits, ass_text="一百二十斤以内闭眼拍M码", work_dir=td
            )
            self.assertEqual(len(diag), 1)
            self.assertTrue(diag[0]["suspected_asr_hallucination"])
            self.assertEqual(diag[0]["clip_id"], "c11_closing")
            self.assertEqual(diag[0]["final_time_window"], [48.2, 50.1])

            # 重复数字场景：seg 0 含白名单 "160厘米"，seg 1 含价格命中 "只要160"，必须按 span 精准定位到 seg 1
            segs_dup = [
                {"start": 1.0, "end": 4.0, "text": "小个子160厘米穿刚好"},
                {"start": 48.0, "end": 50.5, "text": "今天只要160"},
            ]
            # seg 0 长度 11，"只要160" 中 "160" 落在 offset [15, 18]
            p_hits_dup = [{"rule": "R5_keyword_digit", "span": [13, 18], "text": "只要160"}]
            diag_dup = diagnose_final_asr_price_hits(segs_dup, p_hits_dup, ass_text="小个子160厘米穿刚好", work_dir=td)
            self.assertEqual(diag_dup[0]["final_time_window"], [48.0, 50.5])
            self.assertEqual(diag_dup[0]["clip_id"], "c11_closing")

            # 若烧录字幕中本就含该数字，则不标为 ASR 幻觉
            diag_real = diagnose_final_asr_price_hits(
                segs, p_hits, ass_text="这件只要1660元", work_dir=td
            )
            self.assertFalse(diag_real[0]["suspected_asr_hallucination"])

    def test_publisher_path_resolution_uia_helpers_and_adb_transport(self):
        with tempfile.TemporaryDirectory() as td:
            pub = dsp.DouyinScheduledPublisher(
                adb_path="adb", serial="192.168.1.50:37459", debug_dir=os.path.join(td, "dbg")
            )
            # 纯文件名落入 debug_dir
            p_bare = pub._resolve_local_path("ready.png")
            self.assertEqual(p_bare, Path(td) / "dbg" / "ready.png")
            # 带子目录相对路径自动创建父目录且不错误拼接到 debug_dir 下
            rel_target = os.path.join(td, "nested", "logs", "dy1.png")
            p_nested = pub._resolve_local_path(rel_target)
            self.assertEqual(p_nested, Path(rel_target))
            self.assertTrue(p_nested.parent.is_dir())

            # ./ready.png 显式带目录分隔符时不得误写到 debug_dir 下
            p_dot = pub._resolve_local_path("./ready.png")
            self.assertEqual(p_dot, Path("./ready.png"))
            with self.assertRaises(ValueError):
                pub._resolve_local_path("")

        xml_adv = '<hierarchy><node text="定时发布" bounds="[48,1850][1032,1970]" /></hierarchy>'
        node = dsp.find_ui_node_by_text(xml_adv, ("定时发布",), y_range=(900, 2250))
        self.assertIsNotNone(node)
        self.assertEqual(node["center_xy"], [540, 1910])
        self.assertTrue(dsp.is_schedule_picker_open(["发布时间（北京时区）", "确定"]))
        self.assertFalse(dsp.is_schedule_picker_open(["高级设置", "设置定时发布"]))

        # adb_transport 解析、防跨设备 mDNS 劫持与断连自愈（且 retry_on_disconnect=False 严禁重试破坏性命令）
        self.assertTrue(at.is_wireless_serial("192.168.1.50:37459"))
        self.assertFalse(at.is_wireless_serial("USB123456"))
        mdns = "List of discovered mdns services\nadb-abc\t_adb-tls-connect._tcp\t192.168.1.50:41234\n"
        eps = at.parse_mdns_wireless_endpoints(mdns)
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0]["endpoint"], "192.168.1.50:41234")
        self.assertTrue(at._mdns_service_matches_target(eps[0], "192.168.1.50:37459"))
        self.assertFalse(at._mdns_service_matches_target(eps[0], "192.168.1.99:37459"))
        self.assertTrue(at._mdns_service_matches_target(eps[0], "adb-abc._adb-tls-connect._tcp"))
        self.assertFalse(at._mdns_service_matches_target(eps[0], "adb-other._adb-tls-connect._tcp"))

        call_log = []

        def fake_raw(adb_path, args, timeout=20, binary=False):
            call_log.append(list(args))
            if args == ["devices"]:
                return subprocess.CompletedProcess([adb_path, *args], 0, "List of devices attached\n192.168.1.50:37459\tdevice\n", "")
            # 第一次命令触发瞬时断连，第二次成功
            if len([c for c in call_log if c[:2] == ["-s", "192.168.1.50:37459"]]) == 1:
                return subprocess.CompletedProcess([adb_path, *args], 1, "", "error: device '192.168.1.50:37459' not found")
            return subprocess.CompletedProcess([adb_path, *args], 0, "ok\n", "")

        with mock.patch.object(at, "_run_raw", side_effect=fake_raw), mock.patch.object(
            at, "ensure_wireless_connected", return_value="192.168.1.50:37459"
        ) as m_rec:
            res, live = at.run_adb_with_reconnect("adb", "192.168.1.50:37459", ["shell", "echo", "hi"])
            self.assertEqual(res.returncode, 0)
            self.assertEqual(live, "192.168.1.50:37459")
            self.assertEqual(m_rec.call_count, 1)

        # retry_on_disconnect=False 时不得重试
        call_log.clear()
        with mock.patch.object(at, "_run_raw", side_effect=fake_raw), mock.patch.object(
            at, "ensure_wireless_connected", return_value="192.168.1.50:37459"
        ) as m_rec2:
            res2, _ = at.run_adb_with_reconnect(
                "adb", "192.168.1.50:37459", ["shell", "rm", "-f", "/tmp/a"], check=False, retry_on_disconnect=False
            )
            self.assertEqual(res2.returncode, 1)
            self.assertEqual(m_rec2.call_count, 0)

    def test_dual_skill_md_byte_identical_and_no_pii(self):
        s1 = (ROOT / ".agents" / "skills" / "live-ecommerce-video-editor" / "SKILL.md").read_bytes()
        s2 = (ROOT / "skills" / "live-ecommerce-video-editor" / "SKILL.md").read_bytes()
        self.assertEqual(s1, s2, "双份 SKILL.md 必须字节完全一致")

        for rel in (
            "src/tools/adb_transport.py",
            "scripts/douyin_scheduled_publisher.py",
            "scripts/jiuyifang_collector.py",
        ):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("192.168.31.221", txt, f"{rel} 不得包含个人内网 IP")
            self.assertNotIn("ePanda", txt, f"{rel} 不得包含个人用户名")


class TestV4AdbTransportAndCoverTiering(unittest.TestCase):
    """V4.0 ADB 乐观直连、内存流截屏与 720p 封面清晰度分级标定离线单元测试。"""

    def test_run_adb_with_reconnect_skips_devices_probe_on_happy_path(self):
        call_log = []

        def fake_raw(adb_path, args, timeout=20, binary=False):
            call_log.append(list(args))
            return subprocess.CompletedProcess([adb_path, *args], 0, "ok\n", "")

        with mock.patch.object(at, "_run_raw", side_effect=fake_raw), mock.patch.object(
            at, "ensure_wireless_connected"
        ) as m_rec:
            res, live = at.run_adb_with_reconnect("adb", "192.168.1.50:37459", ["shell", "echo", "hi"])
        self.assertEqual(res.returncode, 0)
        self.assertEqual(live, "192.168.1.50:37459")
        self.assertEqual(m_rec.call_count, 0)
        # 乐观直连：首次即执行真实命令，绝不再先跑 `adb devices` 探测
        self.assertEqual(call_log, [["-s", "192.168.1.50:37459", "shell", "echo", "hi"]])

    def test_run_adb_with_reconnect_retries_once_after_transient_error(self):
        call_log = []

        def fake_raw(adb_path, args, timeout=20, binary=False):
            call_log.append(list(args))
            if len(call_log) == 1:
                return subprocess.CompletedProcess([adb_path, *args], 1, "", "error: device offline")
            return subprocess.CompletedProcess([adb_path, *args], 0, "ok\n", "")

        with mock.patch.object(at, "_run_raw", side_effect=fake_raw), mock.patch.object(
            at, "ensure_wireless_connected", return_value="192.168.1.50:37459"
        ) as m_rec:
            res, _ = at.run_adb_with_reconnect("adb", "192.168.1.50:37459", ["shell", "echo", "hi"])
        self.assertEqual(res.returncode, 0)
        self.assertEqual(m_rec.call_count, 1)
        self.assertEqual(len(call_log), 2)

    def test_run_adb_with_reconnect_does_not_retry_non_transient_error(self):
        def fake_raw(adb_path, args, timeout=20, binary=False):
            return subprocess.CompletedProcess([adb_path, *args], 1, "", "Permission denied")

        with mock.patch.object(at, "_run_raw", side_effect=fake_raw), mock.patch.object(
            at, "ensure_wireless_connected"
        ) as m_rec:
            res, _ = at.run_adb_with_reconnect(
                "adb", "192.168.1.50:37459", ["shell", "ls"], check=False
            )
        self.assertEqual(res.returncode, 1)
        self.assertEqual(m_rec.call_count, 0)

    def test_adb_screencap_bytes_validates_png_magic(self):
        png = b"\x89PNG\r\n\x1a\n" + b"body"
        with mock.patch.object(at, "_run_raw") as m_raw:
            m_raw.return_value = subprocess.CompletedProcess(["adb"], 0, png, b"")
            self.assertEqual(at.adb_screencap_bytes("adb", "192.168.1.50:37459"), png)
            args = m_raw.call_args.args[1]
            self.assertEqual(args, ["-s", "192.168.1.50:37459", "exec-out", "screencap", "-p"])

        with mock.patch.object(at, "_run_raw") as m_raw:
            m_raw.return_value = subprocess.CompletedProcess(["adb"], 0, b"NOT_A_PNG", b"")
            self.assertIsNone(at.adb_screencap_bytes("adb", "192.168.1.50:37459"))

        with mock.patch.object(at, "_run_raw") as m_raw:
            m_raw.return_value = subprocess.CompletedProcess(["adb"], 1, b"", b"error")
            self.assertIsNone(at.adb_screencap_bytes("adb", "192.168.1.50:37459"))

        with mock.patch.object(at, "_run_raw", side_effect=subprocess.TimeoutExpired("adb", 20)):
            self.assertIsNone(at.adb_screencap_bytes("adb", "192.168.1.50:37459"))

    def test_adb_screencap_bytes_never_retries_after_timeout(self):
        with mock.patch.object(at, "_run_raw", side_effect=subprocess.TimeoutExpired("adb", 20)) as m_raw, \
             mock.patch.object(at, "ensure_wireless_connected") as m_rec:
            at.adb_screencap_bytes("adb", "192.168.1.50:37459")
        self.assertEqual(m_raw.call_count, 1)
        self.assertEqual(m_rec.call_count, 0)

    def test_resolve_sharpness_tier_720p_and_1080p(self):
        from src.tools.extract_cover_candidates import resolve_sharpness_tier

        tier_720 = resolve_sharpness_tier(720, 1280, {"sharpness_min": 200, "sharp_admission_min": 80})
        self.assertEqual(tier_720["resolution_tier"], "720p")
        self.assertEqual(tier_720["source_resolution"], "720x1280")
        self.assertEqual(tier_720["effective_sharpness_min"], 90.0)

        tier_1080 = resolve_sharpness_tier(1080, 1920, {"sharpness_min": 200})
        self.assertEqual(tier_1080["resolution_tier"], "1080p+")
        self.assertEqual(tier_1080["effective_sharpness_min"], 200.0)

        # 720p 档位受地板约束：sharp_min*0.45 低于地板时取地板
        floored = resolve_sharpness_tier(720, 1280, {"sharpness_min": 100, "sharp_admission_min": 60})
        self.assertEqual(floored["effective_sharpness_min"], 60.0)

        # 显式配置优先
        explicit = resolve_sharpness_tier(
            720, 1280, {"sharpness_min": 200, "sharpness_min_720p": 77.5}
        )
        self.assertEqual(explicit["effective_sharpness_min"], 77.5)

    def test_resolve_sharpness_tier_boundaries(self):
        from src.tools.extract_cover_candidates import resolve_sharpness_tier

        self.assertEqual(resolve_sharpness_tier(1000, 1777, {"sharpness_min": 200})["resolution_tier"], "1080p+")
        self.assertEqual(resolve_sharpness_tier(760, 1351, {"sharpness_min": 200})["resolution_tier"], "720p")
        self.assertEqual(resolve_sharpness_tier(1080, 1440, {"sharpness_min": 200})["resolution_tier"], "1080p+")

    def test_constraints_yaml_exposes_720p_key(self):
        import yaml

        data = yaml.safe_load((ROOT / "contracts" / "constraints.yaml").read_text(encoding="utf-8"))
        self.assertIn("sharpness_min_720p", data["cover"])


if __name__ == "__main__":
    unittest.main()
