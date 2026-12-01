# publishdir — 用户态发布目录与读取工具

两个本地根目录之间**只复制**（读 src + 写 dst，无跨根 rename/hardlink），
把源根目录的某次快照作为一个**版本**原子发布到目标根目录，读者按已发布版本读取。

## 目录布局（dest_root）

```
dest_root/
├── versions/000001/        # 已提交的不可变版本（含 MANIFEST.json 校验清单）
├── versions/000002/
├── staging/tmp-<uuid>/     # 进行中的复制：唯一临时空间，有配额上限
├── current -> versions/000002   # 发布指针：rename 符号链接原子切换
├── readers/<uuid>.lock     # 每个活读者一个 flock 锁文件，内容是钉住的版本号
└── .publish.lock           # 单发布者互斥锁（GC 共用）
```

## 两级语义：逐文件持久化 ≠ 全量版本可见性

| 层级 | 机制 | 保证 |
|---|---|---|
| 逐文件持久化 | 每个文件写完即 `fsync`；收尾时 fsync 全部目录项、versions 目录、根目录 | 任意时刻掉电，已 fsync 的文件与名称不丢 |
| 全量版本可见性 | `current` 符号链接的一次原子 `rename` | 读者要么看到整个旧版本，要么看到整个新版本，永不见半成品 |

复制途中每个文件还会**重读校验**（SHA-256 对比源端流式哈希）：校验失败即中止，
指针不动、staging 清空、读者无感。版本落盘顺序：
`复制+fsync 每个文件 → 写 MANIFEST → fsync 目录链 → rename 进 versions/ → 切换指针`，
因此指针可见的版本必然完整且已持久化。

## 临时空间有上限

- `staging_limit`（默认 256MiB）：单次发布的暂存字节上限，超限即中止并清空；
- staging/ 同时只存在一个 `tmp-*` 目录（单发布者锁）；
- 崩溃遗留由下一次发布或 `recover()` 收回 —— 临时空间恒有界。

## 崩溃恢复矩阵（demo 场景 2 实测）

| 死亡点 | current | 读者看到 | 恢复动作 |
|---|---|---|---|
| 复制中途 `copy:<file>` | 旧版本 | 旧版本 | `recover()` 清 staging |
| 切换前 `before_switch` | 旧版本 | 旧版本 | GC 回收未发布的孤儿版本 |
| 切换后 `after_switch` | 新版本 | 完整新版本 | 无需动作（切换前已全量 fsync） |

## 旧版本清理：eager vs wait

读者打开 `Reader` 即通过 flock 钉住版本；进程死亡锁自动失效，GC 视锁文件为垃圾。

- **eager 提前清理**：发布后立即删除所有非当前版本。省空间；已打开的旧 fd
  仍可读（POSIX unlink 语义，inode 保活到最后一次 close），但对旧版本的
  新 `open()` 立即 ENOENT。
- **wait 等待读者**：只删无活读者钉住的旧版本。读者活跃期间新旧两版同时占盘
  （demo 场景 4：768KiB vs 1.5MiB），读者离开后 GC 收敛到相同占用。

## 使用

```bash
python3 demo.py            # 全部故障场景 + 空间对比（含断言）

python3 -m publishdir publish SRC DST --staging-limit 268435456 --gc wait
python3 -m publishdir current DST
python3 -m publishdir read DST path/to/file --verify
python3 -m publishdir gc DST --mode wait
python3 -m publishdir recover DST
```

```python
from publishdir import publish, Reader
publish("src/", "dst/", gc_policy="wait")
with Reader.open("dst/") as r:        # 钉住当前版本
    data = r.read_bytes("a.bin", verify=True)
    fd = r.open_file("b.bin")         # 可持有到下次发布之后
```

## 假设与边界

- 单发布者（`.publish.lock` 互斥）；读者数量不限。
- 版本不可变：发布后不再写入，更新只能发新版本。
- eager 的"省空间"是目录项层面：被引用的文件块要等最后一个 fd 关闭才由内核真正释放。
