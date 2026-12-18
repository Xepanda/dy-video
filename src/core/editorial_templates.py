"""Whitelisted editorial templates shared by planning and QC."""

TEMPLATES = {
    "legacy_45_65": {"duration_range": (45.0, 65.0), "style": "legacy"},
    "b0807_original_segmented_15_25": {"duration_range": (15.0, 25.0), "style": "original_segmented"},
    "decision_28_40": {"duration_range": (28.0, 40.0), "style": "decision", "playback_speed": 1.15},
}

def build_segment_prompts(template_id, opening_question, observations, duration_sec):
    if template_id not in ("b0807_original_segmented_15_25", "decision_28_40"):
        return []
    if not isinstance(opening_question, str) or not opening_question.strip() or not isinstance(observations, list) or len(observations) < 2:
        raise ValueError("短片模板需要实物问题及至少两段人工核实观察提示")
    low, high = TEMPLATES[template_id]["duration_range"]
    if not low <= float(duration_sec) <= high:
        raise ValueError(f"模板时长须为{low:g}–{high:g}秒")
    if any(isinstance(o, dict) for o in observations) and not all(isinstance(o, dict) for o in observations):
        raise ValueError("提示格式不一致")
    prompts = [{"start": 0.0, "end": 3.0, "text": opening_question.strip()}]
    span = (float(duration_sec) - 3) / len(observations)
    for i, text in enumerate(observations):
        if isinstance(text, dict) and template_id == "decision_28_40":
            start = float(text["at"])
            if not prompts[-1]["end"] <= start <= duration_sec - 1:
                raise ValueError("观察提示超出时间轴或重叠")
            label = text.get("text")
            if not isinstance(label, str) or not label.strip():
                raise ValueError("观察提示不得为空")
            prompts.append({"start": start, "end": min(duration_sec, start + 2.6), "text": label.strip()})
            continue
        if not isinstance(text, str) or not text.strip():
            raise ValueError("观察提示不得为空")
        prompts.append({"start": 3 + i * span, "end": 3 + (i + 1) * span, "text": text.strip()})
    return prompts


def resolve_template(spec):
    options = (spec or {}).get("options") or {}
    ids = [options[k] for k in ("editorial_template", "template_id") if options.get(k)]
    if len(set(ids)) > 1:
        raise ValueError("editorial_template 与 template_id 冲突")
    template_id = ids[0] if ids else "legacy_45_65"
    if template_id not in TEMPLATES:
        raise ValueError(f"未知剪辑模板: {template_id}")
    return template_id, TEMPLATES[template_id]

def check_decision(spec, plan, manifest):
    """Verify the agent brief against the actual compiled and rendered assets."""
    import re
    template = resolve_template(spec)[0]
    if "decision_28_40" not in (template, plan.get("editorial_template")):
        return
    if template != plan.get("editorial_template"):
        raise ValueError("剪辑模板不匹配")
    style = spec.get("cover_style")
    if style not in ("editorial_sash", "clean_frame_card") or manifest.get("cover_style") != style:
        raise ValueError("新版封面缺失或回退")
    if not manifest.get("cover_hook_formula") or not spec.get("product", {}).get("cover_hook_title"):
        raise ValueError("缺少封面标题或渲染记录")
    options = spec["options"]
    if plan.get("playback_speed") != options.get("playback_speed", 1.15):
        raise ValueError("实际倍速偏离任务要求")
    cues = plan.get("segment_observations")
    duration = float(plan["total_expected_duration"])
    question = plan.get("opening_question", "")
    build_segment_prompts(template, question, cues, duration)
    if not question.endswith(("?", "？")) or not all(isinstance(c, dict) for c in cues):
        raise ValueError("需要开场问题和带成片秒数的提示")
    if cues[-1]["at"] < duration - 8:
        raise ValueError("尾段缺少选购提示")
    brief = options.get("editorial_brief") or {}
    for key in ("audience", "opening_action", "detail_evidence", "decision", "title", "caption"):
        if not isinstance(brief.get(key), str) or not brief[key].strip().strip("#") or brief[key].strip().startswith("#"):
            raise ValueError(f"缺少有效内容 {key}")
    decision_copy(spec)
    tags = re.findall(r"#([^#\s]+)", brief["caption"])
    if not 2 <= len(tags) <= 5 or len(tags) != len(set(tags)):
        raise ValueError("需附二至五个不重复的相关话题")
    if brief.get("trend_tag") and (brief["trend_tag"] not in tags or not str(brief.get("trend_source") or "").strip()):
        raise ValueError("热点缺少来源或与文案不一致")


def decision_copy(spec):
    """Canonical two-line publication text, sourced from the reviewed job brief."""
    from src.tools.detect_violation import ViolationDetector
    brief = (spec.get("options") or {}).get("editorial_brief") or {}
    detector = ViolationDetector()
    lines = []
    for field in ("title", "caption"):
        value = brief.get(field)
        if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1 or value != value.strip():
            raise ValueError(f"发布文案缺失或格式异常 {field}")
        if any(hit["severity"] == "BLOCK" for hit in detector.scan_text(value)):
            raise ValueError(f"发布文案违规 {field}")
        lines.append(value)
    return "\n".join(lines)


def frozen_copy(spec, plan):
    expected = decision_copy(spec)
    if plan.get("editorial_template") != "decision_28_40" or plan.get("publish_copy") != expected:
        raise ValueError("发布文案与冻结计划不一致")
    return expected


def verify_copy_file(spec, plan, path):
    from pathlib import Path
    expected = frozen_copy(spec, plan)
    if Path(path).read_text(encoding="utf-8-sig").removesuffix("\n") != expected:
        raise ValueError("交付文案与冻结计划不一致")
    return expected


def screen_matches_copy(expected, report):
    if not report.get("screen_text_found") or not report.get("passed"):
        return False
    actual = report.get("description_text") or ""
    if report.get("has_dual_fields"):
        actual = (report.get("title_text") or "") + "\n" + actual
    return actual.replace("\r\n", "\n") == expected
