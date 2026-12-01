"""版本回收：提前清理（eager）与等待读者离开（wait）两种策略。

布局（dest_root）：
    versions/<000001>/   已提交的不可变版本（只有指针切换后读者才可见）
    staging/tmp-*/       进行中的复制，唯一临时空间，有配额上限
    current -> versions/<id>   发布指针，原子切换
    readers/<uuid>.lock  每个活跃读者一个 flock 锁文件，内容为其钉住的版本号
"""
from __future__ import annotations

import fcntl
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

VERSIONS = "versions"
STAGING = "staging"
READERS = "readers"
CURRENT = "current"
PUBLISH_LOCK = ".publish.lock"


def ensure_layout(root: Path) -> None:
    for d in (VERSIONS, STAGING, READERS):
        (root / d).mkdir(parents=True, exist_ok=True)


@contextmanager
def publish_lock(root: Path):
    """单发布者互斥；GC 也走同一把锁，避免删到刚 rename 还没切换的版本。"""
    ensure_layout(root)
    fd = os.open(root / PUBLISH_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def current_version(root: Path) -> str | None:
    """当前发布的版本号；从未发布过返回 None。"""
    try:
        target = os.readlink(root / CURRENT)
    except FileNotFoundError:
        return None
    return Path(target).name


def list_versions(root: Path) -> list[str]:
    vdir = root / VERSIONS
    if not vdir.is_dir():
        return []
    return sorted(p.name for p in vdir.iterdir() if p.is_dir())


def recover(root: Path) -> list[str]:
    """崩溃恢复：清空 staging/（那里只可能有未完成、未发布的复制）。

    临时空间因此总是有界的：一次发布最多占 staging_limit，
    崩溃遗留由下一次发布或显式 recover() 收回。
    """
    removed = []
    sdir = root / STAGING
    if sdir.is_dir():
        for p in sdir.iterdir():
            shutil.rmtree(p, ignore_errors=True)
            removed.append(p.name)
    return removed


def live_pins(root: Path) -> dict[str, int]:
    """扫描 readers/*.lock：能抢到锁的是死读者（顺手清掉），抢不到的是活读者。

    返回 {版本号: 活读者数}。flock 随进程死亡自动释放，无需心跳。
    """
    pins: dict[str, int] = {}
    rdir = root / READERS
    if not rdir.is_dir():
        return pins
    for lock in rdir.glob("*.lock"):
        fd = os.open(lock, os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                version = lock.read_text().strip()
                if version:
                    pins[version] = pins.get(version, 0) + 1
            else:
                # 抢到锁 = 持有者已退出，锁文件是垃圾
                lock.unlink()
        finally:
            os.close(fd)
    return pins


def _remove_versions(root: Path, victims: list[str]) -> list[str]:
    removed = []
    for v in victims:
        shutil.rmtree(root / VERSIONS / v, ignore_errors=True)
        removed.append(v)
    return removed


def gc_eager(root: Path) -> list[str]:
    """提前清理：发布后立即删除所有非当前版本，不等读者。

    已打开的旧 fd 仍可读（inode 由内核保活到最后一次 close），
    但对旧版本的任何新 open() 会 ENOENT。空间立即从目录树中消失。
    """
    with publish_lock(root):
        return _gc_eager_locked(root)


def _gc_eager_locked(root: Path) -> list[str]:
    cur = current_version(root)
    return _remove_versions(root, [v for v in list_versions(root) if v != cur])


def gc_wait(root: Path) -> tuple[list[str], list[str]]:
    """等待读者离开：只删"非当前且无活读者钉住"的版本。

    返回 (已删除, 因读者钉住而保留)。旧版本在被钉住期间仍可被新 open()，
    代价是多个版本同时占盘。
    """
    with publish_lock(root):
        return _gc_wait_locked(root)


def _gc_wait_locked(root: Path) -> tuple[list[str], list[str]]:
    cur = current_version(root)
    pinned = live_pins(root)
    victims, kept = [], []
    for v in list_versions(root):
        if v == cur:
            continue
        (kept if v in pinned else victims).append(v)
    return _remove_versions(root, victims), kept
