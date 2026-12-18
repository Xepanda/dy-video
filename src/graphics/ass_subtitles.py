#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ass_subtitles.py - 抖音安全视域动态变色 ASS 字幕生成器（V3.8 升级）
================================================================
1. 支持动态 MarginV（默认 240px；V3.8 clean_highlight 抬升至 420px / y≈78%，
   精准落在胸腰下方自然视线区，彻底避开底部小黄车与账号文案）；
2. 核心卖点关键词亮黄发光高亮: {\\c&H0000E6FF&}，按词长优先且不嵌套覆写，
   支持 max_highlights_per_line（如每句仅亮黄 1 个核心词）保持高级克制感；
3. 输出带 UTF-8 BOM 的 .ass 文件，防止 FFmpeg 中文乱码。
"""

import os
import re
from typing import List, Dict, Any

ASS_HL_YELLOW = "&H0000E6FF&"   # 亮黄变色高亮 (BGR)
ASS_WHITE = "&H00FFFFFF&"


def format_ass_timestamp(seconds: float) -> str:
    """转换秒数为 ASS 格式: H:MM:SS.cs"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def sanitize_ass_text(text: str) -> str:
    """清理字幕原始文本中的换行与 ASS 花括号指令块，防止破坏 Dialogue 行或注入样式标签。"""
    if not text:
        return ""
    cleaned = str(text).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    cleaned = re.sub(r"\{[^}]*\}", "", cleaned)
    cleaned = cleaned.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", cleaned).strip()


def highlight_keywords_in_text(
    text: str,
    keywords: List[str],
    max_highlights: int = 0,
) -> str:
    """对文本中的核心卖点词进行黄色高亮着色（最长词优先、不重叠嵌套、支持单行高亮次数上限）。"""
    safe_text = sanitize_ass_text(text)
    if not safe_text or not keywords:
        return safe_text
    cleaned_kws = sorted(
        {sanitize_ass_text(str(kw)) for kw in keywords if sanitize_ass_text(str(kw or ""))},
        key=len,
        reverse=True,
    )
    if not cleaned_kws:
        return safe_text

    pattern = re.compile("|".join(re.escape(k) for k in cleaned_kws))
    parts: List[str] = []
    last_end = 0
    hits = 0
    for m in pattern.finditer(safe_text):
        if max_highlights > 0 and hits >= max_highlights:
            break
        parts.append(safe_text[last_end : m.start()])
        parts.append(f"{{\\c{ASS_HL_YELLOW}}}{m.group(0)}{{\\c{ASS_WHITE}}}")
        last_end = m.end()
        hits += 1
    parts.append(safe_text[last_end:])
    return "".join(parts)


def generate_ass_subtitles(
    events: List[Dict[str, Any]],
    output_ass_path: str,
    keywords: List[str] = None,
    margin_v: int = 240,
    font_size: int = 50,
    max_highlights_per_line: int = 0,
) -> str:
    """生成合规的 .ass 竖屏字幕文件"""
    os.makedirs(os.path.dirname(os.path.abspath(output_ass_path)), exist_ok=True)
    safe_margin_v = max(220, int(margin_v or 240))
    safe_font_size = max(34, min(64, int(font_size or 50)))
    max_hl = max(0, int(max_highlights_per_line or 0))

    header = [
        "[Script Info]",
        "Title: Douyin E-Commerce Subtitles",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: DouyinSubtitle,Microsoft YaHei,{safe_font_size},&H00FFFFFF,&H000000FF,&H0015151A,&H80000000,-1,0,0,0,"
        f"100,100,1,0,1,4.0,1.8,2,48,48,{safe_margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    dialogues = []
    for ev in events:
        t_start = format_ass_timestamp(ev["t_start"])
        t_end = format_ass_timestamp(ev["t_end"])
        colored_text = highlight_keywords_in_text(
            ev["text"], keywords or [], max_highlights=max_hl
        )
        if ev.get("guide"):
            colored_text = r"{\an8\pos(540,156)\fs68\bord5\shad2\fad(60,120)}" + colored_text
        dialogues.append(
            f"Dialogue: 0,{t_start},{t_end},DouyinSubtitle,,0,0,0,,{colored_text}"
        )

    full_content = "\n".join(header + dialogues) + "\n"
    with open(output_ass_path, "w", encoding="utf-8-sig") as f:
        f.write(full_content)

    print(
        f"[SUBTITLE] 已生成 {len(events)} 行变色字幕 "
        f"(MarginV={safe_margin_v}, max_hl={max_hl or 'all'}): {output_ass_path}"
    )
    return output_ass_path
