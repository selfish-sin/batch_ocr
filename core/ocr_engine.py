"""
OCR引擎模块 - RapidOCR封装
负责：调用RapidOCR识别图片/PDF页面中的文字
"""

import importlib.util
import logging
import threading
import time
from typing import Dict, Optional

from core.text_utils import fix_ocr_spacing, fix_ocr_punctuation, words_to_markdown

logger = logging.getLogger(__name__)


class RapidOCREngine:
    """
    RapidOCR引擎封装。

    注意：RapidOCR不保证线程安全。多worker并发处理时，
    每个worker应通过 RapidOCREngine.create_engine() 创建独立实例，
    避免共享同一个引擎导致竞争条件。
    """

    def __init__(self, confidence_threshold: float = 0.0, lazy: bool = False):
        """
        Args:
            confidence_threshold: 单词置信度门槛，低于此值的词丢弃。
                                  0 表示全部保留（向后兼容）。
            lazy: 为 True 时不在构造期加载 ONNX 模型，首次调用 ocr_image()
                  时才加锁初始化（避免启动与多 lane 构建时白白初始化多份）。
        """
        self.engine = None
        self._available_flag = False
        self._lazy = bool(lazy)
        self._init_attempted = False
        self._initializing = False
        self._init_lock = threading.Lock()
        self.init_error = None   # (error_type, message) 初始化失败原因
        self.confidence_threshold = float(confidence_threshold or 0.0)
        if not self._lazy:
            self._ensure_initialized()

    @property
    def available(self) -> bool:
        """懒加载模式下只探测依赖包是否存在，不触发模型加载。"""
        if self._available_flag or self._init_attempted:
            return self._available_flag
        if self._lazy:
            try:
                return importlib.util.find_spec("rapidocr_onnxruntime") is not None
            except (ValueError, ImportError):
                return False
        return self._available_flag

    @available.setter
    def available(self, value: bool) -> None:
        self._available_flag = bool(value)
        if not value and not self._initializing:
            self._init_attempted = True

    def _ensure_initialized(self) -> None:
        if self._init_attempted:
            return
        with self._init_lock:
            if self._init_attempted:
                return
            self._initializing = True
            try:
                self._init_engine()
            finally:
                self._initializing = False
                self._init_attempted = True

    @classmethod
    def create_engine(cls, confidence_threshold: float = 0.0,
                      lazy: bool = False) -> "RapidOCREngine":
        """
        工厂方法：创建一个新的独立RapidOCREngine实例。
        多线程/多worker场景下，每个worker应调用此方法获取独立引擎。
        """
        return cls(confidence_threshold=confidence_threshold, lazy=lazy)

    def _init_engine(self):
        """初始化RapidOCR。

        关键改动：初始化失败不再向上抛异常。RapidOCR 只是本地兜底引擎，
        GLM 才是主力。任何导入/初始化错误（依赖缺失、版本不兼容、模型
        缓存损坏等）都只记录并标记为不可用，由路由器降级处理，避免整个
        OCR 管线崩溃（此前会因未捕获异常导致拖拽/批量任务直接失败）。
        """
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError:
            self.available = False
            self.init_error = (
                "missing_dependency",
                "RapidOCR 未安装（依赖缺失）：请运行 pip install rapidocr-onnxruntime",
            )
            logger.error(self.init_error[1])
            return

        try:
            # v1.2.3 用默认参数即可，不需要传参（不兼容旧参数名）
            self.engine = RapidOCR()
            self.available = True
            logger.info("RapidOCR引擎初始化成功")
        except Exception as e:
            self.available = False
            self.init_error = ("init_failed", f"RapidOCR 初始化失败：{e}")
            logger.error(self.init_error[1])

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
                ],
                "elapsed_sec": 1.23  # v4.2.2 资源记账用
            }
        """
        if self.engine is None:
            if self._lazy and not self._init_attempted:
                self._ensure_initialized()
        if self.engine is None:
            etype, emsg = (self.init_error
                           if self.init_error else
                           ("uninitialized", "RapidOCR 引擎未初始化"))
            return {"text": "", "md_raw": "", "confidence": 0, "words": [],
                    "elapsed_sec": 0.0, "error": emsg, "error_type": etype,
                    "engine": "rapid"}

        t_start = time.time()
        try:
            # RapidOCR返回 (results_list, elapsed_times)
            raw_result = self.engine(image)

            # 兼容不同版本返回格式
            if isinstance(raw_result, tuple):
                result = raw_result[0]  # 取识别结果列表
            else:
                result = raw_result

            if result is None or len(result) == 0:
                return {"text": "", "md_raw": "", "confidence": 0, "words": [],
                        "elapsed_sec": time.time() - t_start, "engine": "rapid"}

            # 解析结果
            words = []
            all_text = []
            total_conf = 0.0

            for item in result:
                bbox = item[0]       # [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
                text = item[1]       # 识别文字
                conf = float(item[2])  # 置信度（可能是字符串）

                # 置信度门槛过滤（config.yaml ocr.engines.rapid.confidence_threshold）
                if self.confidence_threshold > 0 and conf < self.confidence_threshold:
                    continue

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
            plain = fix_ocr_punctuation(fix_ocr_spacing("\n".join(all_text)))
            # 版面还原 Markdown：供 output 阶段直接写 .md
            md_raw = words_to_markdown(words)
            if md_raw:
                md_raw = fix_ocr_punctuation(fix_ocr_spacing(md_raw))
            else:
                md_raw = plain

            return {
                "text": plain,
                "md_raw": md_raw,
                "confidence": round(avg_confidence, 4),
                "words": words,
                "elapsed_sec": time.time() - t_start,
                "engine": "rapid",
            }

        except Exception as e:
            logger.error(f"OCR识别失败: {e}")
            return {"text": "", "md_raw": "", "confidence": 0, "words": [],
                    "error": str(e), "elapsed_sec": time.time() - t_start,
                    "engine": "rapid"}
