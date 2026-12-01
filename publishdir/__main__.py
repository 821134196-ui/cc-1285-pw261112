"""命令行入口：

    python -m publishdir publish SRC DST [--staging-limit N] [--gc none|eager|wait]
    python -m publishdir current DST
    python -m publishdir read DST REL [--version V] [--verify]
    python -m publishdir gc DST [--mode wait|eager]
    python -m publishdir recover DST
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import gc as _gc
from .publisher import DEFAULT_STAGING_LIMIT, PublishError, publish
from .reader import Reader, ReaderError
from .util import du_bytes, human


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="publishdir", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("publish", help="把 SRC 全量复制并原子发布到 DST")
    p.add_argument("src", type=Path)
    p.add_argument("dst", type=Path)
    p.add_argument("--staging-limit", type=int, default=DEFAULT_STAGING_LIMIT,
                   help="staging/ 临时空间上限（字节）")
    p.add_argument("--gc", choices=["none", "eager", "wait"], default="none",
                   help="发布后的旧版本清理策略")

    p = sub.add_parser("current", help="打印当前发布版本")
    p.add_argument("dst", type=Path)

    p = sub.add_parser("read", help="按已发布版本读取一个文件到 stdout")
    p.add_argument("dst", type=Path)
    p.add_argument("rel")
    p.add_argument("--version", help="指定版本（默认当前指针）")
    p.add_argument("--verify", action="store_true", help="对照 MANIFEST 校验")

    p = sub.add_parser("gc", help="回收旧版本")
    p.add_argument("dst", type=Path)
    p.add_argument("--mode", choices=["wait", "eager"], default="wait")

    p = sub.add_parser("recover", help="清空崩溃遗留的 staging/")
    p.add_argument("dst", type=Path)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "publish":
            vid = publish(args.src, args.dst,
                          staging_limit=args.staging_limit, gc_policy=args.gc)
            print(f"已发布 {vid}（当前占用 {human(du_bytes(args.dst))}）")
        elif args.cmd == "current":
            print(_gc.current_version(args.dst) or "（未发布）")
        elif args.cmd == "read":
            with Reader.open(args.dst, version=args.version) as r:
                sys.stdout.buffer.write(r.read_bytes(args.rel, verify=args.verify))
        elif args.cmd == "gc":
            if args.mode == "eager":
                removed = _gc.gc_eager(args.dst)
                print(f"eager 清理: 删除 {removed or '无'}")
            else:
                removed, kept = _gc.gc_wait(args.dst)
                print(f"wait 清理: 删除 {removed or '无'}，被读者钉住保留 {kept or '无'}")
        elif args.cmd == "recover":
            print(f"清理 staging: {_gc.recover(args.dst) or '无遗留'}")
    except (PublishError, ReaderError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
