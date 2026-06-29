"""
OCR引擎模块 - RapidOCR封装
负责：调用RapidOCR识别图片/PDF页面中的文字
"""

import logging
from typing import Dict, Optional

from core.text_utils import fix_ocr_spacing, fix_ocr_punctuation

logger = logging.getLogger(__name__)


class RapidOCREngine:
    """
    RapidOCR引擎封装。

    注意：RapidOCR不保证线程安全。多worker并发处理时，
    每个worker应通过 RapidOCREngine.create_engine() 创建独立实例，
    避免共享同一个引擎导致竞争条件。
    """

    def __init__(self):
        self.engine = None
        self._init_engine()

    @classmethod
    def create_engine(cls) -> "RapidOCREngine":
        """
        工厂方法：创建一个新的独立RapidOCREngine实例。
        多线程/多worker场景下，每个worker应调用此方法获取独立引擎。
        """
        return cls()

    def _init_engine(self):
        """初始化RapidOCR"""
        try:
            from rapidocr_onnxruntime import RapidOCR
            # v1.2.3 用默认参数即可，不需要传参（不兼容旧参数名）
            self.engine = RapidOCR()
            logger.info("RapidOCR引擎初始化成功")
        except ImportError:
            logger.error("RapidOCR未安装，请运行: pip install rapidocr-onnxruntime")
            raise
        except Exception as e:
            logger.error(f"RapidOCR初始化失败: {e}")
            raise

    def ocr_image(self, image) -> Dict:
        """
        对单张图片进行OCR识别

        Args:
            image: numpy数组 或 图片文件路径

        Returns:
            {
                "text": "识别的全部文字",
                "confidence": 0.95,  # 平均置信度
                "words": [  # 每个文字块的详细信息
                    {"text": "...", "bbox": [x1,y1,x2,y2], "confidence": 0.98},
                    ...
                ]
            }
        """
        if self.engine is None:
            return {"text": "", "confidence": 0, "words": []}

        try:
            # RapidOCR返回 (results_list, elapsed_times)
            raw_result = self.engine(image)

            # 兼容不同版本返回格式
            if isinstance(raw_result, tuple):
                result = raw_result[0]  # 取识别结果列表
            else:
                result = raw_result

            if result is None or len(result) == 0:
                return {"text": "", "confidence": 0, "words": []}

            # 解析结果
            words = []
            all_text = []
            total_conf = 0.0

            for item in result:
                bbox = item[0]       # [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
                text = item[1]       # 识别文字
                conf = float(item[2])  # 置信度（可能是字符串）

                # 转成 [x_min, y_min, x_max, y_max] 格式
                xs = [p[0] for p in bbox]
                ys = [p[1] for p in bbox]

                words.append({
                    "text": text,
                    "bbox": [min(xs), min(ys), max(xs), max(ys)],
                    "confidence": conf
                })
                all_text.append(text)
                total_conf += conf

            avg_confidence = total_conf / len(words) if words else 0

            return {
                "text": fix_ocr_punctuation(fix_ocr_spacing("\n".join(all_text))),
                "confidence": round(avg_confidence, 4),
                "words": words
            }

        except Exception as e:
            logger.error(f"OCR识别失败: {e}")
            return {"text": "", "confidence": 0, "words": [], "error": str(e)}
