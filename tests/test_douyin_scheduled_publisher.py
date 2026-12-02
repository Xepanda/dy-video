#!/usr/bin/env python3
"""单元测试：分身抖音定时发布工具核心逻辑（V3.7）。"""

import datetime as dt
import sys
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
