# -*- coding: utf-8 -*-
"""
tests/test_competitor_learning.py
竞品视频下载解析、风格/节奏/切片/封面拆解与规则沉淀离线单元测试（无需联网）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

import yaml

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.tools.competitor_analyzer import (
    _detect_shots_and_transitions,
    _format_cover_panel_titles,
    analyze_competitor_video,
    classify_aspect_ratio,
    classify_packaging_mode,
    classify_shot_tier,
    compute_cut_sentence_alignment,
    detect_cuts_from_diffs,
    is_safe_guideline_text,
    persist_playbook_entry,
    render_competitor_markdown,
    split_cover_poster_vs_subtitle,
    synthesize_reusable_insights,
    tag_narrative_role,
)
from src.tools.competitor_downloader import (
    CompetitorDownloadError,
    check_douyin_blocked,
    download_competitor_video,
    extract_aweme_id_from_url,
    extract_share_url,
    parse_aweme_detail_payload,
    parse_share_text_hints,
)


def _make_three_shot_video(dest_path: str) -> None:
    """用真实 ffmpeg 生成 3 段明显硬切（红→蓝→绿，每段 2s，共 6s，带静音音轨）的微型测试视频。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=270x480:d=2.0:r=25",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=270x480:d=2.0:r=25",
        "-f",
        "lavfi",
        "-i",
        "color=c=green:s=270x480:d=2.0:r=25",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=6.0:sample_rate=48000",
        "-filter_complex",
        "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        "3:a",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        dest_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg 生成测试视频失败: {res.stderr}")


class TestCompetitorDownloaderUnits(unittest.TestCase):
    def test_extract_share_url_and_hints(self) -> None:
        raw = (
            "6.48 复制打开抖音，看看【唐小木【爆款穿搭】的作品】"
            "木木宠粉福利，人手一件，绝美重工蕾丝打底衫毛衣 #蕾丝打底衫 "
            "https://v.douyin.com/roSaRzujxkc/ WMJ:/ u@F.Ul 07/27 :4pm"
        )
        self.assertEqual(extract_share_url(raw), "https://v.douyin.com/roSaRzujxkc/")
        hints = parse_share_text_hints(raw)
        self.assertEqual(hints["author_hint"], "唐小木【爆款穿搭】")
        self.assertIn("蕾丝打底衫", hints["hashtags_hint"])
        self.assertTrue(hints["desc_hint"].startswith("木木宠粉福利"))
        self.assertFalse(hints["desc_hint"].startswith("】"))

        with self.assertRaises(CompetitorDownloadError):
            extract_share_url("")
        with self.assertRaises(CompetitorDownloadError):
            extract_share_url("没有链接的纯文本")

    def test_extract_aweme_id_and_blocked_check(self) -> None:
        self.assertEqual(
            extract_aweme_id_from_url("https://www.iesdouyin.com/share/video/7713430032533693297/?region=CN"),
            "7713430032533693297",
        )
        self.assertEqual(
            extract_aweme_id_from_url("https://www.douyin.com/video/7713430032533693297"),
            "7713430032533693297",
        )
        self.assertEqual(
            extract_aweme_id_from_url("https://www.douyin.com/user/abc?modal_id=7713430032533693297"),
            "7713430032533693297",
        )
        self.assertIsNone(extract_aweme_id_from_url("https://example.com/foo"))

        self.assertIsNotNone(check_douyin_blocked("https://verify.snssdk.com/captcha", "", ""))
        self.assertIsNotNone(check_douyin_blocked("https://www.douyin.com/video/123", "", "请完成安全验证"))
        self.assertIsNone(check_douyin_blocked("https://www.douyin.com/video/123", "穿搭分享 - 抖音", "精选 推荐"))

    def test_parse_aweme_detail_payload(self) -> None:
        payload = {
            "aweme_detail": {
                "aweme_id": "7713430032533693297",
                "desc": "绝美重工蕾丝打底衫 #蕾丝打底衫 #秋冬内搭",
                "text_extra": [{"hashtag_name": "温柔风穿搭"}],
                "author": {"nickname": "唐小木【爆款穿搭】", "sec_uid": "MS4w", "follower_count": 120000},
                "statistics": {"digg_count": 1000, "comment_count": 50, "collect_count": 400, "share_count": 120},
                "video": {
                    "duration": 38500,
                    "width": 1080,
                    "height": 1920,
                    "bit_rate": [
                        {"is_h265": 1, "bit_rate": 4000000, "play_addr": {"url_list": ["https://cdn.test/h265.mp4"]}},
                        {"is_h265": 0, "bit_rate": 3000000, "play_addr": {"url_list": ["https://cdn.test/h264.mp4"]}},
                    ],
                    "play_addr": {"url_list": ["https://cdn.test/playwm/fallback.mp4"]},
                    "origin_cover": {"url_list": ["https://cdn.test/origin_cover.jpg"]},
                },
            }
        }
        meta = parse_aweme_detail_payload(payload)
        self.assertEqual(meta["aweme_id"], "7713430032533693297")
        self.assertEqual(meta["author"]["nickname"], "唐小木【爆款穿搭】")
        self.assertEqual(meta["statistics"]["collect_to_digg_ratio"], 0.4)
        self.assertEqual(meta["hashtags"], ["蕾丝打底衫", "秋冬内搭", "温柔风穿搭"])
        # H.264 应排在 H.265 之前，且 playwm 自动替换为 play
        self.assertEqual(meta["video_urls"][0], "https://cdn.test/h264.mp4")
        self.assertIn("https://cdn.test/play/fallback.mp4", meta["video_urls"])
        self.assertEqual(meta["cover_urls"], ["https://cdn.test/origin_cover.jpg"])
        self.assertFalse(meta["is_image_note"])

        # 图文/图集作品（aweme_type=68 且无视频流）必须明确标记 is_image_note
        note_meta = parse_aweme_detail_payload(
            {
                "aweme_detail": {
                    "aweme_id": "999888777666",
                    "aweme_type": 68,
                    "desc": "秋冬毛衣图文合集",
                    "images": [{"url_list": ["https://cdn.test/img1.jpg"]}],
                    "video": {},
                }
            }
        )
        self.assertTrue(note_meta["is_image_note"])
        self.assertEqual(note_meta["video_urls"], [])

    def test_missing_local_video_reports_clear_error(self) -> None:
        from scripts.learn_competitor_video import main as learn_main
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = learn_main(["--video", "definitely_not_existing_file_12345.mp4"])
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["status"], "DOWNLOAD_ERROR")
        self.assertIn("本地视频文件不存在", out["error"])


class TestCompetitorAnalyzerUnits(unittest.TestCase):
    def test_pure_classifiers_and_alignment(self) -> None:
        self.assertEqual(classify_aspect_ratio(1080, 1920), "9:16")
        self.assertEqual(classify_aspect_ratio(1080, 1440), "3:4")
        self.assertEqual(classify_aspect_ratio(1000, 1000), "1:1")

        self.assertEqual(classify_shot_tier(1.8), "punch")
        self.assertEqual(classify_shot_tier(5.5), "standard")
        self.assertEqual(classify_shot_tier(10.2), "deep_proof")

        self.assertEqual(classify_packaging_mode({"top_banner_ratio": 0.0, "mid_sticker_ratio": 0.0, "bottom_subtitle_ratio": 0.0}), "raw_cut")
        self.assertEqual(classify_packaging_mode({"top_banner_ratio": 0.0, "mid_sticker_ratio": 0.0, "bottom_subtitle_ratio": 0.8}), "subtitle_only")
        self.assertEqual(classify_packaging_mode({"top_banner_ratio": 0.6, "mid_sticker_ratio": 0.5, "bottom_subtitle_ratio": 0.9}), "branded_packaged")

        self.assertEqual(tag_narrative_role("重工蕾丝面料手感特别软糯亲肤"), "FABRIC")
        self.assertEqual(tag_narrative_role("冬天搭配大衣皮草羽绒服通勤约会一套搞定"), "STYLING")
        self.assertEqual(tag_narrative_role(""), "VISUAL_ONLY")

        # 句末对齐 vs L-Cut
        segs = [
            {"start": 0.0, "end": 3.0, "text": "姐妹们看这件蕾丝打底衫"},
            {"start": 3.1, "end": 8.0, "text": "冬天搭配大衣皮草羽绒服都特别绝美显瘦"},
        ]
        align = compute_cut_sentence_alignment([3.05, 5.5], segs, tol_sec=0.45)
        self.assertEqual(align["aligned_count"], 1)
        self.assertEqual(align["l_cut_count"], 1)
        self.assertEqual(align["l_cut_ratio"], 0.5)

    def test_detect_cuts_from_diffs(self) -> None:
        times = [i * 0.04 for i in range(150)]  # 6s @ 25fps
        diffs = [1.5] * 150
        diffs[50] = 45.0  # t=2.0s
        diffs[51] = 30.0  # adjacent peak should be NMS suppressed
        diffs[100] = 52.0  # t=4.0s
        cuts = detect_cuts_from_diffs(times, diffs, median_mult=4.5, min_abs_diff=10.0, min_gap_sec=0.6)
        self.assertEqual(cuts, [50, 100])

    def test_end_to_end_real_ffmpeg_three_shot_analysis_and_playbook_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src_mp4 = os.path.join(td, "sample_competitor.mp4")
            _make_three_shot_video(src_mp4)

            dl = download_competitor_video(src_mp4, output_root=os.path.join(td, "dl"))
            self.assertTrue(os.path.isfile(dl["video_path"]))
            self.assertAlmostEqual(dl["probe"]["duration_sec"], 6.0, delta=0.3)

            report = analyze_competitor_video(
                video_path=dl["video_path"],
                work_dir=dl["work_dir"],
                source_metadata=dl,
                skip_asr=True,
                skip_ocr=True,
            )
            self.assertEqual(report["editing_rhythm"]["shot_count"], 3)
            self.assertEqual(report["editing_rhythm"]["cut_count"], 2)
            self.assertEqual(report["editing_rhythm"]["hard_cut_count"], 2)
            self.assertEqual(report["editing_rhythm"]["dissolve_count"], 0)
            self.assertTrue(os.path.isfile(report["report_json_path"]))
            self.assertTrue(os.path.isfile(report["report_md_path"]))
            self.assertTrue(os.path.isfile(report["visual_artifacts"]["storyboard"]))
            self.assertTrue(os.path.isfile(report["visual_artifacts"]["cover_analysis"]))

            md = render_competitor_markdown(report)
            self.assertIn("分镜时空切片表", md)
            self.assertIn("封面特征分析", md)

            # 持久化去重更新验证
            pb_path = os.path.join(td, "competitor_playbooks.yaml")
            pb1 = persist_playbook_entry(report, playbook_path=pb_path)
            pb2 = persist_playbook_entry(report, playbook_path=pb_path)
            self.assertEqual(len(pb1["studied_videos"]), 1)
            self.assertEqual(len(pb2["studied_videos"]), 1)
            with open(pb_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
            self.assertEqual(loaded["studied_videos"][0]["metrics"]["shot_count"], 3)

    def test_director_digest_injects_competitor_playbook_guidelines(self) -> None:
        from src.core.director_digest import build_director_digest, load_competitor_guidelines

        guidelines = load_competitor_guidelines()
        self.assertGreaterEqual(len(guidelines), 4)
        self.assertTrue(any("硬切" in g for g in guidelines))

        with tempfile.TemporaryDirectory() as td:
            cands = [
                {
                    "candidate_id": "c_01",
                    "source_id": "src_01",
                    "source_start_ms": 0,
                    "source_end_ms": 5000,
                    "text": "这件蕾丝打底衫面料亲肤软糯",
                    "product_relation": "SAME_SKU",
                    "eligible": True,
                    "composite_score": 0.9,
                }
            ]
            scores = [
                {
                    "candidate_id": "c_01",
                    "product_relation": "SAME_SKU",
                    "eligible": True,
                    "narrative_role": "FABRIC",
                    "duplicate_cluster_id": "cl_1",
                }
            ]
            res = build_director_digest(td, cands, scores, cover_candidates=[], product_profile={"name": "蕾丝打底衫"})
            with open(res["director_brief_md"], "r", encoding="utf-8") as f:
                brief_md = f.read()
            with open(res["director_brief_json"], "r", encoding="utf-8") as f:
                brief_json = json.load(f)
            self.assertIn("已沉淀竞品学习规则", brief_md)
            self.assertIn("contracts/competitor_playbooks.yaml", brief_md)
            self.assertIn("high_energy_styling_fastcut", brief_md)
            self.assertEqual((brief_json.get("recommended_competitor_preset") or {}).get("preset_id"), "high_energy_styling_fastcut")

            res2 = build_director_digest(td, cands, scores, cover_candidates=[], product_profile={"name": "高腰A字半身裙"})
            with open(res2["director_brief_json"], "r", encoding="utf-8") as f:
                brief_json2 = json.load(f)
            self.assertEqual((brief_json2.get("recommended_competitor_preset") or {}).get("preset_id"), "trust_proof_three_stage")

    def test_dissolve_detection_silent_video_cover_subtitle_and_compliance_guard(self) -> None:
        # 1) 真实 ffmpeg 0.4s 叠化 + 无音轨静音视频
        with tempfile.TemporaryDirectory() as td:
            diss_mp4 = os.path.join(td, "dissolve_silent.mp4")
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=red:s=270x480:d=2.2:r=25",
                "-f", "lavfi", "-i", "color=c=blue:s=270x480:d=2.2:r=25",
                "-filter_complex", "[0:v][1:v]xfade=transition=fade:duration=0.4:offset=1.8[v]",
                "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", diss_mp4,
            ]
            subprocess.run(cmd, check=True, timeout=30)
            shot_data = _detect_shots_and_transitions(diss_mp4)
            self.assertEqual(shot_data["summary"]["dissolve_count"], 1)
            self.assertEqual(shot_data["summary"]["hard_cut_count"], 0)
            # 0.4s @ 25fps = 10 帧叠化，修复线性插值公式后内部混合帧应 >= 5
            self.assertGreaterEqual(shot_data["cuts"][0]["blend_frames"], 5)

            rep = analyze_competitor_video(diss_mp4, os.path.join(td, "work"), skip_asr=False, skip_ocr=True)
            self.assertFalse(rep["audio_style"]["has_audio"])
            joined_strengths = "\n".join(rep["reusable_strengths"])
            self.assertIn("无音轨", joined_strengths)
            self.assertNotIn("None dB", joined_strengths)
            self.assertNotIn("人声纯净主导", joined_strengths)

            # 2) 封面底部烧录字幕与独立海报大字分离
            cov = split_cover_poster_vs_subtitle(
                {
                    "valid": True,
                    "width": 720,
                    "height": 1280,
                    "ocr_boxes": [
                        {"text": "秋冬重工蕾丝", "box": [120, 140, 600, 220], "zone": "top", "score": 0.95},
                        {"text": "收到货如果质量不好", "box": [100, 960, 620, 1020], "zone": "bottom", "score": 0.96},
                    ],
                },
                {"bottom_subtitle_ratio": 1.0},
                [{"start": 0.0, "end": 3.0, "text": "收到货如果质量不好怎么办"}],
            )
            assert cov is not None
            self.assertEqual(cov["poster_texts"], ["秋冬重工蕾丝"])
            self.assertEqual(cov["subtitle_overlay_texts"], ["收到货如果质量不好"])

            # 3) 合规过滤 + visual_review_notes 保留
            self.assertFalse(is_safe_guideline_text("封面大字写全网最低39.9元秒杀"))
            self.assertTrue(is_safe_guideline_text("封面大字控制在 1~3 行，突出材质与版型"))

            pb = os.path.join(td, "pb.yaml")
            with open(pb, "w", encoding="utf-8") as f:
                yaml.safe_dump(
                    {
                        "schema_version": "1.0",
                        "active_director_guidelines": ["保留既有精校规则"],
                        "studied_videos": [{"id": "sample_99", "visual_review_notes": ["人工复核要点不可丢失"]}],
                    },
                    f,
                    allow_unicode=True,
                )
            fake_rep = {
                "source_metadata": {"aweme_id": "sample_99"},
                "video_specs": {"duration_sec": 32.0, "width": 720, "height": 1280},
                "editing_rhythm": {"shot_count": 4, "cut_count": 3, "hard_cut_ratio": 1.0, "avg_shot_sec": 8.0},
                "style_profile": {"packaging_mode": "subtitle_only"},
                "audio_style": {"has_audio": True, "bgm_likely": False, "boom_present": False},
                "cover_features": {
                    "official_cover": {
                        "aspect_ratio_label": "9:16",
                        "ocr_texts": ["全网最低39.9元秒杀"],
                        "text_area_ratio": 0.05,
                    }
                },
                "slicing_analysis": {},
            }
            s_list, r_list = synthesize_reusable_insights(fake_rep)
            r_list.append({"area": "unsafe_test", "rule": "口播写只要39.9元全网最低秒杀", "target_module": "x"})
            fake_rep["reusable_strengths"] = s_list
            fake_rep["workflow_recommendations"] = r_list
            saved = persist_playbook_entry(fake_rep, playbook_path=pb)
            self.assertEqual(saved["studied_videos"][0].get("visual_review_notes"), ["人工复核要点不可丢失"])
            for g in saved["active_director_guidelines"]:
                self.assertNotIn("39.9元", g)
                self.assertNotIn("秒杀", g)

    def test_cover_readability_no_nested_parens_and_header_distinguishes_poster_vs_subtitle(self) -> None:
        # 1) 封面文案优点不含嵌套中文括号（分别测试有/无底部字幕两种情况）
        for sub_lines, expected_frag in (
            (["收到货如果质量不好"], "仅首帧底端含视频字幕 1 行、无独立海报大字"),
            ([], "无杂乱遮挡文字"),
        ):
            rep = {
                "video_specs": {"duration_sec": 55.0},
                "editing_rhythm": {"cut_count": 0},
                "style_profile": {"packaging_mode": "subtitle_only"},
                "audio_style": {"has_audio": True, "bgm_likely": False, "boom_present": False},
                "slicing_analysis": {},
                "cover_features": {
                    "official_cover": {
                        "aspect_ratio_label": "9:16",
                        "sharpness": 1038.4,
                        "poster_texts": [],
                        "subtitle_overlay_texts": sub_lines,
                        "poster_text_area_ratio": 0.0,
                    }
                },
            }
            strengths, _ = synthesize_reusable_insights(rep)
            cov_lines = [s for s in strengths if s.startswith("封面主打")]
            self.assertEqual(len(cov_lines), 1)
            self.assertIn(expected_frag, cov_lines[0])
            # 确认不存在嵌套中文括号 `（...（`
            self.assertEqual(cov_lines[0].count("（"), 1)
            self.assertEqual(cov_lines[0].count("）"), 1)

        # 2) cover_analysis.jpg 图顶双行标题区分独立海报字与底部烧录字幕
        l1, l2 = _format_cover_panel_titles(
            "官方封面",
            {
                "width": 360,
                "height": 640,
                "aspect_ratio_label": "9:16",
                "poster_texts": [],
                "subtitle_overlay_texts": ["收到货如果质量不好"],
                "ocr_texts": ["收到货如果质量不好"],
            },
        )
        self.assertEqual(l1, "官方封面 | 360x640 (9:16)")
        self.assertEqual(l2, "海报字=0行 / 字幕=1行")

        l1_fb, l2_fb = _format_cover_panel_titles(
            "视频首帧",
            {
                "width": 720,
                "height": 1280,
                "aspect_ratio_label": "9:16",
                "ocr_texts": ["测试字幕"],
            },
        )
        self.assertEqual(l1_fb, "视频首帧 | 720x1280 (9:16)")
        self.assertEqual(l2_fb, "OCR=1行")


if __name__ == "__main__":
    unittest.main()
