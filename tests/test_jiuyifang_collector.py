# -*- coding: utf-8 -*-
"""
tests/test_jiuyifang_collector.py
久一坊安卓防风控采集器离线单元测试（无需连接真机、无需联网）。
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from scripts.jiuyifang_collector import (
    OcrBox,
    SafetyConfig,
    detect_risk_prompt,
    detect_screen_state,
    find_all_text,
    find_text,
    parse_export_filename,
    parse_ls_mp4_sizes,
    parse_product_title_and_sku,
    parse_rapidocr_result,
    parse_time_segments,
    parse_ui_xml_for_url,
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


if __name__ == "__main__":
    unittest.main()
