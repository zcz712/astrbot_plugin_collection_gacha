"""GachaAdminAPI 管理接口测试：卡池/稀有度/藏品 CRUD、导入、上传、按 QQ 管理。

运行方式：

    python tests/test_admin_api.py -v
"""

from __future__ import annotations

import io
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import stub_astrbot  # noqa: E402

stub_astrbot.install()

from admin_api import (  # noqa: E402
    ADMIN_API_VERSION,
    GachaAdminAPI,
    GachaAdminError,
)
from store import GachaStore  # noqa: E402


class Clock:
    def __init__(self) -> None:
        self.moment = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: int) -> None:
        self.moment += timedelta(seconds=seconds)


class FakePlugin:
    """GachaAdminAPI 需要的最小插件替身。"""

    def __init__(self, data_dir: Path, store: GachaStore) -> None:
        self._data_dir = data_dir
        self.store = store

    @property
    def data_dir(self) -> Path:
        return self._data_dir


class AdminApiTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = Path(tempfile.mkdtemp(prefix="gacha-admin-"))
        self.clock = Clock()
        self.store = GachaStore(self._tmpdir / "collection.db", clock=self.clock)
        self.plugin = FakePlugin(self._tmpdir, self.store)
        self.admin = GachaAdminAPI(self.plugin)
        self.assertEqual(GachaAdminAPI.ADMIN_API_VERSION, ADMIN_API_VERSION)
        self.pool = await self.store.create_pool("demo", "测试池")
        rarities = {
            rarity["key"]: rarity["id"]
            for rarity in await self.store.list_rarities(self.pool["id"])
        }
        self.rarity_ids = rarities
        self.item = await self.store.create_item(
            self.pool["id"], "card", "测试卡", rarities["普卡"]
        )

    async def asyncTearDown(self) -> None:
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # 概览与卡池
    # ------------------------------------------------------------------
    async def test_status_counts(self):
        status = await self.admin.status()
        self.assertEqual(status["pools"], 1)
        self.assertEqual(status["items"], 1)
        self.assertEqual(status["open_pools"], 0)

    async def test_pool_crud(self):
        pools = await self.admin.list_pools()
        self.assertEqual(pools[0]["key"], "demo")
        self.assertEqual(pools[0]["item_count"], 1)
        self.assertEqual(len(pools[0]["rarities"]), 4)

        created = await self.admin.create_pool(
            {"key": "second", "name": "第二个池", "single_cost": 20, "status": "open"}
        )
        self.assertEqual(created["status"], "open")

        updated = await self.admin.update_pool(
            created["id"], {"name": "改名", "sort_order": 3}
        )
        self.assertEqual(updated["name"], "改名")
        self.assertEqual(updated["sort_order"], 3)

        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.update_pool(created["id"], {"status": "hidden"})
        self.assertEqual(ctx.exception.status_code, 400)

        result = await self.admin.delete_pool(created["id"])
        self.assertTrue(result["deleted"])
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.delete_pool(created["id"])
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_pool_blocked_after_issuance(self):
        await self.store.apply_draw(
            "default:10001",
            self.pool["id"],
            [
                {
                    "id": self.item["id"],
                    "key": self.item["key"],
                    "name": self.item["name"],
                    "rarity_key": "普卡",
                    "rarity_name": "普卡",
                    "level": 1,
                }
            ],
            request_id="draw-1",
        )
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.delete_pool(self.pool["id"])
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_create_pool_rejects_bad_payload(self):
        with self.assertRaises(GachaAdminError):
            await self.admin.create_pool({"key": "bad key", "name": "x"})
        with self.assertRaises(GachaAdminError):
            await self.admin.create_pool({"key": "ok", "name": ""})
        with self.assertRaises(GachaAdminError):
            await self.admin.create_pool({"key": "demo", "name": "重名"})

    # ------------------------------------------------------------------
    # 稀有度与藏品
    # ------------------------------------------------------------------
    async def test_replace_rarities(self):
        result = await self.admin.replace_rarities(
            self.pool["id"],
            [
                {"key": "普卡", "name": "普卡", "level": 1, "weight": 90},
                {"key": "SR", "name": "稀有", "level": 2, "weight": 10},
            ],
        )
        self.assertEqual(
            [rarity["key"] for rarity in result], ["普卡", "SR"]
        )
        # 普卡下已有藏品：从清单里去掉普卡的整体替换必须被拒绝
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.replace_rarities(
                self.pool["id"],
                [{"key": "SR", "name": "稀有", "level": 2, "weight": 10}],
            )
        self.assertEqual(ctx.exception.status_code, 409)
        with self.assertRaises(GachaAdminError):
            await self.admin.replace_rarities(self.pool["id"], [])
        with self.assertRaises(GachaAdminError):
            await self.admin.replace_rarities(
                self.pool["id"], [{"key": "A", "weight": 0}]
            )

    async def test_item_crud(self):
        created = await self.admin.create_item(
            self.pool["id"],
            {"key": "card2", "name": "第二张", "rarity_id": self.rarity_ids["特普"]},
        )
        self.assertEqual(created["rarity_key"], "特普")
        updated = await self.admin.update_item(
            created["id"], {"weight": 5, "enabled": False}
        )
        self.assertEqual(updated["weight"], 5)
        self.assertFalse(updated["enabled"])
        listed = await self.admin.list_items(
            self.pool["id"], enabled_only=True
        )
        self.assertEqual(listed["total"], 1)  # card 仍启用
        result = await self.admin.delete_item(created["id"])
        self.assertTrue(result["deleted"])

    async def test_item_errors(self):
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.update_item(99999, {"name": "x"})
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(GachaAdminError):
            await self.admin.create_item(
                self.pool["id"],
                {"key": "card", "name": "重名", "rarity_id": self.rarity_ids["普卡"]},
            )
        # 已发出后不可删
        await self.store.apply_draw(
            "default:10001",
            self.pool["id"],
            [
                {
                    "id": self.item["id"],
                    "key": self.item["key"],
                    "name": self.item["name"],
                    "rarity_key": "普卡",
                    "rarity_name": "普卡",
                    "level": 1,
                }
            ],
            request_id="draw-del",
        )
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.delete_item(self.item["id"])
        self.assertEqual(ctx.exception.status_code, 409)

    # ------------------------------------------------------------------
    # 图片上传
    # ------------------------------------------------------------------
    async def test_save_item_image(self):
        result = await self.admin.save_item_image(
            self.item["id"], "photo.PNG", b"fake-png-bytes"
        )
        # 扩展名统一小写，文件名跟随藏品 key
        self.assertEqual(result["image"], "images/demo/card.png")
        stored = await self.store.get_item(self.item["id"])
        self.assertEqual(stored["image"], "images/demo/card.png")
        target = self._tmpdir / "images" / "demo" / "card.png"
        self.assertTrue(target.is_file())
        # image_file 能找回该文件
        path = await self.admin.image_file(self.item["id"])
        self.assertEqual(path.name, "card.png")

    async def test_save_item_image_rejects_bad_extension(self):
        with self.assertRaises(GachaAdminError):
            await self.admin.save_item_image(
                self.item["id"], "virus.exe", b"nope"
            )

    async def test_image_file_missing_and_remote(self):
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.image_file(self.item["id"])
        self.assertEqual(ctx.exception.status_code, 404)
        await self.store.update_item(self.item["id"], image="https://x/a.png")
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.image_file(self.item["id"])
        self.assertEqual(ctx.exception.status_code, 404)

    # ------------------------------------------------------------------
    # 目录导入
    # ------------------------------------------------------------------
    def _make_pack(self, name: str, manifest: dict | None, files: int = 3) -> Path:
        pack_dir = self._tmpdir / "packs" / name
        pack_dir.mkdir(parents=True, exist_ok=True)
        for index in range(files):
            (pack_dir / f"img{index:02d}.png").write_bytes(b"png")
        if manifest is not None:
            import json

            (pack_dir / "pack.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )
        return pack_dir

    async def test_discover_and_import_plain_pack(self):
        self._make_pack("luotianyi", None, files=3)
        packs = await self.admin.list_packs()
        self.assertEqual(len(packs), 1)
        self.assertFalse(packs[0]["has_manifest"])
        self.assertEqual(packs[0]["images"], 3)

        result = await self.admin.import_pack("luotianyi")
        pool = result["pool"]
        self.assertEqual(pool["key"], "luotianyi")
        self.assertEqual(pool["status"], "closed")
        self.assertEqual(result["created"], 3)
        listed = await self.store.list_items(pool["id"])
        self.assertEqual(listed["total"], 3)
        first = listed["items"][0]
        self.assertEqual(first["rarity_key"], "普卡")  # 默认最低稀有度
        self.assertEqual(first["image"], f"images/luotianyi/{first['key']}.png")
        copied = self._tmpdir / "images" / "luotianyi" / f"{first['key']}.png"
        self.assertTrue(copied.is_file())

    async def test_import_pack_with_manifest(self):
        self._make_pack(
            "stage",
            {
                "name": "舞台收藏集",
                "key": "stage",
                "description": "舞台主题",
                "single_cost": 20,
                "rarities": [
                    {"key": "R", "name": "R", "level": 1, "weight": 70},
                    {"key": "SSR", "name": "SSR", "level": 3, "weight": 30},
                ],
                "items": [
                    {
                        "file": "img00.png",
                        "key": "solo",
                        "name": "独唱",
                        "rarity": "SSR",
                    },
                    {
                        "file": "img01.png",
                        "key": "duet",
                        "name": "合唱",
                        "rarity": "R",
                    },
                ],
            },
            files=3,
        )
        result = await self.admin.import_pack("stage")
        pool = result["pool"]
        self.assertEqual(pool["name"], "舞台收藏集")
        self.assertEqual(result["created"], 2)
        items = {item["key"]: item for item in result["pool_items"]}
        self.assertEqual(items["solo"]["rarity_key"], "SSR")

    async def test_import_pack_rejects_missing_dir_and_bad_manifest(self):
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.import_pack("ghost")
        self.assertEqual(ctx.exception.status_code, 404)
        pack_dir = self._tmpdir / "packs" / "broken"
        pack_dir.mkdir(parents=True)
        (pack_dir / "pack.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.import_pack("broken")
        self.assertEqual(ctx.exception.status_code, 400)
        # 路径穿越被拒绝
        with self.assertRaises(GachaAdminError):
            await self.admin.import_pack("../escape")

    async def test_import_manifest_item_without_file_gets_no_image(self):
        self._make_pack(
            "mixed",
            {
                "items": [
                    {"file": "img00.png", "key": "withimg", "name": "有图"},
                    {"file": "missing.png", "key": "nolist", "name": "无文件"},
                ]
            },
            files=1,
        )
        result = await self.admin.import_pack("mixed")
        self.assertEqual(result["created"], 2)
        listed = {
            item["key"]: item
            for item in (await self.store.list_items(
                result["pool"]["id"], page_size=50
            ))["items"]
        }
        self.assertTrue(listed["withimg"]["image"])
        self.assertEqual(listed["nolist"]["image"], "")

    # ------------------------------------------------------------------
    # 按 QQ 管理
    # ------------------------------------------------------------------
    async def _seed_user(self, owner: str = "default:10001") -> None:
        await self.store.apply_draw(
            owner,
            self.pool["id"],
            [
                {
                    "id": self.item["id"],
                    "key": self.item["key"],
                    "name": self.item["name"],
                    "rarity_key": "普卡",
                    "rarity_name": "普卡",
                    "level": 1,
                }
            ],
            cost=10,
            request_id=f"draw-{owner}",
        )
        draw = await self.store.get_draw(f"draw-{owner}")
        await self.store.set_draw_payment(draw["id"], "settled")

    async def test_user_search_and_detail(self):
        await self._seed_user()
        users = await self.admin.search_users("10001")
        self.assertEqual(users[0]["owner_key"], "default:10001")
        detail = await self.admin.user_detail("default:10001")
        self.assertEqual(detail["cards"], 1)
        self.assertEqual(detail["inventory"]["total"], 1)
        self.assertEqual(len(detail["recent_draws"]), 1)
        self.assertEqual(detail["stats"]["spent"], 10)
        with self.assertRaises(GachaAdminError):
            await self.admin.user_detail("")

    async def test_grant_revoke_block_clear(self):
        granted = await self.admin.grant("default:10002", self.item["id"], 2)
        self.assertEqual(len(granted["instance_ids"]), 2)
        removed = await self.admin.revoke(granted["instance_ids"][0])
        self.assertEqual(removed["removed"]["owner_key"], "default:10002")
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.revoke(99999)
        self.assertEqual(ctx.exception.status_code, 404)
        blocked = await self.admin.set_block("default:10002", True, "作弊")
        self.assertTrue(blocked["blocked"])
        detail = await self.admin.user_detail("default:10002")
        self.assertIsNotNone(detail["block"])
        cleared = await self.admin.clear_user("default:10002")
        self.assertEqual(cleared["removed"], 1)
        await self.admin.set_block("default:10002", False)
        detail = await self.admin.user_detail("default:10002")
        self.assertIsNone(detail["block"])

    async def test_wrap_maps_status_code(self):
        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.create_pool({"key": "demo", "name": "重复"})
        self.assertEqual(ctx.exception.status_code, 400)


    # ------------------------------------------------------------------
    # zip 导入
    # ------------------------------------------------------------------
    @staticmethod
    def _build_zip(entries: dict[str, bytes]) -> bytes:
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        return buffer.getvalue()

    async def test_import_zip_one_pack_skips_videos(self):
        """整个 zip 是一个收藏集：子目录是藏品，视频等非图片被忽略。"""
        data = self._build_zip(
            {
                "今天穿什么/今天穿什么_image.png": b"png-1",
                "织梦/织梦_image.jpg": b"jpg-1",
                "织梦/织梦_video.mp4": b"video",
                "织梦/pack.json": '{"name": "织梦"}'.encode(),
                "说明.txt": b"readme",
            }
        )
        result = await self.admin.import_zip("闪耀.zip", data)
        self.assertEqual(
            result["added"], [{"name": "闪耀", "images": 2}]
        )
        self.assertIn("织梦/织梦_video.mp4", result["skipped"])
        self.assertIn("说明.txt", result["skipped"])
        pack_root = self._tmpdir / "packs" / "闪耀"
        self.assertTrue((pack_root / "今天穿什么" / "今天穿什么_image.png").is_file())
        self.assertTrue((pack_root / "织梦" / "pack.json").is_file())
        self.assertFalse((pack_root / "织梦" / "织梦_video.mp4").exists())
        self.assertFalse((self._tmpdir / "packs" / "说明.txt").exists())
        # 待导入列表递归统计图片数
        packs = await self.admin.list_packs()
        shine = next(pack for pack in packs if pack["name"] == "闪耀")
        self.assertEqual(shine["images"], 2)

    async def test_import_zip_wrapper_dirs_and_root_images(self):
        """多余的顶层包装目录被吸收；根部散图计入同一个包。"""
        data = self._build_zip(
            {
                "闪耀/闪耀/今天穿什么/今天穿什么_image.png": b"png-1",
                "solo.png": b"png-2",
            }
        )
        result = await self.admin.import_zip("stage.zip", data)
        self.assertEqual(result["added"], [{"name": "stage", "images": 2}])
        self.assertTrue(
            (
                self._tmpdir / "packs" / "stage" / "闪耀" / "闪耀"
                / "今天穿什么" / "今天穿什么_image.png"
            ).is_file()
        )
        self.assertTrue((self._tmpdir / "packs" / "stage" / "solo.png").is_file())

    async def test_import_shine_pack_aggregates_subdirectories(self):
        """用户场景端到端：闪耀.zip → 一个卡池，每个套装子目录一个藏品。"""
        entries: dict[str, bytes] = {}
        for name in ("今天穿什么", "织梦", "幽蓝"):
            entries[f"闪耀/{name}/{name}_image.png"] = f"png-{name}".encode()
        entries["闪耀/织梦/织梦_video.mp4"] = b"video"
        result = await self.admin.import_zip("闪耀.zip", self._build_zip(entries))
        self.assertEqual(result["added"], [{"name": "闪耀", "images": 3}])

        imported = await self.admin.import_pack("闪耀")
        pool = imported["pool"]
        self.assertEqual(pool["key"], "闪耀")
        self.assertEqual(pool["name"], "闪耀")
        self.assertEqual(imported["created"], 3)
        keys = {item["key"]: item for item in imported["pool_items"]}
        self.assertEqual(
            sorted(keys), ["今天穿什么", "幽蓝", "织梦"]
        )
        self.assertEqual(keys["织梦"]["image"], "images/闪耀/织梦.png")
        image_file = self._tmpdir / "images" / "闪耀" / "织梦.png"
        self.assertTrue(image_file.is_file())
        # 导入完成即清理包目录：图片已在 images/ 里，源文件不再占空间
        self.assertFalse((self._tmpdir / "packs" / "闪耀").exists())
        cleaned = imported["cleaned"]
        self.assertEqual(cleaned["removed_files"], 3)
        self.assertGreater(cleaned["bytes"], 0)
        self.assertEqual(await self.admin.list_packs(), [])

    async def test_import_failure_keeps_pack_dir(self):
        """导入中途失败时保留包目录，便于修复后重试。"""
        self._make_pack("keep", None, files=2)
        original = self.store.create_item

        async def failing_create_item(*args, **kwargs):
            raise RuntimeError("disk broken")

        self.store.create_item = failing_create_item  # type: ignore[method-assign]
        try:
            with self.assertRaises(RuntimeError):
                await self.admin.import_pack("keep")
        finally:
            self.store.create_item = original  # type: ignore[method-assign]
        self.assertTrue((self._tmpdir / "packs" / "keep").is_dir())
        self.assertEqual(
            len(list((self._tmpdir / "packs" / "keep").glob("*.png"))), 2
        )

    # ------------------------------------------------------------------
    # 图片压缩
    # ------------------------------------------------------------------
    @staticmethod
    def _big_noise_png() -> bytes:
        import os

        from PIL import Image

        img = Image.frombytes("RGB", (1600, 2000), os.urandom(1600 * 2000 * 3))
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        return buffer.getvalue()

    async def test_import_compresses_large_images(self):
        self._make_pack("big", None, files=0)
        pack_dir = self._tmpdir / "packs" / "big"
        data = self._big_noise_png()
        (pack_dir / "big_image.png").write_bytes(data)

        result = await self.admin.import_pack("big")
        item = result["pool_items"][0]
        self.assertEqual(item["key"], "big")
        self.assertTrue(item["image"].endswith(".jpg"), item["image"])
        stored = self._tmpdir / item["image"]
        self.assertTrue(stored.is_file())
        self.assertLess(stored.stat().st_size, len(data))

    async def test_save_item_image_compresses(self):
        data = self._big_noise_png()
        result = await self.admin.save_item_image(
            self.item["id"], "photo.PNG", data
        )
        self.assertTrue(result["image"].endswith(".jpg"), result["image"])
        stored = self._tmpdir / result["image"]
        self.assertTrue(stored.is_file())
        self.assertLess(stored.stat().st_size, len(data))

    async def test_compress_all_images_migrates_fields(self):
        target_dir = self._tmpdir / "images" / "demo"
        target_dir.mkdir(parents=True, exist_ok=True)
        data = self._big_noise_png()
        (target_dir / "card.png").write_bytes(data)
        await self.store.update_item(self.item["id"], image="images/demo/card.png")
        url_item = await self.store.create_item(
            self.pool["id"],
            "urlcard",
            "URL卡",
            self.rarity_ids["普卡"],
            image="https://example.com/a.png",
        )
        gone_item = await self.store.create_item(
            self.pool["id"],
            "gonecard",
            "失踪卡",
            self.rarity_ids["普卡"],
            image="images/demo/gone.png",
        )

        result = await self.admin.compress_all_images()
        self.assertEqual(result["compressed"], 1)
        self.assertEqual(result["missing"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertGreater(result["saved_bytes"], 0)

        updated = await self.store.get_item(self.item["id"])
        self.assertTrue(updated["image"].endswith(".jpg"), updated["image"])
        self.assertFalse((target_dir / "card.png").exists())
        self.assertTrue((self._tmpdir / updated["image"]).is_file())
        # URL 与缺失文件不受影响
        self.assertEqual(
            (await self.store.get_item(url_item["id"]))["image"],
            "https://example.com/a.png",
        )
        self.assertEqual(
            (await self.store.get_item(gone_item["id"]))["image"],
            "images/demo/gone.png",
        )
        # 再跑一遍：已是压缩图 → 跳过
        again = await self.admin.compress_all_images()
        self.assertEqual(again["compressed"], 0)
        self.assertGreaterEqual(again["skipped"], 1)

    async def test_import_zip_rejects_traversal_and_bad_archive(self):
        data = self._build_zip({"../evil.png": b"evil"})
        result = await self.admin.import_zip("bad.zip", data)
        self.assertEqual(result["added"], [])
        self.assertIn("../evil.png", result["skipped"])
        self.assertFalse((self._tmpdir / "evil.png").exists())
        self.assertFalse((self._tmpdir / "packs" / "evil.png").exists())

        with self.assertRaises(GachaAdminError) as ctx:
            await self.admin.import_zip("x.zip", b"not-a-zip")
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_import_zip_size_limits(self):
        import admin_api as admin_api_module

        original = admin_api_module.MAX_ZIP_BYTES
        admin_api_module.MAX_ZIP_BYTES = 10
        try:
            with self.assertRaises(GachaAdminError) as ctx:
                await self.admin.import_zip("big.zip", b"x" * 11)
            self.assertEqual(ctx.exception.status_code, 413)
        finally:
            admin_api_module.MAX_ZIP_BYTES = original

        original_uncompressed = admin_api_module.MAX_ZIP_UNCOMPRESSED_BYTES
        admin_api_module.MAX_ZIP_UNCOMPRESSED_BYTES = 4
        try:
            with self.assertRaises(GachaAdminError) as ctx:
                await self.admin.import_zip(
                    "bomb.zip", self._build_zip({"a.png": b"12345"})
                )
            self.assertEqual(ctx.exception.status_code, 413)
        finally:
            admin_api_module.MAX_ZIP_UNCOMPRESSED_BYTES = original_uncompressed

    async def test_import_pack_strips_image_suffix_in_names(self):
        self._make_pack("shine", None, files=0)
        pack_dir = self._tmpdir / "packs" / "shine"
        (pack_dir / "幽蓝_image.png").write_bytes(b"png")
        result = await self.admin.import_pack("shine")
        items = result["pool_items"]
        self.assertEqual(items[0]["key"], "幽蓝")
        self.assertEqual(items[0]["name"], "幽蓝")


if __name__ == "__main__":
    unittest.main(verbosity=2)
