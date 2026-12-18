#!/usr/bin/env python3
"""单元测试：分身抖音定时发布工具核心逻辑（V3.7）。"""

import base64
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import douyin_scheduled_publisher as dsp


def _assist_with_media(pub, **kwargs):
    with tempfile.TemporaryDirectory() as td:
        video = Path(td) / "fixture.mp4"
        video.write_bytes(b"fixture")
        probe = subprocess.CompletedProcess(["ffprobe"], 0, '{"format":{"duration":"52"}}', "")
        with mock.patch.object(dsp.subprocess, "run", return_value=probe):
            return pub.publish_assist(video=str(video), **kwargs)


class TestDouyinScheduledPublisher(unittest.TestCase):
    def setUp(self):
        self.tz_bj = dt.timezone(dt.timedelta(hours=8))
        self.now = dt.datetime(2026, 12, 1, 9, 30, tzinfo=self.tz_bj)

    def test_plan_next_day_slots_three_staggered_non_top_of_hour(self):
        slots = dsp.plan_next_day_slots(count=3, now=self.now)
        self.assertEqual(len(slots), 3)
        self.assertEqual([s["time_hm"] for s in slots], ["11:45", "17:35", "20:20"])
        for s in slots:
            self.assertEqual(s["date_iso"], "2026-12-02")
            self.assertEqual(s["picker_date"], "12月2日")
            # 确保非整点错峰
            self.assertFalse(s["time_hm"].endswith(":00"))

    def test_resolve_schedule_datetime_guards(self):
        ok = dsp.resolve_schedule_datetime("tomorrow", "17:35", now=self.now)
        self.assertEqual(ok.strftime("%Y-%m-%d %H:%M"), "2026-12-02 17:35")
        self.assertEqual(dsp.format_douyin_picker_date(ok), "12月2日")

        # 少于提前 2 小时应拒绝
        with self.assertRaises(ValueError):
            dsp.resolve_schedule_datetime("today", "10:30", now=self.now)

        # 超过 14 天应拒绝
        with self.assertRaises(ValueError):
            dsp.resolve_schedule_datetime("2026-12-20", "11:45", now=self.now)

    def test_find_exact_sku_node_in_xml_strict_boundary(self):
        xml = """
        <hierarchy>
          <node text="CONCISETXM【唐小木】立领腰带中长大衣 DY26651" bounds="[396,519][1058,574]" />
          <node text="CONCISETXM【唐小木】百搭半高领针织打底衫 S26776" bounds="[396,841][1058,896]" />
          <node text="【唐小木】蜜熊手工钉钻半高领针织衫 S265 76" bounds="[396,1163][1058,1221]" />
        </hierarchy>
        """
        m1 = dsp.find_exact_sku_node_in_xml(xml, "DY26651")
        self.assertIsNotNone(m1)
        self.assertIn("DY26651", m1["title"])
        self.assertEqual(m1["checkbox_xy"], [70, 644])

        # 空格变体兼容
        m2 = dsp.find_exact_sku_node_in_xml(xml, "S26576")
        self.assertIsNotNone(m2)
        self.assertIn("蜜熊", m2["title"])

        # 拒绝前缀误匹配（S267 不得命中 S26776）
        self.assertIsNone(dsp.find_exact_sku_node_in_xml(xml, "S267"))
        self.assertIsNone(dsp.find_exact_sku_node_in_xml(xml, "S99999"))

    def test_audit_publish_copy_compliance(self):
        clean = dsp.audit_publish_copy_compliance(
            "这件法式木耳花边针织开衫好温柔",
            "软糯亲肤不扎人，燕麦奶茶灰多色实拍 #秋冬穿搭 #木耳边针织衫",
        )
        self.assertEqual(clean, [])

        bad_price = dsp.audit_publish_copy_compliance("到手只要¥89.9", "秋冬百搭")
        self.assertTrue(any("价格" in v for v in bad_price))

        bad_extreme = dsp.audit_publish_copy_compliance("全网最显瘦大衣", "100%必买")
        self.assertGreaterEqual(len(bad_extreme), 1)

    def test_parse_picker_ocr_boxes_triple_row_fallback(self):
        # 模拟中心行分钟漏检，仅上一行(50)和下一行(52)检出，三行冗余应精确推导为 51
        def box(x1, y1, x2, y2):
            return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

        ocr_items = [
            (box(140, 290, 330, 345), "12月2日", 0.99),  # cy = 1520 + 317.5 = 1837.5
            (box(500, 290, 575, 345), "17", 0.99),      # hour center = 17
            (box(800, 165, 870, 215), "50", 0.98),      # row above: cy = 1710 -> 50+1 = 51
            (box(800, 430, 870, 480), "52", 0.98),      # row below: cy = 1975 -> 52-1 = 51
        ]
        d, h, m = dsp.parse_picker_ocr_boxes(ocr_items, crop_y_offset=1520)
        self.assertEqual(d, "12月2日")
        self.assertEqual(h, 17)
        self.assertEqual(m, 51)

        # 模拟中心行 OCR 把 51 误识为 5l
        ocr_items_2 = [
            (box(140, 290, 330, 345), "12月2日", 0.99),
            (box(500, 290, 575, 345), "20", 0.99),
            (box(800, 290, 870, 345), "2O", 0.95),
        ]
        d2, h2, m2 = dsp.parse_picker_ocr_boxes(ocr_items_2, crop_y_offset=1520)
        self.assertEqual((d2, h2, m2), ("12月2日", 20, 20))

    def test_screencap_uses_tmp_not_sdcard_to_avoid_gallery_pollution(self):
        src = (ROOT / "scripts" / "douyin_scheduled_publisher.py").read_text(encoding="utf-8")
        self.assertIn('remote = "/data/local/tmp/_dy_pub_scr.png"', src)
        self.assertNotIn('remote = "/sdcard/_dy_pub_scr.png"', src)
        # 确保不含硬编码个人内网 IP 或个人用户名路径
        self.assertNotIn("192.168.31.221", src)
        self.assertNotIn("C:\\Users\\ePanda", src)

    def test_jiuyifang_collector_in_stock_and_sku_sync_guards(self):
        src = (ROOT / "scripts" / "jiuyifang_collector.py").read_text(encoding="utf-8")
        self.assertIn('for pill_label in ("有素材", "有库存"):', src)
        self.assertIn("[SKU-SYNC]", src)
        self.assertIn('find_text(ed_boxes, "搜索商品"', src)

    def test_qc_deliver_auto_populated_ref_images_alignment(self):
        src = (ROOT / "src" / "runtime" / "stages" / "qc_deliver.py").read_text(encoding="utf-8")
        self.assertIn('for auto_key in ("reference_images", "item_images"):', src)
        self.assertIn("if auto_key not in lp and auto_key in sp_prod:", src)


class TestV4FastPhoneControl(unittest.TestCase):
    """V4.0 极速后端 / SKU 库存过滤 / 文末定位 / 拨轮单调 / publish-assist 离线单元测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_find_all_exact_sku_nodes_flags_out_of_stock(self):
        xml = """
        <hierarchy>
          <node text="CONCISETXM【唐小木】立领腰带中长大衣 DY26651" bounds="[396,519][1058,574]" />
          <node text="无库存" bounds="[900,600][1050,640]" />
          <node text="【唐小木】蜜熊手工钉钻半高领针织衫 S26576" bounds="[396,900][1058,955]" />
          <node text="库存 12" bounds="[900,980][1050,1020]" />
          <node text="【唐小木】百搭半高领针织打底衫 S26776" bounds="[396,1200][1058,1255]" />
          <node text="已售罄" bounds="[900,1280][1050,1320]" />
        </hierarchy>
        """
        nodes = dsp.find_all_exact_sku_nodes_in_xml(xml, "DY26651")
        self.assertEqual(len(nodes), 1)
        self.assertFalse(nodes[0]["in_stock"])
        self.assertIn("无库存", nodes[0]["stock_texts"])

        nodes2 = dsp.find_all_exact_sku_nodes_in_xml(xml, "S26576")
        self.assertEqual(len(nodes2), 1)
        self.assertTrue(nodes2[0]["in_stock"])

        # 全部无库存时精确查找必须返回 None；有库存项优先返回
        self.assertIsNone(dsp.find_exact_sku_node_in_xml(xml, "DY26651"))
        self.assertIsNone(dsp.find_exact_sku_node_in_xml(xml, "S26776"))
        hit = dsp.find_exact_sku_node_in_xml(xml, "S26576")
        self.assertIsNotNone(hit)
        self.assertTrue(hit["in_stock"])
        self.assertEqual(hit["checkbox_xy"], [70, 1025])

        # 前缀误匹配仍然拒绝
        self.assertEqual(dsp.find_all_exact_sku_nodes_in_xml(xml, "S267"), [])

    def test_find_all_exact_sku_nodes_ambiguous_all_in_stock(self):
        xml = """
        <hierarchy>
          <node text="大衣 DY26651 尺码S" bounds="[396,519][1058,574]" />
          <node text="大衣 DY26651 尺码M" bounds="[396,841][1058,896]" />
        </hierarchy>
        """
        nodes = dsp.find_all_exact_sku_nodes_in_xml(xml, "DY26651")
        self.assertEqual(len(nodes), 2)
        self.assertTrue(all(n["in_stock"] for n in nodes))

    def test_find_sku_tab_switch_target(self):
        xml = """
        <hierarchy>
          <node text="选品车" bounds="[40,300][300,360]" />
          <node text="我的橱窗" bounds="[380,300][700,360]" />
          <node text="专属高佣" bounds="[760,300][1040,360]" />
        </hierarchy>
        """
        target = dsp.find_sku_tab_switch_target(xml)
        self.assertIsNotNone(target)
        # V4.2：同屏多 Tab 时按 SKU_TAB_SWITCH_LABELS 顺序优先「专属高佣」
        self.assertEqual(dsp.SKU_TAB_SWITCH_LABELS, ("专属高佣", "我的橱窗"))
        self.assertEqual(target["label"], "专属高佣")
        self.assertEqual(target["center_xy"], [900, 330])

        # 仅有「我的橱窗」时回退到它
        xml_only_shop = '<hierarchy><node text="我的橱窗" bounds="[380,300][700,360]" /></hierarchy>'
        fallback = dsp.find_sku_tab_switch_target(xml_only_shop)
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback["label"], "我的橱窗")
        self.assertEqual(fallback["center_xy"], [540, 330])
        self.assertIsNone(dsp.find_sku_tab_switch_target("<hierarchy><node text='选品车' /></hierarchy>"))

    def test_verify_publish_copy_text_hashtag_and_compliance(self):
        ok = dsp.verify_publish_copy_text("秋冬大衣好看 #秋冬穿搭 #大衣 #显瘦 #女装", min_hashtags=4)
        self.assertTrue(ok["passed"])
        self.assertEqual(ok["hashtag_count"], 4)
        self.assertEqual(ok["violations"], [])

        short = dsp.verify_publish_copy_text("秋冬大衣好看 #秋冬穿搭", min_hashtags=4)
        self.assertFalse(short["passed"])
        self.assertEqual(short["hashtag_count"], 1)
        self.assertTrue(any("话题" in p for p in short["problems"]))

        bad = dsp.verify_publish_copy_text("到手只要¥89.9 #a #b #c #d", min_hashtags=4)
        self.assertFalse(bad["passed"])
        self.assertTrue(bad["violations"])

    def test_move_cursor_to_end_sends_repeated_dpad_down_then_move_end(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name)
        sent = []
        pub.keyevent = lambda code, wait=0.4: sent.append(code)
        pub.move_cursor_to_end(wait=0.0)
        self.assertEqual(sent, [20, 20, 20, 20, 123])

    def test_backend_auto_degrades_to_adb_when_u2_unavailable(self):
        backend = dsp.FastPhoneBackend("adb", "mock", requested="auto")
        self.assertEqual(backend.active, "pending")
        with mock.patch.dict(sys.modules, {"uiautomator2": None}):
            self.assertFalse(backend.ensure())
        self.assertEqual(backend.active, "adb")
        self.assertFalse(backend.is_u2)

    def test_backend_explicit_u2_raises_on_connect_failure(self):
        backend = dsp.FastPhoneBackend("adb", "mock", requested="u2")
        with mock.patch.dict(sys.modules, {"uiautomator2": None}):
            with self.assertRaises(RuntimeError):
                backend.ensure()

    def test_backend_u2_reuses_single_device_and_ocr(self):
        calls = []

        class FakeDevice:
            def window_size(self):
                return (1080, 2400)

            def click(self, x, y):
                calls.append(("click", x, y))

            def screenshot(self, filename):
                Path(filename).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

            def dump_hierarchy(self):
                return "<hierarchy><node text='ok' bounds='[0,0][10,10]' /></hierarchy>"

            def press(self, key):
                calls.append(("press", key))

            def swipe(self, *a, **kw):
                calls.append(("swipe", a))

        fake_u2 = mock.Mock()
        fake_u2.connect.return_value = FakeDevice()
        backend = dsp.FastPhoneBackend("adb", "mock", requested="u2")
        with mock.patch.dict(sys.modules, {"uiautomator2": fake_u2}):
            self.assertTrue(backend.ensure())
            self.assertTrue(backend.ensure())
        self.assertEqual(fake_u2.connect.call_count, 1)
        self.assertEqual(backend.active, "u2")

    def test_publisher_screencap_uses_adb_memory_stream_and_falls_back(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._use_u2 = lambda: False
        png = b"\x89PNG\r\n\x1a\n" + b"payload"
        with mock.patch.object(dsp, "adb_screencap_bytes", return_value=png):
            out = pub.screencap("shot.png")
        self.assertEqual(out.read_bytes(), png)
        self.assertEqual(out, Path(self.tmp.name) / "shot.png")

        fallback_calls = []

        def fake_adb(*args, **kwargs):
            fallback_calls.append(list(args))
            target = Path(args[2]) if args[0] == "pull" else None
            if target:
                target.write_bytes(b"\x89PNG\r\n\x1a\nfallback")
            return subprocess.CompletedProcess(["adb"], 0, "", "")

        pub.adb = fake_adb
        with mock.patch.object(dsp, "adb_screencap_bytes", return_value=None):
            out2 = pub.screencap("shot2.png")
        self.assertEqual(out2.read_bytes(), b"\x89PNG\r\n\x1a\nfallback")
        self.assertIn(["shell", "screencap", "-p", "/data/local/tmp/_dy_pub_scr.png"], fallback_calls)

    def test_input_chinese_text_uses_adbkeyboard_and_restores_ime(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._use_u2 = lambda: False
        calls = []

        def fake_adb(*args, **kwargs):
            calls.append(list(args))
            if args[:3] == ("shell", "settings", "get"):
                return subprocess.CompletedProcess(["adb"], 0, "com.sohu.inputmethod.sogou/.SogouIME\n", "")
            return subprocess.CompletedProcess(["adb"], 0, "", "")

        pub.adb = fake_adb
        with mock.patch("time.sleep") as mock_sleep:
            result = pub.input_chinese_text("立领腰带中长大衣")
        self.assertEqual(result["input_method"], "adbkeyboard_b64")
        self.assertTrue(result["slow_type"])
        self.assertGreaterEqual(result["chunks_count"], 4)
        self.assertIn(["shell", "ime", "set", "com.android.adbkeyboard/.AdbIME"], calls)
        b64_calls = [c for c in calls if "ADB_INPUT_B64" in c]
        self.assertEqual(len(b64_calls), result["chunks_count"])
        reconstructed = "".join(base64.b64decode(c[-1]).decode("utf-8") for c in b64_calls)
        self.assertEqual(reconstructed, "立领腰带中长大衣")
        self.assertEqual(mock_sleep.call_count, result["chunks_count"] - 1)
        self.assertEqual(calls[-1], ["shell", "ime", "set", "com.sohu.inputmethod.sogou/.SogouIME"])

        # slow_type=False 保留单次整段发送能力
        calls.clear()
        result_fast = pub.input_chinese_text("立领腰带中长大衣", slow_type=False)
        self.assertFalse(result_fast["slow_type"])
        self.assertEqual(result_fast["chunks_count"], 1)
        self.assertEqual(len([c for c in calls if "ADB_INPUT_B64" in c]), 1)

        with self.assertRaises(ValueError):
            pub.input_chinese_text("   ")

    def test_set_short_title_rejects_noncompliant_copy(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        res = pub.set_short_title("到手只要¥89.9")
        self.assertFalse(res["accepted"])
        self.assertTrue(res["violations"])

    def test_publish_assist_fail_closed_without_final_click(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._use_u2 = lambda: False
        pub.launch_cloned_douyin = lambda: None
        pub.check_quota_limit_on_screen = lambda *a, **kw: None
        pub.dump_xml = lambda name: (
            '<hierarchy><node text="大衣 DY26651" bounds="[396,519][1058,574]" />'
            '<node text="无库存" bounds="[900,600][1050,640]" /></hierarchy>'
        )
        pub.screencap = lambda name: Path(self.tmp.name) / "assist.png"
        result = _assist_with_media(pub,
            sku_id="DY26651", publish_mode="immediate", auto_navigate=False, ignore_local_quota=True
        )
        self.assertEqual(result["status"], "NO_IN_STOCK_SKU")
        self.assertFalse(result["final_publish_clicked"])
        self.assertTrue(any(s["state"] == "NO_IN_STOCK_SKU" for s in result["states"]))
        self.assertTrue(any(s["state"] == "QUOTA_OK" for s in result["states"]))

    def test_publish_assist_reports_ambiguous_sku(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._use_u2 = lambda: False
        pub.launch_cloned_douyin = lambda: None
        pub.check_quota_limit_on_screen = lambda *a, **kw: None
        pub.dump_xml = lambda name: (
            '<hierarchy><node text="CONCISETXM【唐小木】大衣 DY26651 尺码S" bounds="[396,519][1058,574]" />'
            '<node text="CONCISETXM【唐小木】大衣 DY26651 尺码M" bounds="[396,841][1058,896]" /></hierarchy>'
        )
        pub.screencap = lambda name: Path(self.tmp.name) / "assist.png"
        result = _assist_with_media(pub, sku_id="DY26651", auto_navigate=False, ignore_local_quota=True)
        self.assertEqual(result["status"], "AMBIGUOUS_SKU")
        self.assertEqual(len(result["candidates"]), 2)

    def test_publish_assist_reports_quota_exceeded(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._use_u2 = lambda: False
        pub.launch_cloned_douyin = lambda: None

        def raise_quota(*a, **kw):
            raise dsp.QuotaLimitExceededError("购物车视频数量已经达到限额")

        pub.check_quota_limit_on_screen = raise_quota
        pub.screencap = lambda name: Path(self.tmp.name) / "assist.png"
        result = _assist_with_media(pub, publish_mode="immediate", auto_navigate=False, ignore_local_quota=True)
        self.assertEqual(result["status"], "QUOTA_EXCEEDED")
        self.assertFalse(result["final_publish_clicked"])

    def test_resolve_picker_delta_is_strictly_linear_no_wrap(self):
        # 抖音时间滚轮是有界线性滚轮：恒返回 tgt - cur，绝不跨 00/59 回卷
        self.assertEqual(dsp.resolve_picker_delta(0, 55, wrap=60), 55)
        self.assertEqual(dsp.resolve_picker_delta(55, 5, wrap=60), -50)
        self.assertEqual(dsp.resolve_picker_delta(0, 23, wrap=24), 23)
        self.assertEqual(dsp.resolve_picker_delta(23, 0, wrap=24), -23)
        self.assertEqual(dsp.resolve_picker_delta(10, 17, wrap=60), 7)
        self.assertEqual(dsp.resolve_picker_delta(17, 10, wrap=60), -7)
        self.assertEqual(dsp.resolve_picker_delta(17, 17, wrap=60), 0)
        self.assertEqual(dsp.resolve_picker_delta(0, 0), 0)
        # wrap 仅为签名兼容保留，传入与否结果一致
        self.assertEqual(
            dsp.resolve_picker_delta(0, 55, wrap=60), dsp.resolve_picker_delta(0, 55)
        )
        self.assertEqual(dsp.resolve_picker_delta(2, 5), 3)
        self.assertEqual(dsp.resolve_picker_delta(5, 2), -3)

    def test_backend_ensure_injects_adb_path_env(self):
        adb_exe = Path(self.tmp.name) / "platform-tools" / "adb.exe"
        adb_exe.parent.mkdir(parents=True, exist_ok=True)
        adb_exe.write_bytes(b"fake-adb")

        class FakeDevice:
            def window_size(self):
                return (1080, 2400)

        fake_u2 = mock.Mock()
        fake_u2.connect.return_value = FakeDevice()
        backend = dsp.FastPhoneBackend(str(adb_exe), "mock", requested="u2")
        with mock.patch.dict(sys.modules, {"uiautomator2": fake_u2}), mock.patch.dict(
            os.environ, {"PATH": "/usr/bin"}, clear=False
        ):
            os.environ.pop("ADBUTILS_ADB_PATH", None)
            self.assertTrue(backend.ensure())
            self.assertEqual(os.environ["ADBUTILS_ADB_PATH"], str(adb_exe))
            self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], str(adb_exe.parent))

    def test_backend_ensure_skips_env_injection_when_adb_missing(self):
        backend = dsp.FastPhoneBackend(
            str(Path(self.tmp.name) / "nope" / "adb.exe"), "mock", requested="auto"
        )
        fake_u2 = mock.Mock()
        fake_u2.connect.side_effect = OSError("no adb")
        with mock.patch.dict(sys.modules, {"uiautomator2": fake_u2}), mock.patch.dict(
            os.environ, {"PATH": "/usr/bin"}, clear=False
        ):
            os.environ.pop("ADBUTILS_ADB_PATH", None)
            self.assertFalse(backend.ensure())
            self.assertNotIn("ADBUTILS_ADB_PATH", os.environ)
            self.assertEqual(os.environ["PATH"], "/usr/bin")

    def test_backend_ensure_does_not_duplicate_path_entry(self):
        adb_exe = Path(self.tmp.name) / "pt" / "adb.exe"
        adb_exe.parent.mkdir(parents=True, exist_ok=True)
        adb_exe.write_bytes(b"fake-adb")

        class FakeDevice:
            def window_size(self):
                return (1080, 2400)

        fake_u2 = mock.Mock()
        fake_u2.connect.return_value = FakeDevice()
        backend = dsp.FastPhoneBackend(str(adb_exe), "mock", requested="u2")
        existing = os.pathsep.join([str(adb_exe.parent), "/usr/bin"])
        with mock.patch.dict(sys.modules, {"uiautomator2": fake_u2}), mock.patch.dict(
            os.environ, {"PATH": existing}, clear=False
        ):
            self.assertTrue(backend.ensure())
            self.assertEqual(os.environ["PATH"], existing)
            self.assertEqual(os.environ["PATH"].count(str(adb_exe.parent)), 1)

    def test_tap_and_swipe_apply_human_coordinate_jitter(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._use_u2 = lambda: False
        calls = []
        pub.adb = lambda *args, **kwargs: calls.append(list(args)) or subprocess.CompletedProcess(["adb"], 0, "", "")
        with mock.patch("time.sleep"):
            for _ in range(5):
                pub.tap(500, 800, wait=0.1)
                pub.swipe(500, 1800, 500, 1200, duration_ms=350, wait=0.1)
        tap_calls = [c for c in calls if c[:3] == ["shell", "input", "tap"]]
        swipe_calls = [c for c in calls if c[:3] == ["shell", "input", "swipe"]]
        self.assertEqual(len(tap_calls), 5)
        for c in tap_calls:
            tx, ty = int(c[3]), int(c[4])
            self.assertTrue(4 <= abs(tx - 500) <= 7)
            self.assertTrue(4 <= abs(ty - 800) <= 7)
        self.assertEqual(len(swipe_calls), 5)
        for c in swipe_calls:
            sx1, sy1, sx2, sy2, dur = int(c[3]), int(c[4]), int(c[5]), int(c[6]), int(c[7])
            self.assertTrue(4 <= abs(sx1 - 500) <= 7)
            self.assertTrue(4 <= abs(sy1 - 1800) <= 7)
            self.assertTrue(4 <= abs(sx2 - 500) <= 7)
            self.assertTrue(4 <= abs(sy2 - 1200) <= 7)
            self.assertTrue(80 <= dur <= 450)

    def test_backend_close_stops_uiautomator_and_ignores_errors(self):
        dev = mock.Mock()
        fake_u2 = mock.Mock()
        fake_u2.connect.return_value = dev
        backend = dsp.FastPhoneBackend("adb", "mock", requested="u2")
        with mock.patch.dict(sys.modules, {"uiautomator2": fake_u2}):
            self.assertTrue(backend.ensure())
        backend.close()
        dev.stop_uiautomator.assert_called_once()
        # 再次 close 不应重复调用或抛错
        backend.close()
        dev.stop_uiautomator.assert_called_once()

        dev2 = mock.Mock()
        dev2.stop_uiautomator.side_effect = RuntimeError("device offline")
        backend._device = dev2
        backend.close()


class TestV41NavigationAndPrecheck(unittest.TestCase):
    """V4.1 本地限额预检、无线端点自动读取、前段拟人导航状态机与 finally 释放测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tz_bj = dt.timezone(dt.timedelta(hours=8))
        self.now = dt.datetime(2026, 12, 13, 18, 0, tzinfo=self.tz_bj)

    def test_detect_douyin_publish_screen_from_real_mi10s_xml_patterns(self):
        home_xml = (
            '<hierarchy><node content-desc="首页，按钮" bounds="[57,2192][149,2255]" />'
            '<node content-desc="拍摄，按钮" bounds="[427,2161][642,2291]" /></hierarchy>'
        )
        cam_xml = (
            '<hierarchy><node content-desc="拍摄，按钮" bounds="[402,1781][677,2056]" />'
            '<node text="分段拍" bounds="[268,1677][463,1801]" />'
            '<node text="相册" bounds="[762,1986][955,2035]" /></hierarchy>'
        )
        album_xml = (
            '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" />'
            '<node text="全部" bounds="[67,266][149,321]" />'
            '<node text="视频" bounds="[283,266][365,321]" />'
            '<node text="图片" bounds="[499,266][581,321]" /></hierarchy>'
        )
        editor_xml = (
            '<hierarchy><node text="选音乐" bounds="[400,100][600,160]" />'
            '<node text="剪辑" bounds="[900,400][1000,460]" />'
            '<node text="下一步" bounds="[820,2100][1020,2200]" /></hierarchy>'
        )
        pub_xml = (
            '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" />'
            '<node text="添加标题" bounds="[44,781][1058,867]" />'
            '<node text="添加标签" bounds="[132,1781][296,1834]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        pub_modified_xml = (
            '<hierarchy><node text="修改封面" bounds="[502,626][634,671]" />'
            '<node text="添加标签" bounds="[132,1781][296,1834]" /></hierarchy>'
        )
        cover_xml = (
            '<hierarchy><node text="取消" bounds="[44,112][220,189]" />'
            '<node text="保存" bounds="[860,112][1036,189]" />'
            '<node text="相册" bounds="[959,1388][1015,1426]" />'
            '<node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>'
        )
        tag_xml = (
            '<hierarchy><node text="添加标签" bounds="[458,1036][622,1091]" />'
            '<node text="商品" bounds="[138,1185][220,1240]" />'
            '<node text="添加作品同款商品" bounds="[708,1185][1036,1240]" />'
            '<node text="小程序" bounds="[138,1340][261,1395]" /></hierarchy>'
        )
        prod_xml = (
            '<hierarchy><node text="选品车" bounds="[40,300][300,360]" />'
            '<node text="我的橱窗" bounds="[380,300][700,360]" /></hierarchy>'
        )

        self.assertEqual(dsp.detect_douyin_publish_screen(home_xml), "HOME_FEED")
        self.assertEqual(dsp.detect_douyin_publish_screen(cam_xml), "CAMERA_SHOOT")
        self.assertEqual(dsp.detect_douyin_publish_screen(album_xml), "ALBUM_PICKER")
        self.assertEqual(dsp.detect_douyin_publish_screen(editor_xml), "VIDEO_EDITOR")
        self.assertEqual(dsp.detect_douyin_publish_screen(pub_xml), "PUBLISH_PAGE")
        self.assertEqual(dsp.detect_douyin_publish_screen(pub_modified_xml), "PUBLISH_PAGE")
        self.assertEqual(dsp.detect_douyin_publish_screen(cover_xml), "COVER_EDITOR")
        self.assertEqual(dsp.detect_douyin_publish_screen(tag_xml), "TAG_SHEET")
        self.assertEqual(dsp.detect_douyin_publish_screen(prod_xml), "PRODUCT_SEARCH")
        self.assertEqual(dsp.detect_douyin_publish_screen("<hierarchy><node text='其他' /></hierarchy>"), "UNKNOWN")

    def test_find_album_first_media_node_picks_top_left_root_view(self):
        xml = """
        <hierarchy>
          <node class="android.widget.RelativeLayout" resource-id="com.ss.android.ugc.aweme:id/x3u" clickable="true" bounds="[0,239][216,349]" />
          <node class="android.widget.FrameLayout" resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[361,349][718,706]" />
          <node class="android.widget.FrameLayout" resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" />
          <node class="android.widget.FrameLayout" resource-id="com.ss.android.ugc.aweme:id/jqg" clickable="true" bounds="[179,349][357,527]" />
        </hierarchy>
        """
        node = dsp.find_album_first_media_node(xml)
        self.assertIsNotNone(node)
        self.assertEqual(node["bounds"], [0, 349, 357, 706])
        self.assertEqual(node["center_xy"], [178, 527])

    def test_check_local_daily_quota_and_cli_precheck_quota(self):
        qpath = Path(self.tmp.name) / "publish_queue.json"
        qpath.write_text(
            json.dumps(
                {
                    "schema_version": "3.9",
                    "items": [
                        {"sku_id": "DY26651", "status": "SCHEDULED", "scheduled_datetime": "2026-12-13 11:45"},
                        {"sku_id": "S26576", "status": "SCHEDULED", "scheduled_datetime": "2026-12-13 20:20"},
                        {"sku_id": "S26776", "status": "QUOTA_DEFERRED", "deferred_date": "2026-12-13"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res_today = dsp.check_local_daily_quota(qpath, daily_quota=2, schedule_date="today", now=self.now)
        self.assertEqual(res_today["target_date"], "2026-12-13")
        self.assertEqual(res_today["scheduled_count"], 2)
        self.assertEqual(res_today["remaining"], 0)
        self.assertTrue(res_today["quota_full"])
        self.assertEqual(res_today["scheduled_skus"], ["DY26651", "S26576"])

    def test_quota_deduplicates_scheduled_skus_and_counts_target_day_published(self):
        qpath = Path(self.tmp.name) / "dedupe_queue.json"
        qpath.write_text(json.dumps({"items": [
            {"sku_id": "LOW", "status": "PUBLISHED", "published_datetime": "2026-12-13 09:00"},
            {"sku_id": "LOW", "status": "SCHEDULED", "scheduled_datetime": "2026-12-13 11:45"},
            {"sku_id": "HIGH", "status": "SCHEDULED", "scheduled_datetime": "2026-12-13 20:20"},
            {"sku_id": "CARRY", "status": "QUOTA_DEFERRED", "deferred_date": "2026-12-13"},
        ]}), encoding="utf-8")
        result = dsp.check_local_daily_quota(qpath, daily_quota=2, schedule_date="today", now=self.now)
        self.assertEqual(result["published_skus"], ["LOW"])
        self.assertEqual(result["scheduled_skus"], ["HIGH"])
        self.assertTrue(result["quota_full"])

        res_tmr = dsp.check_local_daily_quota(qpath, daily_quota=2, schedule_date="tomorrow", now=self.now)
        self.assertEqual(res_tmr["target_date"], "2026-12-14")
        self.assertFalse(res_tmr["quota_full"])
        self.assertEqual(res_tmr["remaining"], 2)

        rc_full = dsp.main(
            ["--action", "precheck-quota", "--queue-path", str(qpath), "--daily-quota", "2", "--schedule-date", "2026-12-13"]
        )
        self.assertEqual(rc_full, 3)

        rc_ok = dsp.main(
            ["--action", "precheck-quota", "--queue-path", str(qpath), "--daily-quota", "2", "--schedule-date", "2026-12-14"]
        )
        self.assertEqual(rc_ok, 0)

    def test_resolve_default_wireless_serial_precedence(self):
        cache1 = Path(self.tmp.name) / "cache1.json"
        cache1.write_text(json.dumps({"serial": "10.0.0.1:5555"}), encoding="utf-8")
        with mock.patch.object(dsp, "DEFAULT_WIRELESS_CACHE_PATH", str(cache1)):
            with mock.patch.dict(os.environ, {"ADB_WIRELESS_TARGET": "10.0.0.2:5555"}, clear=False):
                self.assertEqual(dsp.resolve_default_wireless_serial("10.0.0.9:5555"), "10.0.0.9:5555")
                self.assertEqual(dsp.resolve_default_wireless_serial(""), "10.0.0.2:5555")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADB_WIRELESS_TARGET", None)
                self.assertEqual(dsp.resolve_default_wireless_serial(""), "10.0.0.1:5555")

    def test_navigate_to_publish_page_full_sequence(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter(
            [
                '<hierarchy><node content-desc="首页，按钮" bounds="[57,2192][149,2255]" /><node content-desc="拍摄，按钮" bounds="[427,2161][642,2291]" /></hierarchy>',
                '<hierarchy><node text="分段拍" bounds="[268,1677][463,1801]" /><node text="相册" bounds="[762,1986][955,2035]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node text="全部" bounds="[67,266][149,321]" /><node text="视频" bounds="[283,266][365,321]" /><node text="图片" bounds="[499,266][581,321]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node text="下一步" bounds="[820,2100][1020,2200]" /></hierarchy>',
                '<hierarchy><node text="剪辑" bounds="[900,400][1000,460]" /><node text="下一步" bounds="[820,2100][1020,2200]" /></hierarchy>',
                '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        res = pub.navigate_to_publish_page(pause_range=(0.0, 0.0))
        self.assertEqual(res["screen"], "PUBLISH_PAGE")
        self.assertEqual(
            res["steps"],
            [
                "TAP_HOME_SHOOT",
                "TAP_CAMERA_ALBUM",
                "TAP_ALBUM_VIDEO_TAB",
                "TAP_ALBUM_FIRST_VIDEO",
                "TAP_ALBUM_NEXT",
                "TAP_EDITOR_NEXT",
            ],
        )
        self.assertEqual(len(taps), 6)

    def test_apply_custom_cover_from_album_sequence(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter(
            [
                '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
                '<hierarchy><node text="保存" bounds="[860,112][1036,189]" /><node text="相册" bounds="[959,1388][1015,1426]" /><node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" /></hierarchy>',
                '<hierarchy><node text="保存" bounds="[860,112][1036,189]" /><node text="相册" bounds="[959,1388][1015,1426]" /><node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>',
                '<hierarchy><node text="修改封面" bounds="[502,626][634,671]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        res = pub.apply_custom_cover_from_album(pause_range=(0.0, 0.0))
        self.assertTrue(res["cover_applied"])
        self.assertEqual(
            res["steps"],
            ["TAP_EDIT_COVER", "TAP_COVER_ALBUM", "TAP_COVER_FIRST_IMAGE", "TAP_COVER_SAVE"],
        )
        self.assertEqual(len(taps), 4)

    def test_open_product_tag_and_check_quota_normal_and_fail_closed(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub.tap = lambda x, y, wait=0.0, **kw: None
        pub.check_quota_limit_on_screen = lambda *a, **kw: None
        xml_seq = iter(
            [
                '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" /><node text="添加标签" bounds="[132,1781][296,1834]" /></hierarchy>',
                '<hierarchy><node text="添加标签" bounds="[458,1036][622,1091]" /><node text="添加作品同款商品" bounds="[708,1185][1036,1240]" /><node text="小程序" bounds="[138,1340][261,1395]" /></hierarchy>',
                '<hierarchy><node text="选品车" bounds="[40,300][300,360]" /><node text="我的橱窗" bounds="[380,300][700,360]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        res = pub.open_product_tag_and_check_quota(pause_range=(0.0, 0.0))
        self.assertTrue(res["quota_ok"])
        self.assertEqual(res["screen"], "PRODUCT_SEARCH")

        # 命中限额弹窗时必须原样抛出 QuotaLimitExceededError
        pub2 = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub2.tap = lambda x, y, wait=0.0, **kw: None
        pub2.check_quota_limit_on_screen = mock.Mock(
            side_effect=dsp.QuotaLimitExceededError("购物车视频数量已经达到限额")
        )
        xml_seq2 = iter(
            [
                '<hierarchy><node text="添加标签" bounds="[458,1036][622,1091]" /><node text="添加作品同款商品" bounds="[708,1185][1036,1240]" /><node text="小程序" bounds="[138,1340][261,1395]" /></hierarchy>',
            ]
        )
        pub2.dump_xml = lambda name: next(xml_seq2)
        with self.assertRaises(dsp.QuotaLimitExceededError):
            pub2.open_product_tag_and_check_quota(pause_range=(0.0, 0.0))

    def test_publish_assist_local_quota_full_early_exit_and_finally_closes_backend(self):
        qpath = Path(self.tmp.name) / "publish_queue.json"
        today_str = dsp.resolve_beijing_now().strftime("%Y-%m-%d")
        qpath.write_text(
            json.dumps(
                {
                    "schema_version": "3.9",
                    "items": [
                        {"sku_id": "A1", "status": "SCHEDULED", "scheduled_datetime": f"{today_str} 11:45"},
                        {"sku_id": "A2", "status": "SCHEDULED", "scheduled_datetime": f"{today_str} 20:20"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._backend.close = mock.Mock()
        pub.launch_cloned_douyin = mock.Mock()
        res = _assist_with_media(pub,
            queue_path=str(qpath),
            daily_quota=2,
            publish_mode="immediate",
            pause_range=(0.0, 0.0),
        )
        self.assertEqual(res["status"], "LOCAL_QUOTA_FULL")
        self.assertFalse(res["final_publish_clicked"])
        self.assertIn("precheck_quota", res["step_timings_ms"])
        pub.launch_cloned_douyin.assert_not_called()
        pub._backend.close.assert_called_once()

    def test_publish_assist_full_auto_navigate_happy_path_and_finally_closes_backend(self):
        qpath = Path(self.tmp.name) / "empty_queue.json"
        video_path = Path(self.tmp.name) / "v.mp4"
        cover_path = Path(self.tmp.name) / "c.jpg"
        video_path.write_bytes(b"synthetic video fixture")
        cover_path.write_bytes(b"synthetic cover fixture")
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._backend.close = mock.Mock()
        pub.tap = lambda x, y, wait=0.0, **kw: None
        pub.push_and_scan_media = lambda v, c, tag="": ("DY26651-00000000000000000000000000000000", "/r/v.mp4", "/r/c.jpg")
        pub.launch_cloned_douyin = lambda: None
        pub.navigate_to_publish_page = lambda **kw: {"screen": "PUBLISH_PAGE", "steps": ["TAP_HOME_SHOOT"]}
        pub.apply_custom_cover_from_album = lambda **kw: {"cover_applied": True, "steps": ["TAP_EDIT_COVER"]}
        pub.open_product_tag_and_check_quota = lambda **kw: {"quota_ok": True, "steps": ["TAP_ADD_TAG"]}
        pub.set_short_title = lambda t: {"accepted": True, "short_title": t, "violations": [],
                                         "confirm_clicked": True, "returned_to_publish_page": True}
        pub.append_hashtag_chips = lambda count=4: {"added_hashtags": ["#a", "#b", "#c", "#d"], "count": 4}
        captured_hint = {}

        def fake_verify(min_hashtags=4, product_hint=""):
            captured_hint["min_hashtags"] = min_hashtags
            captured_hint["product_hint"] = product_hint
            return {
                "passed": True,
                "hashtag_count": 4,
                "screen_text_found": True,
                "problems": [],
            }

        pub.verify_publish_copy_on_screen = fake_verify
        pub.screencap = lambda name: Path(self.tmp.name) / "ready.png"

        xml_seq = iter(
            [
                # 首次选品车无结果，存在「我的橱窗」Tab
                '<hierarchy><node text="选品车" bounds="[40,300][300,360]" /><node text="我的橱窗" bounds="[380,300][700,360]" /></hierarchy>',
                # 切换「我的橱窗」后命中唯一有库存 SKU
                '<hierarchy><node text="CONCISETXM【唐小木】立领腰带中长大衣 DY26651" bounds="[396,519][1058,574]" /></hierarchy>',
                # 发布页（触发 append_hashtag_chips）
                '<hierarchy><node text="修改封面" bounds="[502,626][634,671]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)

        probe_ok = subprocess.CompletedProcess(["ffprobe"], 0, '{"format":{"duration":"52.0"}}', "")
        with mock.patch.object(dsp.subprocess, "run", return_value=probe_ok):
            res = pub.publish_assist(
                video=str(video_path),
                cover=str(cover_path),
                sku_id="DY26651",
                short_title="立领腰带中长大衣",
                publish_mode="immediate",
                entry_mode="home_shoot",
                queue_path=str(qpath),
                pause_range=(0.0, 0.0),
            )
        self.assertEqual(res["status"], "AWAITING_FINAL_CONFIRM")
        self.assertFalse(res["final_publish_clicked"])
        self.assertIn("navigate_to_publish_page", res["step_timings_ms"])
        self.assertIn("apply_custom_cover", res["step_timings_ms"])
        self.assertIn("open_product_tag_and_check_quota", res["step_timings_ms"])
        self.assertIn("sku_match", res["step_timings_ms"])
        self.assertTrue(any(s["state"] == "SKU_TAB_SWITCHED" for s in res["states"]))
        self.assertTrue(any(s["state"] == "SKU_MATCHED" for s in res["states"]))
        # P1-B：入口必须把已核实商品标题（选品车命中卡片标题）透传给话题兜底
        self.assertEqual(
            captured_hint["product_hint"],
            "CONCISETXM【唐小木】立领腰带中长大衣 DY26651",
            f"publish_assist 必须透传已核实商品标题: {captured_hint}",
        )
        pub._backend.close.assert_called_once()


class TestV42TopicNormalization(unittest.TestCase):
    """V4.2 发布链路：话题严格去重 / 过滤跑偏 / 核心检索词兜底 / 数量收敛。"""

    def test_dedupe_repeated_topic(self):
        text = "这件短款羽绒服真的显瘦 #时尚短款羽绒服 #鹅绒服 #时尚短款羽绒服 #显瘦"
        res = dsp.normalize_publish_topics(text, product_hint="鹅绒服")
        topics = res["topics"]
        self.assertEqual(len(topics), len({dsp._topic_key(t) for t in topics}),
                         f"话题必须严格去重: {topics}")
        self.assertEqual(topics.count("#时尚短款羽绒服"), 1, f"重复话题未去重: {topics}")
        self.assertTrue(any("#时尚短款羽绒服" in d for d in res["dropped"]))

    def test_filter_off_topic_travel_tags(self):
        text = "鹅绒服保暖又轻 #鹅绒服 #旅游穿搭攻略 #出游穿什么 #显瘦"
        res = dsp.normalize_publish_topics(text, product_hint="鹅绒服女装")
        joined = " ".join(res["topics"])
        self.assertNotIn("旅游穿搭攻略", joined, f"跑偏话题未过滤: {res['topics']}")
        self.assertNotIn("出游穿什么", joined, f"跑偏话题未过滤: {res['topics']}")
        self.assertIn("#鹅绒服", joined)

    def test_core_keyword_fallback_apparel(self):
        res = dsp.normalize_publish_topics(
            "这件短款羽绒服超显瘦", product_hint="唐小木女装 鹅绒服")
        topics = res["topics"]
        self.assertIn("#唐小木", topics, f"必须兜底品牌词: {topics}")
        self.assertIn("#鹅绒服", topics, f"鹅绒服品类必须兜底 #鹅绒服: {topics}")
        self.assertIn("#秋冬女生的年度风格穿搭", topics, f"需兜底官方热榜词: {topics}")
        self.assertGreaterEqual(len(topics), 4, f"总话题数应 >= 4: {topics}")
        self.assertLessEqual(len(topics), 5, f"总话题数应 <= 5: {topics}")

    def test_core_keyword_fallback_shoes(self):
        res = dsp.normalize_publish_topics(
            "加绒雪地靴真的不冷", product_hint="唐小木女鞋 雪地靴")
        topics = res["topics"]
        self.assertIn("#唐小木", topics)
        self.assertIn("#雪地靴", topics, f"女鞋品类必须兜底 #雪地靴: {topics}")
        self.assertTrue(4 <= len(topics) <= 5, f"总话题数应 4~5: {topics}")

    def test_topic_count_capped_and_text_rebuilt(self):
        text = "正文 #a1 #a2 #a3 #a4 #a5 #a6 #a7"
        res = dsp.normalize_publish_topics(text, product_hint="女装")
        self.assertLessEqual(len(res["topics"]), 5, f"话题数必须收敛到 <=5: {res['topics']}")
        self.assertEqual(dsp.count_hashtags(res["text"]), len(res["topics"]),
                         f"重建正文的话题数应与 topics 一致: {res['text']}")
        self.assertTrue(res["text"].startswith("正文"), f"主体文案应保留在前: {res['text']}")
        self.assertTrue(dsp.verify_publish_copy_text(res["text"], min_hashtags=4)["passed"])

    def test_clean_text_unchanged_semantics(self):
        res = dsp.normalize_publish_topics("干净文案 #唐小木 #鹅绒服", product_hint="鹅绒服")
        self.assertEqual(res["topics"][:2], ["#唐小木", "#鹅绒服"])
        self.assertEqual(res["dropped"], [])

    # ---- P1-3：严禁商品属性误述 ----

    def test_duck_down_never_gets_goose_down_topic(self):
        """鸭绒外套绝不能被补成 #鹅绒服（材质属性误述）。"""
        res = dsp.normalize_publish_topics(
            "鸭绒外套轻薄保暖", product_hint="唐小木 鸭绒外套 羽绒服")
        topics = res["topics"]
        self.assertEqual(res["category"], "down", f"应识别为羽绒品类: {res}")
        self.assertNotIn("#鹅绒服", topics, f"鸭绒商品不得补 #鹅绒服: {topics}")
        self.assertIn("#唐小木", topics, f"品牌词必须保留: {topics}")
        self.assertIn("#羽绒服穿搭", topics, f"应只补通用羽绒品类词: {topics}")
        self.assertTrue(4 <= len(topics) <= 5, f"话题数应 4~5: {topics}")

    def test_martin_boots_never_get_snow_boots_topic(self):
        """马丁靴/普通鞋靴绝不能被补成 #雪地靴。"""
        for hint in ("唐小木 马丁靴", "唐小木 女鞋 短靴", "唐小木 鞋"):
            res = dsp.normalize_publish_topics("这双靴子很好穿", product_hint=hint)
            topics = res["topics"]
            self.assertEqual(res["category"], "shoe", f"{hint} 应识别为鞋类: {res}")
            self.assertNotIn("#雪地靴", topics, f"{hint} 不得补 #雪地靴: {topics}")
            self.assertIn("#女鞋穿搭", topics, f"{hint} 应补通用女鞋词: {topics}")
            self.assertIn("#唐小木", topics, f"{hint} 品牌词必须保留: {topics}")

    def test_attribute_topic_only_when_verified(self):
        """细分词只在已核实属性命中时出现。"""
        self.assertEqual(dsp.detect_attribute_topics("唐小木 鹅绒服"), ["#鹅绒服"])
        self.assertEqual(dsp.detect_attribute_topics("唐小木 雪地靴"), ["#雪地靴"])
        self.assertEqual(dsp.detect_attribute_topics("唐小木 鸭绒外套"), [])
        self.assertEqual(dsp.detect_attribute_topics("唐小木 马丁靴"), [])
        self.assertEqual(dsp.detect_attribute_topics("唐小木 女装"), [])

    def test_body_contrast_sentence_not_treated_as_attribute(self):
        """正文里的对比句（"比鹅绒服还暖"）不能当作材质证据。"""
        res = dsp.normalize_publish_topics(
            "这件鸭绒外套比鹅绒服还暖", product_hint="唐小木 鸭绒外套")
        self.assertNotIn("#鹅绒服", res["topics"],
                         f"正文对比句不得触发细分词: {res['topics']}")
        self.assertIn("#羽绒服穿搭", res["topics"])
        # P1-B：无 product_hint 时**不再**退回正文取证（正文不足以证明本品材质）
        res2 = dsp.normalize_publish_topics("鹅绒服很暖", product_hint="")
        self.assertNotIn("#鹅绒服", res2["topics"],
                         f"product_hint 缺失时禁止从正文猜材质: {res2['topics']}")

    def test_five_topics_keeps_brand_anchor(self):
        """已有 5 个有效话题但缺品牌词时，必须置换末尾弱词保留 #唐小木。"""
        text = "这件外套好看 #秋冬穿搭 #显瘦穿搭 #女装分享 #高性价比好物 #外套推荐"
        res = dsp.normalize_publish_topics(text, product_hint="唐小木 女装 外套")
        topics = res["topics"]
        self.assertIn("#唐小木", topics, f"5 话题时必须仍保留品牌词: {topics}")
        self.assertTrue(4 <= len(topics) <= 5, f"总话题数应维持 4~5: {topics}")
        self.assertEqual(len(topics), 5, f"满额时应置换而非追加到 6 个: {topics}")
        # 被置换的必须是末尾弱词（通用池成员），不得砍掉用户原有强词
        self.assertTrue(res["dropped"], f"应有被置换的记录: {res}")
        self.assertEqual(dsp.count_hashtags(res["text"]), len(topics))
        self.assertIn("#唐小木", res["text"])

    def test_brand_anchor_kept_when_already_present(self):
        """品牌词已在首位时不得重复添加，也不得被置换。"""
        text = "正文 #唐小木 #秋冬穿搭 #显瘦穿搭 #女装分享 #高性价比好物"
        res = dsp.normalize_publish_topics(text, product_hint="唐小木 女装")
        topics = res["topics"]
        self.assertEqual(topics.count("#唐小木"), 1, f"品牌词不得重复: {topics}")
        self.assertTrue(4 <= len(topics) <= 5, f"话题数应 4~5: {topics}")

    # ---- P1-B：无 product_hint 时禁止猜材质/季节；入口必须透传 product_hint ----

    def test_no_product_hint_never_guesses_goose_down_from_body(self):
        """P1-B 回归：无 product_hint 时"鸭绒外套比鹅绒服还暖"不得补 #鹅绒服。"""
        res = dsp.normalize_publish_topics("鸭绒外套比鹅绒服还暖", product_hint="")
        topics = res["topics"]
        self.assertNotIn("#鹅绒服", topics,
                         f"无 product_hint 时禁止从正文比较句猜材质: {topics}")
        self.assertNotIn("#雪地靴", topics, f"不得猜鞋型: {topics}")
        # 只允许品牌 + 中性穿搭词
        self.assertIn("#唐小木", topics, f"品牌锚点必须保留: {topics}")
        for t in topics:
            self.assertIn(
                t,
                {"#唐小木"} | set(dsp.NEUTRAL_TOPIC_POOL),
                f"无 product_hint 时只允许中性品牌/穿搭词: {topics}",
            )
        self.assertEqual(res["product_hint_used"], "")

    def test_no_product_hint_never_guesses_winter_coat_for_summer_dress(self):
        """P1-B 回归：无 product_hint 时"夏季连衣裙"不得补 #冬季外套。"""
        res = dsp.normalize_publish_topics("夏季连衣裙清爽显瘦", product_hint="")
        topics = res["topics"]
        self.assertNotIn("#冬季外套", topics,
                         f"无 product_hint 时禁止盲补季节外套词: {topics}")
        self.assertNotIn("#夏季穿搭", topics, f"无 product_hint 时同样不猜季节: {topics}")
        self.assertNotIn("#秋冬女生的年度风格穿搭", topics,
                         f"官方秋冬热榜词同样不得盲补: {topics}")
        self.assertNotIn("#秋冬穿搭", topics, f"通用池里的季节词也不得盲补: {topics}")
        for t in topics:
            self.assertIn(
                t,
                {"#唐小木"} | set(dsp.NEUTRAL_TOPIC_POOL),
                f"无 product_hint 时只允许中性品牌/穿搭词: {topics}",
            )

    def test_no_product_hint_keeps_existing_topics_untouched(self):
        """无 product_hint 时正文已有的话题照常保留，只是不再新增任何属性/季节词。"""
        res = dsp.normalize_publish_topics("鸭绒外套比鹅绒服还暖 #鸭绒外套", product_hint="")
        self.assertIn("#鸭绒外套", res["topics"], f"原有话题不得被删: {res['topics']}")
        self.assertNotIn("#鹅绒服", res["topics"])

    def test_verified_hint_still_enables_attribute_and_season(self):
        """有已核实标题时，材质/季节细分词照常生效（收口不得误伤正常链路）。"""
        res = dsp.normalize_publish_topics("鹅绒服很暖", product_hint="唐小木 鹅绒服")
        self.assertIn("#鹅绒服", res["topics"], f"已核实标题应命中材质细分词: {res['topics']}")
        self.assertEqual(res["product_hint_used"], "唐小木 鹅绒服")

    def test_summer_hint_gets_summer_not_winter(self):
        """已核实标题为夏季商品时不得补冬季词。"""
        res = dsp.normalize_publish_topics("清爽显瘦", product_hint="唐小木 夏季连衣裙")
        topics = res["topics"]
        self.assertNotIn("#冬季外套", topics, f"夏季商品不得补 #冬季外套: {topics}")
        self.assertNotIn("#秋冬女生的年度风格穿搭", topics)
        self.assertNotIn("#秋冬穿搭", topics, f"无秋冬信号不得补秋冬通用词: {topics}")

    def test_shoe_category_never_gets_coat_season_topic(self):
        """鞋靴类不得补 `#冬季外套`（外套属性误述）。"""
        res = dsp.normalize_publish_topics("很暖", product_hint="唐小木 加绒雪地靴")
        self.assertNotIn("#冬季外套", res["topics"], f"鞋靴不得补外套季节词: {res['topics']}")
        self.assertIn("#雪地靴", res["topics"], f"已核实雪地靴应命中细分词: {res['topics']}")

    def test_comparison_clause_stripped_even_from_verified_title(self):
        """标题本身含比较句时，被比较词不得被当成本品属性。"""
        res = dsp.normalize_publish_topics(
            "很暖", product_hint="唐小木 鸭绒外套 比鹅绒服还暖")
        self.assertNotIn("#鹅绒服", res["topics"],
                         f"标题里的比较句不得触发细分词: {res['topics']}")

    # ---- PR #24 P1：非外套冬季品不得补 `#冬季外套` ----

    def test_non_coat_winter_items_never_get_winter_coat_topic(self):
        """「冬季加绒裤」「加厚毛衣」等非外套冬季品只补中性 `#冬季穿搭`。"""
        for hint in ("唐小木 冬季加绒裤", "唐小木 加厚毛衣", "唐小木 冬季针织半身裙"):
            res = dsp.normalize_publish_topics("保暖显瘦", product_hint=hint)
            topics = res["topics"]
            self.assertNotIn(
                "#冬季外套", topics,
                f"{hint} 非外套冬季品不得补 #冬季外套: {topics}")
            self.assertIn(
                "#冬季穿搭", topics,
                f"{hint} 应补中性冬季词 #冬季穿搭: {topics}")
            self.assertTrue(4 <= len(topics) <= 5, f"话题数应 4~5: {topics}")

    def test_coat_winter_items_still_get_winter_coat_topic(self):
        """明确为外套/大衣/羽绒服/鹅绒服时仍补 `#冬季外套`（收口不得误伤）。"""
        for hint in ("唐小木 冬季大衣", "唐小木 鸭绒外套", "唐小木 鹅绒服"):
            res = dsp.normalize_publish_topics("保暖显瘦", product_hint=hint)
            topics = res["topics"]
            self.assertIn("#冬季外套", topics,
                          f"{hint} 明确外套类应补 #冬季外套: {topics}")
            self.assertNotIn("#冬季穿搭", topics,
                             f"{hint} 外套类不再重复补中性词: {topics}")

    def test_verified_season_topics_direct_unit(self):
        """_verified_season_topics：季节信号与外套属性解耦。"""
        self.assertEqual(
            dsp._verified_season_topics("唐小木 冬季加绒裤"), ["#冬季穿搭"])
        self.assertEqual(
            dsp._verified_season_topics("唐小木 加厚毛衣"), ["#冬季穿搭"])
        self.assertEqual(
            dsp._verified_season_topics("唐小木 冬季大衣"), ["#冬季外套"])
        # 鞋靴类仍一律不补
        self.assertEqual(
            dsp._verified_season_topics("唐小木 加绒雪地靴", "shoe"), [])
        # 夏季不受影响
        self.assertEqual(
            dsp._verified_season_topics("唐小木 夏季连衣裙"), ["#夏季穿搭"])

    def test_verify_copy_entry_passes_product_hint_through(self):
        """P1-B：verify-copy 入口必须把 product_hint 透传给 normalize_publish_topics。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", backend="adb")
        pub.read_edittext_text = lambda: "鸭绒外套比鹅绒服还暖"
        rep = pub.verify_publish_copy_on_screen(min_hashtags=4, product_hint="唐小木 鸭绒外套")
        self.assertEqual(rep["normalized"]["product_hint_used"], "唐小木 鸭绒外套")
        self.assertNotIn("#鹅绒服", rep["normalized"]["topics"])
        # 不传 product_hint 时不得猜材质
        rep_no_hint = pub.verify_publish_copy_on_screen(min_hashtags=4)
        self.assertEqual(rep_no_hint["normalized"]["product_hint_used"], "")
        self.assertNotIn("#鹅绒服", rep_no_hint["normalized"]["topics"])

    def test_cli_verify_copy_forwards_product_title(self):
        """P1-B：CLI --product-title 必须透传到 verify_publish_copy_on_screen。"""
        captured = {}

        class _FakePub:
            def verify_publish_copy_on_screen(self, min_hashtags=4, product_hint=""):
                captured["min_hashtags"] = min_hashtags
                captured["product_hint"] = product_hint
                return {"passed": True, "hashtag_count": 4}

            def close(self):
                captured["closed"] = True

        args = dsp.build_arg_parser().parse_args(
            ["--action", "verify-copy", "--min-hashtags", "4",
             "--product-title", "唐小木 鹅绒服"])
        with mock.patch.object(dsp, "resolve_default_wireless_serial", return_value="mock"), \
                mock.patch.object(dsp, "resolve_adb_binary", return_value="adb"), \
                mock.patch.object(dsp, "DouyinScheduledPublisher", return_value=_FakePub()):
            rc = dsp.main(["--action", "verify-copy", "--min-hashtags", "4",
                           "--product-title", "唐小木 鹅绒服"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["product_hint"], "唐小木 鹅绒服",
                         f"CLI 必须透传 --product-title: {captured}")


class TestGrowthPlanEntryNavigation(unittest.TestCase):
    """V4.3.1 新人成长计划「去发布」(+15% 官方流量扶持) 导航入口单测。"""

    def test_detect_screen_and_first_thumb_on_growth_plan_all_videos(self):
        xml = (
            '<hierarchy>'
            '<node clickable="true" bounds="[0,90][1080,239]" />'
            '<node text="所有视频" bounds="[410,104][598,225]" />'
            '<node clickable="true" bounds="[0,239][357,596]" />'
            '<node clickable="true" bounds="[361,239][718,596]" />'
            '</hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(xml), "ALBUM_PICKER")
        thumb = dsp.find_album_first_media_node(xml)
        self.assertIsNotNone(thumb)
        self.assertEqual(thumb["bounds"], [0, 239, 357, 596])

        preview_xml = (
            '<hierarchy>'
            '<node text="下一步" bounds="[800,2100][1020,2220]" />'
            '<node text="选择" bounds="[50,2100][200,2220]" />'
            '</hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(preview_xml), "VIDEO_EDITOR")

    def test_find_growth_plan_ocr_action_picks_video_publish_not_live_or_study(self):
        growth_items = [
            ("新人成长计划", 539, 244),
            ("电商视频投稿享专属流量激励", 325, 724),
            ("去发布", 919, 752),
            ("电商开播享专属流量激励", 288, 881),
            ("去备播", 919, 931),
            ("学习电商规则课程", 232, 1082),
            ("去学习", 918, 1110),
        ]
        act = dsp.find_growth_plan_ocr_action(growth_items)
        self.assertEqual(act["action"], "TAP_GROWTH_PLAN_PUBLISH")
        self.assertEqual(act["center_xy"], [919, 752])

        ecom_items = [
            ("全部数据", 160, 613),
            ("新人成长计划", 200, 1228),
            ("电商视频投稿享专属流量激励", 308, 1322),
            ("去查看", 911, 1349),
            ("选品广场", 153, 1684),
        ]
        act2 = dsp.find_growth_plan_ocr_action(ecom_items)
        self.assertEqual(act2["action"], "TAP_ECOMMERCE_GROWTH_PLAN")
        self.assertEqual(act2["center_xy"], [200, 1228])

        expired_items = [
            ("全部数据", 160, 613),
            ("结算佣金》", 915, 771),
            ("选品广场", 153, 1684),
        ]
        act3 = dsp.find_growth_plan_ocr_action(expired_items)
        self.assertEqual(act3["action"], "GROWTH_PLAN_UNAVAILABLE")

    def test_navigate_to_publish_page_growth_plan_full_sequence(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))

        xml_seq = iter([
            '<hierarchy><node content-desc="拍摄，按钮" bounds="[432,2162][647,2296]" />'
            '<node text="我" content-desc="我，按钮" bounds="[949,2197][995,2260]" /></hierarchy>',
            '<hierarchy><node content-desc="拍摄，按钮" bounds="[432,2162][647,2296]" />'
            '<node content-desc="电商带货" bounds="[44,1162][187,1294]" /></hierarchy>',
            '<hierarchy><node class="android.webkit.WebView" bounds="[0,0][1080,2340]" /></hierarchy>',
            '<hierarchy><node class="android.webkit.WebView" bounds="[0,0][1080,2340]" /></hierarchy>',
            '<hierarchy><node text="所有视频" bounds="[410,104][598,225]" />'
            '<node clickable="true" bounds="[0,239][357,596]" /></hierarchy>',
            '<hierarchy><node text="下一步" bounds="[820,2100][1040,2220]" />'
            '<node text="选择" bounds="[40,2100][180,2220]" /></hierarchy>',
            '<hierarchy><node text="剪辑" bounds="[900,400][1000,460]" />'
            '<node text="下一步" bounds="[820,2100][1040,2220]" /></hierarchy>',
            '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
        ])
        ocr_seq = iter([
            [("全部数据", 160, 613), ("新人成长计划", 200, 1228), ("选品广场", 153, 1684)],
            [("新人成长计划", 539, 244), ("电商视频投稿享专属流量激励", 325, 724), ("去发布", 919, 752)],
        ])
        pub.dump_xml = lambda name: next(xml_seq)
        pub._ocr_scan_items = lambda name: next(ocr_seq)

        res = pub.navigate_to_publish_page(pause_range=(0.0, 0.0), entry_mode="growth_plan")
        self.assertEqual(res["screen"], "PUBLISH_PAGE")
        self.assertEqual(res["entry_mode"], "growth_plan")
        self.assertTrue(res["growth_plan_used"])
        self.assertEqual(
            res["steps"],
            [
                "TAP_HOME_PROFILE",
                "TAP_PROFILE_ECOMMERCE",
                "TAP_ECOMMERCE_GROWTH_PLAN",
                "TAP_GROWTH_PLAN_PUBLISH",
                "TAP_ALBUM_FIRST_VIDEO",
                # V4.3.2：预览页「下一步」灰显，必须先点左下角「选择」再点「下一步」
                "TAP_PREVIEW_SELECT",
                "TAP_EDITOR_NEXT",
            ],
        )
        self.assertEqual(taps[2], (200, 1228))
        self.assertEqual(taps[3], (919, 752))
        self.assertEqual(taps[4], (178, 417))
        self.assertEqual(taps[5], (110, 2160))

    def test_growth_plan_unavailable_fails_closed_by_default(self):
        pub = dsp.DouyinScheduledPublisher("adb", "mock", backend="adb")
        pub.tap = lambda x, y, wait=0.0, **kw: None
        pub.dump_xml = lambda name: '<hierarchy><node class="android.webkit.WebView" /></hierarchy>'
        pub._ocr_scan_items = lambda name: [
            ("全部数据", 160, 613),
            ("结算佣金》", 915, 771),
            ("选品广场", 153, 1684),
        ]
        with self.assertRaises(RuntimeError) as ctx:
            pub.navigate_to_publish_page(pause_range=(0.0, 0.0), entry_mode="growth_plan")
        self.assertIn("GROWTH_PLAN_ENTRY_UNAVAILABLE", str(ctx.exception))

    def test_cli_entry_mode_defaults_to_growth_plan(self):
        args = dsp.build_arg_parser().parse_args(["--action", "publish-assist"])
        self.assertEqual(args.entry_mode, "growth_plan")
        self.assertFalse(args.allow_entry_fallback)

    def test_growth_plan_blocks_unverified_publish_page_entry(self):
        """P1 回归：已在发布页且未经过「新人成长计划 → 去发布」时，导航与 publish_assist 均 fail-closed 阻断。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", backend="adb")
        pub.dump_xml = lambda name: (
            '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        with self.assertRaises(RuntimeError) as ctx:
            pub.navigate_to_publish_page(pause_range=(0.0, 0.0), entry_mode="growth_plan")
        self.assertIn("GROWTH_PLAN_ENTRY_UNVERIFIED", str(ctx.exception))

        pub2 = dsp.DouyinScheduledPublisher("adb", "mock", backend="adb")
        pub2._backend.close = mock.Mock()
        pub2.launch_cloned_douyin = lambda: None
        pub2.screencap = lambda name: Path("mock.png")
        pub2.navigate_to_publish_page = lambda **kw: {
            "screen": "PUBLISH_PAGE",
            "entry_mode": "growth_plan",
            "growth_plan_used": False,
            "steps": [],
        }
        res = _assist_with_media(pub2,
            publish_mode="immediate",
            entry_mode="growth_plan",
            ignore_local_quota=True,
            pause_range=(0.0, 0.0),
        )
        self.assertEqual(res["status"], "GROWTH_PLAN_ENTRY_UNVERIFIED")
        self.assertFalse(res["final_publish_clicked"])

    def test_find_growth_plan_ocr_action_stops_when_no_video_anchor(self):
        """P2 回归：仅识别到计划标题和多个「去发布」但缺少视频行锚点时，返回 None 拒绝盲点。"""
        ambiguous_items = [
            ("新人成长计划", 539, 244),
            ("图文投稿任务", 320, 720),
            ("去发布", 919, 752),
            ("随拍打卡任务", 320, 920),
            ("去发布", 919, 952),
        ]
        self.assertIsNone(dsp.find_growth_plan_ocr_action(ambiguous_items))


class TestV432UiSpeedup(unittest.TestCase):
    """V4.3.2 实盘 UI 修复：预览页先「选择」、新版封面文案、短标题 10 字上限、剪贴板弹窗、两段下滑定时发布。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tz_bj = dt.timezone(dt.timedelta(hours=8))

    def test_navigate_preview_page_taps_select_before_next(self):
        """成长计划相册视频预览页：未勾选「选择」时「下一步」灰显，必须先点「选择」再点「下一步」。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter(
            [
                '<hierarchy><node content-desc="首页，按钮" bounds="[57,2192][149,2255]" /><node content-desc="拍摄，按钮" bounds="[427,2161][642,2291]" /></hierarchy>',
                '<hierarchy><node text="分段拍" bounds="[268,1677][463,1801]" /><node text="相册" bounds="[762,1986][955,2035]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node text="全部" bounds="[67,266][149,321]" /><node text="视频" bounds="[283,266][365,321]" /><node text="图片" bounds="[499,266][581,321]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node text="下一步" bounds="[820,2100][1020,2200]" /></hierarchy>',
                # 真机 _nav_5.xml.._nav_19.xml 预览页：左下角「选择」+ 灰显「下一步」
                '<hierarchy><node text="选择" bounds="[138,2197][220,2252]" /><node text="下一步" bounds="[766,2153][1047,2274]" /></hierarchy>',
                '<hierarchy><node text="剪辑" bounds="[900,400][1000,460]" /><node text="下一步" bounds="[766,2153][1047,2274]" /></hierarchy>',
                '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        res = pub.navigate_to_publish_page(pause_range=(0.0, 0.0))
        self.assertEqual(res["screen"], "PUBLISH_PAGE")
        self.assertEqual(
            res["steps"],
            [
                "TAP_HOME_SHOOT",
                "TAP_CAMERA_ALBUM",
                "TAP_ALBUM_VIDEO_TAB",
                "TAP_ALBUM_FIRST_VIDEO",
                "TAP_ALBUM_NEXT",
                "TAP_PREVIEW_SELECT",
                "TAP_EDITOR_NEXT",
            ],
        )
        self.assertEqual(taps[5], (179, 2224))
        self.assertEqual(taps[6], (906, 2213))

    def test_detect_and_apply_cover_supports_new_ai_cover_copy_and_plus_album(self):
        """新版抖音「AI智能封面 / AI 编辑封面」发布页与封面页「+ 相册」入口必须可识别可点击。"""
        pub_xml = (
            '<hierarchy><node content-desc="" text="AI智能封面" bounds="[414,610][667,687]" />'
            '<node text="添加标签" bounds="[132,1781][296,1834]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(pub_xml), "PUBLISH_PAGE")
        ai_edit_xml = (
            '<hierarchy><node text="AI 编辑封面" bounds="[414,610][667,687]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(ai_edit_xml), "PUBLISH_PAGE")

        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter(
            [
                pub_xml,
                '<hierarchy><node text="保存" bounds="[860,112][1036,189]" /><node text="+ 相册" bounds="[959,1388][1015,1426]" /><node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>',
                '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" /><node resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" /></hierarchy>',
                '<hierarchy><node text="保存" bounds="[860,112][1036,189]" /><node text="+ 相册" bounds="[959,1388][1015,1426]" /><node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>',
                '<hierarchy><node text="AI智能封面" bounds="[414,610][667,687]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        res = pub.apply_custom_cover_from_album(pause_range=(0.0, 0.0))
        self.assertTrue(res["cover_applied"])
        self.assertEqual(
            res["steps"],
            ["TAP_EDIT_COVER", "TAP_COVER_ALBUM", "TAP_COVER_FIRST_IMAGE", "TAP_COVER_SAVE"],
        )
        # 首击落在「AI智能封面」中心，第二击落在「+ 相册」中心
        self.assertEqual(taps[0], (540, 648))
        self.assertEqual(taps[1], (987, 1407))

    def test_sanitize_short_title_caps_at_ten_chars(self):
        """短标题硬上限 10 字：纯函数干净截断，未超限时原样返回。"""
        self.assertEqual(dsp.SHORT_TITLE_MAX_CHARS, 10)
        self.assertEqual(dsp.sanitize_short_title("立领腰带中长大衣"), "立领腰带中长大衣")
        self.assertEqual(dsp.sanitize_short_title("  立领腰带中长大衣  "), "立领腰带中长大衣")
        long_title = "冬季加厚立领腰带中长款双面呢大衣女"
        capped = dsp.sanitize_short_title(long_title)
        self.assertEqual(len(capped), 10)
        self.assertEqual(capped, "冬季加厚立领腰带中长")
        self.assertEqual(len(dsp.sanitize_short_title("一二三四五六七八九十，")), 10)
        self.assertEqual(dsp.sanitize_short_title("一二三四五六七八九十，"), "一二三四五六七八九十")
        self.assertEqual(dsp.sanitize_short_title(long_title, max_chars=4), "冬季加厚")

    def test_set_short_title_marks_truncated_and_keeps_original(self):
        """set_short_title 合规审计通过后自动收敛到 10 字，并回传 truncated / original_short_title。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub.tap = lambda x, y, wait=0.0, **kw: None
        pub.dismiss_keyboard_safe = lambda wait=0.8: None
        pub.input_chinese_text = lambda text, clear_first=False: {"input_method": "adbkeyboard_b64", "text": text}
        pub.dump_xml = lambda name: (
            '<hierarchy><node class="android.widget.EditText" bounds="[44,781][1058,867]" /></hierarchy>'
        )
        long_title = "冬季加厚立领腰带中长款双面呢大衣女"
        res = pub.set_short_title(long_title)
        self.assertTrue(res["accepted"])
        self.assertEqual(res["short_title"], "冬季加厚立领腰带中长")
        self.assertEqual(len(res["short_title"]), 10)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["original_short_title"], long_title)

        # 未超限时零改动、truncated=False（保持既有合规短标题行为）
        res_ok = pub.set_short_title("立领腰带中长大衣")
        self.assertEqual(res_ok["short_title"], "立领腰带中长大衣")
        self.assertFalse(res_ok["truncated"])

        # 违规文案仍然拒绝写入
        res_bad = pub.set_short_title("到手只要¥89.9")
        self.assertFalse(res_bad["accepted"])
        self.assertTrue(res_bad["violations"])

    def test_find_clipboard_popup_dismiss_node_pure_function(self):
        """剪贴板口令识别弹窗：需同时命中识别特征与关闭按钮，否则返回 None。"""
        popup_xml = (
            '<hierarchy><node text="检测到剪贴板商品口令" bounds="[100,900][980,960]" />'
            '<node text="暂不" bounds="[120,1500][400,1560]" />'
            '<node text="去看看" bounds="[600,1500][960,1560]" /></hierarchy>'
        )
        node = dsp.find_clipboard_popup_dismiss_node(popup_xml)
        self.assertIsNotNone(node)
        self.assertEqual(node["text"], "暂不")
        self.assertEqual(node["center_xy"], [260, 1530])

        # 只有剪贴板特征、无关闭按钮 → None
        self.assertIsNone(
            dsp.find_clipboard_popup_dismiss_node(
                '<hierarchy><node text="发现商品" bounds="[100,900][980,960]" /></hierarchy>'
            )
        )
        # 只有「取消」、无剪贴板特征（发布页常态）→ None，绝不乱点
        self.assertIsNone(
            dsp.find_clipboard_popup_dismiss_node(
                '<hierarchy><node text="取消" bounds="[44,112][220,189]" /></hierarchy>'
            )
        )
        self.assertIsNone(dsp.find_clipboard_popup_dismiss_node(""))

    def test_publish_assist_dismisses_clipboard_popup_before_sku_lookup(self):
        """publish_assist 选品查 SKU 前命中剪贴板弹窗时自动关闭并记录 CLIPBOARD_POPUP_DISMISSED。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub._backend.close = mock.Mock()
        pub.launch_cloned_douyin = lambda: None
        pub.check_quota_limit_on_screen = lambda *a, **kw: None
        pub.screencap = lambda name: Path(self.tmp.name) / "assist.png"
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter(
            [
                '<hierarchy><node text="检测到剪贴板商品口令" bounds="[100,900][980,960]" />'
                '<node text="暂不" bounds="[120,1500][400,1560]" /></hierarchy>',
                '<hierarchy><node text="选品车" bounds="[40,300][300,360]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        res = _assist_with_media(pub,
            sku_id="DY26651", publish_mode="immediate", auto_navigate=False, ignore_local_quota=True
        )
        self.assertTrue(any(s["state"] == "CLIPBOARD_POPUP_DISMISSED" for s in res["states"]))
        self.assertEqual(taps[0], (260, 1530))
        # 弹窗关闭后重新抓取 UI 树再查 SKU（未命中则 fail-closed）
        self.assertEqual(res["status"], "NO_IN_STOCK_SKU")
        self.assertFalse(res["final_publish_clicked"])

    def test_open_and_dial_schedule_picker_two_stage_swipe_from_publish_page(self):
        """从发布页进入：先上滑露出「高级设置」并点开，再在弹窗内上滑露出「定时发布」。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        swipes = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        pub.swipe = lambda x1, y1, x2, y2, duration_ms=350, wait=0.8, **kw: swipes.append((x1, y1, x2, y2))
        pub.dial_schedule_picker = lambda target_dt, out_png: {
            "locked": True,
            "target_datetime": target_dt.strftime("%Y-%m-%d %H:%M"),
        }
        xml_seq = iter(
            [
                '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" /><node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>',
                '<hierarchy><node text="编辑封面" bounds="[502,626][634,671]" /><node text="高级设置" bounds="[40,1900][300,1960]" /></hierarchy>',
                '<hierarchy><node text="高级设置" bounds="[40,1900][300,1960]" /><node text="保存草稿" bounds="[40,1700][300,1760]" /></hierarchy>',
                '<hierarchy><node text="高级设置" bounds="[40,1900][300,1960]" /><node text="定时发布" bounds="[40,1500][300,1560]" /></hierarchy>',
                '<hierarchy><node text="发布时间（北京时区）" bounds="[100,1400][980,1460]" /><node text="确定" bounds="[860,2300][1020,2360]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        target = dt.datetime(2026, 12, 15, 11, 45, tzinfo=self.tz_bj)
        res = pub.open_and_dial_schedule_picker(target, out_png="picker.png", swipe_settle_sec=0.0)
        self.assertTrue(res["locked"])
        self.assertEqual(
            swipes,
            [(540, 1850, 540, 950), (540, 2050, 540, 1150)],
        )
        self.assertEqual(taps[0], (170, 1930))
        self.assertEqual(taps[1], (170, 1530))

    def test_open_and_dial_schedule_picker_backward_compatible_without_extra_swipe(self):
        """向后兼容：首帧已见「定时发布」或滚轮已打开时零额外滑动、行为与原实现一致。"""
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        swipes = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        pub.swipe = lambda *a, **kw: swipes.append(a)
        pub.dial_schedule_picker = lambda target_dt, out_png: {"locked": True}
        xml_seq = iter(
            [
                '<hierarchy><node text="高级设置" bounds="[40,1900][300,1960]" /><node text="定时发布" bounds="[40,1500][300,1560]" /></hierarchy>',
                '<hierarchy><node text="发布时间（北京时区）" bounds="[100,1400][980,1460]" /><node text="确定" bounds="[860,2300][1020,2360]" /></hierarchy>',
            ]
        )
        pub.dump_xml = lambda name: next(xml_seq)
        target = dt.datetime(2026, 12, 15, 20, 20, tzinfo=self.tz_bj)
        res = pub.open_and_dial_schedule_picker(target, out_png="picker.png", swipe_settle_sec=0.0)
        self.assertTrue(res["locked"])
        self.assertEqual(swipes, [])
        self.assertEqual(taps, [(170, 1530)])

        # 首帧滚轮已打开：直接进入拨轮，零滑动零点击
        pub2 = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps2 = []
        swipes2 = []
        pub2.tap = lambda x, y, wait=0.0, **kw: taps2.append((x, y))
        pub2.swipe = lambda *a, **kw: swipes2.append(a)
        pub2.dial_schedule_picker = lambda target_dt, out_png: {"locked": True}
        pub2.dump_xml = lambda name: (
            '<hierarchy><node text="发布时间（北京时区）" bounds="[100,1400][980,1460]" /></hierarchy>'
        )
        pub2.open_and_dial_schedule_picker(target, out_png="picker.png", swipe_settle_sec=0.0)
        self.assertEqual(swipes2, [])
        self.assertEqual(taps2, [])


class TestPublishScreenPrecedence(unittest.TestCase):
    """新版抖音发布页同含「AI智能封面」与「发布成功后将保存内容至本地」时不得误判为 COVER_EDITOR。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_publish_page_with_ai_cover_and_save_local_hint_returns_publish_page(self):
        real_pub_xml = (
            '<hierarchy><node content-desc="AI智能封面" bounds="[414,610][667,687]" />'
            '<node text="编辑封面" bounds="[502,626][634,671]" />'
            '<node text="添加标题" bounds="[44,781][1058,867]" />'
            '<node text="添加作品描述.." bounds="[44,867][1058,1165]" />'
            '<node text="添加标签" bounds="[132,1781][296,1834]" />'
            '<node text="发布成功后将保存内容至本地" bounds="[306,2040][774,2117]" />'
            '<node text="限时日常" bounds="[360,2145][600,2266]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(real_pub_xml), "PUBLISH_PAGE")

        modified_pub_xml = (
            '<hierarchy><node content-desc="AI智能封面" bounds="[414,610][667,687]" />'
            '<node text="修改封面" bounds="[502,626][634,671]" />'
            '<node text="发布成功后将保存内容至本地" bounds="[306,2040][774,2117]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(modified_pub_xml), "PUBLISH_PAGE")

        minimal_ai_pub_xml = (
            '<hierarchy><node content-desc="AI智能封面" bounds="[414,610][667,687]" />'
            '<node text="发布成功后将保存内容至本地" bounds="[306,2040][774,2117]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(minimal_ai_pub_xml), "PUBLISH_PAGE")

        draft_only_xml = (
            '<hierarchy><node text="保存草稿" bounds="[40,2145][280,2266]" />'
            '<node text="发布成功后将保存内容至本地" bounds="[306,2040][774,2117]" />'
            '<node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(draft_only_xml), "UNKNOWN")

    def test_real_cover_editor_still_detected(self):
        real_cover_xml = (
            '<hierarchy><node text="取消" bounds="[44,112][220,189]" />'
            '<node text="保存" bounds="[860,112][1036,189]" />'
            '<node text="隐藏元素" bounds="[40,1200][200,1260]" />'
            '<node text="相册" bounds="[959,1388][1015,1426]" />'
            '<node text="点击输入文字" bounds="[300,900][780,980]" />'
            '<node text="文字样式" bounds="[40,1700][220,1760]" />'
            '<node text="智能封面" bounds="[76,1856][220,1905]" />'
            '<node text="封面模板" bounds="[300,2100][480,2160]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(real_cover_xml), "COVER_EDITOR")

        talkback_cover_xml = (
            '<hierarchy><node content-desc="保存，按钮" bounds="[860,112][1036,189]" />'
            '<node text="+ 相册" bounds="[959,1388][1015,1426]" />'
            '<node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>'
        )
        self.assertEqual(dsp.detect_douyin_publish_screen(talkback_cover_xml), "COVER_EDITOR")

    def test_navigate_and_apply_cover_with_real_new_publish_page_xml(self):
        pub_before_xml = (
            '<hierarchy><node content-desc="AI智能封面" bounds="[414,610][667,687]" />'
            '<node text="编辑封面" bounds="[502,626][634,671]" />'
            '<node text="发布成功后将保存内容至本地" bounds="[306,2040][774,2117]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        pub_after_xml = (
            '<hierarchy><node content-desc="AI智能封面" bounds="[414,610][667,687]" />'
            '<node text="修改封面" bounds="[502,626][634,671]" />'
            '<node text="发布成功后将保存内容至本地" bounds="[306,2040][774,2117]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        cover_xml = (
            '<hierarchy><node text="取消" bounds="[44,112][220,189]" />'
            '<node text="保存" bounds="[860,112][1036,189]" />'
            '<node text="相册" bounds="[959,1388][1015,1426]" />'
            '<node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>'
        )
        album_xml = (
            '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" />'
            '<node resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" /></hierarchy>'
        )

        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub.dump_xml = lambda name: pub_before_xml
        nav_res = pub.navigate_to_publish_page(entry_mode="home_shoot", pause_range=(0.0, 0.0))
        self.assertEqual(nav_res["screen"], "PUBLISH_PAGE")
        self.assertEqual(nav_res["steps"], [])

        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter([pub_before_xml, cover_xml, album_xml, cover_xml, pub_after_xml])
        pub.dump_xml = lambda name: next(xml_seq)
        cov_res = pub.apply_custom_cover_from_album(pause_range=(0.0, 0.0))
        self.assertTrue(cov_res["cover_applied"])
        self.assertEqual(cov_res["screen"], "PUBLISH_PAGE")
        self.assertEqual(
            cov_res["steps"],
            ["TAP_EDIT_COVER", "TAP_COVER_ALBUM", "TAP_COVER_FIRST_IMAGE", "TAP_COVER_SAVE"],
        )
        self.assertEqual(taps[0], (540, 648))


class TestDouyinPublisherV433Fixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_navigate_preview_select_ocr_fallback_in_video_editor_and_unknown(self):
        # 1) VIDEO_EDITOR XML 未暴露「选择」，仅通过 OCR 命中后点击「选择」再进入 PUBLISH_PAGE
        editor_no_sel_xml = (
            '<hierarchy><node text="剪辑" bounds="[80,2000][200,2080]" />'
            '<node text="下一步" bounds="[846,2190][970,2235]" /></hierarchy>'
        )
        pub_xml = (
            '<hierarchy><node text="AI编辑封面" bounds="[502,626][634,671]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        xml_seq = iter([editor_no_sel_xml, pub_xml])
        pub.dump_xml = lambda name: next(xml_seq)

        def fake_ocr_fallback(xml, texts, shot_name="", y_range=None, exact=False):
            if "选择" in texts:
                return {"text": "选择", "center_xy": [179, 2225], "source": "ocr"}
            return None

        pub._find_node_with_ocr_fallback = fake_ocr_fallback
        res = pub.navigate_to_publish_page(entry_mode="home_shoot", pause_range=(0.0, 0.0))
        self.assertEqual(res["screen"], "PUBLISH_PAGE")
        self.assertEqual(res["steps"], ["TAP_PREVIEW_SELECT"])
        self.assertEqual(taps, [(179, 2225)])

        # 2) UNKNOWN 分支：XML 仅暴露「下一步」导致落入 UNKNOWN，优先 OCR 点击「选择」而非死循环点下一步
        unknown_next_xml = '<hierarchy><node text="下一步" bounds="[846,2190][970,2235]" /></hierarchy>'
        pub2 = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps2 = []
        pub2.tap = lambda x, y, wait=0.0, **kw: taps2.append((x, y))
        xml_seq2 = iter([unknown_next_xml, pub_xml])
        pub2.dump_xml = lambda name: next(xml_seq2)

        def fake_ocr_unknown(xml, texts, shot_name="", y_range=None, exact=False):
            if "下一步" in texts:
                return {"text": "下一步", "center_xy": [908, 2212], "source": "xml"}
            if "选择" in texts:
                return {"text": "选择", "center_xy": [179, 2225], "source": "ocr"}
            return None

        pub2._find_node_with_ocr_fallback = fake_ocr_unknown
        res2 = pub2.navigate_to_publish_page(entry_mode="home_shoot", pause_range=(0.0, 0.0))
        self.assertEqual(res2["screen"], "PUBLISH_PAGE")
        self.assertEqual(res2["steps"], ["TAP_PREVIEW_SELECT"])
        self.assertEqual(taps2, [(179, 2225)])

    def test_cover_button_no_space_variants_detected_and_clicked(self):
        for label in ("AI编辑封面", "AI修改封面", "AI 修改封面"):
            xml = (
                f'<hierarchy><node text="{label}" bounds="[502,626][634,671]" />'
                '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
            )
            self.assertEqual(dsp.detect_douyin_publish_screen(xml), "PUBLISH_PAGE")

        pub_before = (
            '<hierarchy><node text="AI编辑封面" bounds="[502,626][634,671]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        cover_xml = (
            '<hierarchy><node text="取消" bounds="[44,112][220,189]" />'
            '<node text="保存" bounds="[860,112][1036,189]" />'
            '<node text="相册" bounds="[959,1388][1015,1426]" />'
            '<node text="智能封面" bounds="[76,1856][220,1905]" /></hierarchy>'
        )
        album_xml = (
            '<hierarchy><node text="所有照片" bounds="[305,104][493,225]" />'
            '<node resource-id="com.ss.android.ugc.aweme:id/root_view" clickable="true" bounds="[0,349][357,706]" /></hierarchy>'
        )
        pub_after = (
            '<hierarchy><node text="AI修改封面" bounds="[502,626][634,671]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        seq = iter([pub_before, cover_xml, album_xml, cover_xml, pub_after])
        pub.dump_xml = lambda name: next(seq)
        res = pub.apply_custom_cover_from_album(pause_range=(0.0, 0.0))
        self.assertTrue(res["cover_applied"])
        self.assertEqual(res["screen"], "PUBLISH_PAGE")
        self.assertEqual(taps[0], (568, 648))

    def test_set_short_title_confirms_done_and_keeps_minimal_mock_compat(self):
        entry_xml = '<hierarchy><node class="android.widget.EditText" bounds="[40,500][900,620]" /></hierarchy>'
        after_xml = (
            '<hierarchy><node text="编辑商品信息" bounds="[300,100][780,180]" />'
            '<node text="完成编辑" bounds="[100,2050][980,2180]" /></hierarchy>'
        )
        confirmed_xml = (
            '<hierarchy><node text="AI编辑封面" bounds="[502,626][634,671]" />'
            '<node text="发作品" bounds="[743,2145][932,2266]" /></hierarchy>'
        )

        # 1) 完整路径：点击「完成编辑」并返回 PUBLISH_PAGE
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        pub.input_chinese_text = lambda text, clear_first=True: {"typed": text}
        pub.dismiss_keyboard_safe = lambda wait=0.8: None
        seq = iter([entry_xml, after_xml, confirmed_xml])
        pub.dump_xml = lambda name: next(seq)
        res = pub.set_short_title("宽松显瘦大衣")
        self.assertTrue(res["accepted"])
        self.assertTrue(res["confirm_clicked"])
        self.assertTrue(res["returned_to_publish_page"])
        self.assertIn((540, 2115), taps)

        # 2) 仅返回 <EditText/> 的极简 mock：不得触发 screencap
        pub_min = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub_min.tap = lambda x, y, wait=0.0, **kw: None
        pub_min.input_chinese_text = lambda text, clear_first=True: {"typed": text}
        pub_min.dismiss_keyboard_safe = lambda wait=0.8: None
        pub_min.dump_xml = lambda name: entry_xml
        pub_min.screencap = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应调用 screencap"))
        res_min = pub_min.set_short_title("宽松显瘦大衣")
        self.assertTrue(res_min["accepted"])
        self.assertFalse(res_min["confirm_clicked"])
        self.assertFalse(res_min["returned_to_publish_page"])

    def test_sku_matching_skips_edittext_and_history_chips_and_truncated_fallback(self):
        # 搜索框 EditText 与 历史搜索短标签 均不能命中，真实商品卡片正常命中
        xml_search = (
            '<hierarchy>'
            '<node class="android.widget.EditText" text="YR26199" bounds="[120,120][860,210]" />'
            '<node text="历史搜索" bounds="[40,260][220,310]" />'
            '<node text="YR26199" bounds="[40,330][210,390]" />'
            '<node text="选品车" bounds="[40,420][180,470]" />'
            '<node text="YR26199 秋冬长款羽绒服" bounds="[260,600][980,680]" />'
            '<node text="到手价 ¥299" bounds="[260,700][460,740]" />'
            '<node text="库存 50" bounds="[500,700][680,740]" />'
            '</hierarchy>'
        )
        matches = dsp.find_all_exact_sku_nodes_in_xml(xml_search, "YR26199")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["title"], "YR26199 秋冬长款羽绒服")
        self.assertTrue(matches[0]["in_stock"])

        # 唯一省略号截断卡片：必须顶部搜索框含目标 SKU 且全局仅 1 张商品卡才命中
        trunc_unsearched_xml = (
            '<hierarchy>'
            '<node text="选品车" bounds="[40,420][180,470]" />'
            '<node text="CONCISETXM【唐小木】冬季加厚…" bounds="[260,600][980,680]" />'
            '<node text="到手价 ¥199" bounds="[260,700][460,740]" />'
            '<node text="月销 320" bounds="[480,700][640,740]" />'
            '<node text="赚 ¥25.0" bounds="[660,700][840,740]" />'
            '</hierarchy>'
        )
        # 未搜索 Tab（无搜索框目标 SKU）严禁误挂
        self.assertIsNone(
            dsp.find_unique_truncated_search_card_in_xml(
                trunc_unsearched_xml, "YR26199", expected_price=199.0, brand_hints=["CONCISETXM", "唐小木"]
            )
        )

        trunc_ok_xml = (
            '<hierarchy>'
            '<node class="android.widget.EditText" text="YR26199" bounds="[217,184][383,224]" />'
            '<node text="选品车" bounds="[40,320][180,365]" />'
            '<node text="CONCISETXM【唐小木】.." bounds="[521,444][1018,488]" />'
            '<node text="到手价" bounds="[396,595][491,627]" />'
            '<node text="520" bounds="[397,639][487,675]" />'
            '<node text="月销" bounds="[793,593][863,630]" />'
            '<node text="11% 赚￥57.2" bounds="[555,641][730,674]" />'
            '<node text="库存" bounds="[957,593][1025,630]" />'
            '</hierarchy>'
        )
        hit = dsp.find_unique_truncated_search_card_in_xml(
            trunc_ok_xml, "YR26199", expected_price=520.0, brand_hints=["CONCISETXM", "唐小木"]
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit["matched_by"], "unique_truncated_card")

        # 佣金 57.2 不得被误当售价，价格不符 / 品牌未命中 / 无库存 / 多卡(含未截断第二卡) 全部 fail-closed
        self.assertIsNone(
            dsp.find_unique_truncated_search_card_in_xml(trunc_ok_xml, "YR26199", expected_price=57.2)
        )
        self.assertIsNone(
            dsp.find_unique_truncated_search_card_in_xml(trunc_ok_xml, "YR26199", expected_price=299.0)
        )
        self.assertIsNone(
            dsp.find_unique_truncated_search_card_in_xml(trunc_ok_xml, "YR26199", brand_hints=["不存在品牌"])
        )
        soldout_xml = trunc_ok_xml.replace("11% 赚￥57.2", "已售罄")
        self.assertIsNone(dsp.find_unique_truncated_search_card_in_xml(soldout_xml, "YR26199"))

        mixed_two_cards_xml = (
            '<hierarchy>'
            '<node class="android.widget.EditText" text="YR26199" bounds="[217,184][383,224]" />'
            '<node text="选品车" bounds="[40,320][180,365]" />'
            '<node text="CONCISETXM【唐小木】.." bounds="[260,500][980,580]" />'
            '<node text="到手价 ¥520" bounds="[260,600][460,640]" />'
            '<node text="月销 100" bounds="[480,600][640,640]" />'
            '<node text="另一款完整标题外套" bounds="[260,960][980,1040]" />'
            '<node text="到手价 ¥399" bounds="[260,1060][460,1100]" />'
            '<node text="月销 200" bounds="[480,1060][640,1100]" />'
            '</hierarchy>'
        )
        self.assertIsNone(dsp.find_unique_truncated_search_card_in_xml(mixed_two_cards_xml, "YR26199"))


class TestDouyinPublisherV434Issue31Fixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_miui_wireless_banner_detect_and_dismiss(self):
        self.assertEqual(dsp.detect_miui_wireless_banner("已连接到无线调试"), "已连接到无线调试")
        self.assertEqual(dsp.detect_miui_wireless_banner("点按即可关闭无线调试"), "点按即可关闭无线调试")
        self.assertEqual(dsp.detect_miui_wireless_banner("无线调试已连接"), "无线调试已连接")
        self.assertIsNone(dsp.detect_miui_wireless_banner("正常发布页面"))

        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        swipes = []
        pub.swipe = lambda x1, y1, x2, y2, duration_ms=350, wait=0.8, jitter=True: swipes.append(
            (x1, y1, x2, y2, duration_ms, wait, jitter)
        )
        xml_seq = iter([
            '<hierarchy><node text="已连接到无线调试" bounds="[40,40][900,120]" /></hierarchy>',
            '<hierarchy><node text="发布" bounds="[40,100][200,160]" /></hierarchy>',
        ])
        pub.dump_xml = lambda name: next(xml_seq)
        pub._ocr_scan_items = lambda shot_name: []
        self.assertTrue(pub.dismiss_wireless_banner_if_needed())
        self.assertEqual(swipes, [(540, 210, 540, 20, 180, 0.5, False)])

        # OCR 兜底命中顶部区域
        pub_ocr = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        swipes_ocr = []
        pub_ocr.swipe = lambda x1, y1, x2, y2, duration_ms=350, wait=0.8, jitter=True: swipes_ocr.append((x1, y1, x2, y2))
        pub_ocr.dump_xml = lambda name: "<hierarchy/>"
        ocr_seq = iter([
            [("点按即可关闭无线调试", 540, 180)],
            [],
        ])
        pub_ocr._ocr_scan_items = lambda shot_name: next(ocr_seq)
        self.assertTrue(pub_ocr.dismiss_wireless_banner_if_needed())
        self.assertEqual(swipes_ocr, [(540, 210, 540, 20)])

        # 无横幅不滑动
        pub_clean = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub_clean.dump_xml = lambda name: "<hierarchy/>"
        pub_clean._ocr_scan_items = lambda shot_name: []
        self.assertFalse(pub_clean.dismiss_wireless_banner_if_needed())

    def test_human_verification_fail_closed_and_clear_input_human(self):
        self.assertEqual(dsp.detect_human_verification_prompt("请完成安全验证"), "请完成安全验证")
        self.assertEqual(dsp.detect_human_verification_prompt("向右滑动完成拼图"), "向右滑动完成拼图")
        self.assertEqual(dsp.detect_human_verification_prompt("请滑动拼图块"), "滑动+拼图")
        self.assertEqual(dsp.detect_human_verification_prompt("点击刷新后完成验证"), "验证+刷新")
        self.assertIsNone(dsp.detect_human_verification_prompt("刷新页面重试"))

        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        with self.assertRaises(dsp.HumanVerificationRequiredError):
            pub.check_human_verification_on_screen('<hierarchy><node text="拖动滑块" /></hierarchy>')

        # publish_assist 命中人机验证立即返回 HUMAN_VERIFICATION_REQUIRED 且零后续点击
        pub_assist = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub_assist.tap = lambda *a, **kw: taps.append(a)
        pub_assist.launch_cloned_douyin = lambda: None
        pub_assist.dump_xml = lambda name: '<hierarchy><node text="请完成安全验证" bounds="[100,200][500,300]" /></hierarchy>'
        pub_assist.screencap = lambda name: Path(self.tmp.name) / name
        res = _assist_with_media(pub_assist, ignore_local_quota=True, auto_navigate=True, pause_range=(0.0, 0.0))
        self.assertEqual(res["status"], "HUMAN_VERIFICATION_REQUIRED")
        self.assertFalse(res["final_publish_clicked"])
        self.assertEqual(taps, [])

        # clear_focused_input_human: 退格上限 <=30 且强制非零拟人间隔
        pub_clr = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        key_calls = []
        sleep_calls = []
        pub_clr.keyevent = lambda code, wait=0.4: key_calls.append((code, wait))
        with mock.patch("scripts.douyin_scheduled_publisher.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
            clr_res = pub_clr.clear_focused_input_human(fallback_backspaces=45)
        self.assertEqual(clr_res["method"], "keyevent_del")
        self.assertEqual(clr_res["backspaces"], 30)
        self.assertTrue(clr_res["capped"])
        self.assertEqual(len(key_calls), 30)
        self.assertTrue(all(code == 67 for code, _ in key_calls))
        self.assertEqual(len(sleep_calls), 30)
        self.assertTrue(all(0.04 <= s <= 0.09 for s in sleep_calls))

    def test_dual_publish_text_fields_parse_audit_and_single_field_compat(self):
        dual_xml = (
            '<hierarchy>'
            '<node class="android.widget.EditText" hint="添加标题" text="显瘦绵羊毛大衣" bounds="[40,680][980,760]" />'
            '<node class="android.widget.EditText" hint="添加作品描述.." text="秋冬通勤必入 #唐小木 #大衣 #女装 #穿搭" bounds="[40,860][980,1150]" />'
            '</hierarchy>'
        )
        parsed = dsp.parse_publish_page_text_fields(dual_xml)
        self.assertTrue(parsed["has_dual_fields"])
        self.assertEqual(parsed["title_text"], "显瘦绵羊毛大衣")
        self.assertEqual(parsed["description_text"], "秋冬通勤必入 #唐小木 #大衣 #女装 #穿搭")

        ok_audit = dsp.audit_publish_title_and_description(parsed["title_text"], parsed["description_text"])
        self.assertTrue(ok_audit["passed"])

        bad_hashtag_title = dsp.audit_publish_title_and_description("标题带 #话题", "正文 #唐小木 #大衣 #女装 #穿搭")
        self.assertFalse(bad_hashtag_title["passed"])

        bad_long_title = dsp.audit_publish_title_and_description("一二三四五六七八九十一二三四五六七八九", "正文 #唐小木 #大衣 #女装 #穿搭")
        self.assertFalse(bad_long_title["passed"])

        # 占位符视为空字符串
        placeholder_xml = (
            '<hierarchy>'
            '<node class="android.widget.EditText" text="添加标题" bounds="[40,680][980,760]" />'
            '<node class="android.widget.EditText" text="添加作品描述.." bounds="[40,860][980,1150]" />'
            '</hierarchy>'
        )
        parsed_ph = dsp.parse_publish_page_text_fields(placeholder_xml)
        self.assertTrue(parsed_ph["has_dual_fields"])
        self.assertEqual(parsed_ph["title_text"], "")
        self.assertEqual(parsed_ph["description_text"], "")

        # 单 EditText 向后兼容
        single_xml = '<hierarchy><node class="android.widget.EditText" text="单框正文 #唐小木 #大衣 #女装 #穿搭" bounds="[40,780][980,1100]" /></hierarchy>'
        parsed_single = dsp.parse_publish_page_text_fields(single_xml)
        self.assertFalse(parsed_single["has_dual_fields"])
        self.assertEqual(parsed_single["description_text"], "单框正文 #唐小木 #大衣 #女装 #穿搭")

        # verify_publish_copy_on_screen 接入双框校验
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        bad_dual_xml = dual_xml.replace("显瘦绵羊毛大衣", "标题误填 #话题")
        pub.dump_xml = lambda name: bad_dual_xml
        rep = pub.verify_publish_copy_on_screen(min_hashtags=4)
        self.assertTrue(rep["has_dual_fields"])
        self.assertFalse(rep["passed"])
        self.assertIn("dual_field_audit", rep)

    def test_verify_product_edit_page_sku_and_auto_remove_mismatch(self):
        edit_mismatch_xml = (
            '<hierarchy>'
            '<node text="编辑商品信息" bounds="[300,100][780,180]" />'
            '<node text="商品标题" bounds="[40,300][240,360]" />'
            '<node text="YR26999 错误款羽绒服" bounds="[40,380][980,450]" />'
            '<node class="android.widget.EditText" text="短标题" bounds="[40,600][900,700]" />'
            '<node text="移除" bounds="[100,2050][300,2180]" />'
            '</hierarchy>'
        )
        chk = dsp.verify_product_edit_page_sku(edit_mismatch_xml, "YR26331")
        self.assertTrue(chk["is_edit_page"])
        self.assertFalse(chk["matched"])
        self.assertEqual(chk["found_skus"], ["YR26999"])

        chk_ok = dsp.verify_product_edit_page_sku(edit_mismatch_xml.replace("YR26999", "YR26331"), "YR26331")
        self.assertTrue(chk_ok["matched"])

        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        typed = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        pub.input_chinese_text = lambda *a, **kw: typed.append(a)
        pub.dump_xml = lambda name: edit_mismatch_xml
        res = pub.set_short_title("显瘦羽绒服", expected_sku_id="YR26331")
        self.assertFalse(res["accepted"])
        self.assertTrue(res["sku_mismatch"])
        self.assertTrue(res["removed_mismatched_product"])
        self.assertEqual(taps, [(200, 2115)])
        self.assertEqual(typed, [])

        # publish_assist 遇到 sku_mismatch 返回 SKU_MISMATCH_ON_EDIT_PAGE
        pub2 = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        pub2.launch_cloned_douyin = lambda: None
        pub2.check_quota_limit_on_screen = lambda *a, **kw: None
        pub2.screencap = lambda name: Path(self.tmp.name) / name
        sku_card_xml = (
            '<hierarchy>'
            '<node class="android.widget.EditText" text="YR26331" bounds="[217,184][383,224]" />'
            '<node text="选品车" bounds="[40,320][180,365]" />'
            '<node text="YR26331 冬季外套" bounds="[260,600][980,680]" />'
            '<node text="到手价 ¥399" bounds="[260,700][460,740]" />'
            '<node text="库存 20" bounds="[500,700][680,740]" />'
            '</hierarchy>'
        )
        seq = iter([sku_card_xml, edit_mismatch_xml])
        pub2.dump_xml = lambda name: next(seq)
        pub2.tap = lambda *a, **kw: None
        pa_res = _assist_with_media(pub2,
            sku_id="YR26331",
            short_title="显瘦羽绒服",
            auto_navigate=False,
            ignore_local_quota=True,
            pause_range=(0.0, 0.0),
        )
        self.assertEqual(pa_res["status"], "SKU_MISMATCH_ON_EDIT_PAGE")
        self.assertTrue(pa_res["removed_mismatched_product"])

        # 编辑商品信息页 XML 未暴露 SKU 时，实机模式（serial != mock）通过 OCR 兜底核验通过，不得误删商品
        xml_no_sku = (
            '<hierarchy>'
            '<node text="编辑商品信息" bounds="[397,123][681,166]" />'
            '<node text="移除" bounds="[891,479][966,516]" />'
            '<node class="android.widget.EditText" bounds="[94,607][900,680]" />'
            '</hierarchy>'
        )
        pub_ocr = dsp.DouyinScheduledPublisher("adb", "192.0.2.1:5555", debug_dir=self.tmp.name, backend="adb")
        taps_ocr = []
        pub_ocr.tap = lambda x, y, wait=0.0, **kw: taps_ocr.append((x, y))
        pub_ocr.input_chinese_text = lambda text, clear_first=True: {"typed": text}
        pub_ocr.dismiss_keyboard_safe = lambda wait=0.8: None
        pub_ocr.dump_xml = lambda name: xml_no_sku
        pub_ocr._ocr_scan_items = lambda shot: [("招财鹅95鹅绒服YR26331", 500, 340)]
        res_ocr = pub_ocr.set_short_title("招财鹅95鹅绒服", confirm_done=False, expected_sku_id="YR26331")
        self.assertTrue(res_ocr["accepted"])
        self.assertNotIn((928, 497), taps_ocr)

    def test_startup_popup_action_and_dismiss(self):
        promo_xml = (
            '<hierarchy>'
            '<node text="开启设置获得更多点赞" bounds="[120,700][960,820]" />'
            '<node text="暂时不用" bounds="[200,1200][500,1300]" />'
            '</hierarchy>'
        )
        act_promo = dsp.find_startup_popup_action(promo_xml)
        self.assertIsNotNone(act_promo)
        self.assertEqual(act_promo["action"], "DISMISS_PROMO_POPUP")
        self.assertEqual(act_promo["center_xy"], [350, 1250])

        draft_xml = (
            '<hierarchy>'
            '<node text="继续编辑作品吗？" bounds="[150,800][930,900]" />'
            '<node text="存草稿" bounds="[180,1250][480,1350]" />'
            '<node text="去编辑" bounds="[600,1250][900,1350]" />'
            '</hierarchy>'
        )
        act_save = dsp.find_startup_popup_action(draft_xml, draft_policy="save_draft")
        self.assertEqual(act_save["action"], "DISMISS_DRAFT_SAVE")
        self.assertEqual(act_save["center_xy"], [330, 1300])

        act_resume = dsp.find_startup_popup_action(draft_xml, draft_policy="resume")
        self.assertEqual(act_resume["action"], "RESUME_DRAFT_EDIT")
        self.assertEqual(act_resume["center_xy"], [750, 1300])

        normal_xml = '<hierarchy><node text="发布" bounds="[700,2100][950,2200]" /></hierarchy>'
        self.assertIsNone(dsp.find_startup_popup_action(normal_xml))

        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        taps = []
        pub.tap = lambda x, y, wait=0.0, **kw: taps.append((x, y))
        seq = iter([promo_xml, draft_xml, normal_xml])
        pub.dump_xml = lambda name: next(seq)
        actions = pub.dismiss_startup_popups(draft_policy="save_draft", max_rounds=3)
        self.assertEqual([a["action"] for a in actions], ["DISMISS_PROMO_POPUP", "DISMISS_DRAFT_SAVE"])
        self.assertEqual(taps, [(350, 1250), (330, 1300)])

    def test_queue_mark_scheduled_upsert_and_cleanup_remote_batch_idempotent(self):
        qpath = Path(self.tmp.name) / "publish_queue.json"
        # upsert=False 时未命中仍返回 False
        self.assertFalse(dsp.mark_queue_item_scheduled(qpath, "YR26331", "2026-12-17 11:45", upsert=False))

        # upsert=True 时自动追加 SCHEDULED 记录
        ok = dsp.mark_queue_item_scheduled(
            qpath,
            "YR26331",
            "2026-12-17 11:45",
            upsert=True,
            video_path="out/a.mp4",
            cover_path="out/a.jpg",
            product_title="冬款羽绒服",
        )
        self.assertTrue(ok)
        loaded = dsp.load_publish_queue(qpath, strict=True)
        self.assertEqual(len(loaded["items"]), 1)
        self.assertEqual(loaded["items"][0]["sku_id"], "YR26331")
        self.assertEqual(loaded["items"][0]["status"], "SCHEDULED")
        self.assertEqual(loaded["items"][0]["video_path"], "out/a.mp4")

        # cleanup_remote_batch 生成的 shell 命令允许目录缺失幂等成功并保留符号链接拒绝
        pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
        cmds = []
        pub.adb = lambda *args, **kw: cmds.append(args)
        pub.cleanup_remote_batch("test-00000000000000000000000000000000")
        shell_cmds = [a[1] for a in cmds if a and a[0] == "shell" and len(a) == 2]
        self.assertGreaterEqual(len(shell_cmds), 3)
        self.assertIn(f'[ -L "{dsp.DEFAULT_REMOTE_DRAFT_DIR}" ]', shell_cmds[0])
        self.assertIn(f'[ ! -e "{dsp.DEFAULT_REMOTE_DRAFT_DIR}" ]', shell_cmds[0])
        self.assertTrue(any("rm -f --" in c for c in shell_cmds[1:]))
        self.assertTrue(all("(" not in c and ")" not in c for c in shell_cmds))

    def test_publish_assist_short_title_requires_confirmed_return_before_filled(self):
        """P1 回归：短标题确认缺失/未返回发布页时必须中止，且不得记录 SHORT_TITLE_FILLED。"""
        def _run(title_result):
            pub = dsp.DouyinScheduledPublisher("adb", "mock", debug_dir=self.tmp.name, backend="adb")
            pub._backend.close = mock.Mock()
            pub.launch_cloned_douyin = lambda: None
            pub.check_quota_limit_on_screen = lambda *a, **kw: None
            pub.screencap = lambda name: Path(self.tmp.name) / "assist.png"
            pub.tap = lambda x, y, wait=0.0, **kw: None
            pub.set_short_title = lambda t: dict(title_result)
            pub.verify_publish_copy_on_screen = lambda **kw: {
                "passed": True,
                "hashtag_count": 0,
                "screen_text_found": True,
                "problems": [],
                "text": "",
                "pinned_comment": "测试置顶评论",
                "normalized": {"topics": [], "category": ""},
            }
            res = _assist_with_media(pub,
                short_title="显瘦羽绒服",
                hashtag_count=0,
                publish_mode="immediate",
                auto_navigate=False,
                ignore_local_quota=True,
                pause_range=(0.0, 0.0),
            )
            return res

        # 1) 缺确认按钮：即使 accepted=True 也必须中止，不记录 SHORT_TITLE_FILLED
        res_no_confirm = _run({"accepted": True, "short_title": "显瘦羽绒服", "violations": [],
                               "confirm_clicked": False, "returned_to_publish_page": False})
        self.assertEqual(res_no_confirm["status"], "SHORT_TITLE_CONFIRM_FAILED")
        self.assertFalse(res_no_confirm["final_publish_clicked"])
        self.assertFalse(any(s["state"] == "SHORT_TITLE_FILLED" for s in res_no_confirm["states"]))
        self.assertIn("确认按钮缺失", res_no_confirm["detail"])

        # 2) 已点击确认但未返回发布页：同样中止
        res_not_returned = _run({"accepted": True, "short_title": "显瘦羽绒服", "violations": [],
                                 "confirm_clicked": True, "returned_to_publish_page": False})
        self.assertEqual(res_not_returned["status"], "SHORT_TITLE_CONFIRM_FAILED")
        self.assertFalse(any(s["state"] == "SHORT_TITLE_FILLED" for s in res_not_returned["states"]))
        self.assertIn("未返回发布页", res_not_returned["detail"])

        # 3) 极简 mock 未回传确认字段：按未确认处理，不得放行
        res_missing_flags = _run({"accepted": True, "short_title": "显瘦羽绒服", "violations": []})
        self.assertEqual(res_missing_flags["status"], "SHORT_TITLE_CONFIRM_FAILED")
        self.assertFalse(any(s["state"] == "SHORT_TITLE_FILLED" for s in res_missing_flags["states"]))

        # 4) 确认成功并返回发布页：才记录 SHORT_TITLE_FILLED 并进入终审确认
        res_ok = _run({"accepted": True, "short_title": "显瘦羽绒服", "violations": [],
                       "confirm_clicked": True, "returned_to_publish_page": True})
        self.assertEqual(res_ok["status"], "AWAITING_FINAL_CONFIRM")
        self.assertTrue(any(s["state"] == "SHORT_TITLE_FILLED" for s in res_ok["states"]))
        self.assertFalse(res_ok["final_publish_clicked"])

    def test_set_short_title_cli_fails_closed_without_confirmed_return(self):
        """set-short-title CLI 在确认缺失/未返回发布页时退出码 1，不报告 OK。"""
        args = dsp.build_arg_parser().parse_args(
            ["--action", "set-short-title", "--short-title", "显瘦羽绒服"]
        )

        class _StubPub:
            def __init__(self, res):
                self._res = res

            def set_short_title(self, title):
                return dict(self._res)

        bad = {"accepted": True, "short_title": "显瘦羽绒服", "violations": [],
               "confirm_clicked": False, "returned_to_publish_page": False}
        with mock.patch("builtins.print") as printed:
            rc_bad = dsp._dispatch_device_action(_StubPub(bad), args)
        self.assertEqual(rc_bad, 1)
        payload_bad = printed.call_args[0][0]
        self.assertIn("CONFIRM_FAILED", payload_bad)

        good = {"accepted": True, "short_title": "显瘦羽绒服", "violations": [],
                "confirm_clicked": True, "returned_to_publish_page": True}
        with mock.patch("builtins.print"):
            rc_good = dsp._dispatch_device_action(_StubPub(good), args)
        self.assertEqual(rc_good, 0)


if __name__ == "__main__":
    unittest.main()
