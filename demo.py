#!/usr/bin/env python3
"""演示 publishdir 的故障语义与清理策略的空间差异。

    python3 demo.py

场景 1  复制校验失败（含临时空间上限）
场景 2  指针切换前后进程退出（子进程在三个崩溃点 _exit）
场景 3  旧句柄未关（eager 清理后旧 fd 仍可读，新 open 失败）
场景 4  空间对比：提前清理 vs 等待读者离开
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from publishdir import (  # noqa: E402
    CopyVerificationError,
    Reader,
    StagingQuotaExceeded,
    VersionGone,
    current_version,
    du_bytes,
    gc_eager,
    gc_wait,
    human,
    list_versions,
    publish,
    recover,
)

ROOT = Path(__file__).resolve().parent
KiB = 1024


def make_src(src: Path, tag: str, nfiles: int = 3, size: int = 256 * KiB) -> None:
    """生成一个源根目录：nfiles 个 size 大小的确定性文件。"""
    src.mkdir(parents=True, exist_ok=True)
    for i in range(nfiles):
        block = (f"{tag}-file{i}-".encode() * 64)[:64]
        (src / f"file{i}.dat").write_bytes(block * (size // len(block)))


def head(title: str) -> None:
    print(f"\n{'=' * 66}\n{title}\n{'=' * 66}")


def crash_publish(src: Path, dst: Path, kill_at: str) -> int:
    """在子进程里发布并在 kill_at 崩溃点死亡，返回退出码。"""
    env = dict(os.environ, POINTWISE_KILL_AT=kill_at)
    code = (
        "import sys; from publishdir import publish; "
        "publish(sys.argv[1], sys.argv[2])"
    )
    r = subprocess.run(
        [sys.executable, "-c", code, str(src), str(dst)],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    if r.stderr.strip():
        print(f"  子进程 stderr: {r.stderr.strip()}")
    return r.returncode


def scenario_1() -> None:
    head("场景 1：复制校验失败 → 发布中止，指针不动，临时空间释放")
    with tempfile.TemporaryDirectory() as t:
        src, dst = Path(t) / "src", Path(t) / "dst"
        make_src(src, "v1")
        v1 = publish(src, dst)
        print(f"v1 发布成功: current={current_version(dst)}")

        def corrupt(staged: Path, rel) -> None:
            if rel.name == "file1.dat":  # 模拟复制路径上的静默损坏
                with open(staged, "r+b") as f:
                    f.write(b"CORRUPTED!")

        try:
            publish(src, dst, fault_inject=corrupt)
            raise AssertionError("应当校验失败")
        except CopyVerificationError as e:
            print(f"校验失败，发布中止: {e}")
        assert current_version(dst) == v1, "指针必须保持 v1"
        assert list_versions(dst) == [v1], "失败版本不得进入 versions/"
        assert du_bytes(dst / "staging") == 0, "staging 必须清空"
        with Reader.open(dst) as r:
            assert r.read_bytes("file1.dat", verify=True)
        print(f"读者无感: current 仍是 {v1}，staging 占用 0B，版本内容可校验")

        print("\n-- 附：临时空间上限 --")
        try:
            publish(src, dst, staging_limit=100 * KiB)  # 版本 ~768KiB，超限
            raise AssertionError("应当超配额")
        except StagingQuotaExceeded as e:
            print(f"超出配额，发布中止: {e}")
        assert current_version(dst) == v1 and du_bytes(dst / "staging") == 0
        print(f"staging 占用回落到 {du_bytes(dst / 'staging')}B，指针仍是 {v1}")


def scenario_2() -> None:
    head("场景 2：指针切换前后进程退出（子进程 _exit(42) 模拟掉电）")
    with tempfile.TemporaryDirectory() as t:
        src, dst = Path(t) / "src", Path(t) / "dst"
        make_src(src, "v1")
        v1 = publish(src, dst)
        print(f"v1 已发布: current={v1}\n")

        print("-- 2a 复制中途崩溃（copy:file1.dat）--")
        make_src(src, "v2")
        rc = crash_publish(src, dst, "copy:file1.dat")
        leftover = du_bytes(dst / "staging")
        print(f"  退出码={rc}，current={current_version(dst)}，staging 遗留 {human(leftover)}")
        assert rc == 42 and current_version(dst) == v1 and leftover > 0
        print(f"  recover() 清掉 {recover(dst)}，staging={human(du_bytes(dst / 'staging'))}")
        assert du_bytes(dst / "staging") == 0

        print("\n-- 2b 指针切换前崩溃（before_switch：版本已落盘未发布）--")
        rc = crash_publish(src, dst, "before_switch")
        orphan = [v for v in list_versions(dst) if v != v1]
        print(f"  退出码={rc}，current={current_version(dst)}，孤儿版本={orphan}")
        assert rc == 42 and current_version(dst) == v1 and len(orphan) == 1
        removed, _ = gc_wait(dst)
        print(f"  gc_wait 回收未发布的孤儿 {removed}，versions={list_versions(dst)}")
        assert list_versions(dst) == [v1]

        print("\n-- 2c 指针切换后崩溃（after_switch：版本已完整可见）--")
        rc = crash_publish(src, dst, "after_switch")
        cur = current_version(dst)
        print(f"  退出码={rc}，current={cur}")
        assert rc == 42 and cur is not None and cur != v1
        with Reader.open(dst) as r:
            for i in range(3):
                assert r.read_bytes(f"file{i}.dat", verify=True)
        print(f"  {cur} 全部文件可读且通过清单校验（切换前已逐文件 fsync）")
        print("\n结论：切换点之前崩溃=读者只见旧版本；之后崩溃=新版本完整可见。")


def scenario_3() -> None:
    head("场景 3：旧句柄未关（eager 清理后，旧 fd 仍可读，新 open 失败）")
    with tempfile.TemporaryDirectory() as t:
        src, dst = Path(t) / "src", Path(t) / "dst"
        make_src(src, "v1")
        v1 = publish(src, dst)

        r = Reader.open(dst)
        old_fd = r.open_file("file0.dat")          # 读者拿到 v1 的句柄
        prefix = old_fd.read(16)
        print(f"读者钉住 {r.version}，打开 file0.dat 读到前缀 {prefix[:7]!r}")

        make_src(src, "v2")
        v2 = publish(src, dst, gc_policy="eager")  # 发布后立刻删旧版本
        print(f"v2 发布并 eager 清理: current={v2}，versions={list_versions(dst)}")
        assert list_versions(dst) == [v2]

        old_fd.seek(0)
        data = old_fd.read(64)                      # 句柄跨过发布与删除
        assert data.startswith(b"v2-") is False and data.startswith(b"v1-")
        print(f"旧 fd 仍读到 v1 内容 {data[:7]!r}（inode 由内核保活到 close）")
        try:
            r.open_file("file0.dat")                # 但对旧版本的新 open…
            raise AssertionError("应当 ENOENT")
        except FileNotFoundError:
            print("对旧版本的新 open() → FileNotFoundError（目录项已删）")
        try:
            Reader.open(dst, version=v1)
            raise AssertionError("应当 VersionGone")
        except VersionGone as e:
            print(f"按旧版本号钉住 → {e}")
        old_fd.close()
        r.close()
        with Reader.open(dst) as r2:
            assert r2.read_bytes("file0.dat").startswith(b"v2-")
        print(f"新读者读到 {v2} 内容。旧句柄语义=POSIX unlink：读得到，找不到。")


def scenario_4() -> None:
    head("场景 4：空间对比 —— 提前清理(eager) vs 等待读者离开(wait)")

    def run(policy: str) -> dict:
        with tempfile.TemporaryDirectory() as t:
            src, dst = Path(t) / "src", Path(t) / "dst"
            make_src(src, "v1")
            publish(src, dst)
            base = du_bytes(dst)
            r = Reader.open(dst)                     # 慢读者钉住 v1
            fd = r.open_file("file0.dat")
            make_src(src, "v2")
            publish(src, dst, gc_policy=policy)
            during = du_bytes(dst)                   # 读者仍在时的占用
            try:
                r.open_file("file1.dat")             # 旧版本上发起新 open
                reopen = "成功"
            except FileNotFoundError:
                reopen = "ENOENT"
            fd_ok = fd.read(8).startswith(b"v1-")
            fd.close()
            r.close()
            gc_wait(dst)                             # 读者离开后兜底回收
            after = du_bytes(dst)
            return {"base": base, "during": during, "after": after,
                    "reopen": reopen, "fd_ok": fd_ok}

    eager, wait = run("eager"), run("wait")
    rows = [
        ("发布后·读者仍在", human(eager["during"]), human(wait["during"])),
        ("读者离开并 GC 后", human(eager["after"]), human(wait["after"])),
        ("旧版本新 open()", eager["reopen"], wait["reopen"]),
        ("已打开的旧 fd", "可读" if eager["fd_ok"] else "失败",
         "可读" if wait["fd_ok"] else "失败"),
    ]
    print(f"{'指标':<18}{'eager 提前清理':<18}{'wait 等待读者':<18}")
    print("-" * 54)
    for name, e, w in rows:
        print(f"{name:<18}{e:<18}{w:<18}")
    assert eager["during"] < wait["during"], "eager 峰值必须更低"
    assert eager["after"] == wait["after"], "读者离开后两者收敛"
    print("\n结论：eager 省一份版本的空间，但旧版本对新 open 立即消失；")
    print("wait 让读者从容离开，代价是读者活跃期间新旧两版同时占盘。")
    print("（eager 的'省'是目录项层面：被打开的文件块要等最后 fd close 才真正释放。）")


def main() -> None:
    scenario_1()
    scenario_2()
    scenario_3()
    scenario_4()
    head("全部场景通过 ✔")


if __name__ == "__main__":
    main()
