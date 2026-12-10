"""藏品图片压缩（Pillow 由 AstrBot 自带，无需额外依赖）。

发送链路会把图片转成 base64 一次性交给协议端，大原图（几 MB 的 PNG 立绘）
会显著拖慢抽卡发图。这里统一压成长边受限的有损格式：

- 含透明通道 → WebP（保留透明）；
- 不透明 → JPEG；
- 动图（GIF）跳过；小图（低于 :data:`MIN_BYTES`）不重编码；
- 压缩结果反而更大、或图片损坏时，原样返回。
"""

from __future__ import annotations

import io
from typing import Any

from astrbot.api import logger

MAX_SIDE = 1200
"""压缩后允许的最大边长（长边）。"""
QUALITY = 85
"""有损压缩质量。"""
MIN_BYTES = 150 * 1024
"""原图低于该字节数时不再重编码。"""

KEPT_SUFFIXES = (".gif",)
"""这些格式直接保留（动图等），不做有损压缩。"""


class PillowUnavailable(RuntimeError):
    """运行环境没有 Pillow（AstrBot 自带，一般不会发生）。"""


def compress_bytes(
    data: bytes,
    source_suffix: str,
    *,
    max_side: int = MAX_SIDE,
    quality: int = QUALITY,
) -> tuple[bytes, str]:
    """压缩图片字节，返回 ``(新字节, 建议扩展名)``。

    不适合压缩时（小图、动图、坏图、压缩无收益）原样返回输入字节与原扩展名，
    调用方据此决定落盘文件名。缺少 Pillow 时抛 :class:`PillowUnavailable`，
    由调用方决定回退方式。
    """
    suffix = (source_suffix or "").lower()
    if suffix in KEPT_SUFFIXES or len(data) < MIN_BYTES:
        return data, suffix or source_suffix
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - AstrBot 自带 Pillow
        raise PillowUnavailable("运行环境缺少 Pillow") from exc
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            frames = getattr(img, "n_frames", 1)
            if frames > 1:
                return data, suffix  # 动图不动
            width, height = img.size
            # 幂等保护：已是压缩格式且尺寸达标 → 不再二次有损编码
            if suffix in (".jpg", ".webp") and max(width, height) <= max_side:
                return data, suffix
            has_alpha = img.mode in ("RGBA", "LA", "PA") or (
                img.mode == "P" and "transparency" in img.info
            )
            if max(width, height) > max_side:
                scale = max_side / max(width, height)
                new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
            output_format, target_suffix = _target_format(has_alpha, source_suffix)
            buffer = io.BytesIO()
            save_kwargs: dict[str, Any] = {"quality": quality}
            if has_alpha:
                if img.mode not in ("RGBA",):
                    img = img.convert("RGBA")
            else:
                img = img.convert("RGB")
                save_kwargs["optimize"] = True
            img.save(buffer, format=output_format, **save_kwargs)
            compressed = buffer.getvalue()
    except Exception as exc:
        logger.warning("抽卡：图片压缩失败，保留原图（%s）", exc)
        return data, suffix or source_suffix
    if len(compressed) >= len(data):
        return data, suffix or source_suffix
    return compressed, target_suffix


def _target_format(has_alpha: bool, source_suffix: str) -> tuple[str, str]:
    """按是否含透明选择输出格式；返回 (Pillow 格式名, 扩展名)。"""
    if has_alpha:
        return "WEBP", ".webp"
    if (source_suffix or "").lower() in (".jpg", ".jpeg"):
        return "JPEG", ".jpg"
    return "JPEG", ".jpg"
