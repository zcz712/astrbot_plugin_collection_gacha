"""imaging.py 图片压缩测试（需要 Pillow；AstrBot 与本机测试环境均自带）。

运行方式：

    python tests/test_imaging.py -v
"""

from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import stub_astrbot  # noqa: E402

stub_astrbot.install()

try:
    from PIL import Image

    HAS_PIL = True
except ImportError:  # pragma: no cover - AstrBot 自带 Pillow
    HAS_PIL = False

from imaging import MIN_BYTES, compress_bytes  # noqa: E402


def _noise_png(width: int = 1600, height: int = 2000) -> bytes:
    """生成噪声大图（PNG 压不动噪声，模拟相机/立绘原图）。"""
    img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def _noise_rgba_png(width: int = 1600, height: int = 2000) -> bytes:
    img = Image.frombytes(
        "RGBA", (width, height), os.urandom(width * height * 4)
    )
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class CompressBytesTests(unittest.TestCase):
    def test_large_opaque_png_becomes_smaller_jpg(self):
        data = _noise_png()
        compressed, suffix = compress_bytes(data, ".png")
        self.assertEqual(suffix, ".jpg")
        self.assertLess(len(compressed), len(data))
        from PIL import Image

        with Image.open(io.BytesIO(compressed)) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertLessEqual(max(img.size), 1200)

    def test_alpha_png_becomes_webp(self):
        data = _noise_rgba_png()
        compressed, suffix = compress_bytes(data, ".png")
        self.assertEqual(suffix, ".webp")
        self.assertLess(len(compressed), len(data))
        from PIL import Image

        with Image.open(io.BytesIO(compressed)) as img:
            self.assertEqual(img.format, "WEBP")
            self.assertEqual(img.mode, "RGBA")

    def test_small_image_kept_as_is(self):
        img = Image.new("RGB", (64, 64), (10, 200, 30))
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        data = buffer.getvalue()
        self.assertLess(len(data), MIN_BYTES)
        compressed, suffix = compress_bytes(data, ".png")
        self.assertEqual(compressed, data)
        self.assertEqual(suffix, ".png")

    def test_animated_gif_kept_as_is(self):
        img = Image.new("P", (200, 200), 0)
        buffer = io.BytesIO()
        img.save(buffer, format="GIF", save_all=True, append_images=[img.copy()])
        data = buffer.getvalue()
        compressed, suffix = compress_bytes(data, ".gif")
        self.assertEqual(compressed, data)
        self.assertEqual(suffix, ".gif")

    def test_corrupt_bytes_kept_as_is(self):
        data = os.urandom(MIN_BYTES + 1024)
        compressed, suffix = compress_bytes(data, ".png")
        self.assertEqual(compressed, data)
        self.assertEqual(suffix, ".png")

    def test_gif_suffix_short_circuits(self):
        data = os.urandom(MIN_BYTES + 1024)
        compressed, suffix = compress_bytes(data, ".gif")
        self.assertEqual(compressed, data)
        self.assertEqual(suffix, ".gif")

    def test_jpg_input_stays_jpg(self):
        img = Image.frombytes("RGB", (1600, 2000), os.urandom(1600 * 2000 * 3))
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=95)
        data = buffer.getvalue()
        compressed, suffix = compress_bytes(data, ".jpg")
        self.assertEqual(suffix, ".jpg")
        self.assertLess(len(compressed), len(data))  # 尺寸缩小带来收益


if __name__ == "__main__":
    unittest.main(verbosity=2)
