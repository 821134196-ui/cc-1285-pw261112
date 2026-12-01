"""底层工具：fsync 链、原子指针切换、目录占用统计。"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

CHUNK = 1024 * 1024  # 复制/校验的读块大小


def fsync_dir(path: os.PathLike | str) -> None:
    """fsync 一个目录，使其中的目录项（文件名）持久化。"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_symlink(target: str, link_path: Path) -> None:
    """原子地把 link_path 指向 target（同目录 tmp 符号链接 + rename + fsync）。

    rename(2) 覆盖已有符号链接是原子的：读者要么看到旧目标，要么看到新目标，
    不存在中间态。这是"全量版本可见性"的唯一切换点。
    """
    tmp = link_path.with_name(f".{link_path.name}.tmp-{uuid.uuid4().hex}")
    os.symlink(target, tmp)
    try:
        os.rename(tmp, link_path)
    finally:
        tmp.unlink(missing_ok=True)
    fsync_dir(link_path.parent)


def du_bytes(path: os.PathLike | str) -> int:
    """目录树的表观占用（字节）。符号链接只计自身，不跟随。"""
    total = 0
    with os.scandir(path) as it:
        for e in it:
            if e.is_symlink():
                continue
            if e.is_dir(follow_symlinks=False):
                total += du_bytes(e.path)
            elif e.is_file(follow_symlinks=False):
                total += e.stat(follow_symlinks=False).st_size
    return total


def human(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n}B"
