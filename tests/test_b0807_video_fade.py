from src.core.editorial_templates import TEMPLATES


def test_short_template_is_whitelisted_without_changing_legacy_fade_contract():
    assert TEMPLATES["b0807_original_segmented_15_25"]["duration_range"] == (15.0, 25.0)
    source = open("src/core/video_assembler.py", encoding="utf-8").read()
    assert 'if plan.get("editorial_template") in ("b0807_original_segmented_15_25", "decision_28_40"):\n            fade_out = 0.0' in source
    assert "afade=t=out" in source
