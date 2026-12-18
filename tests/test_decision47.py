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

@pytest.mark.parametrize("field", ["title", "caption"])
def test_blocked_publish_copy(field):
    spec, plan, manifest = fixture()
    spec["options"]["editorial_brief"][field] = "销量第一 #家居服 #条纹"
    with pytest.raises(ValueError, match="违规"):
        check_decision(spec, plan, manifest)


def test_frozen_file_and_screen(tmp_path):
    from src.core.editorial_templates import decision_copy, verify_copy_file, screen_matches_copy
    spec, plan, _ = fixture()
    expected = decision_copy(spec)
    path = tmp_path / "copywriting.md"
    with pytest.raises(ValueError):
        verify_copy_file(spec, plan, path)
    plan["publish_copy"] = expected
    with pytest.raises(FileNotFoundError):
        verify_copy_file(spec, plan, path)
    path.write_text(expected + "\n", encoding="utf8")
    assert verify_copy_file(spec, plan, path) == expected
    title, body = expected.splitlines()
    report = dict(screen_text_found=True, passed=True, has_dual_fields=True, title_text=title, description_text=body)
    assert screen_matches_copy(expected, report)
    assert not screen_matches_copy(expected, {})
    assert not screen_matches_copy(expected, dict(report, description_text=body+"变更"))
    assert not screen_matches_copy(expected, dict(report, title_text="其他"))
    assert screen_matches_copy(expected, dict(report, has_dual_fields=False, description_text=expected))
    for bad in ("", "销量第一", expected+"其他"):
        path.write_text(bad, encoding="utf8")
        with pytest.raises(ValueError):
            verify_copy_file(spec, plan, path)


def test_copy_before_device(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from scripts import douyin_scheduled_publisher as dsp
    from src.core.editorial_templates import decision_copy
    spec, plan, _ = fixture()
    plan["publish_copy"] = decision_copy(spec)
    video, job, frozen, copy = [tmp_path / name for name in ("final.mp4", "spec.json", "plan.json", "copywriting.md")]
    job.write_text(json.dumps(spec))
    frozen.write_text(json.dumps(plan))
    video.write_bytes(b"video")
    monkeypatch.setattr(dsp.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout='{"format":{"duration":"32"}}'))
    with pytest.raises(FileNotFoundError):
        dsp.validate_local_media_template(video, str(job), str(frozen))
    copy.write_text("销量第一", encoding="utf8")
    with pytest.raises(ValueError):
        dsp.validate_local_media_template(video, str(job), str(frozen))
    copy.write_text(plan["publish_copy"], encoding="utf8")
    assert dsp.validate_local_media_template(video, str(job), str(frozen))["publish_copy"] == plan["publish_copy"]


@pytest.mark.parametrize("body,code", [("商品实拍 #条纹 #实穿", 0), ("未审核 #条纹 #实穿", 1), ("", 1)])
def test_terminal_verify_copy(monkeypatch, body, code):
    from unittest.mock import Mock
    from scripts import douyin_scheduled_publisher as dsp
    expected = "看拉链\n商品实拍 #条纹 #实穿"
    monkeypatch.setattr(dsp, "validate_local_media_template", lambda *args: {"publish_copy": expected})
    pub = Mock()
    pub.verify_publish_copy_on_screen.return_value = dict(screen_text_found=bool(body), passed=True,
        has_dual_fields=True, title_text="看拉链", description_text=body)
    args = dsp.build_arg_parser().parse_args(["--action", "verify-copy", "--video", "final.mp4",
        "--spec-path", "spec.json", "--plan-path", "plan.json"])
    assert dsp._dispatch_device_action(pub, args) == code
