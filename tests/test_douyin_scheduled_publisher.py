#!/usr/bin/env python3
"""单元测试：分身抖音定时发布工具核心逻辑（V3.7）。"""

import base64
import datetime as dt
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
        self.assertEqual(target["label"], "我的橱窗")
        self.assertEqual(target["center_xy"], [540, 330])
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
        result = pub.publish_assist(sku_id="DY26651", publish_mode="immediate")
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
        result = pub.publish_assist(sku_id="DY26651")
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
        result = pub.publish_assist(publish_mode="immediate")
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


if __name__ == "__main__":
    unittest.main()
