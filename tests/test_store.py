"""GachaStore 数据层测试：建表、CRUD、唯一约束、抽卡写入与回收。

运行方式：

    python tests/test_store.py -v
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import stub_astrbot  # noqa: E402

stub_astrbot.install()

from store import (  # noqa: E402
    DEFAULT_RARITY_PRESETS,
    GachaStore,
    GachaStoreError,
)


class Clock:
    def __init__(self) -> None:
        self.moment = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: int) -> None:
        self.moment += timedelta(seconds=seconds)


class StoreTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = Path(tempfile.mkdtemp(prefix="gacha-test-"))
        self.clock = Clock()
        self.store = GachaStore(self._tmpdir / "collection.db", clock=self.clock)

    async def asyncTearDown(self) -> None:
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    async def make_pool(self, key: str = "demo", **kwargs) -> dict:
        return await self.store.create_pool(key, key.upper() + " 池", **kwargs)

    async def add_item(self, pool_id: int, rarity_key: str, key: str, **kwargs):
        rarities = {
            rarity["key"]: rarity["id"]
            for rarity in await self.store.list_rarities(pool_id)
        }
        return await self.store.create_item(
            pool_id, key, key.upper(), rarities[rarity_key], **kwargs
        )


class PoolCrudTests(StoreTestCase):
    async def test_create_pool_gets_default_rarities(self):
        pool = await self.make_pool()
        self.assertEqual(pool["status"], "closed")
        self.assertEqual(pool["single_cost"], 10)
        self.assertIsNone(pool["multi_cost"])
        self.assertEqual(pool["multi_size"], 10)
        rarities = await self.store.list_rarities(pool["id"])
        self.assertEqual(
            [rarity["key"] for rarity in rarities],
            [spec["key"] for spec in DEFAULT_RARITY_PRESETS],
        )
        self.assertEqual(rarities[0]["weight"], 60)

    async def test_duplicate_key_rejected(self):
        await self.make_pool("demo")
        with self.assertRaises(GachaStoreError) as ctx:
            await self.make_pool("demo")
        self.assertIn("已存在", str(ctx.exception))

    async def test_get_pool_by_id_and_key(self):
        pool = await self.make_pool("demo")
        by_id = await self.store.get_pool(pool["id"])
        by_key = await self.store.get_pool("demo")
        self.assertEqual(by_id["id"], by_key["id"])
        self.assertIsNone(await self.store.get_pool("missing"))

    async def test_update_pool_fields(self):
        pool = await self.make_pool("demo")
        updated = await self.store.update_pool(
            pool["id"],
            name="新名字",
            status="open",
            single_cost=20,
            multi_cost=180,
            multi_size=10,
            sort_order=5,
        )
        self.assertEqual(updated["name"], "新名字")
        self.assertEqual(updated["status"], "open")
        self.assertEqual(updated["single_cost"], 20)
        self.assertEqual(updated["multi_cost"], 180)
        self.assertEqual(updated["sort_order"], 5)
        listed = await self.store.list_pools(only_open=True)
        self.assertEqual([item["id"] for item in listed], [pool["id"]])

    async def test_delete_pool_blocked_after_issuance(self):
        pool = await self.make_pool("demo")
        item = await self.add_item(pool["id"], "R", "card1")
        # 未发出前可删
        self.assertTrue(await self.store.delete_item(item["id"]))
        self.assertTrue(await self.store.delete_pool(pool["id"]))
        # 发出过之后不可删
        pool = await self.make_pool("demo2")
        item = await self.add_item(pool["id"], "R", "card1")
        await self.store.apply_draw(
            "default:10001",
            pool["id"],
            [
                {
                    "id": item["id"],
                    "key": item["key"],
                    "name": item["name"],
                    "rarity_key": "R",
                    "rarity_name": "R",
                    "level": 1,
                }
            ],
            request_id=f"draw-{uuid.uuid4().hex[:8]}",
        )
        with self.assertRaises(GachaStoreError) as ctx:
            await self.store.delete_pool(pool["id"])
        self.assertEqual(ctx.exception.status_code, 409)


class RarityTests(StoreTestCase):
    async def test_replace_rarities_upsert_and_delete(self):
        pool = await self.make_pool("demo")
        # R 挂上藏品
        rarities = {
            r["key"]: r["id"] for r in await self.store.list_rarities(pool["id"])
        }
        await self.store.create_item(pool["id"], "c1", "C1", rarities["R"])
        # 整体替换：R 更新、SR 更新、SSR/UR 因无藏品被删、新增 SP
        result = await self.store.replace_rarities(
            pool["id"],
            [
                {"key": "R", "name": "普通", "level": 1, "weight": 70},
                {"key": "SR", "name": "稀有", "level": 2, "weight": 30},
                {"key": "SP", "name": "特别", "level": 5, "weight": 1},
            ],
        )
        self.assertEqual(
            [(r["key"], r["weight"]) for r in result],
            [("R", 70), ("SR", 30), ("SP", 1)],
        )

    async def test_replace_keeps_rarity_with_items(self):
        pool = await self.make_pool("demo")
        rarities = {
            r["key"]: r["id"] for r in await self.store.list_rarities(pool["id"])
        }
        await self.store.create_item(pool["id"], "c1", "C1", rarities["UR"])
        with self.assertRaises(GachaStoreError) as ctx:
            await self.store.replace_rarities(
                pool["id"],
                [{"key": "R", "name": "R", "level": 1, "weight": 100}],
            )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_replace_validation_errors(self):
        pool = await self.make_pool("demo")
        with self.assertRaises(GachaStoreError):
            await self.store.replace_rarities(pool["id"], [])
        with self.assertRaises(GachaStoreError):
            await self.store.replace_rarities(
                pool["id"],
                [
                    {"key": "A", "level": 1, "weight": 0},
                    {"key": "B", "level": 2, "weight": 0},
                ],
            )


class ItemCrudTests(StoreTestCase):
    async def test_create_and_list_items(self):
        pool = await self.make_pool("demo")
        await self.add_item(pool["id"], "R", "card1")
        await self.add_item(pool["id"], "R", "card2", weight=5, enabled=False)
        listed = await self.store.list_items(pool["id"])
        self.assertEqual(listed["total"], 2)
        enabled = await self.store.list_items(pool["id"], enabled_only=True)
        self.assertEqual(enabled["total"], 1)
        first = enabled["items"][0]
        self.assertEqual(first["rarity_key"], "R")
        self.assertEqual(first["issued"], 0)

    async def test_duplicate_item_key_in_pool_rejected(self):
        pool = await self.make_pool("demo")
        await self.add_item(pool["id"], "R", "card1")
        with self.assertRaises(GachaStoreError) as ctx:
            await self.add_item(pool["id"], "R", "card1")
        self.assertIn("已存在", str(ctx.exception))

    async def test_same_key_allowed_in_other_pool(self):
        pool_a = await self.make_pool("a")
        pool_b = await self.make_pool("b")
        await self.add_item(pool_a["id"], "R", "card1")
        item = await self.add_item(pool_b["id"], "R", "card1")
        self.assertIsNotNone(item)

    async def test_rarity_must_belong_to_pool(self):
        pool_a = await self.make_pool("a")
        pool_b = await self.make_pool("b")
        rarities_b = {
            r["key"]: r["id"] for r in await self.store.list_rarities(pool_b["id"])
        }
        with self.assertRaises(GachaStoreError):
            await self.store.create_item(
                pool_a["id"], "card1", "C1", rarities_b["R"]
            )

    async def test_update_and_delete_item(self):
        pool = await self.make_pool("demo")
        item = await self.add_item(pool["id"], "R", "card1")
        updated = await self.store.update_item(
            item["id"], name="改名", weight=7, enabled=False
        )
        self.assertEqual(updated["name"], "改名")
        self.assertEqual(updated["weight"], 7)
        self.assertFalse(updated["enabled"])
        self.assertTrue(await self.store.delete_item(item["id"]))
        self.assertIsNone(await self.store.get_item(item["id"]))

    async def test_delete_issued_item_blocked(self):
        pool = await self.make_pool("demo")
        item = await self.add_item(pool["id"], "R", "card1")
        await self.store.apply_draw(
            "default:10001",
            pool["id"],
            [
                {
                    "id": item["id"],
                    "key": item["key"],
                    "name": item["name"],
                    "rarity_key": "R",
                    "rarity_name": "R",
                    "level": 1,
                }
            ],
            request_id="draw-1",
        )
        with self.assertRaises(GachaStoreError) as ctx:
            await self.store.delete_item(item["id"])
        self.assertEqual(ctx.exception.status_code, 409)
        # 但可以下架
        updated = await self.store.update_item(item["id"], enabled=False)
        self.assertFalse(updated["enabled"])


class DrawTests(StoreTestCase):
    async def make_pick(self, pool_id: int, key: str = "card1"):
        item = await self.add_item(pool_id, "R", key)
        return {
            "id": item["id"],
            "key": item["key"],
            "name": item["name"],
            "image": item["image"],
            "rarity_key": "R",
            "rarity_name": "R",
            "level": 1,
        }

    async def test_apply_draw_marks_new_and_duplicates(self):
        pool = await self.make_pool("demo")
        pick = await self.make_pick(pool["id"])
        first = await self.store.apply_draw(
            "default:10001", pool["id"], [pick], cost=10, request_id="draw-1"
        )
        self.assertTrue(first["results"][0]["new"])
        self.assertEqual(first["results"][0]["copy_index"], 1)
        self.assertEqual(first["payment_status"], "held")
        second = await self.store.apply_draw(
            "default:10001", pool["id"], [pick], cost=10, request_id="draw-2"
        )
        self.assertFalse(second["results"][0]["new"])
        self.assertEqual(second["results"][0]["copy_index"], 2)
        # 其他用户抽同一张仍是 NEW
        third = await self.store.apply_draw(
            "default:10002", pool["id"], [pick], cost=10, request_id="draw-3"
        )
        self.assertTrue(third["results"][0]["new"])

    async def test_draw_roundtrip_and_payment(self):
        pool = await self.make_pool("demo")
        pick = await self.make_pick(pool["id"])
        await self.store.apply_draw(
            "default:10001", pool["id"], [pick], cost=90, request_id="req-1"
        )
        draw = await self.store.get_draw("req-1")
        self.assertEqual(draw["cost"], 90)
        self.assertEqual(len(draw["results"]), 1)
        await self.store.set_draw_payment(draw["id"], "settled")
        after = await self.store.get_draw(draw["id"])
        self.assertEqual(after["payment_status"], "settled")
        self.assertEqual(await self.store.unresolved_draws(), [])

    async def test_unresolved_draws_lists_held_and_failed(self):
        pool = await self.make_pool("demo")
        pick = await self.make_pick(pool["id"])
        await self.store.apply_draw(
            "default:10001", pool["id"], [pick], cost=10, request_id="a"
        )
        draw_b = await self.store.apply_draw(
            "default:10001", pool["id"], [pick], cost=10, request_id="b"
        )
        await self.store.set_draw_payment(draw_b["id"], "commit_failed")
        await self.store.apply_draw(
            "default:10001", pool["id"], [pick], cost=10, request_id="c"
        )
        draw_c = await self.store.get_draw("c")
        await self.store.set_draw_payment(draw_c["id"], "settled")
        unresolved = await self.store.unresolved_draws()
        self.assertEqual(
            sorted(draw["request_id"] for draw in unresolved), ["a", "b"]
        )

    async def test_apply_draw_rejects_empty_picks(self):
        pool = await self.make_pool("demo")
        with self.assertRaises(GachaStoreError):
            await self.store.apply_draw("default:10001", pool["id"], [])


class InventoryTests(StoreTestCase):
    async def seed(self, owner: str = "default:10001", n: int = 3):
        pool = await self.make_pool("demo")
        picks = []
        for index in range(n):
            item = await self.add_item(pool["id"], "R", f"card{index}")
            picks.append(
                {
                    "id": item["id"],
                    "key": item["key"],
                    "name": item["name"],
                    "image": "",
                    "rarity_key": "R",
                    "rarity_name": "R",
                    "level": 1,
                }
            )
        await self.store.apply_draw(
            owner, pool["id"], picks, cost=30, request_id="req-seed"
        )
        return pool

    async def test_inventory_paging(self):
        await self.seed(n=5)
        page1 = await self.store.inventory("default:10001", page_size=2)
        self.assertEqual(page1["total"], 5)
        self.assertEqual(page1["total_pages"], 3)
        self.assertEqual(len(page1["items"]), 2)
        page3 = await self.store.inventory("default:10001", page=3, page_size=2)
        self.assertEqual(len(page3["items"]), 1)

    async def test_owned_counts_and_collection(self):
        pool = await self.seed(n=2)
        counts = await self.store.owned_counts("default:10001")
        self.assertEqual(sum(counts.values()), 2)
        detail = await self.store.collection(pool["id"], "default:10001")
        owned_items = [item for item in detail["items"] if item["owned"]]
        self.assertEqual(len(owned_items), 2)
        other = await self.store.collection(pool["id"], "default:10002")
        self.assertTrue(all(item["owned"] == 0 for item in other["items"]))

    async def test_transfer_and_gift_history(self):
        await self.seed()
        bag = await self.store.inventory("default:10001")
        instance_id = bag["items"][0]["id"]
        moved = await self.store.transfer_instance(
            instance_id, "default:10001", "default:10002"
        )
        self.assertEqual(moved["owner_key"], "default:10002")
        self.assertIn("转赠自", moved["note"])
        gifts = await self.store.list_gifts("default:10001")
        self.assertEqual(gifts[0]["to_key"], "default:10002")
        # 原主人不能再转同一份
        with self.assertRaises(GachaStoreError) as ctx:
            await self.store.transfer_instance(
                instance_id, "default:10001", "default:10003"
            )
        self.assertEqual(ctx.exception.status_code, 403)
        with self.assertRaises(GachaStoreError):
            await self.store.transfer_instance(
                instance_id, "default:10002", "default:10002"
            )
        with self.assertRaises(GachaStoreError) as ctx:
            await self.store.transfer_instance(99999, "default:10001", "default:10002")
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_revoke_owned_only_takes_own_held(self):
        await self.seed()
        draw = await self.store.get_draw("req-seed")
        instance_ids = [r["instance_id"] for r in draw["results"]]
        # 把其中一份提前转给别人：对账时不应收回
        await self.store.transfer_instance(
            instance_ids[0], "default:10001", "default:10002"
        )
        revoked = await self.store.revoke_owned(draw["id"])
        self.assertEqual(len(revoked), 2)
        owners = await self.store.owned_counts("default:10001")
        self.assertEqual(sum(owners.values()), 0)
        kept = await self.store.get_instance(instance_ids[0])
        self.assertEqual(kept["owner_key"], "default:10002")
        after = await self.store.get_draw("req-seed")
        self.assertEqual(after["payment_status"], "revoked")

    async def test_revoke_instance_and_clear_user(self):
        await self.seed()
        bag = await self.store.inventory("default:10001")
        first = bag["items"][0]["id"]
        removed = await self.store.revoke_instance(first)
        self.assertEqual(removed["id"], first)
        self.assertIsNone(await self.store.get_instance(first))
        removed_rest = await self.store.clear_user("default:10001")
        self.assertEqual(removed_rest, 2)
        self.assertEqual((await self.store.inventory("default:10001"))["total"], 0)


class StatsAndBlocksTests(StoreTestCase):
    async def test_draw_stats_and_recent(self):
        pool = await self.make_pool("demo")
        item = await self.add_item(pool["id"], "R", "card1")
        pick = {
            "id": item["id"],
            "key": item["key"],
            "name": item["name"],
            "image": "",
            "rarity_key": "R",
            "rarity_name": "R",
            "level": 1,
        }
        await self.store.apply_draw(
            "default:10001", pool["id"], [pick] * 10, cost=90, request_id="s1"
        )
        draw = await self.store.get_draw("s1")
        await self.store.set_draw_payment(draw["id"], "settled")
        stats = await self.store.draw_stats("default:10001")
        self.assertEqual(stats["draws"], 1)
        self.assertEqual(stats["cards"], 10)
        self.assertEqual(stats["spent"], 90)
        recent = await self.store.recent_draws("default:10001")
        self.assertEqual(recent[0]["request_id"], "s1")
        all_recent = await self.store.recent_draws(None)
        self.assertEqual(len(all_recent), 1)

    async def test_blocks(self):
        await self.store.set_block("default:10001", True, reason="作弊")
        block = await self.store.is_blocked("default:10001")
        self.assertIsNotNone(block)
        self.assertEqual(block["reason"], "作弊")
        self.assertIsNone(await self.store.is_blocked("default:10002"))
        await self.store.set_block("default:10001", False)
        self.assertIsNone(await self.store.is_blocked("default:10001"))
        listed = await self.store.blocks()
        self.assertEqual(listed, [])

    async def test_search_users_and_detail(self):
        await self.test_draw_stats_and_recent()
        users = await self.store.search_users("10001")
        self.assertEqual(users[0]["owner_key"], "default:10001")
        # 只有禁抽记录（无持有）也会出现在列表里
        await self.store.set_block("default:10009", True, reason="")
        users = await self.store.search_users("")
        keys = {user["owner_key"] for user in users}
        self.assertIn("default:10009", keys)
        detail = await self.store.user_detail("default:10001")
        self.assertEqual(detail["cards"], 10)
        self.assertEqual(detail["stats"]["spent"], 90)
        self.assertIsNone(detail["block"])


class MiscTests(StoreTestCase):
    async def test_counts_and_healthcheck(self):
        pool = await self.make_pool("demo")
        await self.add_item(pool["id"], "R", "card1")
        counts = await self.store.counts()
        self.assertEqual(counts["pools"], 1)
        self.assertEqual(counts["items"], 1)
        self.assertTrue(await self.store.healthcheck())

    async def test_bad_clock_falls_back_to_now(self):
        store = GachaStore(self._tmpdir / "other.db", clock=lambda: "not-a-datetime")
        pool = await store.create_pool("x", "X")
        self.assertIn("created_at", pool)


if __name__ == "__main__":
    unittest.main(verbosity=2)
