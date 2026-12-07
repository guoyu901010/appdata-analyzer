"""数据模型与离线统计（不依赖 Qt，可以单独测试）。

扫描结果在内存中表示为一棵节点树：

    DirNode   目录：保存自身及全部后代的累计大小 / 文件数，以及直接子节点列表
    FileNode  文件：只保存文件名；完整路径按需用父目录的 path 拼接

几十万个文件如果各存一份完整路径会浪费不少内存，所以两个类都用 __slots__，
并且不缓存完整路径。实测每个节点约 270 字节：31 万个文件 + 3.8 万个目录约 95 MB。
"""
from __future__ import annotations

import heapq
import itertools
import os
import time
from operator import attrgetter

# ---------- FileNode.flags ----------
F_LINK = 1          # 符号链接：不跟随，按链接自身大小计（Windows 上为 0 字节）
F_HARDLINK_DUP = 2  # 硬链接的“后续引用”：同一份数据已在别处计过一次，这里按 0 字节计，避免重复统计

# ---------- DirNode.flags ----------
D_LINK = 1          # 目录符号链接 / 目录联接点(junction)：不跟随，防止循环遍历和重复统计
D_DENIED = 2        # 目录本身无法列出（无权限、路径失效等），原因保存在 err 中
D_PARTIAL = 4       # 扫描被取消时该目录还没扫完，数据不完整

FLAG_TEXT_DIR = {D_LINK: "链接（未跟随）", D_DENIED: "无法访问", D_PARTIAL: "未扫完"}
FLAG_TEXT_FILE = {F_LINK: "符号链接", F_HARDLINK_DUP: "硬链接（未重复计数）"}

# 常见扩展名的中文说明（仅用于界面提示）
EXT_HINTS = {
    ".log": "日志文件", ".etl": "跟踪日志", ".txt": "文本", ".tmp": "临时文件", ".temp": "临时文件",
    ".bak": "备份文件", ".old": "旧版本备份", ".db": "数据库", ".sqlite": "数据库", ".sqlite3": "数据库",
    ".mdb": "数据库", ".dat": "数据文件", ".bin": "二进制数据", ".json": "JSON 数据", ".xml": "XML 数据",
    ".cache": "缓存数据", ".pak": "资源包", ".dll": "动态链接库", ".exe": "可执行文件", ".sys": "驱动 / 系统文件",
    ".dmp": "崩溃转储", ".cab": "压缩包", ".zip": "压缩包", ".7z": "压缩包", ".msi": "安装包",
    ".jpg": "图片", ".jpeg": "图片", ".png": "图片", ".gif": "图片", ".webp": "图片", ".ico": "图标",
    ".mp4": "视频", ".mp3": "音频", ".pdf": "PDF 文档", ".js": "脚本", ".ts": "脚本",
}


def format_size(num: float) -> str:
    """字节数 -> 人类可读的大小（按 Windows 的习惯使用 1024 进制）。"""
    num = float(num)
    if num < 1024:
        return f"{int(num):,} B"
    for unit in ("KB", "MB", "GB", "TB"):
        num /= 1024.0
        if num < 1024 or unit == "TB":
            if num < 10:
                return f"{num:.2f} {unit}"
            if num < 100:
                return f"{num:.1f} {unit}"
            return f"{num:.0f} {unit}"
    return f"{num:.0f} PB"


def format_datetime(ts: float) -> str:
    """时间戳 -> 'YYYY-MM-DD HH:MM'；无效时间返回空串。"""
    if not ts or ts < 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OSError, OverflowError, ValueError):
        return ""


def ext_of(name: str) -> str:
    """文件名 -> 小写扩展名（含点，例如 '.log'；没有扩展名则为空串）。

    等价于 os.path.splitext(name)[1].lower()，但省掉了 splitext 里为通用路径做的
    各种判断——扫描时每个文件都要调用一次，这里是个实打实的热点。
    """
    # 与 splitext 保持一致：开头的点不算扩展名分隔符（'.gitignore'、'..config' 都没有扩展名）
    name = name.lstrip(".")
    i = name.rfind(".")
    if i <= 0:
        return ""
    return name[i:].lower()


def flag_texts(node) -> list:
    table = FLAG_TEXT_DIR if isinstance(node, DirNode) else FLAG_TEXT_FILE
    return [text for flag, text in table.items() if node.flags & flag]


def top_limit(count: int, top_n: int) -> int:
    """某一层里要突出显示的项数（Top N 规则；主树、条形图和“文件类型”页共用，保证三处高亮的是同一批）。

    最多 top_n 项。如果这一层的项目数不到 top_n 的两倍，就只标出较大的一半左右——
    否则在一个只有 5 项的目录里 N=20 会让整层都被高亮，反而看不出重点。
    """
    return min(top_n, max(1, (count + 1) // 2))


class FileNode:
    __slots__ = ("name", "size", "mtime", "ext", "flags", "parent", "rank", "nlink")

    # 类属性：让调用方可以用同样的属性名读取目录和文件，而不必先判断类型
    file_count = 0
    dir_count = 0
    error_count = 0

    def __init__(self, name: str, size: int, mtime: float, ext: str, flags: int, parent: "DirNode"):
        self.name = name
        self.size = size      # 计入统计的大小（硬链接的后续引用为 0）
        self.mtime = mtime
        self.ext = ext
        self.flags = flags
        self.parent = parent
        self.rank = -1        # 在同级兄弟中按大小的排名（0 = 最大），由树模型维护；-1 表示未排名
        self.nlink = None     # 这份数据的硬链接总数（st_nlink）；只对做过去重检查的文件有值，None 表示没查过

    @property
    def path(self) -> str:
        return os.path.join(self.parent.path, self.name)


class DirNode:
    __slots__ = ("name", "path", "size", "mtime", "dirs", "files",
                 "file_count", "dir_count", "error_count", "flags", "err", "parent", "rank")

    def __init__(self, name: str, path: str, mtime: float = 0.0, parent: "DirNode | None" = None):
        self.name = name
        self.path = path          # 目录数量少得多，保存完整路径
        self.size = 0             # 子树内所有文件的大小之和
        self.mtime = mtime        # 子树内最新的修改时间
        self.dirs = []            # 直接子目录（DirNode）
        self.files = []           # 直接子文件（FileNode）
        self.file_count = 0       # 子树内文件总数（递归）
        self.dir_count = 0        # 子树内子目录总数（递归，不含链接目录）
        self.error_count = 0      # 子树内无法访问的项目数
        self.flags = 0
        self.err = None           # 目录自身无法列出时的错误信息
        self.parent = parent
        self.rank = -1


# ---------- 遍历 ----------

def iter_dirs(node: DirNode):
    """深度优先遍历 node 及其所有后代目录（用显式栈，避免深层目录递归溢出）。"""
    stack = [node]
    while stack:
        d = stack.pop()
        yield d
        stack.extend(d.dirs)


def iter_dirs_sorted(node: DirNode):
    """同 iter_dirs，但每一层的子目录按大小从大到小访问（用于导出，读起来更顺）。"""
    size_of = attrgetter("size")
    stack = [node]
    while stack:
        d = stack.pop()
        yield d
        stack.extend(sorted(d.dirs, key=size_of, reverse=True))


def iter_files(node: DirNode):
    """遍历 node 子树内的所有文件。"""
    for d in iter_dirs(node):
        yield from d.files


def describe(node) -> str:
    """节点的完整说明（用作悬浮提示）。"""
    lines = [node.path]
    if isinstance(node, DirNode):
        if node.flags & D_DENIED:
            lines.append(f"无法访问：{node.err}")
        elif node.flags & D_LINK:
            lines.append("这是一个目录链接（符号链接 / 联接点），为避免循环和重复统计没有跟随。")
        if node.flags & D_PARTIAL:
            lines.append("扫描被取消时这个目录还没有扫完，数据不完整。")
        if not node.flags & (D_LINK | D_DENIED):
            lines.append(f"{format_size(node.size)}（{node.size:,} 字节）"
                         f" · {node.file_count:,} 个文件 · {node.dir_count:,} 个子目录")
            if node.error_count:
                lines.append(f"其中有 {node.error_count} 个项目无法访问，未计入")
    else:
        lines.append(f"{format_size(node.size)}（{node.size:,} 字节） · 修改于 {format_datetime(node.mtime)}")
        nlink = node.nlink or 0
        if node.flags & F_HARDLINK_DUP:
            extra = f"（共 {nlink:,} 个引用）" if nlink > 1 else ""
            lines.append("硬链接：这份数据已在别处统计过一次，这里不重复计入" + extra + "。")
        elif node.flags & F_LINK:
            lines.append("符号链接：不跟随，按链接自身大小计。")
        elif nlink > 1:
            lines.append(f"这份数据有 {nlink:,} 个硬链接引用，其余引用按 0 计，避免重复统计。")
    return "\n".join(lines)


# ---------- 文件类型统计 ----------

class Analysis:
    """对一个目录（含所有后代）做的一次离线统计。"""
    __slots__ = ("ext_rows", "ext_files", "size", "file_count")

    def __init__(self, ext_rows, ext_files, size, file_count):
        self.ext_rows = ext_rows      # [(扩展名, 总字节, 文件数)]，按字节降序
        self.ext_files = ext_files    # {扩展名: [FileNode]} 该扩展名下最大的若干文件，按大小降序
        self.size = size
        self.file_count = file_count


def analyze(node: DirNode, per_ext_limit: int = 1000) -> Analysis:
    """一次遍历，同时得到：各扩展名占用、每种扩展名下最大的 per_ext_limit 个文件。

    大文件按扩展名分开保存，所以“只看 .log 的大文件”得到的是真正的 .log 前几名，
    而不是“全体前几名里恰好是 .log 的那些”。
    """
    exts = {}      # 扩展名 -> [总字节, 文件数]
    heaps = {}     # 扩展名 -> 小顶堆 [(大小, 序号, FileNode)]，堆里始终是该类型最大的若干个
    seq = itertools.count()
    push, replace = heapq.heappush, heapq.heapreplace
    stack = [node]
    while stack:
        d = stack.pop()
        for f in d.files:
            e = exts.get(f.ext)
            if e is None:
                exts[f.ext] = [f.size, 1]
            else:
                e[0] += f.size
                e[1] += 1
            if f.size > 0:
                h = heaps.get(f.ext)
                if h is None:
                    heaps[f.ext] = h = []
                item = (f.size, next(seq), f)
                if len(h) < per_ext_limit:
                    push(h, item)
                elif f.size > h[0][0]:
                    replace(h, item)
        stack.extend(d.dirs)

    ext_rows = sorted(((ext, v[0], v[1]) for ext, v in exts.items()),
                      key=lambda r: (-r[1], -r[2], r[0]))
    ext_files = {ext: [t[2] for t in sorted(h, reverse=True)] for ext, h in heaps.items()}
    return Analysis(ext_rows, ext_files, sum(v[0] for v in exts.values()), sum(v[1] for v in exts.values()))


def top_files(analysis: Analysis, ext: str | None = None, limit: int = 100) -> list:
    """从统计结果里取最大的 limit 个文件；ext 为 None 时不限扩展名（空串表示“无扩展名”）。"""
    if ext is not None:
        return analysis.ext_files.get(ext, [])[:limit]
    if not analysis.ext_files:
        return []
    merged = heapq.merge(*analysis.ext_files.values(), key=attrgetter("size"), reverse=True)
    return list(itertools.islice(merged, limit))
