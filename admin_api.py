"""收藏集抽卡后台管理接口（供「积分中心」面板调用）。

依赖方向：积分插件 → 本接口（运行时可选能力）。抽卡插件实例把
:class:`GachaAdminAPI` 挂在 ``gacha_admin_api`` 属性上；积分面板只依赖
``ADMIN_API_VERSION``、方法签名与 :class:`GachaAdminError` 的
``status_code`` 约定，不导入抽卡插件的任何代码。

约定：

- 业务错误抛 :class:`GachaAdminError`（``ValueError`` 子类），
  ``status_code`` 供 Web 层映射（默认 400，不存在 404，状态冲突 409）；
- 卡池导入的图片统一复制到 ``images/<卡池key>/<藏品key>.<扩展名>``；
- 待导入目录位于 ``packs/<目录名>/``，可选 ``pack.json`` 描述稀有度与藏品。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import shutil
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from astrbot.api import logger

try:  # 正常安装时，AstrBot 以 data.plugins.<插件名>.admin_api 的方式导入
    from .imaging import PillowUnavailable, compress_bytes
    from .pools import (
        GachaValidationError,
        validate_item_payload,
        validate_key,
        validate_pool_payload,
        validate_rarity_payloads,
    )
    from .store import POOL_CLOSED
except ImportError:  # pragma: no cover - 以顶层模块加载时（单元测试）
    from imaging import (  # type: ignore[no-redef]
        PillowUnavailable,
        compress_bytes,
    )
    from pools import (  # type: ignore[no-redef]
        GachaValidationError,
        validate_item_payload,
        validate_key,
        validate_pool_payload,
        validate_rarity_payloads,
    )
    from store import POOL_CLOSED  # type: ignore[no-redef]

ADMIN_API_VERSION = 1
"""管理接口版本；积分面板据此判断兼容性。"""

MAX_PAGE_SIZE = 100

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
PACKS_DIR_NAME = "packs"
IMAGES_DIR_NAME = "images"
PACK_MANIFEST = "pack.json"

MAX_ZIP_BYTES = 512 * 1024 * 1024
"""zip 上传的大小上限（压缩后）。"""
MAX_ZIP_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
"""zip 解压后的总大小上限（防压缩炸弹）。"""
MAX_ZIP_DEPTH = 8
"""zip 内条目允许的最大目录深度。"""

# 素材包常见的「套装名_image.png」命名：导入时去掉尾部 _image 后缀
ITEM_STEM_SUFFIX_RE = re.compile(r"_image$", re.IGNORECASE)


def _clean_stem(stem: str) -> str:
    """文件名主干去掉尾部 ``_image`` 后缀，作为藏品标识与名称。"""
    cleaned = ITEM_STEM_SUFFIX_RE.sub("", stem).strip()
    return cleaned or stem.strip()


def _safe_pack_name(name: str) -> str:
    """把 zip 文件名 / 顶层目录名整理成安全的待导入包目录名。"""
    text = str(name or "").strip().replace("\\", "/").split("/")[-1].strip(". ")
    return text[:64]


class GachaAdminError(ValueError):
    """管理接口的业务错误；``status_code`` 供 Web 层映射。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class GachaAdminAPI:
    """收藏集抽卡的后台管理能力，全部以插件实例为操作入口。"""

    ADMIN_API_VERSION = ADMIN_API_VERSION
    """版本握手字段；积分面板读取它判断兼容性。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    @property
    def store(self) -> Any:
        return self._plugin.store

    @property
    def data_dir(self) -> Path:
        return Path(self._plugin.data_dir)

    # ------------------------------------------------------------------
    # 概览
    # ------------------------------------------------------------------
    async def status(self) -> dict[str, Any]:
        counts = await self.store.counts()
        pools = await self.store.list_pools()
        blocks = await self.store.blocks(only_blocked=True)
        return {
            "pools": counts.get("pools", 0),
            "open_pools": sum(
                1 for pool in pools if pool["status"] == "open"
            ),
            "items": counts.get("items", 0),
            "instances": counts.get("instances", 0),
            "draws": counts.get("draws", 0),
            "gifts": counts.get("gifts", 0),
            "blocked_users": len(blocks),
            "packs": len(self._discover_packs()),
        }

    # ------------------------------------------------------------------
    # 卡池
    # ------------------------------------------------------------------
    async def list_pools(self) -> list[dict[str, Any]]:
        pools = await self.store.list_pools()
        result = []
        for pool in pools:
            data = dict(pool)
            items = await self.store.list_items(pool["id"], page_size=1)
            data["item_count"] = items["total"]
            rarities = await self.store.list_rarities(pool["id"])
            data["rarities"] = [
                {key: rarity[key] for key in ("key", "name", "level", "weight")}
                for rarity in rarities
            ]
            result.append(data)
        return result

    async def get_pool(self, pool_id: int) -> dict[str, Any]:
        pool = await self.store.get_pool(int(pool_id))
        if pool is None:
            raise GachaAdminError("卡池不存在", status_code=404)
        return pool

    async def create_pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            fields = validate_pool_payload(payload or {})
            return await self.store.create_pool(
                fields["key"],
                fields["name"],
                description=fields.get("description", ""),
                single_cost=fields.get("single_cost", 10),
                sort_order=fields.get("sort_order", 0),
                status=fields.get("status", POOL_CLOSED),
            )
        except Exception as exc:
            raise self._wrap(exc) from exc

    async def update_pool(self, pool_id: int, payload: dict[str, Any]) -> dict:
        await self.get_pool(pool_id)
        try:
            fields = validate_pool_payload(payload or {}, partial=True)
            updated = await self.store.update_pool(int(pool_id), **fields)
        except Exception as exc:
            raise self._wrap(exc) from exc
        if updated is None:
            raise GachaAdminError("卡池不存在", status_code=404)
        return updated

    async def delete_pool(self, pool_id: int) -> dict[str, Any]:
        await self.get_pool(pool_id)
        try:
            deleted = await self.store.delete_pool(int(pool_id))
        except Exception as exc:
            raise self._wrap(exc) from exc
        return {"deleted": bool(deleted)}

    # ------------------------------------------------------------------
    # 稀有度
    # ------------------------------------------------------------------
    async def list_rarities(self, pool_id: int) -> list[dict[str, Any]]:
        await self.get_pool(pool_id)
        return await self.store.list_rarities(int(pool_id))

    async def replace_rarities(
        self, pool_id: int, payload: Any
    ) -> list[dict[str, Any]]:
        await self.get_pool(pool_id)
        try:
            specs = validate_rarity_payloads(payload)
            return await self.store.replace_rarities(int(pool_id), specs)
        except Exception as exc:
            raise self._wrap(exc) from exc

    # ------------------------------------------------------------------
    # 藏品
    # ------------------------------------------------------------------
    async def list_items(
        self,
        pool_id: int,
        *,
        page: int = 1,
        page_size: int = 50,
        enabled_only: bool = False,
    ) -> dict[str, Any]:
        await self.get_pool(pool_id)
        return await self.store.list_items(
            int(pool_id),
            enabled_only=bool(enabled_only),
            page=max(1, int(page or 1)),
            page_size=min(MAX_PAGE_SIZE, max(1, int(page_size or 50))),
        )

    async def get_item(self, item_id: int) -> dict[str, Any]:
        item = await self.store.get_item(int(item_id))
        if item is None:
            raise GachaAdminError("藏品不存在", status_code=404)
        return item

    async def create_item(
        self, pool_id: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        await self.get_pool(pool_id)
        try:
            fields = validate_item_payload(payload or {})
            return await self.store.create_item(
                int(pool_id),
                fields["key"],
                fields["name"],
                fields["rarity_id"],
                image=fields.get("image", ""),
                description=fields.get("description", ""),
                enabled=fields.get("enabled", True),
                weight=fields.get("weight"),
            )
        except Exception as exc:
            raise self._wrap(exc) from exc

    async def update_item(self, item_id: int, payload: dict[str, Any]) -> dict:
        await self.get_item(item_id)
        try:
            fields = validate_item_payload(payload or {}, partial=True)
            updated = await self.store.update_item(int(item_id), **fields)
        except Exception as exc:
            raise self._wrap(exc) from exc
        if updated is None:
            raise GachaAdminError("藏品不存在", status_code=404)
        return updated

    async def delete_item(self, item_id: int) -> dict[str, Any]:
        await self.get_item(item_id)
        try:
            deleted = await self.store.delete_item(int(item_id))
        except Exception as exc:
            raise self._wrap(exc) from exc
        return {"deleted": bool(deleted)}

    # ------------------------------------------------------------------
    # 图片
    # ------------------------------------------------------------------
    def _images_dir(self, pool_key: str) -> Path:
        return self.data_dir / IMAGES_DIR_NAME / pool_key

    async def image_file(self, item_id: int) -> Path:
        """返回藏品的本地图片路径；没有可用图片时抛 404。"""
        item = await self.get_item(item_id)
        image = str(item.get("image") or "").strip()
        if not image or image.lower().startswith(("http://", "https://")):
            raise GachaAdminError("该藏品没有可用的本地图片", status_code=404)
        candidate = Path(image)
        if not candidate.is_file():
            candidate = self.data_dir / image
        if not candidate.is_file():
            raise GachaAdminError("藏品图片文件已丢失", status_code=404)
        return candidate

    async def save_item_image(
        self, item_id: int, filename: str, data: bytes
    ) -> dict[str, Any]:
        """保存上传的图片到 ``images/<pool>/<item>.<ext>`` 并回填藏品字段。

        图片会先压缩（扩展名可能变化，如 png → jpg）；缺少 Pillow 时原样保存。
        """
        item = await self.get_item(item_id)
        pool = await self.get_pool(item["pool_id"])
        suffix = Path(filename or "").suffix.lower()
        if suffix not in IMAGE_EXTENSIONS:
            raise GachaAdminError(
                "只支持 " + "、".join(IMAGE_EXTENSIONS) + " 格式的图片"
            )
        with contextlib.suppress(PillowUnavailable):
            data, suffix = compress_bytes(data, suffix)
        target_dir = self._images_dir(pool["key"])
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{item['key']}{suffix}"
        target.write_bytes(data)
        image_field = f"{IMAGES_DIR_NAME}/{pool['key']}/{target.name}"
        updated = await self.store.update_item(item["id"], image=image_field)
        return {"image": image_field, "item": updated}

    async def upload_pool_image(
        self, pool_id: int, filename: str, data: bytes
    ) -> dict[str, Any]:
        """面板上传：按文件名建档（key=文件名主干），归入最低稀有度。

        图片会先压缩（扩展名可能变化）；缺少 Pillow 时原样保存。
        """
        pool = await self.get_pool(pool_id)
        suffix = Path(filename or "").suffix.lower()
        if suffix not in IMAGE_EXTENSIONS:
            raise GachaAdminError(
                "只支持 " + "、".join(IMAGE_EXTENSIONS) + " 格式的图片"
            )
        with contextlib.suppress(PillowUnavailable):
            data, suffix = compress_bytes(data, suffix)
        stem = _clean_stem(Path(filename or "").stem.strip())
        try:
            key = validate_key(stem, "藏品标识")
        except GachaValidationError as exc:
            raise GachaAdminError(str(exc), status_code=400) from exc
        existing = await self.store.list_items(pool["id"], page_size=MAX_PAGE_SIZE)
        if any(item["key"] == key for item in existing["items"]):
            raise GachaAdminError(
                f"藏品标识「{key}」在该卡池内已存在", status_code=409
            )
        rarities = await self.store.list_rarities(pool["id"])
        if not rarities:
            raise GachaAdminError("该卡池还没有稀有度，请先配置", status_code=409)
        lowest = min(rarities, key=lambda rarity: int(rarity["level"]))
        target_dir = self._images_dir(pool["key"])
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{key}{suffix}"
        target.write_bytes(data)
        image_field = f"{IMAGES_DIR_NAME}/{pool['key']}/{target.name}"
        item = await self.store.create_item(
            pool["id"], key, stem, lowest["id"], image=image_field
        )
        return {"item": item, "image": image_field}

    # ------------------------------------------------------------------
    # 图片压缩（发送走 base64，大原图会显著拖慢抽卡发图）
    # ------------------------------------------------------------------
    async def compress_all_images(self) -> dict[str, Any]:
        """压缩库内全部藏品图片（数据迁移），返回统计。

        只处理 ``images/`` 相对路径的本地图片；URL 与缺失文件跳过；
        扩展名变化时更新藏品字段并删除旧文件。
        """
        items: list[dict[str, Any]] = []
        for pool in await self.store.list_pools():
            page = 1
            while True:
                data = await self.store.list_items(
                    pool["id"], page=page, page_size=100
                )
                items.extend(data["items"])
                if page >= int(data["total_pages"]):
                    break
                page += 1
        try:
            plans, stats = await asyncio.to_thread(self._plan_compressions, items)
        except PillowUnavailable as exc:
            raise GachaAdminError(
                f"运行环境缺少 Pillow，无法压缩图片：{exc}", status_code=500
            ) from exc
        for item_id, new_rel, _saved in plans:
            await self.store.update_item(item_id, image=new_rel)
        return {**stats, "updated": len(plans)}

    def _plan_compressions(
        self, items: list[dict[str, Any]]
    ) -> tuple[list[tuple[int, str, int]], dict[str, int]]:
        """逐张压缩并落盘，返回 ``[(藏品ID, 新相对路径, 释放字节), ...]`` 与统计。"""
        stats: dict[str, int] = {
            "compressed": 0,
            "skipped": 0,
            "missing": 0,
            "saved_bytes": 0,
        }
        plans: list[tuple[int, str, int]] = []
        prefix = f"{IMAGES_DIR_NAME}/"
        for item in items:
            image = str(item.get("image") or "").strip()
            if not image or image.lower().startswith(("http://", "https://")):
                continue
            if not image.startswith(prefix):
                stats["skipped"] += 1
                continue
            path = self.data_dir / image
            if not path.is_file():
                stats["missing"] += 1
                continue
            data = path.read_bytes()
            try:
                new_data, suffix = compress_bytes(data, path.suffix)
            except PillowUnavailable:
                raise
            except Exception:
                stats["skipped"] += 1
                continue
            if suffix == path.suffix.lower() and len(new_data) == len(data):
                stats["skipped"] += 1
                continue
            new_rel = f"{image.rsplit('/', 1)[0]}/{path.stem}{suffix}"
            (self.data_dir / new_rel).write_bytes(new_data)
            if suffix != path.suffix.lower():
                with contextlib.suppress(OSError):
                    path.unlink()
            saved = len(data) - len(new_data)
            stats["compressed"] += 1
            stats["saved_bytes"] += max(0, saved)
            plans.append((int(item["id"]), new_rel, saved))
        return plans, stats

    # ------------------------------------------------------------------
    # 目录导入（引擎与内容分离：图片包放到 packs/<目录>/ 即可被发现）
    # ------------------------------------------------------------------
    def _packs_root(self) -> Path:
        return self.data_dir / PACKS_DIR_NAME

    def _discover_packs(self) -> list[dict[str, Any]]:
        root = self._packs_root()
        if not root.is_dir():
            return []
        packs = []
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            images = [
                path
                for path in entry.rglob("*")
                if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
            ]
            manifest_path = entry / PACK_MANIFEST
            manifest: dict[str, Any] = {}
            if manifest_path.is_file():
                try:
                    loaded = json.loads(
                        manifest_path.read_text(encoding="utf-8")
                    )
                    if isinstance(loaded, dict):
                        manifest = loaded
                except (OSError, json.JSONDecodeError):
                    logger.warning("抽卡：读取 pack.json 失败：%s", manifest_path)
            packs.append(
                {
                    "name": entry.name,
                    "images": len(images),
                    "has_manifest": bool(manifest),
                    "manifest_name": str(manifest.get("name") or ""),
                    "declared_items": len(manifest.get("items") or []),
                }
            )
        return packs

    async def list_packs(self) -> list[dict[str, Any]]:
        """发现待导入的图片目录。"""
        return self._discover_packs()

    def _load_pack_manifest(self, pack_name: str) -> tuple[Path, dict[str, Any]]:
        safe = Path(pack_name).name  # 拒绝路径穿越
        pack_dir = self._packs_root() / safe
        if not pack_dir.is_dir():
            raise GachaAdminError(f"待导入目录「{pack_name}」不存在", status_code=404)
        manifest_path = pack_dir / PACK_MANIFEST
        manifest: dict[str, Any] = {}
        if manifest_path.is_file():
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest = loaded
            except (OSError, json.JSONDecodeError) as exc:
                raise GachaAdminError(
                    f"pack.json 解析失败：{exc}", status_code=400
                ) from exc
        return pack_dir, manifest

    async def import_pack(
        self, pack_name: str, *, pool_key: str | None = None
    ) -> dict[str, Any]:
        """把 ``packs/<目录名>/`` 导入为一个默认关闭的新卡池。

        无 ``pack.json`` 时（默认最低稀有度）：

        - 包根的散图：每张图一个藏品，标识取文件名主干（去掉 ``_image`` 后缀）；
        - 含图片的子目录：每个目录一个藏品，标识取目录名，图片取目录内
          文件名排序第一张（子目录里多余图片忽略，可在面板里补传）；
        - 只含子目录、不含直接图片的中间包装目录自动跳过。

        有 ``pack.json`` 时按清单建稀有度与藏品（清单里的文件必须存在）。
        """
        pack_dir, manifest = self._load_pack_manifest(pack_name)
        pool_key = (pool_key or manifest.get("key") or pack_dir.name).strip()
        pool_name = str(manifest.get("name") or pack_dir.name).strip()
        description = str(manifest.get("description") or "").strip()
        try:
            pool = await self.store.create_pool(
                pool_key,
                pool_name,
                description=description,
                single_cost=int(manifest.get("single_cost") or 10),
                sort_order=int(manifest.get("sort_order") or 0),
                status=POOL_CLOSED,
                rarities=manifest.get("rarities") or None,
            )
        except Exception as exc:
            raise self._wrap(exc) from exc

        rarities = {
            rarity["key"]: rarity["id"]
            for rarity in await self.store.list_rarities(pool["id"])
        }
        levels = {
            rarity["key"]: rarity
            for rarity in await self.store.list_rarities(pool["id"])
        }
        lowest_key = min(
            levels.values(), key=lambda rarity: int(rarity["level"])
        )["key"]
        default_rarity_id = rarities[lowest_key]

        declared = manifest.get("items")
        created: list[dict[str, Any]] = []
        skipped: list[str] = []
        if isinstance(declared, list) and declared:
            available = {
                path.name.lower(): path
                for path in pack_dir.iterdir()
                if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
            }
            for entry in declared:
                if not isinstance(entry, dict):
                    continue
                file_name = str(entry.get("file") or "").strip()
                key = str(entry.get("key") or "").strip()
                name = str(entry.get("name") or "").strip()
                if not key or not name:
                    skipped.append(file_name or key or "?")
                    continue
                rarity_id = rarities.get(str(entry.get("rarity") or ""))
                if rarity_id is None:
                    rarity_id = default_rarity_id
                source = available.get(file_name.lower()) if file_name else None
                image_field = ""
                if source is not None:
                    image_field = self._copy_pack_image(
                        source, pool["key"], key
                    )
                item = await self.store.create_item(
                    pool["id"],
                    key,
                    name,
                    rarity_id,
                    image=image_field,
                    description=str(entry.get("description") or "").strip(),
                    enabled=True,
                    weight=entry.get("weight"),
                )
                created.append(item)
        else:
            targets: list[tuple[str, Path]] = []
            # 包根散图：每图一个藏品
            for path in sorted(pack_dir.iterdir()):
                if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
                    continue
                stem = _clean_stem(path.stem)
                if stem:
                    targets.append((stem, path))
                else:
                    skipped.append(path.name)
            # 含图子目录：每目录一个藏品（递归吸收多余的顶层包装目录）
            for sub in sorted(p for p in pack_dir.iterdir() if p.is_dir()):
                for directory, images in self._image_dirs(sub):
                    stem = _clean_stem(directory.name)
                    if stem and images:
                        targets.append((stem, images[0]))
                    elif not stem:
                        skipped.append(directory.name)
            for stem, source in targets:
                unique_key = stem
                serial = 2
                while any(item["key"] == unique_key for item in created):
                    unique_key = f"{stem}-{serial}"
                    serial += 1
                image_field = self._copy_pack_image(source, pool["key"], unique_key)
                item = await self.store.create_item(
                    pool["id"],
                    unique_key,
                    stem,
                    default_rarity_id,
                    image=image_field,
                )
                created.append(item)

        # 导入完成后清理包目录：图片已复制到 images/，源文件不再占用空间；
        # 导入中途失败时不会走到这里，包目录保留以便修复后重试。
        cleaned = self._cleanup_pack_dir(pack_dir)
        result = {
            "pool": pool,
            "created": len(created),
            "pool_items": created,
            "skipped": skipped,
            "packs": self._discover_packs(),
        }
        if cleaned is not None:
            result["cleaned"] = cleaned
        return result

    @staticmethod
    def _cleanup_pack_dir(pack_dir: Path) -> dict[str, int] | None:
        """删除已导入的待导入包目录，返回清理的文件数与字节数。"""
        if not pack_dir.is_dir():
            return None
        removed_files = 0
        removed_bytes = 0
        for path in pack_dir.rglob("*"):
            if path.is_file():
                removed_files += 1
                with contextlib.suppress(OSError):
                    removed_bytes += path.stat().st_size
        shutil.rmtree(pack_dir, ignore_errors=True)
        if pack_dir.exists():
            logger.warning("抽卡：导入后清理包目录失败：%s", pack_dir)
            return None
        return {"removed_files": removed_files, "bytes": removed_bytes}

    @staticmethod
    def _image_dirs(directory: Path) -> list[tuple[Path, list[Path]]]:
        """递归找出目录树里每个**直接**含图片的目录及其图片列表。

        只含子目录的包装目录（如「闪耀/闪耀/」）不会产出藏品，
        真正装图的叶子目录各自成为一个藏品。
        """
        direct = sorted(
            path
            for path in directory.iterdir()
            if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
        )
        found: list[tuple[Path, list[Path]]] = []
        if direct:
            found.append((directory, direct))
        for sub in sorted(p for p in directory.iterdir() if p.is_dir()):
            found.extend(GachaAdminAPI._image_dirs(sub))
        return found

    def _copy_pack_image(self, source: Path, pool_key: str, item_key: str) -> str:
        """把待导入图片压缩后复制到 ``images/<pool>/<key>.<ext>``，返回相对路径。

        压缩输出扩展名可能变化（如 png → jpg/webp）；缺少 Pillow 或坏图时
        原样复制。
        """
        target_dir = self._images_dir(pool_key)
        target_dir.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        suffix = source.suffix.lower()
        try:
            data, suffix = compress_bytes(data, suffix)
        except PillowUnavailable:
            suffix = source.suffix.lower()
        target = target_dir / f"{item_key}{suffix}"
        target.write_bytes(data)
        return f"{IMAGES_DIR_NAME}/{pool_key}/{target.name}"

    # ------------------------------------------------------------------
    # zip 导入（面板上传压缩包 → 解压到 packs/ → 再走「待导入」）
    # ------------------------------------------------------------------
    async def import_zip(self, filename: str, data: bytes) -> dict[str, Any]:
        """把上传的 zip 整体解压为 ``packs/<zip名>/`` 的一个待导入包。

        一个 zip 就是一个收藏集（卡池）：

        - zip 内的目录层级原样保留（多余的顶层包装目录不影响导入）；
        - 忽略视频等非图片文件，保留 ``pack.json`` 清单；
        - 拒绝路径穿越（``..`` / 绝对路径）与超大压缩包。
        """
        if len(data) > MAX_ZIP_BYTES:
            raise GachaAdminError(
                f"压缩包超过 {MAX_ZIP_BYTES // (1024 * 1024)}MB 上传限制",
                status_code=413,
            )
        stem = _safe_pack_name(Path(filename or "").stem) or "pack"
        try:
            return await asyncio.to_thread(self._import_zip_sync, stem, data)
        except zipfile.BadZipFile as exc:
            raise GachaAdminError("不是有效的 zip 压缩包", status_code=400) from exc

    def _import_zip_sync(self, stem: str, data: bytes) -> dict[str, Any]:
        packs_root = self._packs_root()
        image_count = 0
        has_manifest = False
        skipped: list[str] = []
        total_uncompressed = 0
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    total_uncompressed += int(info.file_size)
                    if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise GachaAdminError(
                            "压缩包解压后超过 "
                            f"{MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB 限制",
                            status_code=413,
                        )
                    name = info.filename.replace("\\", "/")
                    parts = PurePosixPath(name).parts
                    if (
                        not parts
                        or PurePosixPath(name).is_absolute()
                        or any(part in ("..", "") for part in parts)
                        or len(parts) > MAX_ZIP_DEPTH
                    ):
                        skipped.append(name)
                        continue
                    leaf = parts[-1]
                    suffix = Path(leaf).suffix.lower()
                    if suffix not in IMAGE_EXTENSIONS and leaf != PACK_MANIFEST:
                        # 忽略视频等非图片文件
                        skipped.append(name)
                        continue
                    target = packs_root.joinpath(stem, *parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(info))
                    if suffix in IMAGE_EXTENSIONS:
                        image_count += 1
                    else:
                        has_manifest = True
        except zipfile.BadZipFile:
            raise
        added: list[dict[str, Any]] = []
        if image_count or has_manifest:
            added.append({"name": stem, "images": image_count})
        return {
            "added": added,
            "skipped": skipped[:20],
            "skipped_total": len(skipped),
            "packs": self._discover_packs(),
        }

    # ------------------------------------------------------------------
    # 按 QQ 管理
    # ------------------------------------------------------------------
    async def search_users(self, keyword: str = "") -> list[dict[str, Any]]:
        return await self.store.search_users(str(keyword or "").strip())

    async def user_detail(self, owner_key: str) -> dict[str, Any]:
        """用户概览 + 背包首页 + 最近抽卡 + 转赠记录。

        ``draws`` 是抽卡次数（来自 store），最近抽卡列表单独叫 ``recent_draws``，
        避免覆盖。
        """
        key = str(owner_key or "").strip()
        if not key:
            raise GachaAdminError("缺少用户标识", status_code=400)
        detail = await self.store.user_detail(key)
        inventory = await self.store.inventory(key, page=1, page_size=50)
        recent_draws = await self.store.recent_draws(key, limit=10)
        gifts = await self.store.list_gifts(key, limit=10)
        return {
            **detail,
            "inventory": inventory,
            "recent_draws": recent_draws,
            "gifts": gifts,
        }

    async def grant(
        self, owner_key: str, item_id: int, count: int = 1
    ) -> dict[str, Any]:
        key = str(owner_key or "").strip()
        if not key:
            raise GachaAdminError("缺少用户标识", status_code=400)
        count = max(1, min(int(count or 1), 100))
        await self.get_item(item_id)
        try:
            ids = await self.store.grant(
                key, int(item_id), count, note="面板发放"
            )
        except Exception as exc:
            raise self._wrap(exc) from exc
        return {"instance_ids": ids, "count": len(ids)}

    async def revoke(self, instance_id: int) -> dict[str, Any]:
        try:
            removed = await self.store.revoke_instance(int(instance_id))
        except Exception as exc:
            raise self._wrap(exc) from exc
        if removed is None:
            raise GachaAdminError("藏品编号不存在", status_code=404)
        return {"removed": removed}

    async def set_block(
        self, owner_key: str, blocked: bool, reason: str = ""
    ) -> dict[str, Any]:
        key = str(owner_key or "").strip()
        if not key:
            raise GachaAdminError("缺少用户标识", status_code=400)
        await self.store.set_block(key, bool(blocked), str(reason or ""))
        return {"owner_key": key, "blocked": bool(blocked)}

    async def clear_user(self, owner_key: str) -> dict[str, Any]:
        key = str(owner_key or "").strip()
        if not key:
            raise GachaAdminError("缺少用户标识", status_code=400)
        removed = await self.store.clear_user(key)
        return {"owner_key": key, "removed": removed}

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    @staticmethod
    def _wrap(exc: Exception) -> Exception:
        """把数据层 / 校验层异常统一包装成 GachaAdminError。"""
        if isinstance(exc, GachaAdminError):
            return exc
        status = getattr(exc, "status_code", None)
        if isinstance(status, int):
            return GachaAdminError(str(exc), status_code=status)
        return GachaAdminError(str(exc), status_code=400)
