"""收藏集抽卡 v1 指令层测试（不依赖 AstrBot 本体）。

覆盖：未链接不可用、禁抽、积分不足、按次数抽卡与计费、次数校验、冷却、
写失败释放预留、结算失败后台补结算、预留过期收回并通知、转赠两步确认、
图鉴背包、卡池开关、按 QQ 的发放/回收/禁抽、发图模式、聊天记录发送与回退。

运行方式：

    python tests/test_gacha.py -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import stub_astrbot  # noqa: E402

stub_astrbot.install()
logging.getLogger("astrbot-test").setLevel(logging.CRITICAL)

from fake_points import FakePointsAPI  # noqa: E402

PLUGIN_DIR = Path(__file__).resolve().parents[1]

USER_UMO = "aiocqhttp:FriendMessage:10001"
ADMIN_UMO = "aiocqhttp:FriendMessage:90000"

DEFAULT_CONFIG = {
    "image_send_mode": "none",
    "draw_cooldown_seconds": 0,
    "gift_code_ttl_seconds": 120,
}


def load_plugin_module():
    spec = importlib.util.spec_from_file_location(
        "collection_gacha_main", PLUGIN_DIR / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["collection_gacha_main"] = module
    spec.loader.exec_module(module)
    return module


main = load_plugin_module()


class FakeResult:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeImage:
    """event.image_result 的替身。"""

    def __init__(self, image: str) -> None:
        self.image = image


class Plain:
    type = "plain"
    text = "正文"


class At:
    """AstrBot At 组件的最小替身。"""

    def __init__(self, qq: str) -> None:
        self.type = "at"
        self.qq = qq


class FakeEvent:
    def __init__(
        self,
        message_str: str,
        sender_id: str = "10001",
        umo: str = USER_UMO,
        admin: bool = False,
        messages: list | None = None,
        platform: str = "aiocqhttp",
        send_fail: bool = False,
    ) -> None:
        self.message_str = message_str
        self._sender_id = sender_id
        self._umo = umo
        self._admin = admin
        self._messages = list(messages or [Plain()])
        self._platform = platform
        self._send_fail = send_fail
        self.sent_chains: list = []
        self.role = "admin" if admin else "member"

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return f"用户{self._sender_id}"

    def get_platform_name(self) -> str:
        return self._platform

    def get_platform_id(self) -> str:
        return self._platform

    def get_messages(self) -> list:
        return list(self._messages)

    def get_self_id(self) -> str:
        return "88888"

    def stop_event(self) -> None:
        return None

    @property
    def unified_msg_origin(self) -> str:
        return self._umo

    def is_admin(self) -> bool:
        return self._admin

    def plain_result(self, text: str) -> FakeResult:
        return FakeResult(text)

    def image_result(self, image: str) -> FakeImage:
        return FakeImage(image)

    async def send(self, message_chain) -> None:
        """插件直接发送（聊天记录）的入口；send_fail 模拟协议端失败。"""
        if self._send_fail:
            raise RuntimeError("simulated send failure")
        self.sent_chains.append(message_chain)


class FakeContext:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.config = {"wake_prefix": ["/"]}
        self.registered: dict[str, object] = {}

    async def send_message(self, umo, message_chain) -> bool:
        text = "".join(part.get("text", "") for part in message_chain.chain)
        self.sent.append((umo, text))
        return True

    def get_config(self) -> dict:
        return self.config

    def get_registered_star(self, name: str):
        return self.registered.get(name)


# ----------------------------------------------------------------------
# 聊天记录（合并转发）断言辅助
# ----------------------------------------------------------------------
def record_nodes(event: FakeEvent) -> list:
    """事件里通过 event.send 发出的全部转发节点。"""
    nodes = []
    for message_chain in event.sent_chains:
        for component in message_chain.chain:
            if getattr(component, "type", "") == "nodes":
                nodes.extend(component.nodes)
    return nodes


def record_text(event: FakeEvent) -> str:
    """把转发节点还原成「名字 + 文本内容」便于断言。"""
    blocks = []
    for node in record_nodes(event):
        texts = [
            getattr(component, "text", "")
            for component in node.content
            if getattr(component, "type", "") == "plain"
        ]
        blocks.append("\n".join([node.name, *texts]))
    return "\n——————\n".join(blocks)


def record_images(event: FakeEvent) -> list:
    """转发节点里的全部图片组件。"""
    images = []
    for node in record_nodes(event):
        for component in node.content:
            if getattr(component, "type", "") == "image":
                images.append(component)
    return images


class GachaTestCase(unittest.IsolatedAsyncioTestCase):
    TMP_ROOT = Path(__file__).resolve().parent / ".tmp"

    def setUp(self) -> None:
        self.TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmpdir = self.TMP_ROOT / f"case-{uuid.uuid4().hex[:8]}"
        self._data_dir = (
            self._tmpdir / "data" / "plugin_data" / "astrbot_plugin_collection_gacha"
        )
        self._old_resolver = main.resolve_data_dir
        main.resolve_data_dir = lambda: self._data_dir
        self.context = FakeContext()
        self._plugins: list = []
        self.plugin = self.new_plugin()
        # main.resolve_data_dir 是从 store 导入的符号，插件实例已在构造时绑定；
        # 这里再补一层保证后续 new_plugin 也用临时目录
        import store as store_module

        self._old_store_resolver = store_module.resolve_data_dir
        store_module.resolve_data_dir = lambda: self._data_dir

    async def asyncTearDown(self) -> None:
        for plugin in self._plugins:
            await plugin.terminate()
        import store as store_module

        store_module.resolve_data_dir = self._old_store_resolver
        main.resolve_data_dir = self._old_resolver
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        with contextlib.suppress(OSError):
            self.TMP_ROOT.rmdir()

    # ------------------------------------------------------------------
    # 测试辅助
    # ------------------------------------------------------------------
    def new_plugin(self, **overrides) -> Any:
        config = dict(DEFAULT_CONFIG)
        config.update(overrides)
        plugin = main.CollectionGachaPlugin(self.context, config)
        self._plugins.append(plugin)
        return plugin

    def register_points(self, *, linked: bool = True, points: int = 1000):
        fake = FakePointsAPI()
        if linked:
            fake.link(main.PLUGIN_NAME)
        fake.set_points("aiocqhttp:10001", points)
        fake.set_points("aiocqhttp:90000", points)
        self.context.registered["astrbot_plugin_points"] = SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(points_api=fake)
        )
        return fake

    async def setup_pool(
        self,
        *,
        open_pool: bool = True,
        single: int = 10,
        image: str = "images/demo/card.png",
    ):
        store = self.plugin.store
        pool = await store.create_pool("demo", "测试池", single_cost=single)
        rarities = {
            rarity["key"]: rarity["id"]
            for rarity in await store.list_rarities(pool["id"])
        }
        self.item = await store.create_item(
            pool["id"], "card", "测试卡", rarities["普卡"], image=image
        )
        if open_pool:
            await store.update_pool(pool["id"], status="open")
        return pool

    def _touch_image(self, relative: str) -> None:
        """在插件数据目录里创建一个极小的图片文件，验证本地路径解析。"""
        target = self._data_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"PNG")

    async def run_cmd(self, handler, event) -> tuple[str, list[str]]:
        texts: list[str] = []
        images: list[str] = []
        async for result in handler(event):
            text = getattr(result, "text", None)
            if text is not None:
                texts.append(text)
            image = getattr(result, "image", None)
            if image is not None:
                images.append(image)
        return "\n".join(texts), images

    # ------------------------------------------------------------------
    # 抽卡前置条件
    # ------------------------------------------------------------------
    async def test_draw_requires_points_plugin(self):
        await self.setup_pool()
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("积分中心", text)
        self.assertIn("astrbot_plugin_points", text)

    async def test_draw_requires_link(self):
        self.register_points(linked=False)
        await self.setup_pool()
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("尚未链接", text)

    async def test_draw_rejects_closed_pool(self):
        self.register_points()
        pool = await self.setup_pool(open_pool=False)
        # 关闭的池不在开放列表里，无法通过序号指定
        for message in ("抽卡", "抽卡 1"):
            text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent(message))
            self.assertIn("没有开放中的卡池", text, message)
        await self.plugin.store.update_pool(pool["id"], status="open")
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡 1"))
        self.assertIn("NEW", text)

    async def test_draw_blocked_user(self):
        fake = self.register_points()
        await self.setup_pool()
        await self.plugin.store.set_block("aiocqhttp:10001", True, reason="测试")
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("禁止抽卡", text)
        self.assertIn("测试", text)
        self.assertEqual(fake.reserve_calls, 0)

    async def test_draw_insufficient_points(self):
        self.register_points(points=5)
        await self.setup_pool(single=10)
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("积分不足", text)
        self.assertIn("签到", text)

    async def test_ambiguous_pools_prompt_selection(self):
        self.register_points()
        await self.setup_pool()
        await self.plugin.store.create_pool("demo2", "测试池二")
        await self.plugin.store.update_pool(
            (await self.plugin.store.get_pool("demo2"))["id"], status="open"
        )
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("请指定", text)
        self.assertIn("测试池二", text)

    # ------------------------------------------------------------------
    # 次数解析
    # ------------------------------------------------------------------
    async def test_invalid_times_rejected(self):
        self.register_points()
        await self.setup_pool()
        for message in ("抽卡 1 11", "抽卡 1 0", "抽卡 1 999"):
            text, _ = await self.run_cmd(
                self.plugin.cmd_draw, FakeEvent(message)
            )
            self.assertIn("1-10", text, message)

    async def test_invalid_pool_index(self):
        self.register_points()
        await self.setup_pool()
        for message in ("抽卡 2", "抽卡 0", "抽卡 999", "抽卡 3 5"):
            text, _ = await self.run_cmd(
                self.plugin.cmd_draw, FakeEvent(message)
            )
            self.assertIn("卡池序号需为 1-1", text, message)
        text, _ = await self.run_cmd(
            self.plugin.cmd_draw, FakeEvent("抽卡 测试池")
        )
        self.assertIn("请使用「卡池」查看卡池序号", text)
        text, _ = await self.run_cmd(
            self.plugin.cmd_draw, FakeEvent("抽卡 1 2 3")
        )
        self.assertIn("参数过多", text)

    async def test_pool_name_no_longer_supported(self):
        self.register_points()
        await self.setup_pool()
        text, _ = await self.run_cmd(
            self.plugin.cmd_draw, FakeEvent("抽卡 测试池 十连")
        )
        self.assertIn("请使用「卡池」查看卡池序号", text)

    # ------------------------------------------------------------------
    # 抽卡成功与计费
    # ------------------------------------------------------------------
    async def test_single_draw_success_commits_points(self):
        fake = self.register_points()
        await self.setup_pool(single=10)
        text, images = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("NEW", text)
        self.assertIn("测试卡", text)
        self.assertIn("本次消耗 10 积分", text)
        self.assertEqual(fake.commit_calls, 1)
        # 扣分：1000 - 10
        self.assertEqual(fake.users["aiocqhttp:10001"]["points"], 990)
        bag = await self.plugin.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 1)
        draw = await self.plugin.store.get_draw(bag["items"][0]["draw_id"])
        self.assertEqual(draw["payment_status"], "settled")
        self.assertEqual(draw["umo"], USER_UMO)

    async def test_single_draw_keeps_text_and_images(self):
        plugin = self.new_plugin(image_send_mode="best")
        self.register_points(points=1000)
        await self.setup_pool(image="images/demo/card.png")
        self._touch_image("images/demo/card.png")
        event = FakeEvent("抽卡")
        text, images = await self.run_cmd(plugin.cmd_draw, event)
        # 单抽仍是普通文本 + 单独图片消息
        self.assertIn("抽卡结果", text)
        self.assertEqual(len(images), 1)
        self.assertEqual(record_nodes(event), [])

    async def test_repeat_draw_marks_copy_index(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("重复（第 2 份）", text)
        self.assertNotIn("NEW", text)

    async def test_count_draw_sends_record_and_charges(self):
        fake = self.register_points(points=1000)
        await self.setup_pool(single=10)
        event = FakeEvent("抽卡 1 10")
        text, images = await self.run_cmd(self.plugin.cmd_draw, event)
        # 多抽走聊天记录：没有普通文本，全部内容在转发节点里
        self.assertEqual(text, "")
        self.assertEqual(images, [])
        nodes = record_nodes(event)
        # 发图模式 none：每张卡一个纯文字节点，昵称位统一、标题只在首节点
        self.assertEqual(len(nodes), 10)
        for node in nodes:
            self.assertEqual(node.name, main.RECORD_SENDER)
        bodies = [
            "\n".join(
                getattr(component, "text", "") for component in node.content
            )
            for node in nodes
        ]
        self.assertTrue(bodies[0].startswith("🎴「测试池」10 连抽"), bodies[0])
        self.assertIn("1. ", bodies[0])
        self.assertTrue(bodies[1].startswith("2. "), bodies[1])
        self.assertIn("10. ", bodies[-1])
        # 消耗与提示附在最后一个节点
        self.assertIn("本次消耗 100 积分", bodies[-1])
        self.assertIn("发送「背包」查看藏品", bodies[-1])
        bag = await self.plugin.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 10)
        self.assertEqual(fake.users["aiocqhttp:10001"]["points"], 900)
        self.assertEqual(fake.commit_calls, 1)

    async def test_draw_five_times_charges_five_singles(self):
        fake = self.register_points(points=1000)
        await self.setup_pool(single=10)
        event = FakeEvent("抽卡 1 5")
        text, _ = await self.run_cmd(self.plugin.cmd_draw, event)
        self.assertEqual(text, "")
        nodes = record_nodes(event)
        self.assertEqual(len(nodes), 5)
        self.assertEqual(nodes[0].name, main.RECORD_SENDER)
        bodies = [
            "\n".join(
                getattr(component, "text", "") for component in node.content
            )
            for node in nodes
        ]
        self.assertTrue(bodies[0].startswith("🎴「测试池」5 连抽"), bodies[0])
        self.assertIn("1. ", bodies[0])
        self.assertIn("5. ", bodies[-1])
        self.assertIn("本次消耗 50 积分", bodies[-1])
        bag = await self.plugin.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 5)
        self.assertEqual(fake.users["aiocqhttp:10001"]["points"], 950)

    async def test_count_draw_falls_back_when_send_fails(self):
        plugin = self.new_plugin(image_send_mode="best")
        self.register_points(points=1000)
        await self.setup_pool(image="images/demo/card.png")
        self._touch_image("images/demo/card.png")
        event = FakeEvent("抽卡 1 10", send_fail=True)
        text, images = await self.run_cmd(plugin.cmd_draw, event)
        # 聊天记录发送失败 → 回退为文本 + 图片
        self.assertIn("10 连抽结果", text)
        self.assertIn("本次消耗 100 积分", text)
        self.assertEqual(len(images), 1)
        self.assertEqual(event.sent_chains, [])

    async def test_cooldown_blocks_rapid_draws(self):
        fake = self.register_points()
        await self.setup_pool(single=10)
        plugin = self.new_plugin(draw_cooldown_seconds=60)
        await self.run_cmd(plugin.cmd_draw, FakeEvent("抽卡"))
        text, _ = await self.run_cmd(plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("抽得太快", text)
        self.assertEqual(fake.reserve_calls, 1)

    async def test_draw_second_pool_by_index(self):
        self.register_points()
        await self.setup_pool()
        await self.plugin.store.create_pool("other", "另一个池")
        await self.plugin.store.update_pool(
            (await self.plugin.store.get_pool("other"))["id"], status="open"
        )
        text, _ = await self.run_cmd(
            self.plugin.cmd_draw, FakeEvent("抽卡 2 1")
        )
        # 另一个池（序号 2）没有可抽取的藏品 → 抽卡失败并退回积分
        self.assertIn("还没有可抽取的藏品", text)
        self.assertIn("积分已退回", text)

    # ------------------------------------------------------------------
    # 失败回滚与对账
    # ------------------------------------------------------------------
    async def test_write_failure_releases_reservation(self):
        fake = self.register_points()
        await self.setup_pool(single=10)
        plugin = self.plugin

        original = plugin.store.apply_draw

        async def failing_apply_draw(*args, **kwargs):
            raise RuntimeError("disk broken")

        plugin.store.apply_draw = failing_apply_draw  # type: ignore[method-assign]
        try:
            text, _ = await self.run_cmd(plugin.cmd_draw, FakeEvent("抽卡"))
        finally:
            plugin.store.apply_draw = original  # type: ignore[method-assign]
        self.assertIn("积分已退回", text)
        self.assertEqual(fake.release_calls, 1)
        released = list(fake.reservations.values())[0]
        self.assertEqual(released["status"], "released")
        self.assertEqual(released["release_reason"], "gacha_write_failed")
        self.assertEqual(await plugin.store.unresolved_draws(), [])

    async def test_commit_failure_starts_background_reconcile(self):
        fake = self.register_points()
        fake.fail_commit = True
        plugin = self.new_plugin()
        # 重建插件注册（新实例共享 context）
        self.context.registered["astrbot_plugin_points"] = SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(points_api=fake)
        )
        await self.setup_pool(single=10)
        text, _ = await self.run_cmd(plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("自动重试", text)
        unresolved = await plugin.store.unresolved_draws()
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["payment_status"], "commit_failed")
        # 修复后手动触发对账 → 补结算
        fake.fail_commit = False
        fixed = await plugin._reconcile_draws()
        self.assertEqual(fixed, 1)
        self.assertEqual(await plugin.store.unresolved_draws(), [])
        bag = await plugin.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 1)

    async def test_reconcile_revokes_draw_when_reservation_released(self):
        fake = self.register_points()
        fake.fail_commit = True
        plugin = self.new_plugin()
        self.context.registered["astrbot_plugin_points"] = SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(points_api=fake)
        )
        await self.setup_pool(single=10)
        text, _ = await self.run_cmd(plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("自动重试", text)
        # 模拟预留最终被释放（如管理员手动释放或过期）
        request_id = list(fake.reservations)[0]
        await fake.release_reservation(request_id, reason="manual_release")
        fixed = await plugin._reconcile_draws()
        self.assertEqual(fixed, 1)
        bag = await plugin.store.inventory("aiocqhttp:10001")
        self.assertEqual(bag["total"], 0)
        draw = await plugin.store.get_draw(request_id)
        self.assertEqual(draw["payment_status"], "revoked")
        # 通知发送到抽卡时的会话
        self.assertTrue(
            any("收回" in sent_text for _, sent_text in self.context.sent),
            self.context.sent,
        )

    async def test_reconcile_revocation_keeps_gifted_copies(self):
        fake = self.register_points()
        fake.fail_commit = True
        plugin = self.new_plugin()
        self.context.registered["astrbot_plugin_points"] = SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(points_api=fake)
        )
        await self.setup_pool(single=10)
        await self.run_cmd(plugin.cmd_draw, FakeEvent("抽卡"))
        request_id = list(fake.reservations)[0]
        bag = await plugin.store.inventory("aiocqhttp:10001")
        instance_id = bag["items"][0]["id"]
        await plugin.store.transfer_instance(
            instance_id, "aiocqhttp:10001", "aiocqhttp:10002"
        )
        await fake.release_reservation(request_id, reason="manual_release")
        await plugin._reconcile_draws()
        kept = await plugin.store.get_instance(instance_id)
        self.assertIsNotNone(kept)
        self.assertEqual(kept["owner_key"], "aiocqhttp:10002")
        draw = await plugin.store.get_draw(request_id)
        self.assertEqual(draw["payment_status"], "revoked")

    # ------------------------------------------------------------------
    # 转赠
    # ------------------------------------------------------------------
    async def test_gift_two_step_confirm(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        bag = await self.plugin.store.inventory("aiocqhttp:10001")
        instance_id = bag["items"][0]["id"]
        text, _ = await self.run_cmd(
            self.plugin.cmd_gift, FakeEvent(f"转赠 {instance_id} 10002")
        )
        self.assertIn("确认转赠", text)
        pending = self.plugin._pending_gifts["aiocqhttp:10001"]
        # 错误码
        text, _ = await self.run_cmd(
            self.plugin.cmd_gift_confirm, FakeEvent("确认转赠 000000")
        )
        self.assertIn("确认码不正确", text)
        # 正确码
        text, _ = await self.run_cmd(
            self.plugin.cmd_gift_confirm,
            FakeEvent(f"确认转赠 {pending['code']}"),
        )
        self.assertIn("已把", text)
        moved = await self.plugin.store.get_instance(instance_id)
        self.assertEqual(moved["owner_key"], "aiocqhttp:10002")
        gifts = await self.plugin.store.list_gifts("aiocqhttp:10001")
        self.assertEqual(gifts[0]["to_key"], "aiocqhttp:10002")
        # 再确认一次已无 pending
        text, _ = await self.run_cmd(
            self.plugin.cmd_gift_confirm,
            FakeEvent(f"确认转赠 {pending['code']}"),
        )
        self.assertIn("没有待确认", text)

    async def test_gift_rejects_bad_target_and_self(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        bag = await self.plugin.store.inventory("aiocqhttp:10001")
        instance_id = bag["items"][0]["id"]
        text, _ = await self.run_cmd(self.plugin.cmd_gift, FakeEvent("转赠 abc 10002"))
        self.assertIn("用法", text)
        text, _ = await self.run_cmd(
            self.plugin.cmd_gift, FakeEvent(f"转赠 {instance_id} 10001")
        )
        self.assertIn("不能把藏品转赠给自己", text)

    async def test_gift_target_resolution_with_at_component(self):
        event = FakeEvent(
            "转赠", messages=[Plain(), At("10002")]
        )
        key = self.plugin._resolve_target_key(event, "")
        self.assertEqual(key, "aiocqhttp:10002")
        key = self.plugin._resolve_target_key(event, "@小美(10003)")
        self.assertEqual(key, "aiocqhttp:10003")

    async def test_gift_code_expires(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        bag = await self.plugin.store.inventory("aiocqhttp:10001")
        instance_id = bag["items"][0]["id"]
        plugin = self.new_plugin(gift_code_ttl_seconds=5)
        await self.run_cmd(plugin.cmd_gift, FakeEvent(f"转赠 {instance_id} 10002"))
        pending = plugin._pending_gifts["aiocqhttp:10001"]
        pending["expires"] -= 100  # 直接把时间拨过去
        text, _ = await self.run_cmd(
            plugin.cmd_gift_confirm, FakeEvent(f"确认转赠 {pending['code']}")
        )
        self.assertIn("过期", text)
        moved = await plugin.store.get_instance(instance_id)
        self.assertEqual(moved["owner_key"], "aiocqhttp:10001")

    # ------------------------------------------------------------------
    # 图鉴 / 背包 / 卡池：聊天记录与回退
    # ------------------------------------------------------------------
    async def test_pools_record_and_fallback(self):
        self.register_points()
        await self.setup_pool(single=15)
        # QQ 平台：聊天记录，仅一个目录节点
        event = FakeEvent("卡池")
        text, _ = await self.run_cmd(self.plugin.cmd_pools, event)
        self.assertEqual(text, "")
        nodes = record_nodes(event)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].name, main.RECORD_SENDER)
        body = "\n".join(
            getattr(component, "text", "") for component in nodes[0].content
        )
        self.assertTrue(body.startswith("🎰卡池"), body)
        self.assertIn("当前开放 1 个卡池", body)
        self.assertIn("1. 测试池 · 单抽 15 积分", body)
        self.assertIn("可一次连抽 1-10 次", body)
        # 非 QQ 平台：文本回退（同内容）
        text, _ = await self.run_cmd(
            self.plugin.cmd_pools, FakeEvent("卡池", platform="webchat")
        )
        self.assertIn("🎰卡池（当前开放 1 个）", text)
        self.assertIn("1. 测试池 · 单抽 15 积分", text)
        self.assertIn("可一次连抽 1-10 次", text)

    async def test_pools_lists_multiple_open_pools(self):
        self.register_points()
        await self.setup_pool(single=15)
        await self.plugin.store.create_pool("demo2", "测试池二", single_cost=20)
        await self.plugin.store.update_pool(
            (await self.plugin.store.get_pool("demo2"))["id"], status="open"
        )
        event = FakeEvent("卡池")
        text, _ = await self.run_cmd(self.plugin.cmd_pools, event)
        self.assertEqual(text, "")
        record = record_text(event)
        self.assertIn("当前开放 2 个卡池", record)
        self.assertIn("1. 测试池 · 单抽 15 积分", record)
        self.assertIn("2. 测试池二 · 单抽 20 积分", record)

    async def test_pools_empty_when_all_closed(self):
        await self.setup_pool(open_pool=False)
        text, _ = await self.run_cmd(self.plugin.cmd_pools, FakeEvent("卡池"))
        self.assertIn("没有开放", text)

    async def test_collection_record(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        event = FakeEvent("图鉴")
        text, _ = await self.run_cmd(self.plugin.cmd_collection, event)
        self.assertEqual(text, "")
        record = record_text(event)
        self.assertIn("📖图鉴「测试池」", record)
        self.assertIn("已收集 1/1 种", record)
        self.assertIn("普卡 1/1", record)
        self.assertIn("测试卡", record)
        # 未拥有者看到 ❓ 标记
        event = FakeEvent("图鉴", sender_id="10002")
        await self.run_cmd(self.plugin.cmd_collection, event)
        self.assertIn("❓ 测试卡", record_text(event))

    async def test_collection_index_and_errors(self):
        self.register_points()
        await self.setup_pool(single=0)
        await self.plugin.store.create_pool("demo2", "测试池二")
        await self.plugin.store.update_pool(
            (await self.plugin.store.get_pool("demo2"))["id"], status="open"
        )
        # 多池未指定 → 列出序号
        text, _ = await self.run_cmd(self.plugin.cmd_collection, FakeEvent("图鉴"))
        self.assertIn("请指定序号", text)
        self.assertIn("1. 测试池", text)
        self.assertIn("2. 测试池二", text)
        # 按序号查看
        event = FakeEvent("图鉴 1")
        text, _ = await self.run_cmd(self.plugin.cmd_collection, event)
        self.assertEqual(text, "")
        self.assertIn("📖图鉴「测试池」", record_text(event))
        text, _ = await self.run_cmd(
            self.plugin.cmd_collection, FakeEvent("图鉴 2")
        )
        self.assertIn("还没有录入藏品", text)  # 测试池二没有藏品
        # 序号越界 / 非数字
        for message in ("图鉴 3", "图鉴 0", "图鉴 测试池"):
            text, _ = await self.run_cmd(
                self.plugin.cmd_collection, FakeEvent(message)
            )
            self.assertIn("卡池序号需为 1-2", text, message)

    async def test_collection_splits_long_rarity_nodes(self):
        self.register_points()
        pool = await self.setup_pool(single=0)
        rarities = {
            rarity["key"]: rarity["id"]
            for rarity in await self.plugin.store.list_rarities(pool["id"])
        }
        for index in range(25):
            await self.plugin.store.create_item(
                pool["id"], f"card{index:02d}", f"卡{index:02d}", rarities["普卡"]
            )
        event = FakeEvent("图鉴")
        await self.run_cmd(self.plugin.cmd_collection, event)
        record = record_text(event)
        self.assertIn("普卡 0/26（1/2）", record)
        self.assertIn("普卡 0/26（2/2）", record)

    async def test_bag_record_and_paging(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡 1 10"))
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡 1 10"))
        event = FakeEvent("背包")
        text, _ = await self.run_cmd(self.plugin.cmd_bag, event)
        self.assertEqual(text, "")
        nodes = record_nodes(event)
        self.assertEqual(len(nodes), 11)  # 汇总 + 10 件
        self.assertEqual(nodes[0].name, main.RECORD_SENDER)
        record = record_text(event)
        self.assertIn("🎒背包 第 1/2 页", record)
        self.assertIn("共 20 件藏品", record)
        self.assertIn("发送「背包 2」查看下一页", record)
        self.assertIn("抽卡获得", record)
        first_item = "\n".join(
            getattr(c, "text", "") for c in nodes[1].content
        )
        self.assertTrue(first_item.startswith("#"), first_item)
        # 第二页
        event = FakeEvent("背包 2")
        await self.run_cmd(self.plugin.cmd_bag, event)
        nodes = record_nodes(event)
        self.assertEqual(len(nodes), 11)
        self.assertEqual(nodes[0].name, main.RECORD_SENDER)
        self.assertIn("🎒背包 第 2/2 页", record_text(event))
        self.assertNotIn("查看下一页", record_text(event))

    async def test_bag_empty_is_plain_text(self):
        await self.setup_pool()
        text, _ = await self.run_cmd(self.plugin.cmd_bag, FakeEvent("背包"))
        self.assertIn("还没有藏品", text)

    async def test_all_list_commands_fall_back_on_non_qq(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        checks = (
            (self.plugin.cmd_pools, "卡池", "🎰"),
            (self.plugin.cmd_collection, "图鉴", "图鉴"),
            (self.plugin.cmd_bag, "背包", "背包"),
            (self.plugin.cmd_pool_list, "卡池列表", "卡池列表"),
            (self.plugin.cmd_bag_of, "背包查看 10001", "背包"),
        )
        for handler, message, marker in checks:
            event = FakeEvent(message, admin=True, umo=ADMIN_UMO, platform="webchat")
            text, _ = await self.run_cmd(handler, event)
            self.assertIn(marker, text, message)
            self.assertEqual(record_nodes(event), [], message)

    # ------------------------------------------------------------------
    # 管理指令
    # ------------------------------------------------------------------
    async def test_pool_open_close_commands(self):
        await self.setup_pool(open_pool=False)
        admin = FakeEvent("卡池开 测试池", admin=True, umo=ADMIN_UMO)
        text, _ = await self.run_cmd(self.plugin.cmd_pool_open, admin)
        self.assertIn("已开放", text)
        pool = await self.plugin.store.get_pool("demo")
        self.assertEqual(pool["status"], "open")
        text, _ = await self.run_cmd(
            self.plugin.cmd_pool_close,
            FakeEvent("卡池关 测试池", admin=True, umo=ADMIN_UMO),
        )
        self.assertIn("已关闭", text)
        pool = await self.plugin.store.get_pool("demo")
        self.assertEqual(pool["status"], "closed")

    async def test_pool_list_record(self):
        await self.setup_pool(open_pool=False)
        event = FakeEvent("卡池列表", admin=True, umo=ADMIN_UMO)
        text, _ = await self.run_cmd(self.plugin.cmd_pool_list, event)
        self.assertEqual(text, "")
        record = record_text(event)
        self.assertIn("🗂卡池列表", record)
        self.assertIn("共 1 个卡池，开放 0 个", record)
        self.assertIn("测试池 [关闭]", record)
        self.assertIn("标识 demo · ID", record)

    async def test_admin_grant_and_revoke(self):
        await self.setup_pool()
        grant = FakeEvent("藏品发放 10002 测试卡 2", admin=True, umo=ADMIN_UMO)
        text, _ = await self.run_cmd(self.plugin.cmd_grant, grant)
        self.assertIn("×2", text)
        self.assertIn("#", text)
        bag = await self.plugin.store.inventory("aiocqhttp:10002")
        self.assertEqual(bag["total"], 2)
        instance_id = bag["items"][0]["id"]
        text, _ = await self.run_cmd(
            self.plugin.cmd_revoke,
            FakeEvent(f"藏品回收 {instance_id}", admin=True, umo=ADMIN_UMO),
        )
        self.assertIn("已回收", text)
        self.assertIsNone(await self.plugin.store.get_instance(instance_id))
        text, _ = await self.run_cmd(
            self.plugin.cmd_revoke,
            FakeEvent("藏品回收 99999", admin=True, umo=ADMIN_UMO),
        )
        self.assertIn("不存在", text)

    async def test_admin_grant_requires_unique_name(self):
        await self.setup_pool()
        await self.plugin.store.create_pool("demo2", "测试池二")
        rarities = {
            r["key"]: r["id"]
            for r in await self.plugin.store.list_rarities(
                (await self.plugin.store.get_pool("demo2"))["id"]
            )
        }
        await self.plugin.store.create_item(
            (await self.plugin.store.get_pool("demo2"))["id"],
            "card",
            "测试卡",
            rarities["普卡"],
        )
        text, _ = await self.run_cmd(
            self.plugin.cmd_grant,
            FakeEvent("藏品发放 10002 测试卡", admin=True, umo=ADMIN_UMO),
        )
        self.assertIn("同名", text)

    async def test_admin_bag_view_and_block(self):
        self.register_points(points=100)
        await self.setup_pool(single=0)
        await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        event = FakeEvent("背包查看 10001", admin=True, umo=ADMIN_UMO)
        await self.run_cmd(self.plugin.cmd_bag_of, event)
        record = record_text(event)
        self.assertIn("🎒10001 的背包", record)
        self.assertIn("共 1 件藏品，抽卡 1 次", record)
        self.assertIn("测试卡", record)
        text, _ = await self.run_cmd(
            self.plugin.cmd_block,
            FakeEvent("抽卡禁用 10001 作弊", admin=True, umo=ADMIN_UMO),
        )
        self.assertIn("已禁止", text)
        text, _ = await self.run_cmd(self.plugin.cmd_draw, FakeEvent("抽卡"))
        self.assertIn("禁止抽卡", text)
        event = FakeEvent("背包查看 10001", admin=True, umo=ADMIN_UMO)
        await self.run_cmd(self.plugin.cmd_bag_of, event)
        self.assertIn("🚫 已被禁抽（作弊）", record_text(event))
        text, _ = await self.run_cmd(
            self.plugin.cmd_unblock,
            FakeEvent("抽卡解禁 10001", admin=True, umo=ADMIN_UMO),
        )
        self.assertIn("解除", text)
        text, _ = await self.run_cmd(
            self.plugin.cmd_draw, FakeEvent("抽卡", sender_id="10001")
        )
        self.assertIn("抽卡结果", text)

    # ------------------------------------------------------------------
    # 发图模式
    # ------------------------------------------------------------------
    async def test_image_mode_best_adds_one_image_node(self):
        plugin = self.new_plugin(image_send_mode="best")
        self.register_points(points=1000)
        await self.setup_pool(image="images/demo/card.png")
        self._touch_image("images/demo/card.png")
        event = FakeEvent("抽卡 1 10")
        await self.run_cmd(plugin.cmd_draw, event)
        nodes = record_nodes(event)
        self.assertEqual(len(nodes), 10)  # 每张卡一个节点
        images = record_images(event)
        self.assertEqual(len(images), 1)
        expected = str((self._data_dir / "images/demo/card.png").resolve())
        self.assertEqual(images[0].path, expected)
        # best：只有最高稀有度（第一个结果）的节点配图，其余节点纯文字
        first_images = [
            c for c in nodes[0].content if getattr(c, "type", "") == "image"
        ]
        self.assertEqual(len(first_images), 1)
        for node in nodes[1:]:
            self.assertEqual(
                [c for c in node.content if getattr(c, "type", "") == "image"], []
            )

    async def test_image_mode_all_adds_every_image_node(self):
        plugin = self.new_plugin(image_send_mode="all")
        self.register_points(points=1000)
        await self.setup_pool(image="images/demo/card.png")
        self._touch_image("images/demo/card.png")
        event = FakeEvent("抽卡 1 10")
        await self.run_cmd(plugin.cmd_draw, event)
        # 每个节点：文字 + 图片交替
        self.assertEqual(len(record_nodes(event)), 10)
        self.assertEqual(len(record_images(event)), 10)
        first = record_nodes(event)[0].content
        self.assertEqual(
            [getattr(c, "type", "") for c in first], ["plain", "image"]
        )

    async def test_image_mode_none_sends_no_image(self):
        plugin = self.new_plugin(image_send_mode="none")
        self.register_points(points=1000)
        await self.setup_pool(image="images/demo/card.png")
        event = FakeEvent("抽卡 1 10")
        await self.run_cmd(plugin.cmd_draw, event)
        self.assertEqual(len(record_nodes(event)), 10)
        self.assertEqual(record_images(event), [])

    async def test_config_schema_defaults_to_all_images(self):
        """配置页默认「全部发图」，下拉为 options + labels 的正确格式。"""
        import json

        schema = json.loads(
            (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8")
        )
        mode = schema["image_send_mode"]
        self.assertEqual(mode["default"], "all")
        self.assertEqual(mode["options"], ["all", "best", "none"])
        self.assertEqual(mode["labels"], ["全部发图", "发图", "不发图"])

    async def test_resolve_image_supports_url_and_missing(self):
        plugin = self.new_plugin()
        self.assertEqual(
            plugin.resolve_image("https://example.com/a.png"),
            "https://example.com/a.png",
        )
        self.assertEqual(plugin.resolve_image("missing.png"), "")
        self.assertEqual(plugin.resolve_image(""), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
