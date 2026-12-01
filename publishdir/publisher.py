"""发布器：把 src_root 全量复制进 dest_root，作为一个新版本原子发布。

两条语义主线：
  * 逐个文件的持久化 —— 每个文件写完即 fsync；全部写完后 fsync 所有目录项。
    任意时刻掉电，已 fsync 的文件不会丢。
  * 全量版本的可见性 —— 读者只见 current 指针指向的版本。指针切换
    （rename 符号链接）是唯一的可见性动作，原子发生；之前的半成品不可见。

两个本地根目录之间只复制（读 src + 写 dst）；rename 只发生在 dest_root 内部
（staging/ -> versions/，指针切换），从不跨根。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

from . import gc as _gc
from .util import CHUNK, atomic_symlink, fsync_dir

DEFAULT_STAGING_LIMIT = 256 * 1024 * 1024  # 临时空间上限：staging/ 内未提交字节数


class PublishError(Exception):
    """发布失败基类；失败时指针不动、staging 清空。"""


class StagingQuotaExceeded(PublishError):
    """本次版本的暂存字节数超过 staging_limit，发布中止。"""


class CopyVerificationError(PublishError):
    """复制校验失败：重读暂存文件的 SHA-256 与源不一致。"""


def _maybe_kill(point: str) -> None:
    """演示用崩溃注入点：环境变量 POINTWISE_KILL_AT 命中即 _exit(42)。

    os._exit 跳过一切 finally/atexit，模拟掉电式进程死亡。
    """
    if os.environ.get("POINTWISE_KILL_AT") == point:
        print(f"[kill-point] 进程在 {point} 处死亡", file=sys.stderr, flush=True)
        os._exit(42)


def _copy_one(src: Path, dst: Path) -> tuple[str, int]:
    """复制单个文件并 fsync（逐文件持久化）。返回 (sha256, 字节数)。"""
    h = hashlib.sha256()
    n = 0
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while chunk := fin.read(CHUNK):
            fout.write(chunk)
            h.update(chunk)
            n += len(chunk)
        fout.flush()
        os.fsync(fout.fileno())
    return h.hexdigest(), n


def _verify_copied(dst: Path, expect_sha: str, expect_size: int) -> None:
    """重读暂存文件校验。复制路径（页缓存/磁盘/控制器）上的静默损坏在此暴露。"""
    h = hashlib.sha256()
    n = 0
    with open(dst, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
            n += len(chunk)
    if n != expect_size or h.hexdigest() != expect_sha:
        raise CopyVerificationError(
            f"{dst}: 校验失败（{n}B/{h.hexdigest()[:12]}… != "
            f"{expect_size}B/{expect_sha[:12]}…）"
        )


def _next_version_id(root: Path) -> str:
    existing = _gc.list_versions(root)
    return f"{(int(existing[-1]) + 1) if existing else 1:06d}"


def publish(
    src_root: os.PathLike | str,
    dest_root: os.PathLike | str,
    *,
    staging_limit: int = DEFAULT_STAGING_LIMIT,
    gc_policy: str = "none",  # none | eager | wait
    fault_inject=None,  # 演示用：fn(staged_path, rel)，在复制后、校验前破坏数据
) -> str:
    """把 src_root 发布为 dest_root 的下一个版本，返回版本号。

    失败（校验不过 / 超配额 / 异常）时：指针不动，staging 清空，读者无感。
    """
    src_root, dest_root = Path(src_root), Path(dest_root)
    if not src_root.is_dir():
        raise PublishError(f"源根目录不存在: {src_root}")
    if gc_policy not in ("none", "eager", "wait"):
        raise ValueError(f"未知 gc_policy: {gc_policy}")

    with _gc.publish_lock(dest_root):
        _gc.recover(dest_root)  # 收回上次崩溃遗留的暂存，保持临时空间有界

        files = sorted(p for p in src_root.rglob("*") if p.is_file())
        stage = dest_root / _gc.STAGING / f"tmp-{uuid.uuid4().hex}"
        manifest: dict[str, dict] = {}
        written = 0
        try:
            for f in files:
                rel = f.relative_to(src_root)
                _maybe_kill(f"copy:{rel}")
                target = stage / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                sha, n = _copy_one(f, target)          # 逐文件持久化
                written += n
                if written > staging_limit:
                    raise StagingQuotaExceeded(
                        f"暂存 {written}B 超过上限 {staging_limit}B，发布中止"
                    )
                if fault_inject is not None:
                    fault_inject(target, rel)          # 演示：注入复制损坏
                _verify_copied(target, sha, n)         # 逐文件校验
                manifest[str(rel)] = {"sha256": sha, "size": n}

            vid = _next_version_id(dest_root)
            doc = {"version": vid, "created": time.time(), "files": manifest}
            mpath = stage / "MANIFEST.json"
            mpath.write_text(json.dumps(doc, ensure_ascii=False, indent=2))
            with open(mpath, "rb") as mf:
                os.fsync(mf.fileno())

            # 名称持久化：fsync staging 内全部目录项，再 rename 进 versions/
            dirs = [stage] + sorted(p for p in stage.rglob("*") if p.is_dir())
            for d in dirs:
                fsync_dir(d)
            final = dest_root / _gc.VERSIONS / vid
            os.rename(stage, final)
            fsync_dir(dest_root / _gc.VERSIONS)

            _maybe_kill("before_switch")   # 崩溃点：版本已落盘但不可见
            atomic_symlink(f"{_gc.VERSIONS}/{vid}", dest_root / _gc.CURRENT)
            _maybe_kill("after_switch")    # 崩溃点：版本已完整可见
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)  # 中止即释放临时空间
            raise

        if gc_policy == "eager":
            _gc._gc_eager_locked(dest_root)
        elif gc_policy == "wait":
            _gc._gc_wait_locked(dest_root)
    return vid
