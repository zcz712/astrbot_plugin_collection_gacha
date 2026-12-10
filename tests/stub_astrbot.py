"""最小 astrbot 模块桩，用于脱离 AstrBot 本体运行插件单元测试。

只实现插件真正用到的接口：指令/权限装饰器、MessageChain、Star、logger、
以及插件数据目录解析函数。
"""

from __future__ import annotations

import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace


class AstrBotConfig(dict):
    """AstrBot 的配置对象（dict 子类）桩。"""


class MessageChain:
    """消息链桩，仅实现插件用到的 ``message()``。"""

    def __init__(self, chain=None):
        self.chain = list(chain or [])

    def message(self, text) -> MessageChain:
        self.chain.append({"type": "plain", "text": str(text)})
        return self


class Plain:
    """文本消息段桩。"""

    type = "plain"

    def __init__(self, text: str = "") -> None:
        self.text = str(text)


class Image:
    """图片消息段桩（对齐真实组件的构造方式）。"""

    type = "image"

    def __init__(self, file: str = "", **_) -> None:
        self.file = file
        self.url = ""
        self.path = ""

    @staticmethod
    def fromFileSystem(path) -> Image:
        image = Image()
        image.path = str(path)
        image.file = Path(path).resolve().as_uri()
        return image

    @staticmethod
    def fromURL(url: str) -> Image:
        image = Image(file=url)
        image.url = url
        return image


class Node:
    """合并转发单节点桩（真实组件为 ``Node(content, **_)``）。"""

    type = "node"

    def __init__(self, content=None, **_) -> None:
        self.content = list(content or [])
        self.name = str(_.get("name", ""))
        self.uin = str(_.get("uin", "0"))


class Nodes:
    """合并转发消息桩。"""

    type = "nodes"

    def __init__(self, nodes=None, **_) -> None:
        self.nodes = list(nodes or [])


class Context:
    """插件上下文桩。"""


class Star:
    """插件基类桩。"""

    name = "astrbot_plugin_echo_chamber"
    author = "test"

    def __init__(self, context, config=None):
        self.context = context
        self.config = config if config is not None else {}

    async def text_to_image(self, text, **kwargs):  # pragma: no cover - 未使用
        raise NotImplementedError

    async def initialize(self) -> None:  # pragma: no cover - 未使用
        return None

    async def terminate(self) -> None:  # pragma: no cover - 未使用
        return None


class Filter:
    """astrbot.api.event.filter 桩。"""

    class PermissionType:
        ADMIN = "admin"
        MEMBER = "member"

    class EventMessageType:
        ALL = "all"
        GROUP_MESSAGE = "group_message"
        PRIVATE_MESSAGE = "private_message"

    @staticmethod
    def command(name=None, alias=None, **kwargs):
        def decorator(func):
            names = {name} if name else set()
            names |= set(alias or ())
            func.__command_names__ = names
            func.__command_kwargs__ = kwargs
            return func

        return decorator

    @staticmethod
    def permission_type(permission_type, **kwargs):
        def decorator(func):
            func.__admin_only__ = permission_type == Filter.PermissionType.ADMIN
            return func

        return decorator

    @staticmethod
    def event_message_type(message_type, **kwargs):
        def decorator(func):
            func.__event_message_type__ = message_type
            func.__event_message_kwargs__ = kwargs
            return func

        return decorator


class AstrMessageEvent:
    """事件基类桩（仅用于类型注解）。"""


def get_astrbot_data_path() -> str:
    return str(Path.cwd() / "data")


class _SimpleResponse:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code


def json_response(data, status_code=200):
    return _SimpleResponse(data, status_code)


def error_response(message, status_code=400):
    return _SimpleResponse({"error": message}, status_code)


def file_response(path, filename=None, content_type=None):
    """文件响应桩：记录路径与类型（积分面板的藏品图片用）。"""
    return _SimpleResponse(
        {"file": str(path), "filename": filename, "content_type": content_type}
    )


def install() -> None:
    """把桩模块注入 sys.modules。"""
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []  # 标记为包

    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = AstrBotConfig
    api.logger = logging.getLogger("astrbot-test")
    api.__path__ = []

    event = types.ModuleType("astrbot.api.event")
    event.filter = Filter
    event.AstrMessageEvent = AstrMessageEvent
    event.MessageChain = MessageChain
    event.__path__ = []

    components = types.ModuleType("astrbot.api.message_components")
    components.Plain = Plain
    components.Image = Image
    components.Node = Node
    components.Nodes = Nodes

    star = types.ModuleType("astrbot.api.star")
    star.Context = Context
    star.Star = Star
    star.__path__ = []

    web = types.ModuleType("astrbot.api.web")
    web.json_response = json_response
    web.error_response = error_response
    web.file_response = file_response
    web.request = SimpleNamespace(username=None)

    core = types.ModuleType("astrbot.core")
    core.__path__ = []
    core_utils = types.ModuleType("astrbot.core.utils")
    core_utils.__path__ = []
    astrbot_path = types.ModuleType("astrbot.core.utils.astrbot_path")
    astrbot_path.get_astrbot_data_path = get_astrbot_data_path

    modules = {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.message_components": components,
        "astrbot.api.star": star,
        "astrbot.api.web": web,
        "astrbot.core": core,
        "astrbot.core.utils": core_utils,
        "astrbot.core.utils.astrbot_path": astrbot_path,
    }
    sys.modules.update(modules)

    astrbot.api = api
    astrbot.core = core
    api.event = event
    api.message_components = components
    api.star = star
    api.web = web
    core.utils = core_utils
    core_utils.astrbot_path = astrbot_path
