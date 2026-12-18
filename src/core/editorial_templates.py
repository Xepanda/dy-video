"""Whitelisted editorial templates shared by planning and QC."""

TEMPLATES = {
    "legacy_45_65": {"duration_range": (45.0, 65.0), "style": "legacy"},
    "b0807_original_segmented_15_25": {"duration_range": (15.0, 25.0), "style": "original_segmented"},
}

def build_segment_prompts(template_id, opening_question, observations, duration_sec):
    if template_id != "b0807_original_segmented_15_25":
        return []
    if not isinstance(opening_question, str) or not opening_question.strip() or not isinstance(observations, list) or len(observations) < 2:
        raise ValueError("短片模板需要实物问题及至少两段人工核实观察提示")
    if not 15 <= float(duration_sec) <= 25:
        raise ValueError("短片时长须为15–25秒")
    prompts = [{"start": 0.0, "end": 3.0, "text": opening_question.strip()}]
    span = (float(duration_sec) - 3) / len(observations)
    for i, text in enumerate(observations):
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
