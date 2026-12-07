"""扫描引擎：在后台线程里递归遍历目录，把结果写进内存中的节点树（见 model.py）。

线程约定
--------
Scanner 只通过回调向外通报事件（回调在后台线程里被调用，界面代码需要自己转回主线程）：

    on_progress(Progress)       进度，约每 0.1 秒最多一次
    on_node_ready(node)         根目录下的一个直接子项目（目录或文件）“封存”完毕
    on_finished(ScanResult)     整个扫描结束（完成或被取消）
    on_failed(traceback_text)   扫描引擎自身出了意外

“封存”表示该节点及其子树此后不会再被修改；界面线程从收到 on_node_ready 起才可以读取它。
这样扫描过程中界面就能逐个显示已经扫完的顶级目录，而不会读到正在变化的数据。

容错 / 链接处理
--------------
* 无法列出的目录：记入错误列表并在节点上打 D_DENIED 标记，扫描继续。
* 目录链接（符号链接、联接点 junction 以及其它重解析点）：一律不跟随，只记为 0 字节的链接
  目录。Windows 用户目录里有一些指向上级的联接点，跟随它们会造成死循环和重复统计。
* 文件符号链接：不跟随，按链接自身大小计（Windows 上为 0）。
* 硬链接：只有不小于 dedupe_min_size 的文件才会额外 os.stat 一次取文件 ID 做去重，
  同一份数据只在第一次出现时计入。
"""
from __future__ import annotations

import os
import threading
import time
import traceback
from dataclasses import dataclass

from fsutil import allocated_size, entry_meta, to_extended_path
from model import (D_DENIED, D_LINK, D_PARTIAL, DirNode, F_HARDLINK_DUP, F_LINK, FileNode,
                   ext_of, format_datetime, format_size)

DEFAULT_DEDUPE_MIN_SIZE = 1024 * 1024   # 只对 ≥ 1 MB 的文件检测硬链接
PROGRESS_INTERVAL = 0.1                 # 进度回调的最小间隔（秒）


@dataclass
class Progress:
    done: int          # 已完成的顶级项目数
    total: int         # 顶级项目总数
    path: str          # 当前正在扫描的路径
    files: int
    dirs: int
    size: int          # 已累计的字节数
    elapsed: float     # 已用时间（秒）


@dataclass
class ScanStats:
    files: int = 0
    dirs: int = 0
    bytes: int = 0             # 已计入的字节数（扫描过程中持续累加，用于显示进度）
    dir_links: int = 0          # 跳过的目录链接数
    hardlink_dups: int = 0      # 被判定为硬链接重复、未重复计入的文件数
    hardlink_dup_size: int = 0  # 这些文件原本的大小合计


@dataclass
class ScanResult:
    root: DirNode
    path: str
    stats: ScanStats
    errors: list                # [(路径, 错误信息), ...]
    cancelled: bool
    started_at: float
    elapsed: float


def error_text(exc: BaseException) -> str:
    """把异常转成一行简短的错误信息（不含路径，路径会单独记录）。"""
    name = type(exc).__name__
    reason = getattr(exc, "strerror", None) or str(exc)
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return f"{name} (WinError {winerror}): {reason}"
    return f"{name}: {reason}"


def _close_iterator(it) -> None:
    """释放目录枚举器占着的目录句柄（根目录用的是普通 list 迭代器，没有 close）。"""
    close = getattr(it, "close", None)
    if close is not None:
        close()


class Scanner(threading.Thread):
    """用法：root = DirNode(...)；Scanner(root, on_progress=..., ...).start()。"""

    def __init__(self, root: DirNode, *, on_progress=None, on_node_ready=None, on_finished=None,
                 on_failed=None, cancel=None, dedupe_hardlinks=True,
                 dedupe_min_size=DEFAULT_DEDUPE_MIN_SIZE, use_allocated_size=False):
        super().__init__(name="appdata-scanner", daemon=True)
        if not isinstance(root, DirNode) or root.parent is not None:
            raise ValueError("root 必须是一个没有父目录的 DirNode")
        self.root = root
        self.on_progress = on_progress
        self.on_node_ready = on_node_ready
        self.on_finished = on_finished
        self.on_failed = on_failed
        self.cancel = cancel if cancel is not None else threading.Event()
        self.dedupe_hardlinks = dedupe_hardlinks
        self.dedupe_min_size = dedupe_min_size
        self.use_allocated_size = use_allocated_size

        self._errors = []        # [(路径, 错误信息)]
        self._stats = ScanStats()
        self._seen = set()       # 已计入的硬链接文件 ID：(st_dev, st_ino)
        self._done = 0           # 已封存的顶级项目数
        self._total = 0          # 顶级项目总数
        self._last_progress = 0.0
        self._t0 = 0.0

    # ------------------------------------------------------------------ 线程入口

    def run(self) -> None:
        try:
            result = self._scan()
        except Exception:
            # 引擎自身的 bug 不应该让界面永远停在“扫描中”
            if self.on_failed:
                self.on_failed(traceback.format_exc())
            return
        if self.on_finished:
            self.on_finished(result)

    # ------------------------------------------------------------------ 主循环

    def _scan(self) -> ScanResult:
        started_at = time.time()
        clock = time.perf_counter
        self._t0 = clock()
        root = self.root

        stack = [root]           # 正在枚举中的目录（从根到当前）
        iters = []               # 与 stack 一一对应的目录枚举器
        cancelled = False
        counter = 0

        # 根目录先一次性读完：顶级项目数量有限，这样才能知道“一共 N 项”用于显示进度
        try:
            root_listing = list(os.scandir(to_extended_path(root.path)))
        except OSError as exc:
            self._deny(root, exc)
            return self._result(started_at, clock() - self._t0, cancelled=False)
        self._total = len(root_listing)
        iters.append(iter(root_listing))

        try:
            while stack:
                parent = stack[-1]
                try:
                    entry = next(iters[-1])
                except StopIteration:
                    iters.pop()
                    if len(stack) == 1:       # 根目录枚举完毕，结束
                        break
                    self._seal(stack.pop())
                    continue
                except OSError as exc:        # 枚举到一半出错（很少见）：按“无法访问”结束该目录
                    _close_iterator(iters.pop())
                    node = stack.pop()
                    self._deny(node, exc)
                    if node is root:
                        break
                    self._seal(node)
                    continue

                if self.cancel.is_set():
                    cancelled = True
                    break

                opened = self._visit(parent, entry)
                if opened is not None:
                    stack.append(opened[0])
                    iters.append(opened[1])

                counter += 1
                if counter & 0x3F == 0:        # 每 64 个条目检查一次是否该上报进度
                    now = clock()
                    self._maybe_progress(parent.path, now, now - self._t0)
        finally:
            # 无论正常结束、取消还是出错，都及时释放目录句柄
            for it in iters:
                _close_iterator(it)
            iters.clear()

        if cancelled:
            # 自最深层往上逐个封存尚未扫完的目录，保留已经得到的部分结果
            while len(stack) > 1:
                node = stack.pop()
                node.flags |= D_PARTIAL
                self._seal(node)
            root.flags |= D_PARTIAL

        now = clock()
        self._maybe_progress(root.path, now, now - self._t0, force=True)
        return self._result(started_at, now - self._t0, cancelled)

    def _visit(self, parent: DirNode, entry):
        """处理一个目录条目。返回 (新目录节点, 它的枚举器) 表示需要继续深入，否则返回 None。"""
        name = entry.name
        # 等价于 os.path.join(parent.path, name)，但省掉了它内部的类型检查和分隔符判断；
        # 目录路径只有盘根 / UNC 根会以反斜杠结尾
        base = parent.path
        path = base + name if base.endswith("\\") else base + "\\" + name
        try:
            st, is_dir, is_reparse, is_symlink = entry_meta(entry)
        except OSError as exc:
            self._errors.append((path, error_text(exc)))
            parent.error_count += 1
            return None

        at_top = parent is self.root

        if is_dir:
            node = DirNode(name, path, st.st_mtime, parent)
            parent.dirs.append(node)
            pushed = False
            if is_reparse:
                # 目录符号链接 / 联接点 / 其它重解析点目录：只登记，不跟随
                node.flags |= D_LINK
                self._stats.dir_links += 1
            else:
                parent.dir_count += 1
                self._stats.dirs += 1
                try:
                    it = os.scandir(to_extended_path(path))
                except OSError as exc:
                    self._deny(node, exc)
                    # 这个目录不会入栈、也就不会经过 _seal()，错误数要在这里直接并入父目录
                    parent.error_count += 1
                else:
                    pushed = True
            if not pushed:
                # 链接目录和无法访问的目录同样不经过 _seal()，把它们的修改时间并入父目录
                if node.mtime > parent.mtime:
                    parent.mtime = node.mtime
            if pushed:
                return node, it          # 等它扫完、经过 _seal() 时再通知界面
            if at_top:
                self._on_node_ready(node)
            return None

        # ---------------- 文件 ----------------
        size = st.st_size
        if self.use_allocated_size:
            size = allocated_size(path, size)       # 可选：按实际磁盘占用统计（压缩/稀疏/占位符）
        flags = F_LINK if is_symlink else 0
        counted = size
        nlink = None
        if self.dedupe_hardlinks and not is_reparse and size >= self.dedupe_min_size:
            is_dup, nlink = self._hardlink_stat(path)
            if is_dup:
                flags |= F_HARDLINK_DUP
                counted = 0
                self._stats.hardlink_dups += 1
                self._stats.hardlink_dup_size += size

        # size 就是“计入统计的大小”：硬链接的后续引用记为 0，这样任何目录的大小都严格等于
        # 它的直接子项之和，排序和 Top N 也不会把同一份数据算两遍
        node = FileNode(name, counted, st.st_mtime, ext_of(name), flags, parent)
        node.nlink = nlink        # 顺手把 st_nlink 记下来，悬浮提示要用（没 stat 过的文件是 None）
        parent.files.append(node)
        parent.file_count += 1
        parent.size += counted
        self._stats.files += 1
        self._stats.bytes += counted
        if st.st_mtime > parent.mtime:
            parent.mtime = st.st_mtime
        if at_top:
            self._on_node_ready(node)
        return None

    def _seal(self, node: DirNode) -> None:
        """一个目录结束：把累计值并入父目录；如果它是顶级项目，通知界面可以显示了。"""
        parent = node.parent
        parent.size += node.size
        parent.file_count += node.file_count
        parent.dir_count += node.dir_count
        parent.error_count += node.error_count
        if node.mtime > parent.mtime:
            parent.mtime = node.mtime
        if parent is self.root:
            self._done += 1
            self._on_node_ready(node)
            now = time.perf_counter()
            self._maybe_progress(node.path, now, now - self._t0)

    def _deny(self, node: DirNode, exc: OSError) -> None:
        """目录无法列出：记录原因并打标记，扫描继续。"""
        node.flags |= D_DENIED
        node.err = error_text(exc)
        node.error_count += 1
        self._errors.append((node.path, node.err))

    def _hardlink_stat(self, path: str) -> tuple:
        """判断文件是否是某个已经统计过的文件的硬链接，返回 (是否重复, 硬链接总数 st_nlink 或 None)。

        目录枚举拿不到硬链接信息（st_nlink / st_ino 都是 0），必须单独 os.stat 一次，
        所以调用方只对不小于 dedupe_min_size 的文件调用本函数。
        拿不到文件 ID 时（文件刚被删除、被独占打开等）按“不是重复”处理：宁可多算也不漏算。
        """
        try:
            st = os.stat(to_extended_path(path), follow_symlinks=False)
        except OSError:
            return False, None
        if st.st_nlink <= 1 or not st.st_ino:
            return False, None
        key = (st.st_dev, st.st_ino)
        if key in self._seen:
            return True, st.st_nlink
        self._seen.add(key)
        return False, st.st_nlink

    def _on_node_ready(self, node) -> None:
        if self.on_node_ready:
            self.on_node_ready(node)

    def _maybe_progress(self, path: str, now: float, elapsed: float, force: bool = False) -> None:
        if self.on_progress is None:
            return
        if not force and now - self._last_progress < PROGRESS_INTERVAL:
            return
        self._last_progress = now
        s = self._stats
        self.on_progress(Progress(self._done, self._total, path, s.files, s.dirs, s.bytes, elapsed))

    def _result(self, started_at: float, elapsed: float, cancelled: bool) -> ScanResult:
        return ScanResult(root=self.root, path=self.root.path, stats=self._stats, errors=self._errors,
                          cancelled=cancelled, started_at=started_at, elapsed=elapsed)


def format_summary(result: ScanResult, max_errors: int = 20000) -> str:
    """扫描结果的文字摘要 + 无法访问的项目清单（显示在“扫描日志”标签页里）。"""
    root, s = result.root, result.stats
    lines = [
        f"扫描目录：{result.path}",
        f"开始时间：{format_datetime(result.started_at)}",
        f"结果：{'已取消，以下为部分结果' if result.cancelled else '完成'}，用时 {result.elapsed:.1f} 秒",
        f"总大小：{format_size(root.size)}（{root.size:,} 字节）",
        f"文件 {s.files:,} 个 · 目录 {s.dirs:,} 个",
        f"无法访问：{len(result.errors)} 项（已跳过，见下方列表）",
        f"目录链接（未跟随）：{s.dir_links} 个",
    ]
    if s.hardlink_dups:
        lines.append(f"硬链接去重：{s.hardlink_dups} 个文件未重复计入，"
                     f"否则总量会多出 {format_size(s.hardlink_dup_size)}")
    if result.errors:
        lines.append("")
        lines.append(f"---- 无法访问的项目（共 {len(result.errors)} 项）----")
        lines.extend(f"{path}    {msg}" for path, msg in result.errors[:max_errors])
        if len(result.errors) > max_errors:
            lines.append(f"…… 其余 {len(result.errors) - max_errors} 项省略")
    return "\n".join(lines)
