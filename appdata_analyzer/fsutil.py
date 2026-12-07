"""Windows 文件系统相关的底层辅助函数（非 Windows 平台自动降级，方便开发调试）。"""
from __future__ import annotations

import os
import stat
import subprocess

IS_WINDOWS = os.name == "nt"

# 以下常量在所有平台上都给出默认值
FILE_ATTRIBUTE_DIRECTORY = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)


def to_extended_path(path: str) -> str:
    """把绝对路径转换成 Windows 的“扩展长度路径”（\\\\?\\ 前缀）。

    普通路径最长约 260 个字符，更深的路径在未开启长路径支持的机器上会直接报错；
    加上 \\\\?\\ 前缀后上限约为 32767 个字符。只用于文件系统调用，不用于显示。
    """
    if not IS_WINDOWS or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):  # UNC 路径 \\server\share\... -> \\?\UNC\server\share\...
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def entry_meta(entry) -> tuple:
    """读取一个目录条目的元信息，返回 (stat, 是否目录, 是否重解析点, 是否符号链接)。

    所有判断都不跟随链接。Windows 上这些信息全部来自目录枚举时顺带拿到的数据
    （FindFirstFile 的结果），所以不会产生额外的系统调用，也不需要打开文件本身
    ——即使文件正被别的程序独占，也能拿到大小。
    """
    st = entry.stat(follow_symlinks=False)
    if IS_WINDOWS:
        attrs = getattr(st, "st_file_attributes", 0)
        is_dir = bool(attrs & FILE_ATTRIBUTE_DIRECTORY)
        is_reparse = bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
        # 符号链接 / 目录联接点(junction) / OneDrive 占位文件等都是“重解析点”，
        # 这里只把 tag 为 IO_REPARSE_TAG_SYMLINK 的当作符号链接
        is_symlink = is_reparse and getattr(st, "st_reparse_tag", 0) == IO_REPARSE_TAG_SYMLINK
    else:
        is_dir = entry.is_dir(follow_symlinks=False)
        is_reparse = is_symlink = entry.is_symlink()
    return st, is_dir, is_reparse, is_symlink


def allocated_size(path: str, logical: int) -> int:
    """返回文件的实际磁盘占用（字节）。

    使用 Windows 的 GetCompressedFileSizeW：压缩文件返回压缩后大小，稀疏文件/OneDrive 占位符
    也会尽量反映实际分配大小；API 失败（文件被独占、路径失效等）时退回逻辑大小，宁可多算不漏算。
    """
    if not IS_WINDOWS:
        return logical
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        get_size = kernel32.GetCompressedFileSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD
        high = wintypes.DWORD(0)
        low = get_size(to_extended_path(path), ctypes.byref(high))
        if low == 0xFFFFFFFF and high.value == 0:      # INVALID_FILE_SIZE
            return logical
        value = (high.value << 32) | int(low)
        return value if value > 0 or logical == 0 else logical
    except Exception:
        return logical


def open_folder(path: str) -> None:
    """在资源管理器中打开目录。

    只对确认是目录的路径调用；如果扫描之后这个位置被换成了文件，这里会直接报错，
    而不会用默认程序把它“打开”。
    """
    if not os.path.isdir(path):
        raise FileNotFoundError(f"目录不存在：{path}")
    os.startfile(path)


def reveal_in_explorer(path: str) -> None:
    """在资源管理器中定位某个文件（打开它所在的文件夹并选中它）。

    注意这里用的是 explorer 的 /select 参数，而不是 os.startfile(path)：
    后者会“执行”文件（双击效果），对一个只读分析工具来说是不可接受的行为。
    """
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
    # explorer 的 /select 参数必须和路径连在一起作为一个参数，所以只能拼字符串
    subprocess.Popen(f'"{exe}" /select,"{path}"')
