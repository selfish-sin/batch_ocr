"""
图像预处理模块
负责：提升OCR前图片质量。默认做温和处理，避免过度处理导致文字变形。
使用PIL和numpy实现，不依赖opencv。
"""

import numpy as np
from PIL import Image, ImageFilter, ImageEnhance


def _numpy_to_pil(image: np.ndarray) -> Image.Image:
    """numpy数组转PIL Image"""
    return Image.fromarray(image.astype(np.uint8))


def _pil_to_numpy(img: Image.Image) -> np.ndarray:
    """PIL Image转numpy数组"""
    return np.array(img, dtype=np.uint8)


def _apply_clahe_pil(image: np.ndarray, clip_limit: float = 2.0, grid_size: int = 8) -> np.ndarray:
    """
    使用PIL/numpy实现类CLAHE（对比度受限自适应直方图均衡化）效果。
    通过分块局部对比度增强来模拟CLAHE的行为。

    类比：把一张灰蒙蒙的照片分成小块，每块单独调亮暗，让整体更清晰。
    """
    img = _numpy_to_pil(image)

    # 转为灰度进行亮度分析
    if img.mode != 'L':
        gray = img.convert('L')
    else:
        gray = img

    gray_arr = np.array(gray, dtype=np.float32)
    h, w = gray_arr.shape

    # 分块处理
    tile_h = max(h // grid_size, 1)
    tile_w = max(w // grid_size, 1)

    # 计算全局统计
    global_mean = gray_arr.mean()
    global_std = gray_arr.std()

    if global_std < 1:
        return image  # 图片几乎全是同一色，不处理

    # 对每个块计算局部增强因子
    enhanced = gray_arr.copy()
    for row in range(0, h, tile_h):
        for col in range(0, w, tile_w):
            tile = gray_arr[row:row+tile_h, col:col+tile_w]
            local_mean = tile.mean()
            local_std = tile.std()

            if local_std < 1:
                continue

            # 受限的局部增强
            gain = min(clip_limit, global_std / max(local_std, 1))
            enhanced[row:row+tile_h, col:col+tile_w] = np.clip(
                (tile - local_mean) * gain + local_mean, 0, 255
            )

    # 如果原图是RGB/RGBA，按亮度比例应用增强（只增强RGB通道，Alpha不动）
    if img.mode in ('RGB', 'RGBA'):
        n_ch = len(img.mode)  # RGB=3, RGBA=4
        img_arr = np.array(img, dtype=np.float32)
        # 避免除零
        safe_gray = np.where(gray_arr < 1, 1, gray_arr)
        ratio = enhanced / safe_gray

        # 只对前3个通道（RGB）应用增强
        result = img_arr.copy()
        for c in range(3):
            result[:, :, c] = np.clip(img_arr[:, :, c] * ratio, 0, 255)

        # 丢弃Alpha通道，OCR只需要RGB
        if n_ch == 4:
            result = result[:, :, :3]

        return result.astype(np.uint8)
    else:
        return enhanced.astype(np.uint8)


def _adaptive_threshold_pil(image: np.ndarray, block_size: int = 15, c: int = 10) -> np.ndarray:
    """
    使用PIL/numpy实现自适应二值化。
    对很暗/低对比度的图片有效，把文字变成纯黑白。

    类比：像用荧光笔把模糊的字迹描清楚。
    """
    img = _numpy_to_pil(image)
    gray = img.convert('L')
    gray_arr = np.array(gray, dtype=np.float32)

    h, w = gray_arr.shape

    # 用均值滤波计算局部阈值（模拟adaptiveThreshold的MEAN方式）
    # 使用PIL的BoxBlur实现局部均值
    kernel_size = block_size if block_size % 2 == 1 else block_size + 1
    radius = kernel_size // 2

    blurred = gray.filter(ImageFilter.BoxBlur(radius))
    threshold_arr = np.array(blurred, dtype=np.float32) - c

    # 二值化
    binary = np.where(gray_arr > threshold_arr, 255, 0).astype(np.uint8)

    # 转回RGB格式（3通道）以兼容后续OCR流程
    result = np.stack([binary, binary, binary], axis=-1)
    return result


def preprocess_image(image: np.ndarray, denoise: bool = True, enhance: bool = True,
                     binarize: bool = False) -> np.ndarray:
    """
    图像预处理 - 智能增强图片质量以提升OCR准确率。

    策略：
    - 始终对低质量图片应用CLAHE对比度增强
    - 对非常暗/低对比度的图片额外应用自适应二值化
    - 温和去噪（使用PIL的中值滤波）

    Args:
        image: RGB numpy数组
        denoise: 是否去噪
        enhance: 是否增强对比度
        binarize: 是否强制二值化（自动检测时会自动决定）

    Returns:
        处理后的numpy数组（RGB格式）
    """
    result = image.copy()

    # 温和去噪（中值滤波，去除椒盐噪声）
    if denoise:
        img_pil = _numpy_to_pil(result)
        img_pil = img_pil.filter(ImageFilter.MedianFilter(size=3))
        result = _pil_to_numpy(img_pil)

    # CLAHE对比度增强
    if enhance:
        result = _apply_clahe_pil(result, clip_limit=2.0, grid_size=8)

    # 自适应二值化（仅在非常暗/低对比度时自动启用）
    if binarize or _is_very_dark(image):
        result = _adaptive_threshold_pil(result)

    return result


def _is_very_dark(image: np.ndarray) -> bool:
    """判断图片是否非常暗或极低对比度，需要二值化处理"""
    gray = np.mean(image, axis=2) if image.ndim == 3 else image.astype(np.float32)
    mean_brightness = gray.mean()
    std_brightness = gray.std()
    # 非常暗（平均亮度<80）或极低对比度（标准差<20）
    return mean_brightness < 80 or std_brightness < 20


def is_low_quality_image(image: np.ndarray) -> bool:
    """
    判断图片是否真正需要预处理（更严格的阈值）。
    避免对正常质量的图片做增强反而降低OCR质量。

    类比：只有真正模糊的照片才需要修，清晰照片修了反而失真。
    """
    if image is None or image.size == 0:
        return False

    # 转灰度
    if image.ndim == 3:
        gray = np.mean(image, axis=2)
    else:
        gray = image.astype(np.float32)

    # 清晰度：用拉普拉斯近似（二阶差分的方差）
    laplacian_h = gray[:, :-2] + gray[:, 2:] - 2 * gray[:, 1:-1]
    laplacian_v = gray[:-2, :] + gray[2:, :] - 2 * gray[1:-1, :]
    sharpness = (laplacian_h.var() + laplacian_v.var()) / 2

    # 对比度：标准差越低越灰
    contrast = gray.std()

    # 更严格：只有锐度极低且对比度很低才预处理
    # 之前阈值是 sharpness<80 or contrast<35，太高了导致好图也被处理
    return sharpness < 30 and contrast < 20
