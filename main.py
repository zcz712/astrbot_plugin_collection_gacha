"""收藏集抽卡插件（astrbot_plugin_collection_gacha）v1.0。

作者：涨伥子

功能概览：

- 一个卡池就是一套收藏集：卡片按稀有度与权重随机抽取，允许重复、可转赠；
- 用户指令：卡池、抽卡 [卡池] [次数]（1-10）、图鉴、背包、转赠（两步确认）；
  列表与多次抽卡结果优先用合并转发（聊天记录）发送，不支持时回退为文本；
- 管理员指令：卡池列表 / 开关、藏品发放 / 回收、背包查看、禁抽 / 解禁；
  卡池、藏品与权重的完整编辑在「积分中心」面板完成；
- 计费走「积分中心」的预留 → 写卡 → 结算状态机；写卡失败自动释放预留，
  结算失败转入后台对账补结算；预留最终过期或被释放时收回该次所得并通知；
- 未链接积分插件时抽卡不可用（不降级为免费）。

依赖方向：抽卡 → 积分插件（单向）。引擎与内容分离：藏品图片后期按目录导入。
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.api.star import Context, Star

try:  # 正常安装时，AstrBot 以 data.plugins.<插件名>.main 的方式导入
    from .admin_api import GachaAdminAPI
    from .points_client import (
        InsufficientPointsError,
        PointsClient,
        PointsClientError,
    )
    from .pools import (
        MAX_DRAW_TIMES,
        GachaValidationError,
        draw_cost,
        parse_draw_args,
        probability_table,
        roll,
    )
    from .store import (
        DATA_FILE_NAME,
        PLUGIN_NAME,
        POOL_OPEN,
        GachaStore,
        GachaStoreError,
        resolve_data_dir,
    )
except ImportError:  # 测试环境直接以顶层模块导入
    from admin_api import GachaAdminAPI
    from points_client import (
        InsufficientPointsError,
        PointsClient,
        PointsClientError,
    )
    from pools import (
        MAX_DRAW_TIMES,
        GachaValidationError,
        draw_cost,
        parse_draw_args,
        probability_table,
        roll,
    )
    from store import (
        DATA_FILE_NAME,
        PLUGIN_NAME,
        POOL_OPEN,
        GachaStore,
        GachaStoreError,
        resolve_data_dir,
    )

# 合并转发（聊天记录）目前只有 OneBot v11（aiocqhttp）适配器支持
FORWARD_PLATFORMS = {"aiocqhttp"}
NODE_TITLE_MAX = 40
"""聊天记录节点外显名字的最大长度。"""
COLLECTION_NODE_LINES = 20
"""图鉴单个节点里最多列出的藏品行数，超出自动拆成多个节点。"""

# 「重复（第 N 份）」与稀有度标记的渲染
NEW_MARK = "✨ NEW"
IMAGE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
# @昵称(QQ号) / @QQ号 的本地兜底解析
AT_NICK_RE = re.compile(r"[@＠][^@＠\s]*[\(（](\d{5,16})[\)）]")
AT_DIGIT_RE = re.compile(r"[@＠](\d{5,16})")

USAGE = (
    "🎴 用法：抽卡 [卡池] [次数]\n"
    "次数 1-10，不写默认 1 次；只有一个开放卡池时可以不写卡池名。"
)
DRAW_HINT = f"抽卡 [卡池] [次数]，可一次连抽 1-{MAX_DRAW_TIMES} 次"


class DrawOutcome:
    """一次抽卡指令的结果：``error`` 非空表示失败提示，否则携带成功数据。"""

    __slots__ = ("pool", "draw", "cost", "warning", "times", "error")

    def __init__(
        self,
        *,
        pool: dict[str, Any] | None = None,
        draw: dict[str, Any] | None = None,
        cost: int = 0,
        warning: str = "",
        times: int = 1,
        error: str = "",
    ) -> None:
        self.pool = pool
        self.draw = draw
        self.cost = cost
        self.warning = warning
        self.times = times
        self.error = error

    @property
    def results(self) -> list[dict[str, Any]]:
        return (self.draw or {}).get("results", [])


class CollectionGachaPlugin(Star):
    """收藏集抽卡插件主类。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context, config)
        self.config: dict[str, Any] = config if config is not None else {}
        self._data_dir = resolve_data_dir()
        self._store = GachaStore(self._data_dir / DATA_FILE_NAME)
        self._points = PointsClient(context)
        self._rng = random.Random()
        # 同一用户两次抽卡的间隔（monotonic 时间戳）
        self._last_draw: dict[str, float] = {}
        # 转赠两步确认：user_key -> 待确认信息
        self._pending_gifts: dict[str, dict[str, Any]] = {}
        # 后台对账循环
        self._reconcile_task: asyncio.Task[None] | None = None
        self._reconcile_delays: tuple[float, ...] = (2, 5, 10, 30)
        self._reconcile_max_rounds = 20
        # 后台管理接口（供积分中心面板调用；面板未安装时无副作用）
        self.gacha_admin_api = GachaAdminAPI(self)

    @property
    def store(self) -> GachaStore:
        """数据仓库（供管理接口与测试使用）。"""
        return self._store

    @property
    def data_dir(self) -> Path:
        """插件数据目录（图片、待导入包的存放位置）。"""
        return self._data_dir

    @property
    def points_api(self) -> Any | None:
        """只读代理：积分插件的 ``points_api``；未安装/未激活时为 ``None``。"""
        return self._points.resolve()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def initialize(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        if not await self._store.healthcheck():
            logger.warning("抽卡：数据库不可用，抽卡与管理功能将不可用。")
            return
        try:
            await self._reconcile_draws()
        except Exception:
            logger.exception("抽卡：启动对账失败。")
        if await self._unresolved_count():
            self._start_reconcile_loop()

    async def terminate(self) -> None:
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconcile_task
            self._reconcile_task = None
        logger.info("收藏集抽卡插件已卸载。")

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def _image_send_mode(self) -> str:
        mode = str(self.config.get("image_send_mode") or "all").strip().lower()
        return mode if mode in ("best", "all", "none") else "all"

    def _cooldown_seconds(self) -> int:
        try:
            return max(0, int(self.config.get("draw_cooldown_seconds") or 0))
        except (TypeError, ValueError):
            return 3

    def _gift_ttl_seconds(self) -> int:
        try:
            return max(5, int(self.config.get("gift_code_ttl_seconds") or 120))
        except (TypeError, ValueError):
            return 120

    @staticmethod
    def _user_key(event: AstrMessageEvent) -> str:
        platform = event.get_platform_id() or event.get_platform_name()
        return f"{platform}:{event.get_sender_id()}"

    @staticmethod
    def _is_admin(event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:  # pragma: no cover
            return str(getattr(event, "role", "")).lower() == "admin"

    @staticmethod
    def _payload(event: AstrMessageEvent, names: tuple[str, ...]) -> str:
        text = (event.message_str or "").lstrip()
        for name in sorted(names, key=len, reverse=True):
            if text == name:
                return ""
            if text.startswith(name):
                rest = text[len(name) :]
                if rest[:1].isspace():
                    return rest.strip()
        return ""

    async def _resolve_pool(self, token: str) -> dict[str, Any] | None:
        """按 key / 名称解析卡池；token 为空且只有一个开放池时直接用它。"""
        token = (token or "").strip()
        pools = await self._store.list_pools()
        if not token:
            open_pools = await self._store.list_pools(only_open=True)
            if len(open_pools) == 1:
                return open_pools[0]
            return None
        for pool in pools:
            if pool["key"] == token:
                return pool
        exact = [pool for pool in pools if pool["name"] == token]
        if len(exact) == 1:
            return exact[0]
        prefix = [pool for pool in pools if pool["name"].startswith(token)]
        if len(prefix) == 1:
            return prefix[0]
        return None

    def _resolve_target_key(
        self, event: AstrMessageEvent, token: str
    ) -> str | None:
        """解析转赠 / 管理指令里的目标：优先复用积分插件的解析器。

        token 为空时只尝试消息里的 At 组件（「转赠 123 @某人」场景，At 不在
        文本里）；token 无法识别时也回退到 At 组件。
        """
        token = (token or "").strip()
        platform = event.get_platform_id() or event.get_platform_name()
        if token:
            api = self._points.resolve()
            if api is not None and hasattr(api, "resolve_target_key"):
                try:
                    key = api.resolve_target_key(event, token)
                    if key:
                        return key
                except Exception:
                    logger.warning("抽卡：调用积分插件解析目标失败，使用本地兜底。")
            if token.isdigit():
                return f"{platform}:{token}"
            match = AT_NICK_RE.search(token) or AT_DIGIT_RE.search(token)
            if match:
                return f"{platform}:{match.group(1)}"
        for component in event.get_messages():
            if (
                getattr(component, "type", "") == "at"
                and str(getattr(component, "qq", "") or "").isdigit()
            ):
                return f"{platform}:{component.qq}"
        return None

    async def _notify(self, umo: str, text: str) -> bool:
        if not umo:
            return False
        try:
            return bool(
                await self.context.send_message(umo, MessageChain().message(text))
            )
        except Exception:
            logger.exception("抽卡：发送通知失败。")
            return False

    # ------------------------------------------------------------------
    # 聊天记录（合并转发）
    # ------------------------------------------------------------------
    @staticmethod
    def _node_title(title: str) -> str:
        """节点外显名字：取标题首行，超长截断。"""
        stripped = title.strip()
        first_line = stripped.splitlines()[0].strip() if stripped else ""
        if not first_line:
            return "…"
        if len(first_line) > NODE_TITLE_MAX:
            return first_line[:NODE_TITLE_MAX] + "…"
        return first_line

    @staticmethod
    def _image_component(resolved: str):
        if resolved.startswith("http"):
            return Image.fromURL(resolved)
        return Image.fromFileSystem(resolved)

    async def _send_record(
        self, event: AstrMessageEvent, nodes: list[tuple[str, str, tuple]]
    ) -> bool:
        """把 ``(标题, 正文, 图片字段)`` 节点列表作为聊天记录发送。

        返回是否成功。平台不支持或发送异常时返回 False，调用方回退为文本；
        不用 ``yield`` 发送是为了在失败时能感知并补发文本。
        """
        if not nodes or event.get_platform_name() not in FORWARD_PLATFORMS:
            return False
        components = []
        for title, body, images in nodes:
            content = []
            if body:
                content.append(Plain(body))
            for image in images:
                resolved = self.resolve_image(str(image))
                if resolved:
                    content.append(self._image_component(resolved))
            if not content:
                continue
            components.append(
                Node(
                    uin=str(event.get_self_id() or "0"),
                    name=self._node_title(title),
                    content=content,
                )
            )
        if not components:
            return False
        try:
            await event.send(MessageChain([Nodes(components)]))
            return True
        except Exception:
            logger.warning("抽卡：聊天记录发送失败，回退为文本消息。", exc_info=True)
            return False

    # ------------------------------------------------------------------
    # 用户指令
    # ------------------------------------------------------------------
    @filter.command("卡池")
    async def cmd_pools(self, event: AstrMessageEvent):
        """列出开放中的卡池、价格与概率公示。"""
        pools = await self._store.list_pools(only_open=True)
        if not pools:
            yield event.plain_result("当前没有开放中的卡池，敬请期待。")
            return
        cards = []
        for pool in pools:
            grouped = await self._store.drawables(pool["id"])
            cards.append((pool, probability_table(grouped)))
        nodes = self._pool_nodes(cards)
        if await self._send_record(event, nodes):
            return
        yield event.plain_result(self._pools_text(cards))

    @staticmethod
    def _pool_chance_lines(table: list[dict[str, Any]]) -> list[str]:
        """概率公示与顶级藏品两行；没有可抽藏品时给出提示。"""
        if not table:
            return ["（该卡池还没有可抽取的藏品）"]
        return [
            "概率："
            + "、".join(
                f"{rarity['name']} {rarity['share'] * 100:.1f}%" for rarity in table
            ),
            "顶级藏品："
            + "、".join(entry["name"] for entry in table[0]["items"][:3]),
        ]

    def _pool_nodes(
        self, cards: list[tuple[dict[str, Any], list[dict[str, Any]]]]
    ) -> list[tuple[str, str, tuple]]:
        """卡池列表的聊天记录节点：首节点目录，之后每个卡池一个节点。"""
        index_lines = [
            f"{index}. {pool['name']} · 单抽 {pool['single_cost']} 积分"
            for index, (pool, _) in enumerate(cards, start=1)
        ]
        head_body = "\n".join(
            [f"当前开放 {len(cards)} 个卡池", *index_lines, DRAW_HINT]
        )
        nodes: list[tuple[str, str, tuple]] = [("🎰卡池", head_body, ())]
        for pool, table in cards:
            lines = [
                f"标识 {pool['key']}",
                f"单抽 {pool['single_cost']} 积分",
            ]
            if pool.get("description"):
                lines.append(str(pool["description"]))
            lines.extend(self._pool_chance_lines(table))
            nodes.append((str(pool["name"]), "\n".join(lines), ()))
        return nodes

    def _pools_text(
        self, cards: list[tuple[dict[str, Any], list[dict[str, Any]]]]
    ) -> str:
        """卡池列表的纯文本回退。"""
        blocks = []
        for pool, table in cards:
            lines = [
                f"🎰 {pool['name']}（{pool['key']}）",
                f"单抽 {pool['single_cost']} 积分",
            ]
            if pool.get("description"):
                lines.append(str(pool["description"]))
            lines.extend(self._pool_chance_lines(table))
            blocks.append("\n".join(lines))
        return "\n——————\n".join(blocks) + f"\n{DRAW_HINT}"

    @filter.command("抽卡")
    async def cmd_draw(self, event: AstrMessageEvent):
        """在开放的卡池里抽卡：抽卡 [卡池] [次数]，次数 1-10。"""
        payload = self._payload(event, ("抽卡",))
        tokens: set[str] = set()
        for pool in await self._store.list_pools():
            tokens.add(str(pool["key"]))
            tokens.add(str(pool["name"]))
        pool_token, times, error = parse_draw_args(payload.split(), tokens)
        if error:
            yield event.plain_result(error)
            return
        outcome = await self._perform_draw(event, pool_token, times or 1)
        if outcome.error:
            yield event.plain_result(outcome.error)
            return
        if outcome.times > 1:
            nodes = self._draw_nodes(outcome)
            if await self._send_record(event, nodes):
                return
        yield event.plain_result(self._render_draw_text(outcome))
        if self._image_send_mode() != "none":
            for image in self._select_draw_images(outcome.draw):
                resolved = self.resolve_image(image)
                if resolved:
                    yield event.image_result(resolved)

    @filter.command("图鉴")
    async def cmd_collection(self, event: AstrMessageEvent):
        """查看卡池收藏进度：图鉴 [卡池]。"""
        key = self._user_key(event)
        words = self._payload(event, ("图鉴",)).split()
        pool = await self._resolve_pool(words[0] if words else "")
        if pool is None:
            yield event.plain_result(
                "请指定卡池：图鉴 <卡池名>\n开放卡池见「卡池」指令。"
            )
            return
        detail = await self._store.collection(pool["id"], key)
        items = detail["items"]
        total = len(items)
        if not total:
            yield event.plain_result(f"「{pool['name']}」还没有录入藏品。")
            return
        nodes = self._collection_nodes(str(pool["name"]), items)
        if await self._send_record(event, nodes):
            return
        owned_items = [item for item in items if item["owned"]]
        lines = [f"📖 图鉴「{pool['name']}」：{len(owned_items)}/{total} 种"]
        by_rarity: dict[int, list[dict[str, Any]]] = {}
        for item in items:
            by_rarity.setdefault(int(item["level"]), []).append(item)
        for level in sorted(by_rarity, reverse=True):
            group = by_rarity[level]
            name = group[0]["rarity_name"] or group[0]["rarity_key"]
            owned_in_group = [item for item in group if item["owned"]]
            parts = []
            for item in group:
                if item["owned"]:
                    parts.append(f"{item['name']}×{item['owned']}")
                else:
                    parts.append(f"？{item['name']}")
            lines.append(
                f"[{name}] {len(owned_in_group)}/{len(group)}："
                + "、".join(parts)
            )
        yield event.plain_result("\n".join(lines))

    def _collection_nodes(
        self, pool_name: str, items: list[dict[str, Any]]
    ) -> list[tuple[str, str, tuple]]:
        """图鉴的聊天记录节点：首节点总进度，之后每档一个节点（超行拆分）。"""

        def progress(group: list[dict[str, Any]]) -> tuple[str, int, int]:
            name = str(group[0]["rarity_name"] or group[0]["rarity_key"])
            owned = sum(1 for item in group if item["owned"])
            return name, owned, len(group)

        by_rarity: dict[int, list[dict[str, Any]]] = {}
        for item in items:
            by_rarity.setdefault(int(item["level"]), []).append(item)
        groups = [by_rarity[level] for level in sorted(by_rarity, reverse=True)]
        progressions = [progress(group) for group in groups]
        owned_items = [item for item in items if item["owned"]]
        head_body = "\n".join(
            [
                f"已收集 {len(owned_items)}/{len(items)} 种",
                *(f"{name} {owned}/{total}" for name, owned, total in progressions),
            ]
        )
        nodes: list[tuple[str, str, tuple]] = [
            (f"📖图鉴「{pool_name}」", head_body, ())
        ]
        for group, (name, owned, total) in zip(groups, progressions, strict=True):
            lines = []
            for item in group:
                if item["owned"]:
                    count = int(item["owned"])
                    lines.append(
                        f"{item['name']} ×{count}"
                        if count > 1
                        else str(item["name"])
                    )
                else:
                    lines.append(f"？{item['name']}")
            chunks = [
                lines[start : start + COLLECTION_NODE_LINES]
                for start in range(0, len(lines), COLLECTION_NODE_LINES)
            ]
            for chunk_index, chunk in enumerate(chunks, start=1):
                suffix = (
                    f"（{chunk_index}/{len(chunks)}）" if len(chunks) > 1 else ""
                )
                nodes.append((f"{name} {owned}/{total}{suffix}", "\n".join(chunk), ()))
        return nodes

    @filter.command("背包")
    async def cmd_bag(self, event: AstrMessageEvent):
        """查看自己的藏品背包：背包 [页码]。"""
        key = self._user_key(event)
        payload = self._payload(event, ("背包",))
        page = 1
        if payload.isdigit():
            page = max(1, int(payload))
        data = await self._store.inventory(key, page=page, page_size=10)
        if data["total"]:
            head = [f"共 {data['total']} 件藏品"]
            if data["total_pages"] > data["page"]:
                head.append(f"发送「背包 {data['page'] + 1}」查看下一页")
            nodes = self._bag_nodes(
                data,
                f"🎒背包 第 {data['page']}/{data['total_pages']} 页",
                head,
            )
            if await self._send_record(event, nodes):
                return
        yield event.plain_result(self._render_bag(data, f"🎒 {key} 的背包"))

    @filter.command("转赠")
    async def cmd_gift(self, event: AstrMessageEvent):
        """转赠一份藏品：转赠 <藏品编号> @接收人。"""
        key = self._user_key(event)
        payload = self._payload(event, ("转赠",))
        parts = payload.split(maxsplit=1)
        # 接收人可以直接 @（At 组件不在文本里，token 留空由解析器兜底）
        if len(parts) < 1 or not parts[0].isdigit():
            yield event.plain_result("用法：转赠 <藏品编号> @接收人")
            return
        instance_id = int(parts[0])
        to_key = self._resolve_target_key(
            event, parts[1] if len(parts) > 1 else ""
        )
        if to_key is None:
            yield event.plain_result(
                "没有识别出接收人，请直接 @对方，或填写对方的 QQ 号。"
            )
            return
        if to_key == key:
            yield event.plain_result("不能把藏品转赠给自己。")
            return
        instance = await self._store.get_instance(instance_id)
        if instance is None:
            yield event.plain_result(f"藏品编号 #{instance_id} 不存在。")
            return
        if instance["owner_key"] != key:
            yield event.plain_result("该藏品不在你的背包里。")
            return
        code = "".join(secrets.choice("0123456789") for _ in range(6))
        self._pending_gifts[key] = {
            "instance_id": instance_id,
            "item_name": instance["name"],
            "to_key": to_key,
            "code": code,
            "expires": time.monotonic() + self._gift_ttl_seconds(),
        }
        yield event.plain_result(
            f"确认转赠「{instance['name']}」（#{instance_id}）给 {to_key}？\n"
            f"2 分钟内发送「确认转赠 {code}」完成转赠；超过时间或发送新的"
            "「转赠」指令会自动作废本确认码。"
        )

    @filter.command("确认转赠", alias={"转赠确认"})
    async def cmd_gift_confirm(self, event: AstrMessageEvent):
        """确认转赠：确认转赠 <6 位确认码>。"""
        key = self._user_key(event)
        payload = self._payload(event, ("确认转赠", "转赠确认")).strip()
        pending = self._pending_gifts.get(key)
        if pending is None:
            yield event.plain_result("当前没有待确认的转赠，请先发送「转赠」指令。")
            return
        if time.monotonic() > pending["expires"]:
            self._pending_gifts.pop(key, None)
            yield event.plain_result("确认码已过期，请重新发起转赠。")
            return
        if payload != pending["code"]:
            yield event.plain_result("确认码不正确，请核对后重试。")
            return
        try:
            moved = await self._store.transfer_instance(
                pending["instance_id"], key, pending["to_key"]
            )
        except GachaStoreError as exc:
            self._pending_gifts.pop(key, None)
            yield event.plain_result(f"转赠失败：{exc}")
            return
        self._pending_gifts.pop(key, None)
        yield event.plain_result(
            f"🎁 已把「{moved['name']}」（#{moved['id']}）转赠给 {moved['owner_key']}。"
        )

    # ------------------------------------------------------------------
    # 抽卡核心
    # ------------------------------------------------------------------
    async def _perform_draw(
        self, event: AstrMessageEvent, pool_token: str, times: int
    ) -> DrawOutcome:
        """执行一次抽卡指令；失败时返回带 ``error`` 的结果，不直接发消息。"""
        key = self._user_key(event)
        pool = await self._resolve_pool(pool_token)
        if pool is None:
            open_pools = await self._store.list_pools(only_open=True)
            if not open_pools:
                return DrawOutcome(error="当前没有开放中的卡池。")
            names = "、".join(item["name"] for item in open_pools)
            if pool_token:
                return DrawOutcome(
                    error=f"没有找到卡池「{pool_token}」。开放中的卡池：{names}"
                )
            return DrawOutcome(error=f"有多个开放卡池，请指定：{names}\n{USAGE}")

        if pool["status"] != POOL_OPEN:
            return DrawOutcome(
                error=f"卡池「{pool['name']}」当前未开放，请稍后再试。"
            )

        block = await self._store.is_blocked(key)
        if block is not None:
            reason = f"（{block['reason']}）" if block["reason"] else ""
            return DrawOutcome(error=f"你已被禁止抽卡{reason}，请联系管理员。")

        times = max(1, min(int(times or 1), MAX_DRAW_TIMES))
        cost = draw_cost(pool, times)

        cooldown = self._cooldown_seconds()
        if cooldown > 0:
            last = self._last_draw.get(key)
            now = time.monotonic()
            if last is not None and now - last < cooldown:
                remaining = int(cooldown - (now - last)) + 1
                return DrawOutcome(error=f"抽得太快啦，请 {remaining} 秒后再试。")
            self._last_draw[key] = now

        api = self._points.resolve()
        if api is None:
            return DrawOutcome(
                error=(
                    "抽卡功能依赖「积分中心」插件：请先安装并启用 "
                    "astrbot_plugin_points。"
                )
            )
        try:
            linked = bool(await self._points.is_linked(PLUGIN_NAME))
        except PointsClientError:
            linked = False
        if not linked:
            return DrawOutcome(
                error="本插件尚未链接到积分中心，暂时无法抽卡；请在积分中心面板链接。"
            )

        request_id = f"gacha-{uuid.uuid4().hex}"
        if cost > 0:
            try:
                await self._points.reserve(key, cost, request_id, reason="gacha_draw")
            except InsufficientPointsError as exc:
                return DrawOutcome(
                    error=(
                        f"积分不足：本次需要 {cost} 积分，"
                        f"当前可用 {exc.available} 积分。\n"
                        "发送「签到」可以每天领取积分。"
                    )
                )
            except PointsClientError as exc:
                logger.warning("抽卡：预留积分失败：%s", exc)
                return DrawOutcome(error="积分服务暂时不可用，请稍后再试。")

        try:
            grouped = await self._store.drawables(pool["id"])
            picks = roll(grouped, times, rng=self._rng)
            draw = await self._store.apply_draw(
                key,
                pool["id"],
                picks,
                cost=cost,
                request_id=request_id,
                umo=getattr(event, "unified_msg_origin", "") or "",
            )
        except (GachaStoreError, GachaValidationError) as exc:
            if cost > 0:
                with contextlib.suppress(PointsClientError):
                    await self._points.release(
                        request_id, reason="gacha_write_failed"
                    )
            return DrawOutcome(error=f"抽卡失败：{exc}（积分已退回）")
        except Exception:
            logger.exception("抽卡：写入抽卡结果失败，释放预留 %s。", request_id)
            if cost > 0:
                with contextlib.suppress(PointsClientError):
                    await self._points.release(
                        request_id, reason="gacha_write_failed"
                    )
            return DrawOutcome(error="抽卡保存失败，请稍后重试（积分已退回）。")

        warning = ""
        if cost > 0:
            try:
                await self._points.commit(request_id)
            except PointsClientError:
                logger.exception("抽卡：结算预留 %s 失败，已转入后台重试。", request_id)
                await self._store.set_draw_payment(
                    draw["id"], "commit_failed"
                )
                self._start_reconcile_loop()
                warning = "⚠️ 积分结算暂未完成，系统会自动重试（不会重复扣分）。"
            else:
                await self._store.set_draw_payment(draw["id"], "settled")
        else:
            await self._store.set_draw_payment(draw["id"], "settled")

        return DrawOutcome(
            pool=pool, draw=draw, cost=cost, warning=warning, times=times
        )

    @staticmethod
    def _draw_line(item: dict[str, Any], index: int) -> str:
        """一抽结果的清单行（带序号）。"""
        mark = NEW_MARK if item["new"] else f"重复（第 {item['copy_index']} 份）"
        rarity = item["rarity_name"] or item["rarity_key"]
        return (
            f"{index}. {mark} [{rarity}] {item['name']}（#{item['instance_id']}）"
        )

    def _draw_nodes(self, outcome: DrawOutcome) -> list[tuple[str, str, tuple]]:
        """多次抽卡的聊天记录节点：每张卡一个节点，文字与图片交替。

        节点外显名统一用「卡池 N 连抽」标题；哪些卡带图由「抽卡发图方式」
        决定（全部发图=每张卡配图，发图=只配最高稀有度一张，不发图=纯文字）。
        消耗、警告与提示行附在最后一个节点的文字末尾。
        """
        results = outcome.results
        count = len(results)
        title = f"🎴「{outcome.pool['name']}」{count} 连抽"
        tail_lines = []
        if outcome.cost > 0:
            tail_lines.append(f"本次消耗 {outcome.cost} 积分")
        if outcome.warning:
            tail_lines.append(outcome.warning)
        tail_lines.append("发送「背包」查看藏品，「转赠 编号 @好友」可以送人。")
        with_image = {id(item) for item in self._select_draw_items(outcome.draw)}
        nodes: list[tuple[str, str, tuple]] = []
        for index, item in enumerate(results, 1):
            body = self._draw_line(item, index)
            images: tuple[str, ...] = ()
            if id(item) in with_image:
                images = (str(item["image"]),)
            if index == count:
                body = "\n".join([body, *tail_lines])
            nodes.append((title, body, images))
        return nodes

    def _render_draw_text(self, outcome: DrawOutcome) -> str:
        """抽卡结果的纯文本：单抽的正常输出，也是多次抽卡的回退。"""
        results = outcome.results
        header = (
            f"🎴 「{outcome.pool['name']}」{len(results)} 连抽结果！"
            if len(results) > 1
            else f"🎴 「{outcome.pool['name']}」抽卡结果！"
        )
        lines = [header]
        for index, item in enumerate(results, start=1):
            mark = NEW_MARK if item["new"] else f"重复（第 {item['copy_index']} 份）"
            prefix = "" if len(results) == 1 else f"{index}. "
            lines.append(
                f"{prefix}{mark} [{item['rarity_name'] or item['rarity_key']}] "
                f"{item['name']}（#{item['instance_id']}）"
            )
        if outcome.cost > 0:
            lines.append(f"本次消耗 {outcome.cost} 积分")
        if outcome.warning:
            lines.append(outcome.warning)
        lines.append("发送「背包」查看藏品，「转赠 编号 @好友」可以送人。")
        return "\n".join(lines)

    def _select_draw_items(self, draw: dict[str, Any]) -> list[dict[str, Any]]:
        """按发图模式选出要配图的结果：all 全选；best 单抽全选、多次只选最高稀有度。"""
        mode = self._image_send_mode()
        if mode == "none":
            return []
        results = draw["results"]
        if not results:
            return []
        if mode == "all" or len(results) == 1:
            targets = results
        else:
            best = max(results, key=lambda item: int(item.get("level") or 0))
            targets = [best]
        return [item for item in targets if item.get("image")]

    def _select_draw_images(self, draw: dict[str, Any]) -> list[str]:
        """按发图模式选出要发送的图片字段。"""
        return [str(item.get("image") or "") for item in self._select_draw_items(draw)]

    # ------------------------------------------------------------------
    # 图片解析（真实发送需要 event 上下文，由指令层调用）
    # ------------------------------------------------------------------
    def resolve_image(self, image: str) -> str:
        """把藏品图片字段解析成可发送的 URL / 本地路径；不可用时返回空串。"""
        image = (image or "").strip()
        if not image:
            return ""
        if IMAGE_URL_RE.match(image):
            return image
        candidate = (self._data_dir / image).resolve()
        if candidate.is_file():
            return str(candidate)
        direct = Path(image)
        if direct.is_file():
            return str(direct)
        return ""

    # ------------------------------------------------------------------
    # 管理员指令
    # ------------------------------------------------------------------
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("卡池列表")
    async def cmd_pool_list(self, event: AstrMessageEvent):
        """列出全部卡池（含未开放的）。"""
        pools = await self._store.list_pools()
        if not pools:
            yield event.plain_result("还没有卡池，请在积分中心面板创建。")
            return
        nodes = self._pool_list_nodes(pools)
        if await self._send_record(event, nodes):
            return
        lines = ["🗂 卡池列表："]
        for pool in pools:
            state = "开放" if pool["status"] == POOL_OPEN else "关闭"
            lines.append(
                f"· {pool['name']}（{pool['key']}）[{state}] "
                f"单抽 {pool['single_cost']}，排序 {pool['sort_order']}，"
                f"ID {pool['id']}"
            )
        yield event.plain_result("\n".join(lines))

    def _pool_list_nodes(
        self, pools: list[dict[str, Any]]
    ) -> list[tuple[str, str, tuple]]:
        """卡池列表（管理员）的聊天记录节点：首节点目录，之后每池一个节点。"""
        open_count = sum(1 for pool in pools if pool["status"] == POOL_OPEN)
        index_lines = [
            f"{index}. {pool['name']}"
            f" [{'开放' if pool['status'] == POOL_OPEN else '关闭'}]"
            for index, pool in enumerate(pools, start=1)
        ]
        head_body = "\n".join(
            [f"共 {len(pools)} 个卡池，开放 {open_count} 个", *index_lines]
        )
        nodes: list[tuple[str, str, tuple]] = [("🗂卡池列表", head_body, ())]
        for pool in pools:
            state = "开放" if pool["status"] == POOL_OPEN else "关闭"
            body = (
                f"标识 {pool['key']} · ID {pool['id']}\n"
                f"单抽 {pool['single_cost']} 积分\n"
                f"排序 {pool['sort_order']}"
            )
            nodes.append((f"{pool['name']} [{state}]", body, ()))
        return nodes

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("卡池开")
    async def cmd_pool_open(self, event: AstrMessageEvent):
        """开放卡池：卡池开 <名称>。"""
        yield event.plain_result(await self._set_pool_status(event, "卡池开", True))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("卡池关")
    async def cmd_pool_close(self, event: AstrMessageEvent):
        """关闭卡池：卡池关 <名称>（不影响已抽到的藏品）。"""
        yield event.plain_result(await self._set_pool_status(event, "卡池关", False))

    async def _set_pool_status(
        self, event: AstrMessageEvent, command: str, opening: bool
    ) -> str:
        payload = self._payload(event, (command,))
        pool = await self._resolve_pool(payload)
        if pool is None:
            pools = await self._store.list_pools()
            if not pools:
                return "还没有任何卡池，请在积分中心面板创建。"
            names = "、".join(pool["name"] for pool in pools)
            return f"用法：{command} <卡池名>。现有卡池：{names}"
        updated = await self._store.update_pool(
            pool["id"], status="open" if opening else "closed"
        )
        state = "开放" if updated["status"] == POOL_OPEN else "关闭"
        return f"卡池「{updated['name']}」已{state}。"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("藏品发放")
    async def cmd_grant(self, event: AstrMessageEvent):
        """发放藏品：藏品发放 <QQ> <藏品名> [数量]。"""
        payload = self._payload(event, ("藏品发放",))
        parts = payload.split()
        if len(parts) < 2:
            yield event.plain_result("用法：藏品发放 <QQ> <藏品名> [数量]")
            return
        to_key = self._resolve_target_key(event, parts[0])
        if to_key is None:
            yield event.plain_result("没有识别出目标 QQ，请填写对方的 QQ 号。")
            return
        name = parts[1]
        count = 1
        if len(parts) >= 3:
            if not parts[2].isdigit():
                yield event.plain_result("数量必须是正整数。")
                return
            count = min(int(parts[2]), 100)
        found = await self._find_items_by_name(name)
        if not found:
            yield event.plain_result(f"没有找到名为「{name}」的藏品。")
            return
        if len(found) > 1:
            listing = "、".join(
                f"{item['name']}（卡池 {item['pool_id']}）" for item in found[:5]
            )
            yield event.plain_result(
                f"有 {len(found)} 个同名藏品，请到面板里发放。{listing}"
            )
            return
        item = found[0]
        ids = await self._store.grant(
            to_key, item["id"], count, note=f"管理员发放 {self._user_key(event)}"
        )
        numbers = "、".join(f"#{i}" for i in ids)
        yield event.plain_result(
            f"已把「{item['name']}」×{len(ids)} 发放给 {to_key}（编号 {numbers}）。"
        )

    async def _find_items_by_name(self, name: str) -> list[dict[str, Any]]:
        pools = await self._store.list_pools()
        found: list[dict[str, Any]] = []
        for pool in pools:
            data = await self._store.list_items(pool["id"], page_size=200)
            found.extend(
                item for item in data["items"] if item["name"] == name
            )
        return found

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("藏品回收")
    async def cmd_revoke(self, event: AstrMessageEvent):
        """回收一份藏品：藏品回收 <藏品编号>。"""
        payload = self._payload(event, ("藏品回收",)).strip()
        if not payload.isdigit():
            yield event.plain_result("用法：藏品回收 <藏品编号>")
            return
        removed = await self._store.revoke_instance(int(payload))
        if removed is None:
            yield event.plain_result(f"藏品编号 #{payload} 不存在。")
            return
        yield event.plain_result(
            f"已回收「{removed['name']}」（#{removed['id']}），"
            f"原持有者 {removed['owner_key']}。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("背包查看")
    async def cmd_bag_of(self, event: AstrMessageEvent):
        """查看某人的背包：背包查看 <QQ> [页码]。"""
        payload = self._payload(event, ("背包查看",))
        parts = payload.split()
        if not parts:
            yield event.plain_result("用法：背包查看 <QQ> [页码]")
            return
        target = self._resolve_target_key(event, parts[0])
        if target is None:
            yield event.plain_result("没有识别出目标 QQ，请填写对方的 QQ 号。")
            return
        page = 1
        if len(parts) >= 2 and parts[1].isdigit():
            page = max(1, int(parts[1]))
        detail = await self._store.user_detail(target)
        data = await self._store.inventory(target, page=page, page_size=10)
        if data["total"]:
            qq_display = target.split(":", 1)[-1] or target
            head = [f"共 {detail['cards']} 件藏品，抽卡 {detail['draws']} 次"]
            if detail["block"] is not None:
                reason = (
                    f"（{detail['block']['reason']}）"
                    if detail["block"]["reason"]
                    else ""
                )
                head.append(f"🚫 已被禁抽{reason}")
            if data["total_pages"] > data["page"]:
                head.append(
                    f"发送「背包查看 {qq_display} {data['page'] + 1}」查看下一页"
                )
            nodes = self._bag_nodes(
                data,
                f"🎒{qq_display} 的背包 第 {data['page']}/{data['total_pages']} 页",
                head,
            )
            if await self._send_record(event, nodes):
                return
        header = (
            f"🎒 {target} 的背包：共 {detail['cards']} 件藏品，"
            f"抽卡 {detail['draws']} 次"
        )
        if detail["block"] is not None:
            header += "，🚫 已被禁抽"
        yield event.plain_result(self._render_bag(data, header))

    def _bag_nodes(
        self, data: dict[str, Any], title: str, head_lines: list[str]
    ) -> list[tuple[str, str, tuple]]:
        """背包的聊天记录节点：首节点汇总，之后每件藏品一个节点。"""
        nodes: list[tuple[str, str, tuple]] = [(title, "\n".join(head_lines), ())]
        for item in data["items"]:
            source = "抽卡获得" if item["source"] == "draw" else "发放"
            rarity = item["rarity_name"] or item["rarity_key"]
            nodes.append(
                (
                    f"#{item['id']} [{rarity}] {item['name']}",
                    f"{source} {item['obtained_at'][:10]}",
                    (),
                )
            )
        return nodes

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("抽卡禁用")
    async def cmd_block(self, event: AstrMessageEvent):
        """禁止某人抽卡：抽卡禁用 <QQ> [理由]。"""
        payload = self._payload(event, ("抽卡禁用",))
        parts = payload.split(maxsplit=1)
        if not parts:
            yield event.plain_result("用法：抽卡禁用 <QQ> [理由]")
            return
        target = self._resolve_target_key(event, parts[0])
        if target is None:
            yield event.plain_result("没有识别出目标 QQ，请填写对方的 QQ 号。")
            return
        reason = parts[1].strip() if len(parts) > 1 else ""
        await self._store.set_block(target, True, reason)
        suffix = f"（{reason}）" if reason else ""
        yield event.plain_result(f"已禁止 {target} 抽卡{suffix}。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("抽卡解禁")
    async def cmd_unblock(self, event: AstrMessageEvent):
        """解除禁抽：抽卡解禁 <QQ>。"""
        payload = self._payload(event, ("抽卡解禁",)).strip()
        if not payload:
            yield event.plain_result("用法：抽卡解禁 <QQ>")
            return
        target = self._resolve_target_key(event, payload)
        if target is None:
            yield event.plain_result("没有识别出目标 QQ，请填写对方的 QQ 号。")
            return
        await self._store.set_block(target, False)
        yield event.plain_result(f"已解除 {target} 的抽卡限制。")

    def _render_bag(self, data: dict[str, Any], header: str) -> str:
        if not data["total"]:
            return f"{header}\n（还没有藏品，快去抽一发！）"
        lines = [
            f"{header}（共 {data['total']} 件）",
            f"第 {data['page']}/{data['total_pages']} 页：",
        ]
        for item in data["items"]:
            source = "获得" if item["source"] == "draw" else "发放"
            lines.append(
                f"· #{item['id']} [{item['rarity_name'] or item['rarity_key']}] "
                f"{item['name']}（{source} {item['obtained_at'][:10]}）"
            )
        if data["total_pages"] > data["page"]:
            lines.append(f"发送「背包 {data['page'] + 1}」查看下一页。")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 后台对账（照搬回声洞的退避重试）
    # ------------------------------------------------------------------
    async def _unresolved_count(self) -> int:
        return len(await self._store.unresolved_draws())

    def _start_reconcile_loop(self) -> None:
        if self._reconcile_task is not None and not self._reconcile_task.done():
            return
        self._reconcile_task = asyncio.create_task(self._reconcile_loop())

    async def _reconcile_loop(self) -> None:
        """按退避间隔反复补结算，直到没有未完成的抽卡支付。"""
        try:
            for round_index in range(self._reconcile_max_rounds):
                delay = self._reconcile_delays[
                    min(round_index, len(self._reconcile_delays) - 1)
                ]
                await asyncio.sleep(delay)
                try:
                    await self._reconcile_draws()
                except Exception:
                    logger.exception("抽卡：后台对账失败，稍后重试。")
                    continue
                if await self._unresolved_count() == 0:
                    return
        except asyncio.CancelledError:
            raise
        finally:
            self._reconcile_task = None

    async def _reconcile_draws(self) -> int:
        """启动对账：补结算 / 收回支付失败的抽卡所得。"""
        api = self._points.resolve()
        if api is None:
            return 0
        pending = await self._store.unresolved_draws()
        fixed = 0
        for draw in pending:
            request_id = str(draw.get("request_id") or "")
            if not request_id:
                continue
            try:
                reservation = await self._points.get_reservation(request_id)
            except PointsClientError:
                logger.exception("抽卡：对账时读取预留 %s 失败。", request_id)
                continue

            if reservation is not None and reservation.status == "held":
                try:
                    await self._points.commit(request_id)
                except PointsClientError:
                    logger.exception("抽卡：补结算预留 %s 失败。", request_id)
                    try:
                        latest = await self._points.get_reservation(request_id)
                    except PointsClientError:
                        latest = None
                    if latest is None or latest.status in ("released", "expired"):
                        await self._revoke_draw(draw)
                        fixed += 1
                    continue
                await self._store.set_draw_payment(draw["id"], "settled")
                fixed += 1
            elif reservation is not None and reservation.status == "committed":
                await self._store.set_draw_payment(draw["id"], "settled")
                fixed += 1
            elif reservation is None or reservation.status in ("released", "expired"):
                await self._revoke_draw(draw)
                fixed += 1
        if fixed:
            logger.info("抽卡：对账修复了 %s 条积分支付记录。", fixed)
        return fixed

    async def _revoke_draw(self, draw: dict[str, Any]) -> None:
        """收回一次抽卡所得中仍由原主人持有的部分，并尽量通知。"""
        revoked = await self._store.revoke_owned(draw["id"])
        if not revoked:
            return
        names = "、".join(f"「{item['name']}」" for item in revoked)
        text = (
            "⚠️ 由于积分结算未能完成，本次抽卡获得的 "
            f"{names} 已被系统收回；已转赠的部分不受影响。"
        )
        await self._notify(str(draw.get("umo") or ""), text)
