# -*- coding: utf-8 -*-
"""单元测试：抖音 3:4 竖版封面尺寸（1080x1440）与零黑屏封面门禁。"""

import os
import sys
import tempfile
import unittest
import numpy as np
from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class TestCover3x4AndNoBlankGate(unittest.TestCase):
    def test_cover_renderer_outputs_douyin_3x4_1080x1440(self):
        from src.graphics.cover_renderer import MixCityCoverRenderer

        with tempfile.TemporaryDirectory() as tmp:
            # 构造 9:16 (1080x1920) 带真实纹理底图，验证等比裁切输出 3:4 (1080x1440)
            rng = np.random.default_rng(42)
            bg_arr = rng.integers(70, 210, size=(1920, 1080, 3), dtype=np.uint8)
            bg_path = os.path.join(tmp, "raw_9x16.jpg")
            Image.fromarray(bg_arr).save(bg_path)

            out_cover = os.path.join(tmp, "cover.jpg")
            out_meta = os.path.join(tmp, "cover_meta.json")
            renderer = MixCityCoverRenderer()
            _, meta = renderer.render_cover_with_meta(
                base_frame_path=bg_path,
                brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
                product_info={
                    "title_line1": "半高领针织打底衫",
                    "title_line2": "秋冬内搭上衣",
                    "item_images": [],
                },
                output_path=out_cover,
                meta_output_path=out_meta,
            )

            with Image.open(out_cover) as im:
                self.assertEqual(im.size, (1080, 1440))
            self.assertEqual(meta["canvas"], [1080, 1440])
            self.assertEqual(meta["aspect_ratio"], "3:4")

            # QC 几何与视觉健康双检必须全部 PASS
            from src.qc.qc_auditor import QcAuditor
            auditor = QcAuditor()
            auditor._audit_cover_visual_health(out_cover, auditor.constraints.get("cover", {}))
            auditor._audit_cover_geometry(out_meta)
            self.assertTrue(auditor.report["all_passed"], f"QC should pass: {auditor.report['checks']}")

    def test_qc_blocks_black_placeholder_cover_and_wrong_9x16_size(self):
        from src.graphics.cover_renderer import MixCityCoverRenderer
        from src.qc.qc_auditor import QcAuditor

        with tempfile.TemporaryDirectory() as tmp:
            # 1) 黑屏底图（即便叠加了品牌字与商品名）必须被 QC BLOCK
            black_bg = os.path.join(tmp, "black.jpg")
            Image.new("RGB", (1080, 1440), color=(30, 30, 30)).save(black_bg)
            out_black = os.path.join(tmp, "cover_black.jpg")
            renderer = MixCityCoverRenderer()
            renderer.render_cover_with_meta(
                base_frame_path=black_bg,
                brand_info={"title_en": "CONCISETXM", "subtitle_cn": "唐小木"},
                product_info={"title_line1": "半高领针织打底衫", "title_line2": "秋冬内搭上衣", "item_images": []},
                output_path=out_black,
            )
            auditor1 = QcAuditor()
            auditor1._audit_cover_visual_health(out_black, auditor1.constraints.get("cover", {}))
            self.assertFalse(auditor1.report["all_passed"])
            blank_chk = [c for c in auditor1.report["checks"] if c["name"] == "封面底图非黑屏校验"]
            self.assertTrue(blank_chk and blank_chk[0]["status"] == "FAIL")

            # 2) 错误尺寸 1080x1920（9:16）必须被 QC BLOCK
            wrong_size = os.path.join(tmp, "cover_9x16.jpg")
            rng = np.random.default_rng(7)
            Image.fromarray(rng.integers(60, 200, size=(1920, 1080, 3), dtype=np.uint8)).save(wrong_size)
            auditor2 = QcAuditor()
            auditor2._audit_cover_visual_health(wrong_size, auditor2.constraints.get("cover", {}))
            self.assertFalse(auditor2.report["all_passed"])
            dim_chk = [c for c in auditor2.report["checks"] if c["name"] == "封面尺寸与比例合规性"]
            self.assertTrue(dim_chk and dim_chk[0]["status"] == "FAIL")


if __name__ == "__main__":
    unittest.main()
