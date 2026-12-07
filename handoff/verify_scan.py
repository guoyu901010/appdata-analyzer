"""扫描引擎的离线验证（不需要界面，不修改系统任何设置）。

在临时目录里构造：普通文件、硬链接、指向上级的目录联接点(junction)、超过 260 字符的深路径，
核对扫描结果、文件类型统计和 CSV 导出；再验证“取消扫描”和“根目录无权限”两条路径；
结束前删除临时目录。

用法（在任何目录下都可以）：python handoff/verify_scan.py
"""
import csv
import os
import shutil
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "appdata_analyzer"))

from exporter import export_dirs, export_extensions, export_files  # noqa: E402
from fsutil import to_extended_path  # noqa: E402
from model import (D_DENIED, D_LINK, D_PARTIAL, DirNode, F_HARDLINK_DUP,  # noqa: E402
                   analyze, iter_dirs, iter_files, top_files)
import scanner  # noqa: E402
from scanner import Scanner, format_summary  # noqa: E402

KiB, MiB = 1024, 1024 ** 2
CANCEL_AFTER_FILES = 10_000     # 测“取消扫描”时：扫到这么多个文件之后再取消，保留下来的才是真正的“部分结果”
FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def scan_sync(root, **kwargs):
    """在当前线程里同步跑完一次扫描，返回 ScanResult。"""
    holder = {}
    Scanner(root, on_finished=lambda res: holder.update(res=res),
            on_failed=lambda tb: holder.update(failed=tb), **kwargs).run()
    assert "failed" not in holder, holder.get("failed")
    return holder["res"]


def check_invariants(root):
    """独立于扫描器实现的核对：每个目录的累计值必须等于它的直接子节点之和。"""
    for d in iter_dirs(root):
        assert d.size == sum(c.size for c in d.files) + sum(c.size for c in d.dirs), f"大小不一致: {d.path}"
        assert d.file_count == len(d.files) + sum(c.file_count for c in d.dirs), f"文件数不一致: {d.path}"
        assert d.dir_count == len([c for c in d.dirs if not c.flags & D_LINK]) + sum(c.dir_count for c in d.dirs), d.path
        for c in d.files + d.dirs:
            assert c.parent is d and c.mtime <= d.mtime, f"时间没有向上汇总: {d.path}"


def find(root, name):
    for d in iter_dirs(root):
        for node in d.dirs + d.files:
            if node.name == name:
                return node
    raise KeyError(name)


def build_fixture(base):
    """建测试数据。返回 (最深那层的目录路径, junction 的路径 或 None)。"""

    def write(rel, size):
        path = os.path.join(base, rel)
        os.makedirs(to_extended_path(os.path.dirname(path)), exist_ok=True)
        with open(to_extended_path(path), "wb") as f:      # 用长路径前缀创建，不依赖系统的长路径设置
            f.write(b"\0" * size)

    write("root.txt", 1000)
    write(os.path.join("A", "big.bin"), 5 * MiB)
    write(os.path.join("A", "sub", "mid.log"), 2 * MiB)
    write(os.path.join("A", "sub", "empty.tmp"), 0)
    deep = os.path.join(base, "A", "deep")
    while len(deep) < 300:
        deep = os.path.join(deep, "d" * 40)
    write(os.path.join(deep, "leaf.bin"), MiB + 1)
    os.makedirs(os.path.join(base, "B"))
    os.link(os.path.join(base, "A", "big.bin"), os.path.join(base, "B", "hardlink.bin"))   # 硬链接不需要特权
    junction = os.path.join(base, "B", "loop_to_root")
    try:
        import _winapi
        _winapi.CreateJunction(base, junction)              # 指向上级的目录联接点
    except (ImportError, OSError) as exc:
        print("  (无法创建 junction，跳过这一项:", exc, ")")
        junction = None
    os.makedirs(os.path.join(base, "E_empty"))
    return deep, junction


def test_fixture(base, deep, junction):
    print("== 夹具：硬链接 / junction 循环 / 深路径 ==")
    root = DirNode(os.path.basename(base), base)
    res = scan_sync(root, on_progress=lambda p: None)
    check_invariants(root)
    expected = 1000 + 5 * MiB + 2 * MiB + MiB + 1
    check(res.cancelled is False and root.size == expected,
          f"总量 {root.size:,} 字节（期望 {expected:,}）：硬链接和 junction 都没有重复计入")
    check(res.stats.hardlink_dups == 1 and res.stats.hardlink_dup_size == 5 * MiB, "硬链接：第二次出现的 5 MB 未重复计入")
    dup = find(root, "hardlink.bin")
    check(bool(dup.flags & F_HARDLINK_DUP) and dup.size == 0, "硬链接的重复项被标记，大小记为 0")
    if junction:
        loop = find(root, "loop_to_root")
        check(bool(loop.flags & D_LINK) and not loop.dirs and not loop.files and res.stats.dir_links == 1,
              "junction 指向上级：只登记不跟随，没有死循环")
    check(sum(1 for f in iter_files(root) if f.name == "leaf.bin") == 1,
          f"深路径（{len(os.path.join(deep, 'leaf.bin'))} 字符）下的文件被统计到")
    # 夹具里的文件：root.txt、big.bin、mid.log、empty.tmp、leaf.bin、hardlink.bin（硬链接也是一个文件）
    check(root.file_count == 6 and root.dir_count == res.stats.dirs, f"文件数 {root.file_count}（期望 6）")

    root2 = DirNode("x", base)
    res2 = scan_sync(root2, dedupe_hardlinks=False)
    check_invariants(root2)
    check(root2.size == expected + 5 * MiB and res2.stats.hardlink_dups == 0, "关闭硬链接去重后 5 MB 被重复计入")
    return root


def test_analysis_and_export(base, root):
    print("\n== 文件类型统计 ==")
    an = analyze(root)
    rows = {ext: (size, count) for ext, size, count in an.ext_rows}
    # .bin = big.bin(5 MB) + leaf.bin(1 MB+1) + hardlink.bin(按 0 计)
    check(rows.get(".log") == (2 * MiB, 1) and rows.get(".bin") == (5 * MiB + MiB + 1, 3),
          f"按扩展名汇总：{ {k: v for k, v in rows.items()} }")
    check(an.size == root.size and an.file_count == root.file_count, "统计的总量与扫描结果一致")
    check([f.name for f in top_files(an, None, 3)] == ["big.bin", "mid.log", "leaf.bin"], "最大的三个文件")
    check([f.name for f in top_files(an, ".log", 10)] == ["mid.log"], "按扩展名取大文件")

    print("\n== CSV 导出 ==")
    out = os.path.join(base, "out")
    os.makedirs(out)
    n_dirs = export_dirs(root, os.path.join(out, "dirs.csv"), root.size)
    n_files = export_files(root, os.path.join(out, "files.csv"))
    n_ext = export_extensions(an, os.path.join(out, "exts.csv"))
    check(n_dirs == sum(1 for _ in iter_dirs(root)) and n_files == root.file_count and n_ext == len(an.ext_rows),
          f"行数：目录 {n_dirs} / 文件 {n_files} / 扩展名 {n_ext}")
    with open(os.path.join(out, "files.csv"), "rb") as f:
        check(f.read(3) == b"\xef\xbb\xbf", "CSV 带 UTF-8 BOM（Excel 直接打开不乱码）")
    with open(os.path.join(out, "dirs.csv"), encoding="utf-8-sig", newline="") as f:
        table = list(csv.reader(f))
    check(table[0][0] == "路径" and table[1][0] == base and int(table[1][5]) == root.file_count,
          "目录 CSV 的第一行数据是扫描根目录")


def build_cancel_fixture(base):
    """建一个足够大的临时夹具，保证扫描一定能在某一层目录内部取消；不依赖真实用户目录。"""
    os.makedirs(to_extended_path(base), exist_ok=True)
    big_dir = os.path.join(base, "big")
    os.makedirs(to_extended_path(big_dir), exist_ok=True)
    # 全部文件放在一个顶级目录下：取消时扫描栈里还有这个目录，才能验证 D_PARTIAL 的传播
    for i in range(CANCEL_AFTER_FILES * 2):
        with open(to_extended_path(os.path.join(big_dir, f"f{i:05d}.dat")), "wb") as f:
            f.write(b"\0")


def test_cancel(base):
    print("\n== 取消扫描（临时夹具）==")
    target = os.path.join(base, "cancel")
    build_cancel_fixture(target)
    root = DirNode("cancel", target)
    cancel = threading.Event()

    def on_progress(progress):          # 扫到足够多的文件之后再取消，保留下来的才是真正的“部分结果”
        if progress.files >= CANCEL_AFTER_FILES:
            cancel.set()

    old_interval = scanner.PROGRESS_INTERVAL
    scanner.PROGRESS_INTERVAL = 0.0          # 夹具很小，保证每个批次的进度回调都能及时看到并触发取消
    try:
        res = scan_sync(root, cancel=cancel, on_progress=on_progress)
    finally:
        scanner.PROGRESS_INTERVAL = old_interval
    check_invariants(root)
    if not res.cancelled:
        check(False, f"取消测试没有在扫描途中触发（扫完 {res.stats.files:,} 个文件，阈值 {CANCEL_AFTER_FILES:,}）")
        return
    partial = sum(1 for d in iter_dirs(root) if d is not root and d.flags & D_PARTIAL)
    # 访问过的每一个文件都必须还在树里（file_count == stats.files），没扫完的目录从最深一层往上逐个封存并打标记
    check(res.cancelled and res.elapsed < 20 and bool(root.flags & D_PARTIAL) and partial > 0
          and root.file_count >= CANCEL_AFTER_FILES and root.file_count == res.stats.files,
          f"取消成功（{res.elapsed:.2f} 秒），保留部分结果：{root.file_count:,} 个文件一个不少，"
          f"{partial:,} 个目录标了“未扫完”")
    check("已取消" in format_summary(res), "摘要标明是部分结果")


def test_denied_root():
    print("\n== 根目录无权限 ==")
    # 这个系统目录普通用户和管理员都打不开，正好不用改任何权限就能测试
    denied = (os.environ.get("SystemDrive") or "C:") + "\\" + "System Volume Information"
    try:
        with os.scandir(denied):
            print("  (该目录当前可以访问，跳过这一项)")
            return
    except OSError:
        pass
    root = DirNode("svi", denied)
    res = scan_sync(root)
    check(res.cancelled is False and bool(root.flags & D_DENIED) and len(res.errors) == 1,
          f"根目录打不开：扫描正常结束并记录原因：{root.err}")
    check("无法访问" in format_summary(res), "摘要里有错误清单")


def main():
    base = tempfile.mkdtemp(prefix="appdata_analyzer_verify_")
    junction = None
    try:
        deep, junction = build_fixture(base)
        root = test_fixture(base, deep, junction)
        test_analysis_and_export(base, root)
        test_cancel(base)
        test_denied_root()
    finally:
        if junction:
            os.rmdir(junction)                              # 只删除链接本身，不会动到它指向的目录
        shutil.rmtree(to_extended_path(base), ignore_errors=True)
        print("\n临时目录已清理:", not os.path.exists(base))
    print(f"\n{len(FAILS)} 项失败")
    for f in FAILS:
        print("   -", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
