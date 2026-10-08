"""OCR 精度参数（卡片 extra → 引擎）回归：渲染 DPI 与送图编码。

背景：模型配置页「OCR 精度」区域把用户选择写进 model_cards.json 卡片 extra，
main.py 装配时注入引擎。这里锁两件事：
1. 默认口径不变（未设置 = 引擎内置：DPI 走内置默认、送图编码按各自默认）；
2. 卡片显式设置确实生效（image_quality / image_format / render_dpi）。

GLM-OCR 于 2026-10-08 因额度耗尽退役，其编码测试迁到同族的 Xiaomi-OCR-0
（当前唯一走送图编码的引擎），口径不变。
"""

import unittest
from unittest.mock import patch

from PIL import Image

from core.hunyuan_ocr_adapter import HunyuanOCREngine
from core.xiaomi_ocr_adapter import XiaomiOCREngine


def _rgb():
    return Image.new("RGB", (24, 16), "white")


class XiaomiImageEncodingTests(unittest.TestCase):
    @staticmethod
    def _engine(**extra):
        return XiaomiOCREngine(card={"id": "xiaomi-ocr", "extra": extra})

    def test_card_quality_used_for_jpeg(self):
        eng = self._engine(image_format="jpeg", image_quality=98)
        with patch.object(Image.Image, "save") as save:
            _b64, fmt = eng._encode_image(_rgb())
        self.assertEqual(fmt, "jpeg")
        self.assertEqual(save.call_args.kwargs.get("quality"), 98)

    def test_card_can_switch_to_png(self):
        eng = self._engine(image_format="png")
        with patch.object(Image.Image, "save") as save:
            _, fmt = eng._encode_image(_rgb())
        self.assertEqual(fmt, "png")
        self.assertEqual(save.call_args.kwargs.get("format"), "PNG")

    def test_render_dpi_reads_card_extra(self):
        self.assertEqual(self._engine(render_dpi=200).render_dpi, 200)
        self.assertEqual(self._engine(render_dpi="bad").render_dpi, 0)
        self.assertEqual(self._engine().render_dpi, 0)


class HunyuanImageEncodingTests(unittest.TestCase):
    @staticmethod
    def _engine(**extra):
        return HunyuanOCREngine(card={"id": "hunyuan-ocr", "extra": extra})

    def test_default_lossless_png(self):
        b64, fmt = self._engine()._encode_image(_rgb())
        self.assertEqual(fmt, "png")
        self.assertTrue(b64)

    def test_card_can_switch_to_jpeg(self):
        eng = self._engine(image_format="jpeg", image_quality=90)
        with patch.object(Image.Image, "save") as save:
            _, fmt = eng._encode_image(_rgb())
        self.assertEqual(fmt, "jpeg")
        self.assertEqual(save.call_args.kwargs.get("quality"), 90)

    def test_render_dpi_reads_card_extra(self):
        self.assertEqual(self._engine(render_dpi=150).render_dpi, 150)
        self.assertEqual(self._engine().render_dpi, 0)


if __name__ == "__main__":
    unittest.main()
