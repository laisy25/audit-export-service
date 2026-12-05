"""私有对象存储抽象。

调用方只依赖 `ObjectStorage` 协议：put / read / open / exists / delete。
本仓库带一个本地等价实现（`LocalPrivateStorage`）：目录 0700、按 org 分前缀、
原子落盘、不产生任何可公开访问的 URL——因为下载必须经过本服务的次数与有效期
闸门，直链 CDN 会绕过第 4 次访问限制。

上线把 `AUDIT_STORAGE_BACKEND` 指向 S3 兼容适配器即可，只需要实现同一协议：
bucket 私有、禁公共读、服务端加密、生命周期策略保留 30 天后删除。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class StorageError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    byte_size: int
    sha256: str
    content_type: str


class ObjectStorage(Protocol):
    def put(self, key: str, data: bytes, *, content_type: str = "text/csv") -> StoredObject: ...

    def read(self, key: str) -> bytes: ...

    def open(self, key: str) -> Iterator[bytes]: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...


def storage_key(org_id: uuid.UUID, request_id: uuid.UUID, filename: str) -> str:
    """对象键里带 org 与申请 id：跨租户永不互相覆盖，也方便按租户做生命周期。"""
    safe = filename.replace("/", "_").replace("\\", "_")
    return f"audit-exports/{org_id}/{request_id}/{safe}"


class LocalPrivateStorage:
    """本地等价实现。root 目录权限 0700，键只能是相对路径。"""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._root, 0o700)
        except OSError:  # pragma: no cover - Windows 上 chmod 语义有限
            pass

    @property
    def root(self) -> Path:
        return self._root

    def _path(self, key: str) -> Path:
        if not key or key.startswith("/") or key.startswith("\\") or ".." in Path(key).parts:
            raise StorageError(f"非法对象键 {key!r}")
        candidate = (self._root / key).resolve()
        if not str(candidate).startswith(str(self._root)):
            raise StorageError(f"对象键越界 {key!r}")
        return candidate

    def put(self, key: str, data: bytes, *, content_type: str = "text/csv") -> StoredObject:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再 os.replace：多 worker 同时写同一键也不会读到半个文件
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return StoredObject(
            key=key,
            byte_size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            content_type=content_type,
        )

    def read(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise StorageError(f"对象不存在 {key}") from exc

    def open(self, key: str) -> Iterator[bytes]:
        path = self._path(key)
        if not path.exists():
            raise StorageError(f"对象不存在 {key}")
        with open(path, "rb") as fh:
            while chunk := fh.read(64 * 1024):
                yield chunk

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        path = self._path(key)
        try:
            path.unlink()
        except FileNotFoundError:
            return

    # 仅供测试/清理使用，不参与业务
    def purge(self) -> None:
        if self._root.exists():
            shutil.rmtree(self._root, ignore_errors=True)
        self._root.mkdir(parents=True, exist_ok=True)
