import pytest

from src.core.editorial_templates import check_decision, build_segment_prompts
from src.core.plan_compiler import resolve_playback_speed


def fixture():
    spec = {"options": {"editorial_template": "decision_28_40",
                        "editorial_brief": dict(audience="居家穿", opening_action="转身", detail_evidence="袖口",
                                                decision="看帽子", title="能穿着睡吗", caption="转过身看帽子 #家居服 #条纹")},
            "cover_style": "editorial_sash", "product": {"cover_hook_title": "有帽子吗"}}
    plan = dict(editorial_template="decision_28_40", playback_speed=1.15, total_expected_duration=32,
                opening_question="能穿着睡吗？", segment_observations=[dict(at=5, text="袖口"), dict(at=26, text="看帽子")])
    return spec, plan, dict(cover_style="editorial_sash", cover_hook_formula="custom_hook")


def test_agent_brief():
    spec, plan, manifest = fixture()
    assert resolve_playback_speed({}, spec, {"video": {"playback_speed": 1}}) == 1.15
    check_decision(spec, plan, manifest)
    events = build_segment_prompts("decision_28_40", "问题？", plan["segment_observations"], 32)
    assert [e["start"] for e in events] == [0, 5, 26]


@pytest.mark.parametrize("key,value", [("cover_style", "clean_natural"), ("playback_speed", 1),
    ("caption", "#家居服 #条纹"), ("caption", "看看 #家居服 #家居服"), ("trend_tag", "条纹"),
    ("total_expected_duration", 25), ("at", 6), ("at", 18), ("at", 35)])
def test_reject_regression(key, value):
    spec, plan, manifest = fixture()
    target = manifest if key in manifest else plan if key in plan else plan["segment_observations"][-1] if key == "at" else spec["options"]["editorial_brief"]
    target[key] = value
    with pytest.raises(ValueError):
        check_decision(spec, plan, manifest)
