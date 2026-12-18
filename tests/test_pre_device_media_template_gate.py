import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import douyin_scheduled_publisher as dsp


@pytest.mark.parametrize("template,duration,ok", [
    ("legacy_45_65", 45, True), ("legacy_45_65", 65, True),
    ("legacy_45_65", 15, False),
    ("b0807_original_segmented_15_25", 15, True),
    ("b0807_original_segmented_15_25", 25, True),
    ("b0807_original_segmented_15_25", 45, False),
    ("unknown", 20, False),
])
def test_local_media_gate_before_device_calls(tmp_path, monkeypatch, template, duration, ok):
    video, cover, spec, plan = (tmp_path / x for x in ("v.mp4", "c.jpg", "spec.json", "plan.json"))
    video.write_bytes(b"v")
    cover.write_bytes(b"c")
    spec.write_text(json.dumps({"options": {"editorial_template": template}}), encoding="utf-8")
    plan.write_text(json.dumps({"editorial_template": template}), encoding="utf-8")
    monkeypatch.setattr(dsp.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, json.dumps({"format": {"duration": str(duration)}}), ""))
    pub = object.__new__(dsp.DouyinScheduledPublisher)
    pub.adb = Mock()
    if ok:
        result = dsp.validate_local_media_template(video, str(spec), str(plan))
        assert result["duration_sec"] == duration
    else:
        with pytest.raises(ValueError):
            dsp.validate_local_media_template(video, str(spec), str(plan))
    if not ok:
        assert pub.adb.call_count == 0


def test_template_conflict_and_probe_failure_rejected(tmp_path, monkeypatch):
    v, s, p = tmp_path / "v.mp4", tmp_path / "s.json", tmp_path / "p.json"
    v.write_bytes(b"x")
    s.write_text(json.dumps({"options": {"editorial_template": "legacy_45_65"}}), encoding="utf-8")
    p.write_text(json.dumps({"editorial_template": "b0807_original_segmented_15_25"}), encoding="utf-8")
    with pytest.raises(ValueError, match="冲突"):
        dsp.validate_local_media_template(v, str(s), str(p))
    p.write_text(json.dumps({"editorial_template": "legacy_45_65"}), encoding="utf-8")
    monkeypatch.setattr(dsp.subprocess, "run", Mock(side_effect=subprocess.CalledProcessError(1, "ffprobe")))
    with pytest.raises(subprocess.CalledProcessError):
        dsp.validate_local_media_template(v, str(s), str(p))


@pytest.mark.parametrize("entry", ["push", "publish"])
def test_missing_video_is_rejected_before_any_adb_call(tmp_path, entry):
    pub = object.__new__(dsp.DouyinScheduledPublisher)
    pub.adb = Mock()
    missing = tmp_path / "missing.mp4"
    if entry == "push":
        with pytest.raises(FileNotFoundError):
            pub.push_and_scan_media(missing, tmp_path / "missing-cover.jpg", "x")
    else:
        with pytest.raises(FileNotFoundError):
            pub.publish_assist(video=str(missing))
    pub.adb.assert_not_called()


@pytest.mark.parametrize("video", ["", "   "])
def test_publish_assist_rejects_blank_video_before_any_device_call(video, monkeypatch):
    pub = object.__new__(dsp.DouyinScheduledPublisher)
    pub.adb = Mock()
    gate = Mock()
    monkeypatch.setattr(dsp, "validate_local_media_template", gate)
    with pytest.raises(ValueError, match="非空视频路径"):
        pub.publish_assist(video=video)
    pub.adb.assert_not_called()
    gate.assert_not_called()


def test_offline_short_video_passes_only_explicit_short_template():
    sample = Path("D:/tmp/txm_b0807/out_no_video_fade.mp4")
    if not sample.is_file():
        pytest.skip("合成短片样例不存在")
    short_spec = {"options": {"editorial_template": "b0807_original_segmented_15_25"}}
    old_spec = {}
    short_file = sample.parent / "preflight-short-spec.json"
    old_file = sample.parent / "preflight-old-spec.json"
    try:
        short_file.write_text(json.dumps(short_spec), encoding="utf-8")
        old_file.write_text(json.dumps(old_spec), encoding="utf-8")
        short = dsp.validate_local_media_template(sample, str(short_file))
        assert short["editorial_template"] == "b0807_original_segmented_15_25"
        with pytest.raises(ValueError, match="超出模板"):
            dsp.validate_local_media_template(sample, str(old_file))
    finally:
        short_file.unlink(missing_ok=True)
        old_file.unlink(missing_ok=True)
