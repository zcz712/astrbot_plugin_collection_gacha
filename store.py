"""收藏集抽卡的数据层（``collection.db``，标准库 SQLite，WAL 模式）。

表结构：

- ``pools``      卡池（一个卡池就是一套收藏集），含价格与开放状态；
- ``rarities``   池内稀有度（R/SR/SSR/…），``(pool_id, key)`` 唯一；
- ``items``      藏品定义，权重留空表示同稀有度内均分；
- ``instances``  持有记录：每抽到一次写一条，转赠即换主；
- ``draws``      抽卡记录，跟踪积分支付状态（held/settled/commit_failed/revoked）；
- ``gifts``      转赠历史；
- ``blocks``     按 QQ 禁抽名单。

所有操作使用独立连接 + ``asyncio.to_thread``，写操作放在 SQLite 事务里。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger

DATA_FILE_NAME = "collection.db"

POOL_OPEN = "open"
POOL_CLOSED = "closed"

PAYMENT_HELD = "held"
PAYMENT_SETTLED = "settled"
PAYMENT_COMMIT_FAILED = "commit_failed"
PAYMENT_REVOKED = "revoked"

SOURCE_DRAW = "draw"
SOURCE_GRANT = "grant"

DEFAULT_RARITY_PRESETS: tuple[dict[str, Any], ...] = (
    {"key": "R", "name": "R", "level": 1, "weight": 60},
    {"key": "SR", "name": "SR", "level": 2, "weight": 30},
    {"key": "SSR", "name": "SSR", "level": 3, "weight": 9},
    {"key": "UR", "name": "UR", "level": 4, "weight": 1},
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'closed',
    single_cost INTEGER NOT NULL DEFAULT 10,
    multi_cost INTEGER,
    multi_size INTEGER NOT NULL DEFAULT 10,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rarities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    level INTEGER NOT NULL DEFAULT 1,
    weight INTEGER NOT NULL DEFAULT 0,
    UNIQUE (pool_id, key)
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
    rarity_id INTEGER NOT NULL REFERENCES rarities(id),
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    image TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    weight INTEGER,
    UNIQUE (pool_id, key)
);
CREATE TABLE IF NOT EXISTS instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    owner_key TEXT NOT NULL,
    obtained_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'draw',
    draw_id INTEGER,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_instances_owner ON instances (owner_key, id);
CREATE INDEX IF NOT EXISTS idx_instances_item ON instances (item_id);
CREATE TABLE IF NOT EXISTS draws (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_key TEXT NOT NULL,
    pool_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    cost INTEGER NOT NULL DEFAULT 0,
    request_id TEXT NOT NULL UNIQUE,
    payment_status TEXT NOT NULL DEFAULT 'held',
    results TEXT NOT NULL DEFAULT '[]',
    umo TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_draws_owner ON draws (owner_key, id);
CREATE TABLE IF NOT EXISTS gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    from_key TEXT NOT NULL,
    to_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    owner_key TEXT PRIMARY KEY,
    blocked INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""

PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
)

PLUGIN_NAME = "astrbot_plugin_collection_gacha"
DATA_DIR_NAME = "astrbot_plugin_collection_gacha"


def resolve_data_dir() -> Path:
    """返回插件数据目录 ``data/plugin_data/astrbot_plugin_collection_gacha``。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
    except ImportError:  # pragma: no cover - 仅用于脱离 AstrBot 的单元测试
        root = Path("data")
    else:
        root = Path(get_astrbot_data_path())
    return root / "plugin_data" / DATA_DIR_NAME


class GachaStoreError(ValueError):
    """数据层校验失败（唯一约束、引用约束、状态不允许等）。"""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(number, maximum))


def _as_optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class GachaStore:
    """收藏集抽卡仓库。"""

    def __init__(self, path: Path, *, clock: Any = None) -> None:
        """
        Args:
            path: SQLite 文件路径。
            clock: 返回带时区 ``datetime`` 的函数；缺省取当前时间，便于测试。
        """
        self._path = Path(path)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._ready = False

    @property
    def path(self) -> Path:
        return self._path

    # ------------------------------------------------------------------
    # 连接
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._clock is not None:
            moment = self._clock()
            if isinstance(moment, datetime):
                return moment
        return datetime.now().astimezone()

    def _ts(self) -> str:
        return self._now().isoformat(timespec="seconds")

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._path, timeout=5)
        conn.row_factory = sqlite3.Row
        for pragma in PRAGMAS:
            conn.execute(pragma)
        if not self._ready:
            conn.executescript(_SCHEMA)
            self._ready = True
        return conn

    @staticmethod
    def _raise_unique(exc: sqlite3.IntegrityError, message: str) -> None:
        raise GachaStoreError(message) from exc

    # ------------------------------------------------------------------
    # 卡池
    # ------------------------------------------------------------------
    @staticmethod
    def _pool_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "key": row["key"],
            "name": row["name"],
            "description": row["description"],
            "status": row["status"],
            "single_cost": row["single_cost"],
            "multi_cost": row["multi_cost"],
            "multi_size": row["multi_size"],
            "sort_order": row["sort_order"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _create_pool_sync(
        self,
        *,
        key: str,
        name: str,
        description: str,
        single_cost: int,
        multi_cost: int | None,
        multi_size: int,
        sort_order: int,
        status: str,
        rarities: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        moment = self._ts()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "PRAGMA foreign_keys=ON"
            )  # 连接级 PRAGMA 需在事务外重复确认
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO pools (key, name, description, status, single_cost,
                                       multi_cost, multi_size, sort_order,
                                       created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        name,
                        description,
                        status,
                        single_cost,
                        multi_cost,
                        multi_size,
                        sort_order,
                        moment,
                        moment,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                self._raise_unique(exc, f"卡池标识「{key}」已存在")
            pool_id = cursor.lastrowid
            for spec in rarities if rarities is not None else list(
                DEFAULT_RARITY_PRESETS
            ):
                conn.execute(
                    "INSERT INTO rarities (pool_id, key, name, level, weight)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        pool_id,
                        str(spec["key"]),
                        str(spec.get("name") or spec["key"]),
                        _clamp_int(spec.get("level"), 1, 0, 10**6),
                        _clamp_int(spec.get("weight"), 0, 0, 10**9),
                    ),
                )
            row = conn.execute(
                "SELECT * FROM pools WHERE id = ?", (pool_id,)
            ).fetchone()
        return self._pool_row(row)  # type: ignore[return-value]

    async def create_pool(
        self,
        key: str,
        name: str,
        *,
        description: str = "",
        single_cost: int = 10,
        multi_cost: int | None = None,
        multi_size: int = 10,
        sort_order: int = 0,
        status: str = POOL_CLOSED,
        rarities: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """新建卡池；默认赠送 R/SR/SSR/UR 四档稀有度，默认关闭。"""
        async with self._lock:
            return await asyncio.to_thread(
                self._create_pool_sync,
                key=str(key).strip(),
                name=str(name).strip(),
                description=str(description or "").strip(),
                single_cost=_clamp_int(single_cost, 10, 0, 10**9),
                multi_cost=_as_optional_int(multi_cost),
                multi_size=_clamp_int(multi_size, 10, 1, 100),
                sort_order=_clamp_int(sort_order, 0, -(10**6), 10**6),
                status=status if status in (POOL_OPEN, POOL_CLOSED) else POOL_CLOSED,
                rarities=rarities,
            )

    def _list_pools_sync(self, only_open: bool) -> list[dict[str, Any]]:
        where = " WHERE status = 'open'" if only_open else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM pools{where} ORDER BY sort_order, id"
            ).fetchall()
        return [self._pool_row(row) for row in rows]  # type: ignore[misc]

    async def list_pools(self, *, only_open: bool = False) -> list[dict[str, Any]]:
        async with self._lock:
            return await asyncio.to_thread(self._list_pools_sync, only_open)

    def _get_pool_sync(self, ref: int | str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            if isinstance(ref, int):
                row = conn.execute(
                    "SELECT * FROM pools WHERE id = ?", (ref,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM pools WHERE key = ?", (str(ref),)
                ).fetchone()
        return self._pool_row(row)

    async def get_pool(self, ref: int | str) -> dict[str, Any] | None:
        """按 ID 或 key 取卡池。"""
        async with self._lock:
            return await asyncio.to_thread(self._get_pool_sync, ref)

    def _update_pool_sync(self, pool_id: int, fields: dict[str, Any]) -> dict | None:
        allowed = {
            "key",
            "name",
            "description",
            "status",
            "single_cost",
            "multi_cost",
            "multi_size",
            "sort_order",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self._get_pool_sync(pool_id)
        updates["updated_at"] = self._ts()
        with closing(self._connect()) as conn, conn:
            assignments = ", ".join(f"{key} = ?" for key in updates)
            params = [*updates.values(), pool_id]
            try:
                conn.execute(f"UPDATE pools SET {assignments} WHERE id = ?", params)
            except sqlite3.IntegrityError as exc:
                self._raise_unique(exc, f"卡池标识「{fields.get('key')}」已存在")
            row = conn.execute(
                "SELECT * FROM pools WHERE id = ?", (pool_id,)
            ).fetchone()
        return self._pool_row(row)

    async def update_pool(self, pool_id: int, **fields: Any) -> dict | None:
        """更新卡池字段（名称、说明、状态、价格、排序等）。"""
        async with self._lock:
            return await asyncio.to_thread(self._update_pool_sync, pool_id, fields)

    def _pool_has_instances_sync(self, conn: sqlite3.Connection, pool_id: int) -> bool:
        row = conn.execute(
            """
            SELECT 1 FROM instances
            WHERE item_id IN (SELECT id FROM items WHERE pool_id = ?)
            LIMIT 1
            """,
            (pool_id,),
        ).fetchone()
        return row is not None

    def _delete_pool_sync(self, pool_id: int) -> bool:
        with closing(self._connect()) as conn, conn:
            if self._pool_has_instances_sync(conn, pool_id):
                raise GachaStoreError(
                    "该卡池已经发出过藏品，不能删除；可以先关闭卡池。",
                    status_code=409,
                )
            cursor = conn.execute("DELETE FROM pools WHERE id = ?", (pool_id,))
            deleted = cursor.rowcount > 0
        return deleted

    async def delete_pool(self, pool_id: int) -> bool:
        """删除从未发出过藏品的卡池（稀有度与藏品级联删除）。"""
        async with self._lock:
            return await asyncio.to_thread(self._delete_pool_sync, pool_id)

    # ------------------------------------------------------------------
    # 稀有度
    # ------------------------------------------------------------------
    @staticmethod
    def _rarity_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "pool_id": row["pool_id"],
            "key": row["key"],
            "name": row["name"],
            "level": row["level"],
            "weight": row["weight"],
            # sqlite3.Row 的 in 遍历的是值，只能用 keys() 判断列名
            "item_count": row["item_count"] if "item_count" in row.keys() else None,  # noqa: SIM118
        }

    def _list_rarities_sync(self, pool_id: int) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT r.*, (SELECT COUNT(*) FROM items i WHERE i.rarity_id = r.id)
                       AS item_count
                FROM rarities r WHERE r.pool_id = ?
                ORDER BY r.level, r.id
                """,
                (pool_id,),
            ).fetchall()
        return [self._rarity_row(row) for row in rows]

    async def list_rarities(self, pool_id: int) -> list[dict[str, Any]]:
        async with self._lock:
            return await asyncio.to_thread(self._list_rarities_sync, pool_id)

    def _replace_rarities_sync(
        self, pool_id: int, specs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """整体替换稀有度：按 key 匹配更新，删除没有藏品的旧行。"""
        if not specs:
            raise GachaStoreError("至少需要一个稀有度")
        seen_keys: set[str] = set()
        normalized: list[dict[str, Any]] = []
        for spec in specs:
            key = str(spec.get("key") or "").strip()
            if not key:
                raise GachaStoreError("稀有度标识不能为空")
            if key in seen_keys:
                raise GachaStoreError(f"稀有度标识「{key}」重复")
            seen_keys.add(key)
            weight = _clamp_int(spec.get("weight"), 0, 0, 10**9)
            normalized.append(
                {
                    "key": key,
                    "name": str(spec.get("name") or key).strip(),
                    "level": _clamp_int(spec.get("level"), 1, 0, 10**6),
                    "weight": weight,
                }
            )
        if all(spec["weight"] == 0 for spec in normalized):
            raise GachaStoreError("至少一个稀有度的权重必须大于 0")
        with closing(self._connect()) as conn, conn:
            existing = {
                row["key"]: row["id"]
                for row in conn.execute(
                    "SELECT id, key FROM rarities WHERE pool_id = ?", (pool_id,)
                ).fetchall()
            }
            kept_ids = set()
            for spec in normalized:
                rarity_id = existing.get(spec["key"])
                if rarity_id is None:
                    cursor = conn.execute(
                        "INSERT INTO rarities (pool_id, key, name, level, weight)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (
                            pool_id,
                            spec["key"],
                            spec["name"],
                            spec["level"],
                            spec["weight"],
                        ),
                    )
                    kept_ids.add(cursor.lastrowid)
                else:
                    conn.execute(
                        "UPDATE rarities SET key = ?, name = ?, level = ?, weight = ?"
                        " WHERE id = ?",
                        (
                            spec["key"],
                            spec["name"],
                            spec["level"],
                            spec["weight"],
                            rarity_id,
                        ),
                    )
                    kept_ids.add(rarity_id)
            for old_key, old_id in existing.items():
                if old_id in kept_ids:
                    continue
                used = conn.execute(
                    "SELECT 1 FROM items WHERE rarity_id = ? LIMIT 1", (old_id,)
                ).fetchone()
                if used:
                    raise GachaStoreError(
                        f"稀有度「{old_key}」下已有藏品，不能删除；请先移动或删除这些藏品",
                        status_code=409,
                    )
                conn.execute("DELETE FROM rarities WHERE id = ?", (old_id,))
        return self._list_rarities_sync(pool_id)

    async def replace_rarities(
        self, pool_id: int, specs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """整体替换卡池稀有度（校验唯一、非负权重、至少一个正权重）。"""
        async with self._lock:
            return await asyncio.to_thread(self._replace_rarities_sync, pool_id, specs)

    # ------------------------------------------------------------------
    # 藏品
    # ------------------------------------------------------------------
    @staticmethod
    def _item_row(row: sqlite3.Row) -> dict[str, Any]:
        data = {
            "id": row["id"],
            "pool_id": row["pool_id"],
            "rarity_id": row["rarity_id"],
            "key": row["key"],
            "name": row["name"],
            "image": row["image"],
            "description": row["description"],
            "enabled": bool(row["enabled"]),
            "weight": row["weight"],
        }
        for extra in ("rarity_key", "rarity_name", "level", "issued"):
            if extra in row.keys():  # noqa: SIM118
                data[extra] = row[extra]
        return data

    _ITEM_SELECT = """
        SELECT i.*, r.key AS rarity_key, r.name AS rarity_name, r.level AS level,
               (SELECT COUNT(*) FROM instances x WHERE x.item_id = i.id) AS issued
        FROM items i JOIN rarities r ON r.id = i.rarity_id
    """

    def _list_items_sync(
        self,
        pool_id: int,
        *,
        enabled_only: bool,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        where = " WHERE i.pool_id = ?"
        params: list[Any] = [pool_id]
        if enabled_only:
            where += " AND i.enabled = 1"
        with closing(self._connect()) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM items i{where}", params
            ).fetchone()[0]
            total_pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, total_pages)
            rows = conn.execute(
                self._ITEM_SELECT
                + where
                + " ORDER BY r.level DESC, i.id LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [self._item_row(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    async def list_items(
        self,
        pool_id: int,
        *,
        enabled_only: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """分页列出卡池藏品（含稀有度信息与已发出数量）。"""
        page = _clamp_int(page, 1, 1, 10**9)
        size = _clamp_int(page_size, 50, 1, 200)
        async with self._lock:
            return await asyncio.to_thread(
                self._list_items_sync,
                pool_id,
                enabled_only=enabled_only,
                page=page,
                page_size=size,
            )

    def _get_item_sync(self, item_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                self._ITEM_SELECT + " WHERE i.id = ?", (item_id,)
            ).fetchone()
        return self._item_row(row) if row else None

    async def get_item(self, item_id: int) -> dict[str, Any] | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_item_sync, item_id)

    def _create_item_sync(
        self,
        pool_id: int,
        *,
        key: str,
        name: str,
        rarity_id: int,
        image: str,
        description: str,
        enabled: bool,
        weight: int | None,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            rarity = conn.execute(
                "SELECT id FROM rarities WHERE id = ? AND pool_id = ?",
                (rarity_id, pool_id),
            ).fetchone()
            if rarity is None:
                raise GachaStoreError("稀有度不存在或不属于该卡池")
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO items (pool_id, rarity_id, key, name, image,
                                       description, enabled, weight)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pool_id,
                        rarity_id,
                        key,
                        name,
                        image,
                        description,
                        1 if enabled else 0,
                        weight,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                self._raise_unique(exc, f"藏品标识「{key}」在该卡池内已存在")
            item_id = cursor.lastrowid
        return self._get_item_sync(item_id)  # type: ignore[return-value]

    async def create_item(
        self,
        pool_id: int,
        key: str,
        name: str,
        rarity_id: int,
        *,
        image: str = "",
        description: str = "",
        enabled: bool = True,
        weight: int | None = None,
    ) -> dict[str, Any]:
        """新建藏品；``weight`` 为空表示同稀有度内均分。"""
        async with self._lock:
            return await asyncio.to_thread(
                self._create_item_sync,
                pool_id,
                key=str(key).strip(),
                name=str(name).strip(),
                rarity_id=int(rarity_id),
                image=str(image or "").strip(),
                description=str(description or "").strip(),
                enabled=bool(enabled),
                weight=_as_optional_int(weight),
            )

    def _update_item_sync(self, item_id: int, fields: dict[str, Any]) -> dict | None:
        allowed = {
            "key": str,
            "name": str,
            "image": str,
            "description": str,
            "enabled": lambda v: 1 if v else 0,
            "weight": _as_optional_int,
            "rarity_id": int,
        }
        updates = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates[key] = allowed[key](value)
        if not updates:
            return self._get_item_sync(item_id)
        with closing(self._connect()) as conn, conn:
            if "rarity_id" in updates:
                row = conn.execute(
                    "SELECT pool_id FROM items WHERE id = ?", (item_id,)
                ).fetchone()
                if row is None:
                    return None
                rarity = conn.execute(
                    "SELECT id FROM rarities WHERE id = ? AND pool_id = ?",
                    (updates["rarity_id"], row["pool_id"]),
                ).fetchone()
                if rarity is None:
                    raise GachaStoreError("稀有度不存在或不属于该卡池")
            assignments = ", ".join(f"{key} = ?" for key in updates)
            try:
                conn.execute(
                    f"UPDATE items SET {assignments} WHERE id = ?",
                    [*updates.values(), item_id],
                )
            except sqlite3.IntegrityError as exc:
                self._raise_unique(
                    exc, f"藏品标识「{fields.get('key')}」在该卡池内已存在"
                )
        return self._get_item_sync(item_id)

    async def update_item(self, item_id: int, **fields: Any) -> dict | None:
        async with self._lock:
            return await asyncio.to_thread(self._update_item_sync, item_id, fields)

    def _delete_item_sync(self, item_id: int) -> bool:
        with closing(self._connect()) as conn, conn:
            issued = conn.execute(
                "SELECT 1 FROM instances WHERE item_id = ? LIMIT 1", (item_id,)
            ).fetchone()
            if issued:
                raise GachaStoreError(
                    "该藏品已经发出过，不能删除；可以先设为「不进入卡池」。",
                    status_code=409,
                )
            cursor = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            return cursor.rowcount > 0

    async def delete_item(self, item_id: int) -> bool:
        """删除从未发出的藏品；已发出的只能下架（enabled=0）。"""
        async with self._lock:
            return await asyncio.to_thread(self._delete_item_sync, item_id)

    # ------------------------------------------------------------------
    # 抽取候选
    # ------------------------------------------------------------------
    def _drawables_sync(self, pool_id: int) -> dict[int, dict[str, Any]]:
        """返回按稀有度分组的可抽藏品：{rarity_id: {rarity 数据, items: [...]}}。"""
        with closing(self._connect()) as conn:
            rarity_rows = conn.execute(
                "SELECT * FROM rarities WHERE pool_id = ? ORDER BY level, id",
                (pool_id,),
            ).fetchall()
            item_rows = conn.execute(
                "SELECT * FROM items WHERE pool_id = ? AND enabled = 1",
                (pool_id,),
            ).fetchall()
        grouped: dict[int, dict[str, Any]] = {}
        for row in rarity_rows:
            grouped[row["id"]] = {
                "id": row["id"],
                "key": row["key"],
                "name": row["name"],
                "level": row["level"],
                "weight": row["weight"],
                "items": [],
            }
        for row in item_rows:
            bucket = grouped.get(row["rarity_id"])
            if bucket is None:
                continue
            bucket["items"].append(
                {
                    "id": row["id"],
                    "key": row["key"],
                    "name": row["name"],
                    "image": row["image"],
                    "weight": row["weight"],
                }
            )
        return grouped

    async def drawables(self, pool_id: int) -> dict[int, dict[str, Any]]:
        """可抽藏品按稀有度分组（用于权重抽取与概率公示）。"""
        async with self._lock:
            return await asyncio.to_thread(self._drawables_sync, pool_id)

    # ------------------------------------------------------------------
    # 抽卡写入与支付状态
    # ------------------------------------------------------------------
    def _apply_draw_sync(
        self,
        *,
        owner_key: str,
        pool_id: int,
        picks: list[dict[str, Any]],
        cost: int,
        request_id: str,
        source: str,
        count: int,
        umo: str = "",
    ) -> dict[str, Any]:
        """一次抽卡的完整写入：draws 行 + instances 行 + NEW/重复标记。

        ``picks`` 是 ``pools.roll()`` 的输出（含稀有度信息），这里只负责落库。
        """
        moment = self._ts()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO draws (owner_key, pool_id, count, cost, request_id,
                                   payment_status, results, umo, created_at)
                VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?)
                """,
                (
                    owner_key,
                    pool_id,
                    count,
                    cost,
                    request_id,
                    PAYMENT_HELD,
                    umo,
                    moment,
                ),
            )
            draw_id = cursor.lastrowid
            results: list[dict[str, Any]] = []
            for pick in picks:
                item_id = int(pick["id"])
                owned = conn.execute(
                    "SELECT COUNT(*) FROM instances"
                    " WHERE item_id = ? AND owner_key = ?",
                    (item_id, owner_key),
                ).fetchone()[0]
                instance = conn.execute(
                    """
                    INSERT INTO instances
                           (item_id, owner_key, obtained_at, source, draw_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (item_id, owner_key, moment, source, draw_id),
                )
                results.append(
                    {
                        "instance_id": instance.lastrowid,
                        "item_id": item_id,
                        "item_key": pick.get("key", ""),
                        "name": pick.get("name", ""),
                        "image": pick.get("image", ""),
                        "rarity_key": pick.get("rarity_key", ""),
                        "rarity_name": pick.get("rarity_name", ""),
                        "level": pick.get("level", 0),
                        "new": owned == 0,
                        "copy_index": owned + 1,
                    }
                )
            conn.execute(
                "UPDATE draws SET results = ? WHERE id = ?",
                (json.dumps(results, ensure_ascii=False), draw_id),
            )
        return {
            "id": draw_id,
            "owner_key": owner_key,
            "pool_id": pool_id,
            "count": count,
            "cost": cost,
            "request_id": request_id,
            "payment_status": PAYMENT_HELD,
            "results": results,
            "umo": umo,
            "created_at": moment,
        }

    async def apply_draw(
        self,
        owner_key: str,
        pool_id: int,
        picks: list[dict[str, Any]],
        *,
        cost: int = 0,
        request_id: str = "",
        source: str = SOURCE_DRAW,
        umo: str = "",
    ) -> dict[str, Any]:
        """在单个事务内写入一次抽卡的所有持有记录。"""
        if not picks:
            raise GachaStoreError("抽取结果为空")
        async with self._lock:
            return await asyncio.to_thread(
                self._apply_draw_sync,
                owner_key=owner_key,
                pool_id=pool_id,
                picks=picks,
                cost=int(cost),
                request_id=str(request_id),
                source=source,
                count=len(picks),
                umo=str(umo or ""),
            )

    def _set_draw_payment_sync(self, draw_id: int, status: str) -> bool:
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE draws SET payment_status = ? WHERE id = ?",
                (status, draw_id),
            )
            return cursor.rowcount > 0

    async def set_draw_payment(self, draw_id: int, status: str) -> bool:
        if status not in (
            PAYMENT_HELD,
            PAYMENT_SETTLED,
            PAYMENT_COMMIT_FAILED,
            PAYMENT_REVOKED,
        ):
            raise GachaStoreError(f"未知的支付状态：{status}")
        async with self._lock:
            return await asyncio.to_thread(self._set_draw_payment_sync, draw_id, status)

    def _get_draw_sync(self, ref: int | str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            if isinstance(ref, int):
                row = conn.execute(
                    "SELECT * FROM draws WHERE id = ?", (ref,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM draws WHERE request_id = ?", (str(ref),)
                ).fetchone()
        return self._draw_row(row)

    @staticmethod
    def _draw_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "owner_key": row["owner_key"],
            "pool_id": row["pool_id"],
            "count": row["count"],
            "cost": row["cost"],
            "request_id": row["request_id"],
            "payment_status": row["payment_status"],
            "results": json.loads(row["results"] or "[]"),
            "umo": row["umo"],
            "created_at": row["created_at"],
        }

    async def get_draw(self, ref: int | str) -> dict[str, Any] | None:
        """按 ID 或 request_id 取抽卡记录。"""
        async with self._lock:
            return await asyncio.to_thread(self._get_draw_sync, ref)

    def _unresolved_draws_sync(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM draws WHERE payment_status IN (?, ?) ORDER BY id",
                (PAYMENT_HELD, PAYMENT_COMMIT_FAILED),
            ).fetchall()
        return [self._draw_row(row) for row in rows]  # type: ignore[misc]

    async def unresolved_draws(self) -> list[dict[str, Any]]:
        """支付状态为 held / commit_failed 的抽卡（对账入口）。"""
        async with self._lock:
            return await asyncio.to_thread(self._unresolved_draws_sync)

    # ------------------------------------------------------------------
    # 持有（背包 / 图鉴 / 转赠 / 回收）
    # ------------------------------------------------------------------
    _INVENTORY_SELECT = """
        SELECT x.id, x.item_id, x.owner_key, x.obtained_at, x.source, x.note,
               x.draw_id, i.name, i.key AS item_key, i.image, i.pool_id,
               r.key AS rarity_key, r.name AS rarity_name, r.level AS level
        FROM instances x
        JOIN items i ON i.id = x.item_id
        JOIN rarities r ON r.id = i.rarity_id
    """

    @staticmethod
    def _inventory_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "item_id": row["item_id"],
            "owner_key": row["owner_key"],
            "obtained_at": row["obtained_at"],
            "source": row["source"],
            "note": row["note"],
            "draw_id": row["draw_id"],
            "name": row["name"],
            "item_key": row["item_key"],
            "image": row["image"],
            "pool_id": row["pool_id"],
            "rarity_key": row["rarity_key"],
            "rarity_name": row["rarity_name"],
            "level": row["level"],
        }

    def _inventory_sync(
        self, owner_key: str, *, pool_id: int | None, page: int, page_size: int
    ) -> dict[str, Any]:
        where = " WHERE x.owner_key = ?"
        params: list[Any] = [owner_key]
        if pool_id is not None:
            where += " AND i.pool_id = ?"
            params.append(pool_id)
        with closing(self._connect()) as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM instances x"
                f" JOIN items i ON i.id = x.item_id{where}",
                params,
            ).fetchone()[0]
            total_pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, total_pages)
            rows = conn.execute(
                self._INVENTORY_SELECT
                + where
                + " ORDER BY x.id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [self._inventory_row(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    async def inventory(
        self,
        owner_key: str,
        *,
        pool_id: int | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        """按持有记录列出背包（最新的在前）。"""
        page = _clamp_int(page, 1, 1, 10**9)
        size = _clamp_int(page_size, 10, 1, 100)
        async with self._lock:
            return await asyncio.to_thread(
                self._inventory_sync,
                owner_key,
                pool_id=pool_id,
                page=page,
                page_size=size,
            )

    def _get_instance_sync(self, instance_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                self._INVENTORY_SELECT + " WHERE x.id = ?", (instance_id,)
            ).fetchone()
        return self._inventory_row(row) if row else None

    async def get_instance(self, instance_id: int) -> dict[str, Any] | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_instance_sync, instance_id)

    def _owned_counts_sync(
        self, owner_key: str, pool_id: int | None = None
    ) -> dict[int, int]:
        where = " WHERE x.owner_key = ?"
        params: list[Any] = [owner_key]
        if pool_id is not None:
            where += " AND i.pool_id = ?"
            params.append(pool_id)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT x.item_id, COUNT(*) AS n FROM instances x"
                " JOIN items i ON i.id = x.item_id"
                f"{where} GROUP BY x.item_id",
                params,
            ).fetchall()
        return {row["item_id"]: row["n"] for row in rows}

    async def owned_counts(
        self, owner_key: str, *, pool_id: int | None = None
    ) -> dict[int, int]:
        """某个用户对各藏品的持有数量（图鉴 / NEW 判定）。"""
        async with self._lock:
            return await asyncio.to_thread(self._owned_counts_sync, owner_key, pool_id)

    def _collection_sync(
        self, pool_id: int, owner_key: str | None
    ) -> dict[str, Any]:
        """图鉴：卡池内全部藏品的稀有度、权重与（可选）某人持有数。"""
        with closing(self._connect()) as conn:
            item_rows = conn.execute(
                self._ITEM_SELECT
                + " WHERE i.pool_id = ? ORDER BY r.level DESC, i.id",
                (pool_id,),
            ).fetchall()
            owned: dict[int, int] = {}
            if owner_key:
                owned = self._owned_counts_sync(owner_key, pool_id)
        items = []
        for row in item_rows:
            data = self._item_row(row)
            data["owned"] = owned.get(data["id"], 0)
            items.append(data)
        return {"items": items}

    async def collection(
        self, pool_id: int, owner_key: str | None = None
    ) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(self._collection_sync, pool_id, owner_key)

    def _transfer_sync(
        self, instance_id: int, from_key: str, to_key: str
    ) -> dict[str, Any]:
        moment = self._ts()
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM instances WHERE id = ?", (instance_id,)
            ).fetchone()
            if row is None:
                raise GachaStoreError("藏品编号不存在", status_code=404)
            if row["owner_key"] != from_key:
                raise GachaStoreError("该藏品不在你的背包里", status_code=403)
            conn.execute(
                "UPDATE instances SET owner_key = ?, note = ? WHERE id = ?",
                (to_key, f"转赠自 {from_key}", instance_id),
            )
            conn.execute(
                """
                INSERT INTO gifts (instance_id, item_id, from_key, to_key, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (instance_id, row["item_id"], from_key, to_key, moment),
            )
        return self._get_instance_sync(instance_id)  # type: ignore[return-value]

    async def transfer_instance(
        self, instance_id: int, from_key: str, to_key: str
    ) -> dict[str, Any]:
        """转赠一份藏品：换主并记录 gifts 历史。"""
        if from_key == to_key:
            raise GachaStoreError("不能转赠给自己")
        async with self._lock:
            return await asyncio.to_thread(
                self._transfer_sync, instance_id, from_key, to_key
            )

    def _revoke_owned_sync(self, draw_id: int) -> list[dict[str, Any]]:
        """收回一次抽卡所得中仍由原主人持有的部分（对账用），返回收回明细。

        抽卡后已转赠给他人的藏品不受影响。
        """
        with closing(self._connect()) as conn, conn:
            draw = conn.execute(
                "SELECT owner_key FROM draws WHERE id = ?", (draw_id,)
            ).fetchone()
            if draw is None:
                return []
            rows = conn.execute(
                """
                SELECT x.id, i.name FROM instances x
                JOIN items i ON i.id = x.item_id
                WHERE x.draw_id = ? AND x.owner_key = ?
                """,
                (draw_id, draw["owner_key"]),
            ).fetchall()
            revoked = []
            for row in rows:
                cursor = conn.execute(
                    "DELETE FROM instances WHERE id = ?", (row["id"],)
                )
                if cursor.rowcount:
                    revoked.append(
                        {
                            "instance_id": row["id"],
                            "owner_key": draw["owner_key"],
                            "name": row["name"],
                        }
                    )
            conn.execute(
                "UPDATE draws SET payment_status = ? WHERE id = ?",
                (PAYMENT_REVOKED, draw_id),
            )
        return revoked

    async def revoke_owned(self, draw_id: int) -> list[dict[str, Any]]:
        """收回支付未完成的抽卡所得；只有仍由原主人持有的部分会被收回。"""
        async with self._lock:
            return await asyncio.to_thread(self._revoke_owned_sync, draw_id)

    def _grant_sync(
        self, owner_key: str, item_id: int, count: int, *, note: str = ""
    ) -> list[int]:
        """管理员发放：直接写入 ``count`` 条持有记录，返回实例编号列表。"""
        moment = self._ts()
        with closing(self._connect()) as conn, conn:
            item = conn.execute(
                "SELECT id FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            if item is None:
                raise GachaStoreError("藏品不存在", status_code=404)
            ids = []
            for _ in range(max(1, count)):
                cursor = conn.execute(
                    """
                    INSERT INTO instances
                           (item_id, owner_key, obtained_at, source, note)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (item_id, owner_key, moment, SOURCE_GRANT, note),
                )
                ids.append(cursor.lastrowid)
        return ids

    async def grant(
        self, owner_key: str, item_id: int, count: int = 1, *, note: str = ""
    ) -> list[int]:
        """管理员按藏品发放若干份（不走抽卡与积分）。"""
        count = _clamp_int(count, 1, 1, 1000)
        async with self._lock:
            return await asyncio.to_thread(
                self._grant_sync, owner_key, item_id, count, note=str(note or "")
            )

    def _revoke_instance_sync(self, instance_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                self._INVENTORY_SELECT + " WHERE x.id = ?", (instance_id,)
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM instances WHERE id = ?", (instance_id,))
        return self._inventory_row(row)

    async def revoke_instance(self, instance_id: int) -> dict[str, Any] | None:
        """管理员回收一份持有记录。"""
        async with self._lock:
            return await asyncio.to_thread(self._revoke_instance_sync, instance_id)

    def _clear_user_sync(self, owner_key: str) -> int:
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM instances WHERE owner_key = ?", (owner_key,)
            )
            return max(0, cursor.rowcount)

    async def clear_user(self, owner_key: str) -> int:
        """清空某个用户的全部藏品，返回删除数量。"""
        async with self._lock:
            return await asyncio.to_thread(self._clear_user_sync, owner_key)

    # ------------------------------------------------------------------
    # 抽卡记录
    # ------------------------------------------------------------------
    def _recent_draws_sync(
        self, owner_key: str | None, *, limit: int
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if owner_key:
                rows = conn.execute(
                    "SELECT * FROM draws WHERE owner_key = ?"
                    " ORDER BY id DESC LIMIT ?",
                    (owner_key, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM draws ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._draw_row(row) for row in rows]  # type: ignore[misc]

    async def recent_draws(
        self, owner_key: str | None = None, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """最近的抽卡记录（指定用户或全部）。"""
        limit = _clamp_int(limit, 10, 1, 100)
        async with self._lock:
            return await asyncio.to_thread(
                self._recent_draws_sync, owner_key, limit=limit
            )

    def _draw_stats_sync(self, owner_key: str) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            totals = conn.execute(
                """
                SELECT COUNT(*) AS draws, COALESCE(SUM(count), 0) AS cards,
                       COALESCE(SUM(cost), 0) AS spent
                FROM draws WHERE owner_key = ? AND payment_status = 'settled'
                """,
                (owner_key,),
            ).fetchone()
            gifts_sent = conn.execute(
                "SELECT COUNT(*) FROM gifts WHERE from_key = ?", (owner_key,)
            ).fetchone()[0]
            gifts_received = conn.execute(
                "SELECT COUNT(*) FROM gifts WHERE to_key = ?", (owner_key,)
            ).fetchone()[0]
        return {
            "draws": totals["draws"],
            "cards": totals["cards"],
            "spent": totals["spent"],
            "gifts_sent": gifts_sent,
            "gifts_received": gifts_received,
        }

    async def draw_stats(self, owner_key: str) -> dict[str, Any]:
        """某用户的抽卡统计（只统计已结算的消耗）。"""
        async with self._lock:
            return await asyncio.to_thread(self._draw_stats_sync, owner_key)

    # ------------------------------------------------------------------
    # 转赠历史
    # ------------------------------------------------------------------
    def _list_gifts_sync(
        self, owner_key: str | None, *, limit: int
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if owner_key:
                rows = conn.execute(
                    """
                    SELECT g.*, i.name FROM gifts g
                    JOIN items i ON i.id = g.item_id
                    WHERE g.from_key = ? OR g.to_key = ?
                    ORDER BY g.id DESC LIMIT ?
                    """,
                    (owner_key, owner_key, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT g.*, i.name FROM gifts g
                    JOIN items i ON i.id = g.item_id
                    ORDER BY g.id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [
            {
                "id": row["id"],
                "instance_id": row["instance_id"],
                "item_id": row["item_id"],
                "item_name": row["name"],
                "from_key": row["from_key"],
                "to_key": row["to_key"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    async def list_gifts(
        self, owner_key: str | None = None, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """转赠历史（指定用户则包含送出与收到）。"""
        limit = _clamp_int(limit, 10, 1, 100)
        async with self._lock:
            return await asyncio.to_thread(
                self._list_gifts_sync, owner_key, limit=limit
            )

    # ------------------------------------------------------------------
    # 禁抽名单
    # ------------------------------------------------------------------
    def _set_block_sync(
        self, owner_key: str, blocked: bool, reason: str
    ) -> None:
        moment = self._ts()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO blocks (owner_key, blocked, reason, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(owner_key) DO UPDATE SET
                    blocked = excluded.blocked,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (owner_key, 1 if blocked else 0, reason, moment),
            )

    async def set_block(self, owner_key: str, blocked: bool, reason: str = "") -> None:
        """加入 / 解除禁抽名单。"""
        async with self._lock:
            await asyncio.to_thread(
                self._set_block_sync, owner_key, bool(blocked), str(reason or "")
            )

    def _blocks_sync(self, *, only_blocked: bool) -> list[dict[str, Any]]:
        where = " WHERE blocked = 1" if only_blocked else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM blocks" + where + " ORDER BY updated_at DESC"
            ).fetchall()
        return [
            {
                "owner_key": row["owner_key"],
                "blocked": bool(row["blocked"]),
                "reason": row["reason"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def blocks(self, *, only_blocked: bool = True) -> list[dict[str, Any]]:
        async with self._lock:
            return await asyncio.to_thread(self._blocks_sync, only_blocked=only_blocked)

    def _is_blocked_sync(self, owner_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM blocks WHERE owner_key = ?", (owner_key,)
            ).fetchone()
        if row is None or not row["blocked"]:
            return None
        return {
            "owner_key": row["owner_key"],
            "reason": row["reason"],
            "updated_at": row["updated_at"],
        }

    async def is_blocked(self, owner_key: str) -> dict[str, Any] | None:
        """返回禁抽信息；未禁用时返回 ``None``。"""
        async with self._lock:
            return await asyncio.to_thread(self._is_blocked_sync, owner_key)

    # ------------------------------------------------------------------
    # 用户搜索（面板用）
    # ------------------------------------------------------------------
    def _search_users_sync(
        self, keyword: str, *, limit: int
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if keyword:
                pattern = f"%{keyword}%"
                rows = conn.execute(
                    """
                    SELECT owner_key,
                           (SELECT COUNT(*) FROM instances x2
                            WHERE x2.owner_key = instances.owner_key) AS cards,
                           MAX(id) AS last_id
                    FROM instances WHERE owner_key LIKE ?
                    GROUP BY owner_key ORDER BY last_id DESC LIMIT ?
                    """,
                    (pattern, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT owner_key,
                           (SELECT COUNT(*) FROM instances x2
                            WHERE x2.owner_key = instances.owner_key) AS cards,
                           MAX(id) AS last_id
                    FROM instances
                    GROUP BY owner_key ORDER BY last_id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            blocked_map = {
                row["owner_key"]: row["blocked"]
                for row in conn.execute("SELECT owner_key, blocked FROM blocks")
            }
        return [
            {
                "owner_key": row["owner_key"],
                "cards": row["cards"],
                "blocked": bool(blocked_map.get(row["owner_key"], 0)),
            }
            for row in rows
        ]

    async def search_users(self, keyword: str = "", *, limit: int = 20) -> list[dict]:
        """搜索有持有记录或禁抽记录的用户（面板按 QQ 管理）。"""
        limit = _clamp_int(limit, 20, 1, 100)
        async with self._lock:
            users = await asyncio.to_thread(
                self._search_users_sync,
                str(keyword or "").strip(),
                limit=limit,
            )
            if not keyword:
                for entry in await asyncio.to_thread(
                    self._blocks_sync, only_blocked=True
                ):
                    if all(u["owner_key"] != entry["owner_key"] for u in users):
                        users.append(
                            {
                                "owner_key": entry["owner_key"],
                                "cards": 0,
                                "blocked": True,
                            }
                        )
            return users

    def _user_detail_sync(self, owner_key: str) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            cards = conn.execute(
                "SELECT COUNT(*) FROM instances WHERE owner_key = ?", (owner_key,)
            ).fetchone()[0]
            draws = conn.execute(
                "SELECT COUNT(*) FROM draws WHERE owner_key = ?", (owner_key,)
            ).fetchone()[0]
        stats = self._draw_stats_sync(owner_key)
        return {
            "owner_key": owner_key,
            "cards": cards,
            "draws": draws,
            "stats": stats,
            "block": self._is_blocked_sync(owner_key),
        }

    async def user_detail(self, owner_key: str) -> dict[str, Any]:
        """面板按 QQ 管理的用户概览（数量、统计、禁抽状态）。"""
        async with self._lock:
            return await asyncio.to_thread(self._user_detail_sync, owner_key)

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------
    def counts_sync(self) -> dict[str, int]:
        with closing(self._connect()) as conn:
            result = {}
            for table in ("pools", "rarities", "items", "instances", "draws", "gifts"):
                result[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
            return result

    async def counts(self) -> dict[str, int]:
        """各表行数（自检与测试用）。"""
        async with self._lock:
            return await asyncio.to_thread(self.counts_sync)

    async def healthcheck(self) -> bool:
        """建表并做一次读写探测，返回是否可用。"""
        try:
            async with self._lock:
                await asyncio.to_thread(self._touch_sync)
            return True
        except Exception:
            logger.exception("抽卡：数据目录不可写。")
            return False

    def _touch_sync(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("SELECT COUNT(*) FROM pools").fetchone()
