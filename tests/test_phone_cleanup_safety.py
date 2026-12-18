"""Regression tests for cleanup; no Android device or publishing account is used."""
import contextlib
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import douyin_scheduled_publisher as publisher
from scripts import jiuyifang_collector as collector


class TestCollectorCleanup(unittest.TestCase):
    remote = "/sdcard/Pictures/WeiXin/fixture.mp4"

    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("ffmpeg and ffprobe required")
        cls.fixture = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixture.cleanup)
        cls.video = Path(cls.fixture.name) / "video.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=32x32:d=1",
             "-c:v", "mpeg4", str(cls.video)],
            check=True, capture_output=True,
        )
        cls.data = cls.video.read_bytes()
        cls.digest = hashlib.sha256(cls.data).hexdigest()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.backup = self.directory / "video.mp4"
        self.backup.write_bytes(self.data)
        (self.directory / "product_meta.json").write_text(json.dumps({
            "downloaded_clips": [{"phone_path": self.remote, "local_path": str(self.backup)}]
        }), encoding="utf-8")
        self.phone_files = {"fixture.mp4": len(self.data)}
        self.adb = Mock()
        self.adb.list_weixin_mp4s.return_value = self.phone_files
        self.adb.phone_export_sha256.return_value = self.digest
        self.job = collector.JiuyifangCollector(self.adb, None, self.tmp.name)

    def run_batch(self, **kwargs):
        return self.job.cleanup_phone_weixin_mp4s(verify_dirs=[self.tmp.name], **kwargs)

    def test_preview_and_missing_or_wrong_hash_preserve_original(self):
        preview = self.run_batch()
        self.assertEqual(preview["target_count"], 1)
        self.assertEqual(preview["deleted_files"], [])
        self.assertEqual(preview["freed_mb"], 0)
        for digest in (None, "b" * 64):
            self.adb.phone_export_sha256.return_value = digest
            self.assertEqual(self.run_batch(dry_run=False)["target_count"], 0)
        self.adb.remove_verified_phone_export.assert_not_called()

    def test_invalid_media_even_with_matching_bytes_or_larger_backup(self):
        broken = b"\0" * len(self.data)
        self.adb.phone_export_sha256.return_value = hashlib.sha256(broken).hexdigest()
        for contents in (broken, self.data + b"extra"):
            self.backup.write_bytes(contents)
            self.assertEqual(self.run_batch(dry_run=False)["target_count"], 0)
        self.adb.remove_verified_phone_export.assert_not_called()

    def test_apply_reports_only_confirmed_removal(self):
        self.adb.remove_verified_phone_export.return_value = False
        result = self.run_batch(dry_run=False)
        self.assertEqual(result["deleted_files"], [])
        self.assertEqual(result["after_count"], 1)
        self.assertEqual(result["kept_files"][0]["reason"], "recheck_failed_or_removal_unconfirmed")
        self.adb.remove_verified_phone_export.return_value = True
        result = self.run_batch(dry_run=False)
        self.assertEqual(result["after_count"], 0)
        self.assertEqual(len(result["deleted_files"]), 1)
        self.adb.remove_verified_phone_export.assert_called_with(self.remote, len(self.data), self.digest)

    def test_just_in_time_guard_checks_exact_bytes_in_local_shell(self):
        if os.name == "nt" or not all(shutil.which(x) for x in ("sh", "stat", "sha256sum")):
            self.skipTest("POSIX mock shell required")
        phone = self.directory / "mock 'phone'.mp4"
        phone.write_bytes(self.data)
        adb = object.__new__(collector.AdbClient)
        adb.serial = "mock"
        adb.safety = SimpleNamespace(download_timeout_sec=30)

        def fake_shell(cmd, timeout):
            self.assertIn(shlex.quote(self.remote), cmd)
            try:
                return subprocess.check_output(
                    ["sh", "-c", cmd.replace(shlex.quote(self.remote), shlex.quote(str(phone)), 1)],
                    timeout=timeout, text=True,
                )
            except subprocess.CalledProcessError as exc:
                raise collector.CollectorError("mock command refused") from exc

        with patch.object(adb, "shell", side_effect=fake_shell), patch.object(
            adb, "_raw", side_effect=lambda args, timeout: fake_shell(args[-1], timeout)
        ):
            self.assertEqual(adb.phone_export_sha256(self.remote, len(self.data)), self.digest)
            self.assertFalse(adb.remove_verified_phone_export(self.remote, len(self.data), "b" * 64))
            self.assertFalse(adb.remove_verified_phone_export(self.remote, len(self.data) + 1, self.digest))
            self.assertTrue(phone.exists())
            self.assertTrue(adb.remove_verified_phone_export(self.remote, len(self.data), self.digest))
            self.assertFalse(phone.exists())

    def test_ambiguous_device_failure_does_not_retry_removal(self):
        adb = object.__new__(collector.AdbClient)
        adb.serial = "mock"
        adb.safety = SimpleNamespace(download_timeout_sec=30)
        with patch.object(adb, "_raw", side_effect=collector.CollectorError("offline")) as raw:
            self.assertFalse(adb.remove_verified_phone_export(self.remote, len(self.data), self.digest))
            raw.assert_called_once()

    def test_collector_cli_defaults_to_preview(self):
        with patch.object(collector, "AdbClient") as adb, patch.object(
            collector, "JiuyifangCollector"
        ) as job, contextlib.redirect_stdout(io.StringIO()):
            job.return_value.cleanup_phone_weixin_mp4s.return_value = {}
            adb.return_value.check_clock_drift.return_value = 0.0
            args = ["--mode", "cleanup-phone", "--adb", "mock"]
            with patch.object(collector, "resolve_adb_path", return_value="mock"):
                for extra, dry_run in (([], True), (["--dry-run"], True), (["--apply-cleanup"], False)):
                    self.assertEqual(collector.main(args + extra), 0)
                    self.assertIs(job.return_value.cleanup_phone_weixin_mp4s.call_args.kwargs["dry_run"], dry_run)

    def test_changed_local_copy_is_not_deleted(self):
        # Both immediate and batch deletion use this final recheck.
        self.backup.write_bytes(b"\0" * len(self.data))
        self.assertFalse(self.job._remove_if_verified(self.remote, len(self.data), str(self.backup), self.digest))
        self.adb.remove_verified_phone_export.assert_not_called()


class TestPublisherCleanup(unittest.TestCase):
    def test_requires_transfer_id_before_constructing_adb_client(self):
        with patch.object(publisher, "DouyinScheduledPublisher") as adb:
            with contextlib.redirect_stdout(io.StringIO()):
                for supplied in ([], ["--batch-id", "../unsafe"], ["--batch-id", "same-sku"]):
                    self.assertEqual(publisher.main(["--serial", "mock", "--action", "cleanup-media", *supplied]), 2)
            adb.assert_not_called()

    @unittest.skipUnless(os.name != "nt" and shutil.which("sh"), "POSIX mock shell required")
    def test_two_same_sku_pushes_do_not_share_cleanup_files(self):
        with tempfile.TemporaryDirectory() as td, patch.object(publisher, "DEFAULT_REMOTE_DRAFT_DIR", td):
            p = publisher.DouyinScheduledPublisher("never-run-adb", "mock", debug_dir=td)
            # The only real operations happen in a temporary local directory.
            p.adb = Mock(side_effect=lambda *a, **kw: subprocess.run(
                ["sh", "-c", a[1]], check=True, capture_output=True
            ) if len(a) == 2 and a[0] == "shell" else None)
            local = Path(td) / "input"
            local.write_bytes(b"temporary-video-fixture")
            with patch.object(publisher, "validate_local_media_template", return_value={"duration_sec": 50.0}):
                id_a, video_a, cover_a = p.push_and_scan_media(local, local, tag="same-sku")
                id_b, video_b, cover_b = p.push_and_scan_media(local, local, tag="same-sku")
            self.assertNotEqual(id_a, id_b)
            for f in (video_a, cover_a, video_b, cover_b):
                Path(f).touch()
            self.assertEqual(p.cleanup_remote_batch(id_a), (video_a, cover_a))
            self.assertFalse(Path(video_a).exists())
            self.assertFalse(Path(cover_a).exists())
            self.assertTrue(Path(video_b).is_file())
            self.assertTrue(Path(cover_b).is_file())

    def test_cleanup_remote_batch_triggers_android13_scan_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = publisher.DouyinScheduledPublisher("never-run-adb", "mock", debug_dir=td)
            p.adb = Mock()
            batch_id = "DY26651-" + "a" * 32
            paths = p.cleanup_remote_batch(batch_id)
            calls = [c.args for c in p.adb.call_args_list]
            for path in paths:
                self.assertIn(
                    ("shell", "content", "call", "--uri", "content://media", "--method", "scan_file", "--arg", path),
                    calls,
                )


if __name__ == "__main__":
    unittest.main()
