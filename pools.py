"""卡池的纯逻辑：校验、概率公示、权重抽取与价格计算。

概率模型：``P(单卡) = 稀有度权重占比 × 单卡在稀有度内的权重占比``。
单卡权重留空（``None``）时，同稀有度内均分。
"""

from __future__ import annotations

import random
import re
from typing import Any

KEY_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,64}$")

MAX_DRAW_TIMES = 10
"""「抽卡」指令单次最多可连抽的次数。"""


class GachaValidationError(ValueError):
    """管理输入校验失败；``status_code`` 供面板映射 HTTP 状态。"""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_key(value: Any, label: str = "标识") -> str:
    """标识只允许中英文、数字、下划线与中划线，便于目录名与图片文件名复用。"""
    text = str(value or "").strip()
    if not text:
        raise GachaValidationError(f"{label}不能为空")
    if not KEY_RE.match(text):
        raise GachaValidationError(
            f"{label}「{text}」不合法：只允许中英文、数字、下划线与中划线，长度 1-64"
        )
    return text


def validate_pool_payload(payload: dict[str, Any], *, partial: bool = False) -> dict:
    """校验卡池新建 / 编辑请求，返回可写卡池表的字段。"""
    fields: dict[str, Any] = {}
    if not partial or "key" in payload:
        fields["key"] = validate_key(payload.get("key"), "卡池标识")
    if not partial or "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise GachaValidationError("卡池名称不能为空")
        fields["name"] = name[:64]
    if "description" in payload:
        fields["description"] = str(payload.get("description") or "").strip()[:500]
    if "status" in payload:
        status = str(payload.get("status") or "").strip()
        if status not in ("open", "closed"):
            raise GachaValidationError("卡池状态只能是 open / closed")
        fields["status"] = status
    if "single_cost" in payload:
        fields["single_cost"] = _non_negative_int(
            payload.get("single_cost"), "单抽价格"
        )
    if "sort_order" in payload:
        try:
            fields["sort_order"] = int(payload.get("sort_order") or 0)
        except (TypeError, ValueError):
            raise GachaValidationError("排序值必须是整数") from None
    return fields


def validate_rarity_payloads(payload: Any) -> list[dict[str, Any]]:
    """校验稀有度整体替换请求：key 唯一、level/weight 非负、至少一个正权重。"""
    if not isinstance(payload, list) or not payload:
        raise GachaValidationError("稀有度列表不能为空")
    specs = []
    seen: set[str] = set()
    for index, raw in enumerate(payload, start=1):
        if not isinstance(raw, dict):
            raise GachaValidationError(f"第 {index} 个稀有度格式不正确")
        key = validate_key(raw.get("key"), f"第 {index} 个稀有度标识")
        if key in seen:
            raise GachaValidationError(f"稀有度标识「{key}」重复")
        seen.add(key)
        name = str(raw.get("name") or key).strip()[:32]
        level = _non_negative_int(raw.get("level", index), f"稀有度「{key}」等级")
        weight = _non_negative_int(raw.get("weight", 0), f"稀有度「{key}」权重")
        specs.append({"key": key, "name": name, "level": level, "weight": weight})
    if all(spec["weight"] == 0 for spec in specs):
        raise GachaValidationError("至少一个稀有度的权重必须大于 0")
    return specs


def validate_item_payload(payload: dict[str, Any], *, partial: bool = False) -> dict:
    """校验藏品新建 / 编辑请求，返回可写字段。"""
    fields: dict[str, Any] = {}
    if not partial or "key" in payload:
        fields["key"] = validate_key(payload.get("key"), "藏品标识")
    if not partial or "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise GachaValidationError("藏品名称不能为空")
        fields["name"] = name[:64]
    if not partial or "rarity_id" in payload:
        fields["rarity_id"] = _positive_int(payload.get("rarity_id"), "稀有度")
    if "image" in payload:
        fields["image"] = str(payload.get("image") or "").strip()[:500]
    if "description" in payload:
        fields["description"] = str(payload.get("description") or "").strip()[:500]
    if "enabled" in payload:
        fields["enabled"] = bool(payload.get("enabled"))
    if "weight" in payload:
        value = payload.get("weight")
        fields["weight"] = (
            None if value in (None, "") else _non_negative_int(value, "藏品权重")
        )
    return fields


def draw_cost(pool: dict[str, Any], times: int) -> int:
    """抽卡价格：单抽价 × 次数。"""
    return int(pool.get("single_cost") or 0) * max(1, int(times))


def parse_draw_args(
    words: list[str], pool_tokens: set[str] | None = None
) -> tuple[str, int, str]:
    """解析「抽卡 [卡池] [次数]」的参数词。

    1-10 的整数视为次数（只能出现一次）；其余纯数字词若不是已知卡池标识，
    视为非法次数；非数字词拼成卡池名（空格分隔，交由卡池解析器做前缀匹配）。

    返回 ``(卡池token, 次数, 错误信息)``；次数为 0 表示未指定（默认抽 1 次）。
    """
    tokens = {token for token in (pool_tokens or ()) if token}
    pool_words: list[str] = []
    times = 0
    for word in words:
        if word.isdigit():
            number = int(word)
            if 1 <= number <= MAX_DRAW_TIMES:
                if times:
                    return "", 0, f"抽卡次数只能指定一次（1-{MAX_DRAW_TIMES}）。"
                times = number
                continue
            if word in tokens:
                pool_words.append(word)
                continue
            return "", 0, f"抽卡次数需为 1-{MAX_DRAW_TIMES} 的整数。"
        pool_words.append(word)
    return " ".join(pool_words), times, ""


def probability_table(grouped: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """概率公示表：每个藏品的百分比与稀有度汇总，权重和为 0 的稀有度跳过。"""
    total_weight = sum(
        int(rarity["weight"]) for rarity in grouped.values() if rarity["items"]
    )
    rarities: list[dict[str, Any]] = []
    for rarity in sorted(
        grouped.values(), key=lambda item: item["level"], reverse=True
    ):
        if not rarity["items"] or int(rarity["weight"]) <= 0:
            continue
        rarity_share = int(rarity["weight"]) / total_weight
        item_total = sum(
            int(item["weight"]) if item["weight"] is not None else 1
            for item in rarity["items"]
        )
        entries = []
        for item in rarity["items"]:
            weight = int(item["weight"]) if item["weight"] is not None else 1
            entries.append(
                {
                    "id": item["id"],
                    "key": item["key"],
                    "name": item["name"],
                    "weight": weight,
                    "chance": rarity_share * (weight / item_total),
                }
            )
        entries.sort(key=lambda entry: (-entry["chance"], entry["id"]))
        rarities.append(
            {
                "key": rarity["key"],
                "name": rarity["name"],
                "level": rarity["level"],
                "weight": int(rarity["weight"]),
                "share": rarity_share,
                "items": entries,
            }
        )
    return rarities


def roll(
    grouped: dict[int, dict[str, Any]], times: int, rng: random.Random | None = None
) -> list[dict[str, Any]]:
    """按权重抽取 ``times`` 次，返回带稀有度信息的藏品列表（可重复）。"""
    rng = rng or random.Random()
    if not any(
        int(rarity["weight"]) > 0 and rarity["items"] for rarity in grouped.values()
    ):
        raise GachaValidationError("该卡池还没有可抽取的藏品", status_code=409)
    picks: list[dict[str, Any]] = []
    for _ in range(max(1, times)):
        rarity, item = _roll_once(grouped, rng)
        picks.append(
            {
                "id": item["id"],
                "key": item["key"],
                "name": item["name"],
                "image": item.get("image", ""),
                "weight": item.get("weight"),
                "rarity_id": rarity["id"],
                "rarity_key": rarity["key"],
                "rarity_name": rarity["name"],
                "level": rarity["level"],
            }
        )
    return picks


def _roll_once(
    grouped: dict[int, dict[str, Any]], rng: random.Random
) -> tuple[dict[str, Any], dict[str, Any]]:
    active = [
        rarity
        for rarity in grouped.values()
        if int(rarity["weight"]) > 0 and rarity["items"]
    ]
    total_weight = sum(int(rarity["weight"]) for rarity in active)
    threshold = rng.random() * total_weight
    accumulated = 0.0
    chosen = active[-1]
    for rarity in active:
        accumulated += int(rarity["weight"])
        if threshold < accumulated:
            chosen = rarity
            break
    items = chosen["items"]
    item_total = sum(
        int(item["weight"]) if item["weight"] is not None else 1 for item in items
    )
    threshold = rng.random() * item_total
    accumulated = 0.0
    item = items[-1]
    for candidate in items:
        weight = int(candidate["weight"]) if candidate["weight"] is not None else 1
        accumulated += weight
        if threshold < accumulated:
            item = candidate
            break
    return chosen, item


def _non_negative_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise GachaValidationError(f"{label}必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise GachaValidationError(f"{label}必须是整数") from None
    if number < 0:
        raise GachaValidationError(f"{label}不能小于 0")
    return number


def _positive_int(value: Any, label: str) -> int:
    number = _non_negative_int(value, label)
    if number < 1:
        raise GachaValidationError(f"{label}必须是正整数")
    return number
