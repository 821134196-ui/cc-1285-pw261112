"""读取器：按已发布的版本读，钉住版本防止被 wait 模式 GC 回收。

读者只通过 current 指针解析版本，永远看不到 staging/ 里的半成品。
打开 Reader 即钉住当前版本（readers/<uuid>.lock + flock），关闭即释放；
进程死亡时 flock 自动失效，GC 会把锁文件当垃圾清掉。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from pathlib import Path

from . import gc as _gc
from .util import CHUNK


class ReaderError(Exception):
    pass


class NoPublishedVersion(ReaderError):
    """dest_root 还没有任何已发布版本。"""


class VersionGone(ReaderError):
    """请求的版本已不存在（典型：eager 清理后还想打开旧版本）。"""


class Reader:
    """一个钉住某次发布版本的读句柄。用法：with Reader.open(root) as r: ..."""

    def __init__(self, root: Path, version: str, lock_fd: int, lock_path: Path):
        self.root = root
        self.version = version
        self._lock_fd = lock_fd
        self._lock_path = lock_path
        self._closed = False

    @classmethod
    def open(cls, root: os.PathLike | str, version: str | None = None) -> "Reader":
        """钉住并返回一个版本。version=None 表示当前发布指针指向的版本。"""
        root = Path(root)
        _gc.ensure_layout(root)
        while True:
            v = version if version is not None else _gc.current_version(root)
            if v is None:
                raise NoPublishedVersion(f"{root} 尚未发布任何版本")
            lock_path = root / _gc.READERS / f"{uuid.uuid4().hex}.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 新文件，必成功
            os.write(fd, v.encode())
            # 复检：加锁期间指针可能已移动 / 版本可能已被 eager 清理
            if version is None and _gc.current_version(root) != v:
                os.close(fd)
                lock_path.unlink(missing_ok=True)
                continue  # 指针动了，重钉新版本
            if not (root / _gc.VERSIONS / v).is_dir():
                os.close(fd)
                lock_path.unlink(missing_ok=True)
                raise VersionGone(f"版本 {v} 已被清理")
            return cls(root, v, fd, lock_path)

    @property
    def version_dir(self) -> Path:
        return self.root / _gc.VERSIONS / self.version

    def path(self, rel: str) -> Path:
        return self.version_dir / rel

    def open_file(self, rel: str):
        """打开版本内文件，返回文件对象。调用方可在发布新版本后继续使用该 fd。"""
        return open(self.path(rel), "rb")

    def read_bytes(self, rel: str, *, verify: bool = False) -> bytes:
        with self.open_file(rel) as f:
            data = f.read()
        if verify:
            self._verify(rel, data)
        return data

    def read_text(self, rel: str, *, verify: bool = False) -> str:
        return self.read_bytes(rel, verify=verify).decode()

    def _verify(self, rel: str, data: bytes) -> None:
        manifest = json.loads((self.version_dir / "MANIFEST.json").read_text())
        entry = manifest["files"].get(rel)
        if entry is None:
            raise ReaderError(f"{rel} 不在版本 {self.version} 的清单中")
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ReaderError(f"{rel} 与版本 {self.version} 清单校验不符")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            os.close(self._lock_fd)  # 释放 flock
            self._lock_path.unlink(missing_ok=True)

    def __enter__(self) -> "Reader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
