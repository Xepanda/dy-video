#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
learn_competitor_video.py - 竞品视频一键下载、拆解与规则沉淀工具 (V3.5)
==========================================================================
用法示例：
  # 1) 直接粘贴抖音分享口令或短链，下载无水印视频 + 官方封面并全维度拆解
  python scripts/learn_competitor_video.py \
    --url "6.48 复制打开抖音，看看【唐小木【爆款穿搭】的作品】... https://v.douyin.com/roSaRzujxkc/ ..." \
    --persist-playbook

  # 2) 分析本地竞品切片/下载好的 MP4 文件
  python scripts/learn_competitor_video.py --video "path/to/competitor.mp4" --persist-playbook

  # 3) 可选对接自建 Evil0ctal/Douyin_TikTok_Download_API 服务
  python scripts/learn_competitor_video.py --url "https://v.douyin.com/xxx/" --api-url "http://127.0.0.1:8000"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional, Sequence

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.tools.competitor_analyzer import (
    DEFAULT_PLAYBOOK_PATH,
    analyze_competitor_video,
    persist_playbook_entry,
)
from src.tools.competitor_downloader import (
    CompetitorDownloadBlockedError,
    CompetitorDownloadError,
    download_competitor_video,
)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="竞品短视频一键下载、风格/节奏/切片/封面拆解与规则沉淀")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", help="抖音分享口令或视频 URL（支持 v.douyin.com 短链）")
    src.add_argument("--video", help="本地竞品视频 .mp4 文件路径")
    p.add_argument(
        "--output-root",
        default=os.path.join(PROJECT_ROOT, "output", "competitor_learning"),
        help="下载与拆解产物根目录（默认 output/competitor_learning）",
    )
    p.add_argument("--cover", default=None, help="可选：本地模式下额外指定官方封面图路径")
    p.add_argument("--api-url", default=None, help="可选：自建 Douyin_TikTok_Download_API 地址")
    p.add_argument("--use-yt-dlp", action="store_true", help="非抖音平台或显式启用 yt-dlp 回退")
    p.add_argument("--skip-asr", action="store_true", help="跳过 Faster-Whisper 语音转录（极速模式）")
    p.add_argument("--skip-ocr", action="store_true", help="跳过 RapidOCR 包装与封面文字识别")
    p.add_argument("--whisper-model", default="small", help="Faster-Whisper 模型规模（默认 small）")
    p.add_argument("--persist-playbook", action="store_true", help="将提炼结论自动沉淀到 contracts/competitor_playbooks.yaml")
    p.add_argument("--playbook-path", default=DEFAULT_PLAYBOOK_PATH, help="规则沉淀 YAML 路径")
    p.add_argument("--json-only", action="store_true", help="仅向 stdout 输出结构化 JSON 摘要")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.video and not os.path.isfile(args.video):
        payload = {"status": "DOWNLOAD_ERROR", "error": f"本地视频文件不存在: {args.video}"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1
    raw_input = args.video or args.url

    try:
        dl = download_competitor_video(
            raw_input,
            output_root=args.output_root,
            api_url=args.api_url,
            use_yt_dlp=args.use_yt_dlp,
        )
    except CompetitorDownloadBlockedError as e:
        payload = {"status": "BLOCKED", "error": str(e)}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2
    except CompetitorDownloadError as e:
        payload = {"status": "DOWNLOAD_ERROR", "error": str(e)}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1

    cover_path = args.cover or dl.get("official_cover_path")
    report = analyze_competitor_video(
        video_path=dl["video_path"],
        work_dir=dl["work_dir"],
        official_cover_path=cover_path,
        source_metadata=dl,
        skip_asr=args.skip_asr,
        skip_ocr=args.skip_ocr,
        whisper_model=args.whisper_model,
    )

    playbook_updated = None
    if args.persist_playbook:
        persist_playbook_entry(report, playbook_path=args.playbook_path)
        playbook_updated = os.path.abspath(args.playbook_path)

    summary = {
        "status": "ANALYZED",
        "aweme_id": dl.get("aweme_id"),
        "author": (dl.get("author") or {}).get("nickname"),
        "video_path": dl.get("video_path"),
        "official_cover_path": cover_path,
        "report_md_path": report.get("report_md_path"),
        "report_json_path": report.get("report_json_path"),
        "storyboard_path": (report.get("visual_artifacts") or {}).get("storyboard"),
        "cover_analysis_path": (report.get("visual_artifacts") or {}).get("cover_analysis"),
        "video_specs": report.get("video_specs"),
        "packaging_mode": (report.get("style_profile") or {}).get("packaging_mode"),
        "editing_rhythm_summary": {
            k: v for k, v in (report.get("editing_rhythm") or {}).items() if k != "pacing_curve"
        },
        "reusable_strengths": report.get("reusable_strengths"),
        "workflow_recommendations": report.get("workflow_recommendations"),
        "playbook_updated": playbook_updated,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
