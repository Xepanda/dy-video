# -*- coding: utf-8 -*-
"""
tests/test_jiuyifang_collector.py
久一坊安卓防风控采集器离线单元测试（无需连接真机、无需联网）。
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from scripts.jiuyifang_collector import (
    AdbClient,
    CollectorError,
    OcrBox,
    SafetyConfig,
    ScreenLockedError,
    WirelessConnectionError,
    classify_adb_transport,
    detect_risk_prompt,
    detect_screen_state,
    find_drawer_search_input,
    is_ascii_alnum_token,
    is_boxes_stuck,
    is_transient_adb_error,
    load_wireless_config,
    parse_adb_devices,
    parse_battery_info,
    parse_export_filename,
    parse_ls_mp4_sizes,
    parse_mdns_services,
    parse_power_and_lock_state,
    parse_product_title_and_sku,
    parse_rapidocr_result,
    parse_time_segments,
    parse_ui_xml_for_url,
    pick_preferred_wireless_device,
    save_wireless_config,
    select_segment_indices,
)


def _box(text: str, cx: int, cy: int, score: float = 0.9) -> OcrBox:
    return OcrBox(text=text, cx=cx, cy=cy, x1=cx - 40, y1=cy - 15, x2=cx + 40, y2=cy + 15, score=score)


class TestJiuyifangCollectorUnits(unittest.TestCase):
    def test_safety_config_enforces_min_delay_and_caps(self) -> None:
        with self.assertRaises(ValueError):
            SafetyConfig(delay_min=0.5).validate()
        with self.assertRaises(ValueError):
            SafetyConfig(max_segments=99).validate()
        cfg = SafetyConfig(delay_min=3.0, delay_max=4.5, max_segments=4)
        cfg.validate()

    def test_parse_rapidocr_and_segments_ordering(self) -> None:
        raw = [
            [[[460, 2080], [620, 2080], [620, 2130], [460, 2130]], "09:05 ~ 09:10", "0.72"],
            [[[120, 2080], [280, 2080], [280, 2130], [120, 2130]], "08:59 ~ 09:05", "0.89"],
            [[[120, 2195], [280, 2195], [280, 2245], [120, 2245]], "09:46 ~ 09:57", "0.80"],
            [[[800, 2080], [960, 2080], [960, 2130], [800, 2130]], "09:42 ~ 09:46", "0.79"],
        ]
        boxes = parse_rapidocr_result(raw)
        pills = parse_time_segments(boxes)
        self.assertEqual(
            [p.label for p in pills],
            ["08:59 ~ 09:05", "09:05 ~ 09:10", "09:42 ~ 09:46", "09:46 ~ 09:57"],
        )

    def test_select_segment_indices(self) -> None:
        self.assertEqual(select_segment_indices(4, "all", 4), [0, 1, 2, 3])
        self.assertEqual(select_segment_indices(4, "2,4,2,99", 4), [1, 3])
        self.assertEqual(select_segment_indices(6, "all", 4), [0, 1, 2, 3])

    def test_detect_risk_prompt_ignores_static_download_tip(self) -> None:
        benign = [
            _box("文件下载", 200, 160),
            _box("下载或保存过程中请勿进行其他操作；切换页面、返回、锁屏或", 500, 1520),
            _box("中断网络等操作可能导致下载失败。", 500, 1570),
            _box("温馨提示：若下载过程中出现网络错误、下载失败等问题，可点击", 500, 1640),
            _box("【复制链接】，粘贴到系统浏览器中下载。", 500, 1690),
        ]
        self.assertIsNone(detect_risk_prompt(benign))

        blocked = [_box("服务器打瞌睡了，请稍后再试", 540, 1200)]
        self.assertIn("服务器打瞌睡", detect_risk_prompt(blocked) or "")
        login_expired = [_box("用户信息获取异常，请登录后重试", 540, 320)]
        self.assertIn("用户信息获取异常", detect_risk_prompt(login_expired) or "")

    def test_screen_state_and_filename_parsing(self) -> None:
        dl_boxes = [
            _box("文件下载", 200, 150),
            _box("文件名", 100, 1196),
            _box("20261121085940_20261121090530.mp4", 400, 1265),
            _box("开始下载", 620, 1408),
        ]
        self.assertEqual(detect_screen_state(dl_boxes), "DOWNLOAD_PAGE")
        self.assertEqual(parse_export_filename(dl_boxes), "20261121085940_20261121090530.mp4")

        perm_boxes = dl_boxes + [
            _box("保存图片或视频到你的相册", 350, 1828),
            _box("允许", 730, 2098),
        ]
        self.assertEqual(detect_screen_state(perm_boxes), "PERMISSION_DIALOG")

    def test_parse_ls_mp4_sizes_and_ui_xml_url(self) -> None:
        ls_out = (
            "total 268660\n"
            "-rw-rw---- 1 root everybody 274829701 2026-11-28 17:02 mmexport1795856521565.mp4\n"
            "-rw-rw---- 1 root everybody 1024 2026-11-28 17:00 note.txt\n"
        )
        self.assertEqual(parse_ls_mp4_sizes(ls_out), {"mmexport1795856521565.mp4": 274829701})

        xml_text = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            "<hierarchy><node text='https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html"
            "?id=3847267904819167432&amp;origin_type=pc_buyin_group"
            "https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html"
            "?id=3856541550867775678&amp;origin_type=pc_buyin_group' /></hierarchy>"
        )
        url = parse_ui_xml_for_url(xml_text)
        self.assertEqual(
            url,
            "https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id=3856541550867775678&origin_type=pc_buyin_group",
        )

    def test_parse_product_title_and_sku(self) -> None:
        boxes = [
            _box("CONCISETXM【唐小木】百搭半高领针织打", 500, 1880),
            _box("底衫秋冬内搭上衣S26776", 500, 1930),
            _box("销量：1000-2500", 360, 2010),
        ]
        title, sku = parse_product_title_and_sku(boxes)
        self.assertIn("百搭半高领", title)
        self.assertEqual(sku, "S26776")


class TestWirelessAdbSupport(unittest.TestCase):
    def test_classify_and_parse_adb_devices_and_preference(self) -> None:
        self.assertEqual(classify_adb_transport("192.168.1.100:37493"), "wireless_tls")
        self.assertEqual(classify_adb_transport("adb-59de30db-abc._adb-tls-connect._tcp"), "wireless_tls")
        self.assertEqual(classify_adb_transport("192.168.1.100:5555"), "wireless_tcpip")
        self.assertEqual(classify_adb_transport("59de30db"), "usb")

        raw = (
            "List of devices attached\n"
            "59de30db               device product:thyme model:M2102J2SC device:thyme transport_id:3\n"
            "192.168.1.100:5555    device product:thyme model:M2102J2SC device:thyme transport_id:2\n"
            "192.168.1.100:37493   device product:thyme model:M2102J2SC device:thyme transport_id:4\n"
            "192.168.1.100:41234   offline transport_id:5\n"
        )
        devs = parse_adb_devices(raw)
        self.assertEqual(len(devs), 4)
        best = pick_preferred_wireless_device(devs)
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.serial, "192.168.1.100:37493")
        self.assertEqual(best.transport_type, "wireless_tls")
        self.assertEqual(best.model, "M2102J2SC")

    def test_parse_mdns_services(self) -> None:
        raw = (
            "List of discovered mdns services\n"
            "adb-59de30db-AbCdEf\t_adb-tls-connect._tcp\t192.168.1.100:37493\n"
            "adb-59de30db-Pair\t_adb-tls-pairing._tcp\t192.168.1.100:41001\n"
        )
        svcs = parse_mdns_services(raw)
        self.assertEqual(len(svcs), 2)
        self.assertEqual(svcs[0]["endpoint"], "192.168.1.100:37493")
        self.assertEqual(svcs[0]["host"], "192.168.1.100")
        self.assertEqual(svcs[0]["port"], "37493")

    def test_parse_power_lock_battery_and_transient_errors(self) -> None:
        p_awake = parse_power_and_lock_state(
            "  mWakefulness=Awake\n  mStayOn=true\n",
            "  mCurrentFocus=Window{2e8b22a u0 com.tencent.mm/.ui.LauncherUI}\n  mDreamingLockscreen=false\n",
        )
        self.assertTrue(p_awake["awake"])
        self.assertFalse(p_awake["locked"])
        self.assertTrue(p_awake["stay_on"])
        self.assertIn("com.tencent.mm", p_awake["current_focus"])

        p_locked = parse_power_and_lock_state(
            "  mWakefulness=Asleep\n  mStayOn=false\n",
            "  isStatusBarKeyguard=true\n  mShowingLockscreen=true\n",
        )
        self.assertFalse(p_locked["awake"])
        self.assertTrue(p_locked["locked"])

        bat = parse_battery_info("  AC powered: true\n  USB powered: false\n  level: 88\n")
        self.assertEqual(bat["level"], 88)
        self.assertTrue(bat["ac_powered"])
        self.assertFalse(bat["usb_powered"])

        self.assertTrue(is_transient_adb_error("adb shell 失败: error: device offline"))
        self.assertTrue(is_transient_adb_error("protocol fault (couldn't read status)"))
        self.assertTrue(is_transient_adb_error("adb -s 192.168.1.100:37493 pull 超时 (>30s)"))
        self.assertFalse(is_transient_adb_error("Permission denied"))

    def test_wireless_only_rejects_usb_and_prefers_tls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "adb_wireless.json")
            client = AdbClient("adb", serial="59de30db", wireless_only=True, wireless_config_path=cfg_path)
            with patch.object(client, "_raw", return_value="List of devices attached\n59de30db device\n"):
                with self.assertRaises(WirelessConnectionError):
                    client.connect()

            # 无无线设备仅有 USB 时，--wireless-only 必须报错而非回退 USB
            client2 = AdbClient("adb", serial=None, wireless_only=True, wireless_config_path=cfg_path)

            def fake_raw_usb_only(args, timeout=30):
                if args[:2] == ["devices", "-l"]:
                    return "List of devices attached\n59de30db device model:M2102J2SC\n"
                if args[:2] == ["mdns", "services"]:
                    return "List of discovered mdns services\n"
                return ""

            with patch.object(client2, "_raw", side_effect=fake_raw_usb_only):
                with self.assertRaises(WirelessConnectionError):
                    client2.connect()

    def test_connect_falls_back_to_mdns_and_saved_config_and_auto_reconnects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "adb_wireless.json")
            save_wireless_config(cfg_path, {"target": "192.168.1.100:37493", "host": "192.168.1.100", "port": 37493})
            self.assertEqual(load_wireless_config(cfg_path).get("target"), "192.168.1.100:37493")

            client = AdbClient("adb", serial=None, wireless_only=True, wireless_config_path=cfg_path)
            calls = []

            def fake_raw(args, timeout=30):
                calls.append(tuple(args))
                if args[:2] == ["devices", "-l"]:
                    return "List of devices attached\n"
                if args[:2] == ["mdns", "services"]:
                    return "List of discovered mdns services\n"
                if args == ["connect", "192.168.1.100:37493"]:
                    return "connected to 192.168.1.100:37493"
                if args == ["-s", "192.168.1.100:37493", "shell", "echo ok"]:
                    return "ok"
                if args == ["-s", "192.168.1.100:37493", "shell", "wm size"]:
                    return "Physical size: 1080x2340"
                return ""

            with patch.object(client, "_raw", side_effect=fake_raw):
                serial = client.connect()
                self.assertEqual(serial, "192.168.1.100:37493")
                self.assertEqual(client.transport_type, "wireless_tls")
                self.assertEqual((client.screen_w, client.screen_h), (1080, 2340))

            # 模拟瞬时 device offline 后自动重连恢复
            shell_attempts = {"n": 0}

            def flaky_raw(args, timeout=30):
                if args == ["-s", "192.168.1.100:37493", "shell", "date +%s"]:
                    shell_attempts["n"] += 1
                    if shell_attempts["n"] == 1:
                        raise CollectorError("adb shell 失败 (rc=1): error: device offline")
                    return "1796033000"
                if args[:2] == ["disconnect", "192.168.1.100:37493"]:
                    return "disconnected"
                if args[:2] == ["devices", "-l"]:
                    return "List of devices attached\n"
                if args == ["connect", "192.168.1.100:37493"]:
                    return "connected to 192.168.1.100:37493"
                if args == ["-s", "192.168.1.100:37493", "shell", "echo ok"]:
                    return "ok"
                return ""

            with patch.object(client, "_raw", side_effect=flaky_raw), patch("scripts.jiuyifang_collector.time.sleep"):
                out = client.shell("date +%s")
                self.assertEqual(out, "1796033000")
                self.assertEqual(shell_attempts["n"], 2)

    def test_pair_validation_and_screen_locked_guard(self) -> None:
        client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True)
        with self.assertRaises(WirelessConnectionError):
            client.pair("192.168.1.100", "123456")
        with self.assertRaises(WirelessConnectionError):
            client.pair("192.168.1.100:41001", "abcdef")
        with patch.object(client, "_raw", return_value="Successfully paired to 192.168.1.100:41001 [guid=adb-xxx]"):
            out = client.pair("192.168.1.100:41001", "123456")
            self.assertIn("Successfully paired", out)

        with patch.object(
            client,
            "get_power_and_lock_state",
            return_value={"wakefulness": "Awake", "awake": True, "stay_on": True, "locked": True, "current_focus": "Keyguard"},
        ):
            with self.assertRaises(ScreenLockedError):
                client.ensure_screen_awake(auto_wakeup=False)

        # 未锁屏但屏幕仍处于熄屏休眠态，也必须拦截防止盲点黑屏
        with patch.object(
            client,
            "get_power_and_lock_state",
            return_value={"wakefulness": "Asleep", "awake": False, "stay_on": False, "locked": False, "current_focus": ""},
        ):
            with self.assertRaises(ScreenLockedError):
                client.ensure_screen_awake(auto_wakeup=False)

    def test_wireless_doctor_reports_clock_drift_and_miui_security_without_crashing(self) -> None:
        client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True)
        client.transport_type = "wireless_tls"

        def fake_shell(cmd, timeout=30):
            if "ro.build.version.release" in cmd:
                return "13"
            if "ro.product.model" in cmd:
                return "M2102J2SC"
            if "adb_wifi_enabled" in cmd:
                return "1"
            if "stay_on_while_plugged_in" in cmd:
                return "7"
            if "wlan0" in cmd:
                return "inet 192.168.1.100/24"
            if "ro.miui.ui.version.name" in cmd:
                return "V816"
            if "persist.security.adbinput" in cmd:
                return "0"
            if "dumpsys battery" in cmd:
                return "level: 85\nAC powered: true\nUSB powered: false"
            if "dumpsys power" in cmd:
                return "mWakefulness=Awake\nmStayOn=true"
            if "dumpsys window" in cmd:
                return "mCurrentFocus=Window{u0 com.tencent.mm}\nmShowingLockscreen=false"
            if "date +%s" in cmd:
                return "1000000000"
            if "Pictures/WeiXin" in cmd:
                return ""
            return ""

        with tempfile.TemporaryDirectory() as td:
            def fake_screenshot(path):
                with open(path, "wb") as f:
                    f.write(b"\x89PNG" + b"0" * 12000)
                return path

            with patch.object(client, "_raw", return_value="Android Debug Bridge version 1.0.41"), \
                 patch.object(client, "shell", side_effect=fake_shell), \
                 patch.object(client, "screenshot", side_effect=fake_screenshot), \
                 patch.object(client, "discover_mdns_wireless_targets", return_value=[]):
                rep = client.wireless_doctor(td)

        self.assertFalse(rep["overall_ok"])
        by_name = {c["name"]: c for c in rep["checks"]}
        self.assertEqual(by_name["clock_sync"]["status"], "FAIL")
        self.assertEqual(by_name["miui_adb_input_security"]["status"], "FAIL")
        self.assertFalse(rep["miui_adb_input_enabled"])

    def test_pull_file_atomic_and_offline_wireless_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True, wireless_config_path=os.path.join(td, "cfg.json"))
            client.transport_type = "wireless_tls"
            dest = os.path.join(td, "clip.mp4")

            # 模拟 pull 产出半截文件（小于 expected_size），必须报错且不残留 .part 或损坏目标文件
            def fake_truncated_pull(sub_args, timeout=30):
                with open(sub_args[2], "wb") as f:
                    f.write(b"1234")
                return ""

            with patch.object(client, "_run_device_cmd", side_effect=fake_truncated_pull):
                with self.assertRaises(CollectorError):
                    client.pull_file("/sdcard/Pictures/WeiXin/a.mp4", dest, expected_size=1024)
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(dest + ".part"))

            # 模拟 pull 完整成功
            def fake_ok_pull(sub_args, timeout=30):
                with open(sub_args[2], "wb") as f:
                    f.write(b"x" * 1024)
                return ""

            with patch.object(client, "_run_device_cmd", side_effect=fake_ok_pull):
                client.pull_file("/sdcard/Pictures/WeiXin/a.mp4", dest, expected_size=1024)
            self.assertEqual(os.path.getsize(dest), 1024)
            self.assertFalse(os.path.exists(dest + ".part"))

            # 模拟设备列表仅有 offline 无线设备且无缓存时，connect() 自动 disconnect+connect 恢复
            c2 = AdbClient("adb", serial=None, wireless_only=True, wireless_config_path=os.path.join(td, "empty.json"))
            state = {"reconnected": False}

            def fake_raw_offline(args, timeout=30):
                if args[:2] == ["devices", "-l"]:
                    st = "device" if state["reconnected"] else "offline"
                    return f"List of devices attached\n192.168.1.100:37493 {st} model:M2102J2SC\n"
                if args[:2] == ["mdns", "services"]:
                    return "List of discovered mdns services\n"
                if args == ["disconnect", "192.168.1.100:37493"]:
                    return "disconnected"
                if args == ["connect", "192.168.1.100:37493"]:
                    state["reconnected"] = True
                    return "connected to 192.168.1.100:37493"
                if args == ["-s", "192.168.1.100:37493", "shell", "echo ok"]:
                    return "ok"
                if args == ["-s", "192.168.1.100:37493", "shell", "wm size"]:
                    return "Physical size: 1080x2340"
                return ""

            with patch.object(c2, "_raw", side_effect=fake_raw_offline):
                self.assertEqual(c2.connect(), "192.168.1.100:37493")
                self.assertEqual(c2.transport_type, "wireless_tls")


class TestV4FastCollector(unittest.TestCase):
    """V4.0 内存流截屏、临时盘 pull 与抽屉搜索过滤离线单元测试。"""

    def test_screenshot_prefers_memory_stream_without_tmp_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True)
            client.transport_type = "wireless_tls"
            dest = os.path.join(td, "cap.png")
            shell_calls = []
            png = b"\x89PNG\r\n\x1a\n" + b"pixels"

            with patch("scripts.jiuyifang_collector.adb_screencap_bytes", return_value=png), \
                 patch.object(client, "shell", side_effect=lambda cmd, timeout=30: shell_calls.append(cmd) or ""), \
                 patch.object(client, "_run_device_cmd", side_effect=AssertionError("不应回退 pull")):
                self.assertEqual(client.screenshot(dest), dest)
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), png)
            self.assertEqual(shell_calls, [])

    def test_screenshot_falls_back_to_local_tmp_not_sdcard(self):
        with tempfile.TemporaryDirectory() as td:
            client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True)
            client.transport_type = "wireless_tls"
            dest = os.path.join(td, "cap.png")
            shell_calls = []

            def fake_shell(cmd, timeout=30):
                shell_calls.append(cmd)
                return ""

            def fake_device_cmd(sub_args, timeout=30):
                with open(sub_args[2], "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\nfallback")
                return ""

            with patch("scripts.jiuyifang_collector.adb_screencap_bytes", return_value=None), \
                 patch.object(client, "shell", side_effect=fake_shell), \
                 patch.object(client, "_run_device_cmd", side_effect=fake_device_cmd):
                client.screenshot(dest)
            joined = "\n".join(shell_calls)
            self.assertIn("/data/local/tmp/_jyf_cap.png", joined)
            self.assertNotIn("/sdcard/_jyf_cap.png", joined)
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"\x89PNG\r\n\x1a\nfallback")

    def test_pull_file_stages_through_local_temp_dir(self):
        with tempfile.TemporaryDirectory() as td:
            client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True)
            client.transport_type = "wireless_tls"
            dest = os.path.join(td, "out", "clip.mp4")
            pulled_to = []

            def fake_pull(sub_args, timeout=30):
                pulled_to.append(sub_args[2])
                with open(sub_args[2], "wb") as f:
                    f.write(b"x" * 512)
                return ""

            with patch.object(client, "_run_device_cmd", side_effect=fake_pull):
                client.pull_file("/sdcard/Pictures/WeiXin/a.mp4", dest, expected_size=512)
            self.assertEqual(os.path.getsize(dest), 512)
            self.assertEqual(len(pulled_to), 1)
            self.assertEqual(
                os.path.normcase(os.path.dirname(os.path.abspath(pulled_to[0]))),
                os.path.normcase(os.path.abspath(tempfile.gettempdir())),
            )
            self.assertFalse(os.path.exists(pulled_to[0]))

    def test_pull_file_rejects_size_mismatch_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as td:
            client = AdbClient("adb", serial="192.168.1.100:37493", wireless_only=True)
            client.transport_type = "wireless_tls"
            dest = os.path.join(td, "clip.mp4")
            staging_seen = []

            def fake_pull(sub_args, timeout=30):
                staging_seen.append(sub_args[2])
                with open(sub_args[2], "wb") as f:
                    f.write(b"1234")
                return ""

            with patch.object(client, "_run_device_cmd", side_effect=fake_pull):
                with self.assertRaises(CollectorError):
                    client.pull_file("/sdcard/a.mp4", dest, expected_size=1024)
            self.assertFalse(os.path.exists(dest))
            self.assertTrue(all(not os.path.exists(p) for p in staging_seen))

    def test_find_drawer_search_input_and_ascii_token_guard(self):
        boxes = [
            _box("搜索商品", 540, 620),
            _box("我的橱窗", 540, 300),
            _box("商品列表", 540, 1400),
        ]
        hit = find_drawer_search_input(boxes)
        self.assertIsNotNone(hit)
        self.assertEqual((hit.cx, hit.cy), (540, 620))
        self.assertIsNone(find_drawer_search_input([_box("商品列表", 540, 1400)]))

        self.assertTrue(is_ascii_alnum_token("S26576"))
        self.assertTrue(is_ascii_alnum_token("DY26651"))
        self.assertFalse(is_ascii_alnum_token("S265 76"))
        self.assertFalse(is_ascii_alnum_token("立领大衣"))
        self.assertFalse(is_ascii_alnum_token(""))

    def test_is_boxes_stuck_detects_bottom(self):
        self.assertTrue(is_boxes_stuck(["a", "b"], ["a", "b"]))
        self.assertFalse(is_boxes_stuck(["a", "b"], ["a", "c"]))
        self.assertFalse(is_boxes_stuck([], ["a"]))


class TestJiuyifangCollectorV433Fixes(unittest.TestCase):
    @staticmethod
    def _mock_addrinfo(ip_str: str):
        return [(2, 1, 6, "", (ip_str, 0))]

    def test_fake_ip_trusted_domain_and_ssrf_boundaries(self):
        from scripts.jiuyifang_collector import (
            _SafeHttpRedirectHandler,
            _validate_public_http_url,
            build_arg_parser,
        )

        # 1) 198.18.7.174 对 jyfcm.com 及子域默认放行，对陌生域名或伪造后缀默认拒绝
        with patch("socket.getaddrinfo", return_value=self._mock_addrinfo("198.18.7.174")):
            self.assertEqual(
                _validate_public_http_url("https://jiuwang.jyfcm.com/a.mp4"),
                "https://jiuwang.jyfcm.com/a.mp4",
            )
            self.assertEqual(
                _validate_public_http_url("https://jyfcm.com/a.mp4"),
                "https://jyfcm.com/a.mp4",
            )
            for bad in (
                "https://unknown.example.com/a.mp4",
                "https://evil-jyfcm.com/a.mp4",
                "https://jyfcm.com.evil.com/a.mp4",
            ):
                with self.assertRaises(CollectorError):
                    _validate_public_http_url(bad, allow_fake_ip=False)

            # allow_fake_ip=True 仅放行 198.18.0.0/15
            self.assertEqual(
                _validate_public_http_url("https://unknown.example.com/a.mp4", allow_fake_ip=True),
                "https://unknown.example.com/a.mp4",
            )

        # 2) 回环 / RFC1918 / 链路本地即使 allow_fake_ip=True 也无条件拒绝
        for private_ip in ("127.0.0.1", "192.168.1.1", "10.0.0.1", "169.254.169.254"):
            with patch("socket.getaddrinfo", return_value=self._mock_addrinfo(private_ip)):
                with self.assertRaises(CollectorError):
                    _validate_public_http_url("https://jiuwang.jyfcm.com/a.mp4", allow_fake_ip=True)

        # 3) 重定向每一跳同样受 allow_fake_ip 与 SSRF 校验
        import urllib.request
        handler = _SafeHttpRedirectHandler(allow_fake_ip=False)
        req = urllib.request.Request("https://jiuwang.jyfcm.com/start.mp4")
        with patch("socket.getaddrinfo", return_value=self._mock_addrinfo("127.0.0.1")):
            with self.assertRaises(CollectorError):
                handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")
        with patch("socket.getaddrinfo", return_value=self._mock_addrinfo("198.18.7.174")):
            with self.assertRaises(CollectorError):
                handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/x.mp4")
            redirected = handler.redirect_request(req, None, 302, "Found", {}, "https://cdn.jyfcm.com/x.mp4")
            self.assertEqual(redirected.full_url, "https://cdn.jyfcm.com/x.mp4")

        # 4) CLI 参数检查
        ns = build_arg_parser().parse_args(["--allow-fake-ip", "--target-sku", "YR26199"])
        self.assertTrue(ns.allow_fake_ip)
        self.assertEqual(ns.target_sku, "YR26199")

    def test_find_workbench_card_for_target_sku_word_boundary_and_scroll(self):
        from scripts.jiuyifang_collector import JiuyifangCollector, find_workbench_card_for_target_sku

        boxes = [
            _box("款号 YR261990 羽绒服", 400, 1200),
            _box("去剪辑", 900, 1400),
            _box("款号 YR26199 羊绒大衣", 400, 1750),
            _box("去剪辑", 900, 1950),
        ]
        hit = find_workbench_card_for_target_sku(boxes, "yr26199")
        self.assertIsNotNone(hit)
        self.assertEqual((hit.cx, hit.cy), (900, 1950))
        self.assertIsNone(find_workbench_card_for_target_sku(boxes, "YR261999"))

        # 跨屏翻页定位与未找到 fail-closed
        with tempfile.TemporaryDirectory() as td:
            adb = AdbClient("adb", serial="mock", wireless_only=True)
            adb.screen_w, adb.screen_h = 1080, 2400
            adb.human_swipe = lambda *a, **kw: None
            collector = JiuyifangCollector(adb=adb, ocr=object(), debug_dir=td)
            collector.ensure_workbench_with_materials = lambda: [
                _box("款号 OTHER111", 400, 1200),
                _box("去剪辑", 900, 1400),
            ]
            # 连续两屏一致触底提前退出并抛 CollectorError
            collector._capture_and_scan = lambda label: (
                os.path.join(td, f"{label}.png"),
                [_box("款号 OTHER111", 400, 1200), _box("去剪辑", 900, 1400)],
            )
            with self.assertRaises(CollectorError):
                collector.collect_from_workbench(target_sku="YR26199")


if __name__ == "__main__":
    unittest.main()