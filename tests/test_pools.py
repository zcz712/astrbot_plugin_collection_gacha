"""pools.py 纯逻辑测试：校验、概率表、权重抽取与价格。

运行方式：

    python tests/test_pools.py -v
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import stub_astrbot  # noqa: E402

stub_astrbot.install()

from pools import (  # noqa: E402
    MAX_DRAW_TIMES,
    GachaValidationError,
    draw_cost,
    parse_draw_args,
    probability_table,
    roll,
    validate_item_payload,
    validate_key,
    validate_pool_payload,
    validate_rarity_payloads,
)


def grouped_pool() -> dict[int, dict]:
    """R/SR/SSR/UR 四档，SSR 内单卡有权重覆盖的样例卡池。"""
    return {
        1: {
            "id": 1,
            "key": "R",
            "name": "R",
            "level": 1,
            "weight": 60,
            "items": [
                {"id": 11, "key": "r1", "name": "普通一", "image": "", "weight": None},
                {"id": 12, "key": "r2", "name": "普通二", "image": "", "weight": None},
            ],
        },
        2: {
            "id": 2,
            "key": "SR",
            "name": "SR",
            "level": 2,
            "weight": 30,
            "items": [
                {"id": 21, "key": "sr1", "name": "稀有", "image": "", "weight": None}
            ],
        },
        3: {
            "id": 3,
            "key": "SSR",
            "name": "SSR",
            "level": 3,
            "weight": 9,
            "items": [
                {"id": 31, "key": "ssr1", "name": "特等", "image": "", "weight": 3},
                {"id": 32, "key": "ssr2", "name": "次特等", "image": "", "weight": None},  # noqa: E501
            ],
        },
        4: {
            "id": 4,
            "key": "UR",
            "name": "UR",
            "level": 4,
            "weight": 0,  # 没有藏品的 UR 不参与抽取
            "items": [],
        },
    }


class ValidatePoolTests(unittest.TestCase):
    def test_create_payload_requires_key_name(self):
        fields = validate_pool_payload(
            {"key": "luotianyi", "name": "洛天依收藏集", "single_cost": 15}
        )
        self.assertEqual(fields["key"], "luotianyi")
        self.assertEqual(fields["name"], "洛天依收藏集")
        self.assertEqual(fields["single_cost"], 15)
        # 未提供的字段不出现在结果里
        self.assertNotIn("status", fields)

    def test_invalid_fields_are_rejected(self):
        with self.assertRaises(GachaValidationError):
            validate_pool_payload({"key": "a b", "name": "x"})
        with self.assertRaises(GachaValidationError):
            validate_pool_payload({"key": "ok", "name": ""})
        with self.assertRaises(GachaValidationError):
            validate_pool_payload({"key": "ok", "name": "x", "status": "hidden"})
        with self.assertRaises(GachaValidationError):
            validate_pool_payload({"key": "ok", "name": "x", "single_cost": -1})
        # 套餐价 / 套餐抽数已删除：字段被忽略而不是报错
        fields = validate_pool_payload(
            {"key": "ok", "name": "x", "multi_cost": 90, "multi_size": 10}
        )
        self.assertNotIn("multi_cost", fields)
        self.assertNotIn("multi_size", fields)


class ValidateRarityTests(unittest.TestCase):
    def test_normalizes_and_orders(self):
        specs = validate_rarity_payloads(
            [
                {"key": "UR", "weight": 1},
                {"key": "R", "name": "普通", "level": 1, "weight": 60},
            ]
        )
        self.assertEqual(specs[0]["key"], "UR")
        self.assertEqual(specs[0]["name"], "UR")
        self.assertEqual(specs[1]["name"], "普通")
        self.assertEqual(specs[0]["level"], 1)

    def test_rejects_duplicates_and_zero_total(self):
        with self.assertRaises(GachaValidationError):
            validate_rarity_payloads(
                [{"key": "R", "weight": 5}, {"key": "R", "weight": 6}]
            )
        with self.assertRaises(GachaValidationError):
            validate_rarity_payloads([{"key": "R", "weight": 0}])
        with self.assertRaises(GachaValidationError):
            validate_rarity_payloads([])
        with self.assertRaises(GachaValidationError):
            validate_rarity_payloads("R")

    def test_negative_weight_rejected(self):
        with self.assertRaises(GachaValidationError):
            validate_rarity_payloads([{"key": "R", "weight": -1}])


class ValidateItemTests(unittest.TestCase):
    def test_full_payload(self):
        fields = validate_item_payload(
            {
                "key": "tianyi",
                "name": "天依",
                "rarity_id": 3,
                "weight": "",
                "image": "images/pool/tianyi.png",
            }
        )
        self.assertEqual(fields["key"], "tianyi")
        self.assertEqual(fields["rarity_id"], 3)
        # 空字符串权重 = 同稀有度均分
        self.assertIsNone(fields["weight"])

    def test_partial_payload_keeps_only_given(self):
        fields = validate_item_payload({"enabled": False}, partial=True)
        self.assertEqual(fields, {"enabled": False})

    def test_rejects_bad_values(self):
        with self.assertRaises(GachaValidationError):
            validate_item_payload({"key": "x", "name": "", "rarity_id": 1})
        with self.assertRaises(GachaValidationError):
            validate_item_payload(
                {"key": "x", "name": "n", "rarity_id": 1, "weight": -3}
            )


class PriceTests(unittest.TestCase):
    def test_draw_cost_is_single_times_count(self):
        pool = {"single_cost": 10}
        self.assertEqual(draw_cost(pool, 1), 10)
        self.assertEqual(draw_cost(pool, 5), 50)
        self.assertEqual(draw_cost(pool, 10), 100)
        # 0 等价于 1 次
        self.assertEqual(draw_cost(pool, 0), 10)


class ParseDrawArgsTests(unittest.TestCase):
    POOL_COUNT = 3

    def test_no_words_means_unspecified(self):
        self.assertEqual(parse_draw_args([], self.POOL_COUNT), (0, 0, ""))

    def test_single_number_is_pool_index(self):
        self.assertEqual(parse_draw_args(["1"], self.POOL_COUNT), (1, 0, ""))
        self.assertEqual(parse_draw_args(["3"], self.POOL_COUNT), (3, 0, ""))

    def test_pair_is_index_and_times(self):
        self.assertEqual(parse_draw_args(["1", "5"], self.POOL_COUNT), (1, 5, ""))
        self.assertEqual(
            parse_draw_args(["3", "10"], self.POOL_COUNT), (3, 10, "")
        )

    def test_index_out_of_range(self):
        index, times, error = parse_draw_args(["5"], self.POOL_COUNT)
        self.assertEqual((index, times), (5, 0))
        self.assertIn("卡池序号需为 1-3", error)
        self.assertIn("多次抽卡格式", error)
        _, _, error = parse_draw_args(["0"], self.POOL_COUNT)
        self.assertIn("卡池序号需为 1-3", error)
        _, _, error = parse_draw_args(["9", "2"], self.POOL_COUNT)
        self.assertIn("卡池序号需为 1-3", error)

    def test_times_out_of_range(self):
        _, _, error = parse_draw_args(["1", "11"], self.POOL_COUNT)
        self.assertEqual(error, "抽卡次数需为 1-10 的整数。")
        _, _, error = parse_draw_args(["1", "0"], self.POOL_COUNT)
        self.assertEqual(error, "抽卡次数需为 1-10 的整数。")

    def test_non_digit_word_rejected(self):
        _, _, error = parse_draw_args(["洛天依"], self.POOL_COUNT)
        self.assertIn("请使用「卡池」查看卡池序号", error)
        _, _, error = parse_draw_args(["1", "十"], self.POOL_COUNT)
        self.assertIn("请使用「卡池」查看卡池序号", error)

    def test_too_many_words_rejected(self):
        _, _, error = parse_draw_args(["1", "2", "3"], self.POOL_COUNT)
        self.assertIn("参数过多", error)

    def test_single_pool_boundary(self):
        self.assertEqual(parse_draw_args(["1"], 1), (1, 0, ""))
        _, _, error = parse_draw_args(["2"], 1)
        self.assertIn("卡池序号需为 1-1", error)

    def test_max_draw_times_constant(self):
        self.assertEqual(MAX_DRAW_TIMES, 10)


class ProbabilityTests(unittest.TestCase):
    def test_probabilities_sum_to_one(self):
        table = probability_table(grouped_pool())
        total = sum(entry["chance"] for rarity in table for entry in rarity["items"])
        self.assertAlmostEqual(total, 1.0, places=9)

    def test_rarity_share_matches_weights(self):
        table = probability_table(grouped_pool())
        shares = {rarity["key"]: rarity["share"] for rarity in table}
        self.assertAlmostEqual(shares["R"], 60 / 99, places=9)
        self.assertAlmostEqual(shares["SR"], 30 / 99, places=9)
        self.assertAlmostEqual(shares["SSR"], 9 / 99, places=9)
        self.assertNotIn("UR", shares)  # 无藏品不参与

    def test_weighted_item_within_rarity(self):
        table = probability_table(grouped_pool())
        ssr = next(rarity for rarity in table if rarity["key"] == "SSR")
        by_key = {entry["key"]: entry["chance"] for entry in ssr["items"]}
        # 权重 3 : 1（均分）
        self.assertAlmostEqual(by_key["ssr1"], (9 / 99) * 0.75, places=9)
        self.assertAlmostEqual(by_key["ssr2"], (9 / 99) * 0.25, places=9)


class RollTests(unittest.TestCase):
    def test_roll_returns_requested_count_with_rarity_info(self):
        picks = roll(grouped_pool(), 10, rng=random.Random(7))
        self.assertEqual(len(picks), 10)
        for pick in picks:
            self.assertIn(pick["rarity_key"], {"R", "SR", "SSR"})
            self.assertIn("level", pick)
            self.assertIn("image", pick)

    def test_roll_never_picks_empty_or_disabled_rarities(self):
        rng = random.Random(1)
        for _ in range(50):
            picks = roll(grouped_pool(), 1, rng=rng)
            self.assertNotEqual(picks[0]["rarity_key"], "UR")

    def test_roll_rejects_pool_without_drawables(self):
        grouped = grouped_pool()
        for rarity in grouped.values():
            rarity["weight"] = 0
        with self.assertRaises(GachaValidationError) as ctx:
            roll(grouped, 1)
        self.assertEqual(ctx.exception.status_code, 409)

    def test_roll_distribution_is_roughly_weighted(self):
        rng = random.Random(42)
        rounds = 3000
        ur_like = 0
        for _ in range(rounds):
            pick = roll(grouped_pool(), 1, rng=rng)[0]
            if pick["rarity_key"] == "SSR" and pick["key"] == "ssr1":
                ur_like += 1
        # 期望 ≈ 3000 × 9/99 × 0.75 ≈ 204；宽松区间防抖动
        self.assertGreater(ur_like, 120)
        self.assertLess(ur_like, 300)


class KeyTests(unittest.TestCase):
    def test_key_charset(self):
        self.assertEqual(validate_key("洛天依-2026_1"), "洛天依-2026_1")
        with self.assertRaises(GachaValidationError):
            validate_key("")
        with self.assertRaises(GachaValidationError):
            validate_key("has space")
        with self.assertRaises(GachaValidationError):
            validate_key("x" * 65)


if __name__ == "__main__":
    unittest.main(verbosity=2)
