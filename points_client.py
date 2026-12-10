"""收藏集抽卡与积分插件之间的客户端封装。

依赖方向是单向的：抽卡插件依赖积分插件，积分插件不依赖抽卡插件。

- 抽卡必须依赖积分插件：未安装 / 未激活 / 未链接时抽卡不可用（不降级为免费）；
- 已链接 → 由这里发起预留（reserve）→ 写抽卡记录 → 结算（commit）。

积分插件的异常类型对抽卡插件是可选依赖，这里用 duck typing 识别「余额不足」，
其余异常统一包装成 :class:`PointsClientError`，避免把第三方异常泄漏给指令层。
"""

from __future__ import annotations

from typing import Any

POINTS_PLUGIN_NAME = "astrbot_plugin_points"

MODE_FREE = "free"
MODE_POINTS = "points"

REASON_PLUGIN_MISSING = "points_plugin_missing"
REASON_NOT_LINKED = "not_linked"
REASON_DISABLED = "require_points_disabled"
REASON_LINK_CHECK_FAILED = "link_check_failed"


class PointsClientError(Exception):
    """调用积分插件失败（不可用、状态错误等）。"""


class InsufficientPointsError(PointsClientError):
    """可用积分不足。"""

    def __init__(self, available: int, required: int) -> None:
        self.available = int(available)
        self.required = int(required)
        super().__init__(
            f"积分不足：需要 {self.required}，当前可用 {self.available}"
        )


def _is_insufficient(exc: BaseException) -> bool:
    return hasattr(exc, "available") and hasattr(exc, "required")


def get_points_api(context: Any) -> Any:
    """（deprecated）从 Context 取出积分插件暴露的 ``points_api``。

    推荐新代码直接使用::

        meta = context.get_registered_star("astrbot_plugin_points")
        api = meta.star_cls.points_api if meta and meta.star_cls else None

    本函数保留一个版本用于兼容旧调用方，未来会移除。
    """
    return PointsClient(context).resolve()


class PointsClient:
    """查找积分插件并把预留/结算异常转换成抽卡插件可处理的类型。"""

    def __init__(self, context: Any) -> None:
        self._context = context

    def resolve(self) -> Any | None:
        """返回积分插件实例暴露的 ``points_api``；未安装/未激活时返回 ``None``。"""
        try:
            metadata = self._context.get_registered_star(POINTS_PLUGIN_NAME)
        except Exception:
            return None
        if metadata is None or getattr(metadata, "activated", True) is False:
            return None
        star = getattr(metadata, "star_cls", None)
        if star is None:
            return None
        api = getattr(star, "points_api", None)
        return api if api is not None else None

    async def is_linked(self, plugin_name: str) -> bool:
        api = self.resolve()
        if api is None:
            return False
        try:
            return bool(await api.is_linked(plugin_name))
        except Exception:
            return False

    async def resolve_mode(
        self, require_points: bool, plugin_name: str
    ) -> tuple[Any | None, str, str]:
        """计算本次投稿的计费模式。

        Returns:
            ``(api, mode, reason)``；``mode`` 为 ``"free"`` 或 ``"points"``。
        """
        api = self.resolve()
        if api is None:
            return None, MODE_FREE, REASON_PLUGIN_MISSING
        try:
            linked = bool(await api.is_linked(plugin_name))
        except Exception:
            return api, MODE_FREE, REASON_LINK_CHECK_FAILED
        if not linked:
            return api, MODE_FREE, REASON_NOT_LINKED
        if not require_points:
            return api, MODE_FREE, REASON_DISABLED
        return api, MODE_POINTS, ""

    async def get_points(self, user_key: str) -> int:
        api = self.resolve()
        if api is None:
            raise PointsClientError("积分插件未安装或未启用")
        try:
            return int(await api.get_points(user_key))
        except Exception as exc:
            raise PointsClientError(str(exc)) from exc

    async def get_available_points(self, user_key: str) -> int:
        api = self.resolve()
        if api is None:
            raise PointsClientError("积分插件未安装或未启用")
        try:
            return int(await api.get_available_points(user_key))
        except Exception as exc:
            raise PointsClientError(str(exc)) from exc

    async def get_reservation(self, reservation_id: str) -> Any | None:
        api = self.resolve()
        if api is None:
            return None
        try:
            return await api.get_reservation(reservation_id)
        except Exception as exc:
            raise PointsClientError(str(exc)) from exc

    async def reserve(
        self,
        user_key: str,
        amount: int,
        request_id: str,
        reason: str = "gacha_draw",
    ) -> Any:
        api = self.resolve()
        if api is None:
            raise PointsClientError("积分插件未安装或未启用")
        try:
            return await api.reserve_points(
                user_key, amount, request_id, reason=reason
            )
        except Exception as exc:
            if _is_insufficient(exc):
                raise InsufficientPointsError(
                    available=getattr(exc, "available", 0),
                    required=getattr(exc, "required", amount),
                ) from exc
            raise PointsClientError(str(exc)) from exc

    async def commit(self, reservation_id: str) -> Any:
        api = self.resolve()
        if api is None:
            raise PointsClientError("积分插件未安装或未启用")
        try:
            return await api.commit_reservation(reservation_id)
        except Exception as exc:
            raise PointsClientError(str(exc)) from exc

    async def release(self, reservation_id: str, reason: str = "") -> Any:
        api = self.resolve()
        if api is None:
            raise PointsClientError("积分插件未安装或未启用")
        try:
            return await api.release_reservation(reservation_id, reason=reason)
        except Exception as exc:
            raise PointsClientError(str(exc)) from exc
