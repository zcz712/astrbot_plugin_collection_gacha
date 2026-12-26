"""抽卡与真实积分插件的集成测试（需要同级的 astrbot_plugin_points 目录）。

覆盖：抽卡扣分并写入 ``gacha_draw`` 流水、积分不足、未链接不可用、
写盘失败释放预留（有 release 流水、无结算流水）。

运行方式：

    python tests/test_integration.py -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import shutil
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))
POINTS_DIR = PLUGIN_DIR.parent / "astrbot_plugin_points"
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"
USER_UMO = "aiocqhttp:FriendMessage:10001"

import stub_astrbot  # noqa: E402

stub_astrbot.install()
logging.getLogger("astrbot-test").setLevel(logging.CRITICAL)


class FakeResult:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeEvent:
    def __init__(self, message_str, sender_id="10001", umo=USER_UMO):
        self.message_str = message_str
        self._sender_id = sender_id
        self._umo = umo
        self.sent_chains = []

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return "小明"

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "aiocqhttp"

    @property
    def unified_msg_origin(self):
        return self._umo

    def is_admin(self):
        return False

    def get_self_id(self):
        return "88888"

    def plain_result(self, text):
        return FakeResult(text)

    def image_result(self, image):
        return FakeResult(f"[图片:{image}]")

    async def send(self, message_chain):
        """聊天记录直发入口（记录下来供断言）。"""
        self.sent_chains.append(message_chain)


class FakePlatformMeta:
    id = "aiocqhttp"
    name = "aiocqhttp"


class FakePlatform:
    def meta(self):
        return FakePlatformMeta()


class FakeContext:
    def __init__(self):
        self.config = {"wake_prefix": ["/"]}
        self.platform_manager = SimpleNamespace(get_insts=lambda: [FakePlatform()])
        self.registered = {}
        self.sent = []
        self.stars = []
        self.web_routes = []

    def get_config(self):
        return self.config

    def get_registered_star(self, name):
        return self.registered.get(name)

    def get_all_stars(self):
        return list(self.stars)

    def register_web_api(self, route, handler, methods, desc):
        self.web_routes.append((route, handler, methods, desc))

    async def send_message(self, umo, message_chain):
        text = "".join(part.get("text", "") for part in message_chain.chain)
        self.sent.append((umo, text))
        return True


async def collect(handler, event):
    return [item.text async for item in handler(event)]


def load_points_module():
    spec = importlib.util.spec_from_file_location(
        "points_main_gacha_integration", POINTS_DIR / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["points_main_gacha_integration"] = module
    spec.loader.exec_module(module)
    return module


def load_gacha_module():
    spec = importlib.util.spec_from_file_location(
        "collection_gacha_main_integration", PLUGIN_DIR / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["collection_gacha_main_integration"] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(
    (POINTS_DIR / "main.py").exists(), "需要同级的 astrbot_plugin_points 目录"
)
class GachaPointsIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmpdir = TMP_ROOT / f"integration-{id(self)}"
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        self._tmpdir.mkdir(parents=True)
        self.data_root = self._tmpdir / "data" / "plugin_data"
        self.points_dir = self.data_root / "astrbot_plugin_points"
        self.gacha_dir = self.data_root / "astrbot_plugin_collection_gacha"
        self.gacha_dir.mkdir(parents=True)
        self.context = FakeContext()
        self.points_main = load_points_module()
        self.gacha_main = load_gacha_module()
        self._old_points_resolver = self.points_main._resolve_data_dir
        self._old_store_resolver = self.gacha_main.resolve_data_dir
        self.points_main._resolve_data_dir = lambda: self.points_dir
        self.gacha_main.resolve_data_dir = lambda: self.gacha_dir

    async def asyncTearDown(self):
        self.points_main._resolve_data_dir = self._old_points_resolver
        self.gacha_main.resolve_data_dir = self._old_store_resolver
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        with contextlib.suppress(OSError):
            TMP_ROOT.rmdir()

    async def build_plugins(self, *, points: int = 100, linked: bool = True):
        points_config = stub_astrbot.AstrBotConfig(
            {
                "checkin_points": 100,
                "timezone": "",
                "max_points": 1_000_000,
                "reservation_ttl_seconds": 600,
                "managed_authors": ["zcz712"],
            }
        )
        points_plugin = self.points_main.PointsPlugin(self.context, points_config)
        await points_plugin.initialize()
        async with points_plugin.store.links_transaction() as data:
            data.setdefault("links", {})[self.gacha_main.PLUGIN_NAME] = linked
        self.context.registered["astrbot_plugin_points"] = SimpleNamespace(
            activated=True, star_cls=points_plugin
        )

        gacha_config = stub_astrbot.AstrBotConfig(
            {
                "image_send_mode": "none",
                "draw_cooldown_seconds": 0,
                "gift_code_ttl_seconds": 120,
            }
        )
        gacha = self.gacha_main.CollectionGachaPlugin(self.context, gacha_config)
        await gacha.initialize()

        if points:
            await points_plugin.points_api.add_points(
                "aiocqhttp:10001", points, reason="admin_command"
            )
        store = gacha.store
        pool = await store.create_pool(
            "demo",
            "测试池",
            single_cost=10,
            status="open",
        )
        rarities = {
            rarity["key"]: rarity["id"]
            for rarity in await store.list_rarities(pool["id"])
        }
        await store.create_item(
            pool["id"], "card", "测试卡", rarities["普卡"], image="images/demo/card.png"
        )
        return points_plugin, gacha

    # ------------------------------------------------------------------
    async def test_draw_deducts_points_and_writes_ledger(self):
        points, gacha = await self.build_plugins(points=100)
        texts = await collect(gacha.cmd_draw, FakeEvent("抽卡"))
        self.assertTrue(any("NEW" in text for text in texts), texts)
        # 扣分：100 - 10
        self.assertEqual(
            await points.points_api.get_points("aiocqhttp:10001"), 90
        )
        # 流水：reserve + commit，reason 都是 gacha_draw
        ledger = points.ledger
        data = await ledger.list(key="aiocqhttp:10001", page_size=50)
        gacha_entries = [
            entry for entry in data["items"] if entry["reason"] == "gacha_draw"
        ]
        kinds = sorted(entry["kind"] for entry in gacha_entries)
        self.assertEqual(kinds, ["commit", "reserve"])
        reserve = next(
            entry for entry in gacha_entries if entry["kind"] == "reserve"
        )
        self.assertEqual(reserve["reserved_delta"], 10)
        commit = next(
            entry for entry in gacha_entries if entry["kind"] == "commit"
        )
        self.assertEqual(commit["delta"], -10)
        # 持有与支付状态
        bag = await gacha.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 1)
        draw = await gacha.store.get_draw(bag["items"][0]["draw_id"])
        self.assertEqual(draw["payment_status"], "settled")

    async def test_count_draw_deducts_points_times_count(self):
        points, gacha = await self.build_plugins(points=100)
        event = FakeEvent("抽卡 1 3")
        texts = await collect(gacha.cmd_draw, event)
        # 多抽通过聊天记录发送，不走普通文本
        self.assertEqual(texts, [])
        self.assertTrue(event.sent_chains)
        # 扣分：100 - 30（单抽价 × 次数）
        self.assertEqual(
            await points.points_api.get_points("aiocqhttp:10001"), 70
        )
        ledger = points.ledger
        data = await ledger.list(key="aiocqhttp:10001", page_size=50)
        gacha_entries = [
            entry for entry in data["items"] if entry["reason"] == "gacha_draw"
        ]
        reserve = next(
            entry for entry in gacha_entries if entry["kind"] == "reserve"
        )
        self.assertEqual(reserve["reserved_delta"], 30)
        commit = next(
            entry for entry in gacha_entries if entry["kind"] == "commit"
        )
        self.assertEqual(commit["delta"], -30)
        bag = await gacha.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 3)

    async def test_draw_insufficient_points(self):
        points, gacha = await self.build_plugins(points=5)
        texts = await collect(gacha.cmd_draw, FakeEvent("抽卡"))
        self.assertTrue(any("积分不足" in text for text in texts), texts)
        bag = await gacha.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 0)
        data = await points.ledger.list(key="aiocqhttp:10001")
        self.assertFalse(
            [entry for entry in data["items"] if entry["reason"] == "gacha_draw"]
        )

    async def test_draw_unlinked_is_unavailable(self):
        points, gacha = await self.build_plugins(points=100, linked=False)
        texts = await collect(gacha.cmd_draw, FakeEvent("抽卡"))
        self.assertTrue(any("尚未链接" in text for text in texts), texts)
        self.assertEqual(
            await points.points_api.get_points("aiocqhttp:10001"), 100
        )

    async def test_write_failure_releases_with_ledger(self):
        points, gacha = await self.build_plugins(points=100)
        original = gacha.store.apply_draw

        async def failing_apply_draw(*args, **kwargs):
            raise RuntimeError("disk broken")

        gacha.store.apply_draw = failing_apply_draw  # type: ignore[method-assign]
        try:
            texts = await collect(gacha.cmd_draw, FakeEvent("抽卡"))
        finally:
            gacha.store.apply_draw = original  # type: ignore[method-assign]
        self.assertTrue(any("积分已退回" in text for text in texts), texts)
        self.assertEqual(
            await points.points_api.get_points("aiocqhttp:10001"), 100
        )
        data = await points.ledger.list(key="aiocqhttp:10001", page_size=50)
        gacha_entries = [
            entry
            for entry in data["items"]
            if entry["reason"] in ("gacha_draw", "gacha_write_failed")
        ]
        kinds = sorted(entry["kind"] for entry in gacha_entries)
        self.assertEqual(kinds, ["release", "reserve"])
        release = next(
            entry for entry in gacha_entries if entry["kind"] == "release"
        )
        self.assertEqual(release["reason"], "gacha_write_failed")
        self.assertEqual(release["reserved_delta"], -10)

    async def test_grant_and_revoke_do_not_touch_points(self):
        points, gacha = await self.build_plugins(points=100)
        store = gacha.store
        items = (await store.list_items(1))["items"]
        await store.grant("aiocqhttp:10002", items[0]["id"], 2, note="面板发放")
        bag = await store.inventory("aiocqhttp:10002")
        self.assertEqual(bag["total"], 2)
        # 积分流水里没有 10002 的任何记录
        data = await points.ledger.list(key="aiocqhttp:10002")
        self.assertEqual(data["items"], [])
        self.assertEqual(
            await points.points_api.get_points("aiocqhttp:10002"), 0
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
