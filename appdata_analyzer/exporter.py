"""把扫描结果导出为 CSV。

统一使用 UTF-8 带 BOM（utf-8-sig）编码：中文 Windows 上的 Excel 双击打开不会乱码。
导出函数只读取内存中的节点树，可以放在后台线程里调用。
"""
from __future__ import annotations

import csv

from model import (flag_texts, format_datetime, format_size, iter_dirs_sorted, iter_files)


def _open(path: str):
    # newline="" 是 csv 模块的要求，否则 Windows 上会出现空行
    return open(path, "w", newline="", encoding="utf-8-sig")


def _share(part: int, whole: int) -> str:
    return f"{part * 100.0 / whole:.2f}%" if whole > 0 else ""


def export_dirs(node, csv_path: str, total_size: int) -> int:
    """导出 node 及其所有后代目录（每个目录一行，大的子目录排在前面）。返回数据行数。"""
    with _open(csv_path) as f:
        w = csv.writer(f)
        w.writerow(["路径", "大小(字节)", "大小", "占扫描总量", "占父目录", "文件数",
                    "子目录数", "无法访问项数", "最新修改时间", "备注"])
        rows = 0
        for d in iter_dirs_sorted(node):
            parent = d.parent
            w.writerow([
                d.path,
                d.size,
                format_size(d.size),
                _share(d.size, total_size),
                "" if d is node else _share(d.size, parent.size),
                d.file_count,
                d.dir_count,
                d.error_count,
                format_datetime(d.mtime),
                "；".join(flag_texts(d)),
            ])
            rows += 1
    return rows


def export_files(node, csv_path: str) -> int:
    """导出 node 子树内的所有文件（每个文件一行）。返回数据行数。"""
    with _open(csv_path) as f:
        w = csv.writer(f)
        w.writerow(["路径", "大小(字节)", "大小", "修改时间", "扩展名", "备注"])
        rows = 0
        for file in iter_files(node):
            w.writerow([
                file.path,
                file.size,
                format_size(file.size),
                format_datetime(file.mtime),
                file.ext or "(无扩展名)",
                "；".join(flag_texts(file)),
            ])
            rows += 1
    return rows


def export_extensions(analysis, csv_path: str) -> int:
    """导出文件类型统计（Analysis.ext_rows）。返回数据行数。"""
    with _open(csv_path) as f:
        w = csv.writer(f)
        w.writerow(["扩展名", "大小(字节)", "大小", "占比", "文件数"])
        rows = 0
        for ext, size, count in analysis.ext_rows:
            w.writerow([ext or "(无扩展名)", size, format_size(size),
                        _share(size, analysis.size), count])
            rows += 1
    return rows
