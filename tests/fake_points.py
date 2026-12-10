"""回声洞测试用的积分插件替身（实现 PointsAPI v2 的常用方法）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace


class FakePointsAPI:
    def __init__(self) -> None:
        self.API_VERSION = 2
        self.users: dict[str, dict[str, int]] = {}
        self.linked: set[str] = set()
        self.reservations: dict[str, dict] = {}
        self.reserve_calls = 0
        self.commit_calls = 0
        self.release_calls = 0
        self.fail_commit = False
        self.fail_reserve: Exception | None = None
        self.fail_get_points = False

    # ------------------------------------------------------------------
    # 测试辅助
    # ------------------------------------------------------------------
    def set_points(self, user_key: str, points: int) -> None:
        self.users[user_key] = {"points": points, "reserved": 0}

    def link(self, plugin_name: str) -> None:
        self.linked.add(plugin_name)

    def held_reservation(self, reservation_id: str, user_key: str, amount: int) -> None:
        self.reservations[reservation_id] = {
            "user_key": user_key,
            "amount": amount,
            "status": "held",
            "reason": "echo_submit",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "expires_at": (datetime.now() + timedelta(minutes=10)).isoformat(
                timespec="seconds"
            ),
        }

    def _user(self, user_key: str) -> dict[str, int]:
        return self.users.setdefault(user_key, {"points": 0, "reserved": 0})

    # ------------------------------------------------------------------
    # PointsAPI
    # ------------------------------------------------------------------
    async def is_linked(self, plugin_name: str) -> bool:
        return plugin_name in self.linked

    async def get_points(self, user_key: str, platform: str = "aiocqhttp") -> int:
        if self.fail_get_points:
            raise RuntimeError("points unavailable")
        return self._user(user_key)["points"]

    async def get_available_points(self, user_key: str) -> int:
        user = self._user(user_key)
        return user["points"] - user["reserved"]

    async def get_profile(self, user_key: str) -> dict:
        user = self._user(user_key)
        return {
            "key": user_key,
            "points": user["points"],
            "reserved": user["reserved"],
            "available": user["points"] - user["reserved"],
            "streak": 0,
            "total_checkin": 0,
            "checked_in_today": False,
        }

    async def reserve_points(
        self,
        user_key: str,
        amount: int,
        request_id: str,
        platform: str = "aiocqhttp",
        reason: str = "",
        ttl_seconds: int | None = None,
    ) -> SimpleNamespace:
        self.reserve_calls += 1
        if self.fail_reserve is not None:
            raise self.fail_reserve
        existing = self.reservations.get(request_id)
        if existing is not None:
            return SimpleNamespace(id=request_id, **existing)
        user = self._user(user_key)
        available = user["points"] - user["reserved"]
        if available < amount:
            error = RuntimeError("insufficient")
            error.available = available  # type: ignore[attr-defined]
            error.required = amount  # type: ignore[attr-defined]
            raise error
        user["reserved"] += amount
        record = {
            "user_key": user_key,
            "amount": amount,
            "status": "held",
            "reason": reason,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "expires_at": (
                datetime.now() + timedelta(seconds=ttl_seconds or 600)
            ).isoformat(timespec="seconds"),
        }
        self.reservations[request_id] = record
        return SimpleNamespace(id=request_id, **record)

    async def commit_reservation(self, request_id: str) -> SimpleNamespace:
        self.commit_calls += 1
        if self.fail_commit:
            raise RuntimeError("commit failed")
        record = self.reservations[request_id]
        if record["status"] == "held":
            user = self._user(record["user_key"])
            user["points"] = max(0, user["points"] - record["amount"])
            user["reserved"] = max(0, user["reserved"] - record["amount"])
            record["status"] = "committed"
        return SimpleNamespace(
            key=record["user_key"],
            action="commit",
            requested=record["amount"],
            before=0,
            after=0,
        )

    async def release_reservation(
        self, request_id: str, reason: str = ""
    ) -> SimpleNamespace:
        self.release_calls += 1
        record = self.reservations[request_id]
        if record["status"] == "held":
            user = self._user(record["user_key"])
            user["reserved"] = max(0, user["reserved"] - record["amount"])
            record["status"] = "released"
            record["release_reason"] = reason
        return SimpleNamespace(
            key=record["user_key"],
            action="release",
            requested=record["amount"],
            before=0,
            after=0,
        )

    async def get_reservation(self, request_id: str) -> SimpleNamespace | None:
        record = self.reservations.get(request_id)
        if record is None:
            return None
        return SimpleNamespace(id=request_id, **record)
