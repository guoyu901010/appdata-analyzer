"""新功能的离线验证：磁盘占用 / 去重阈值 / ExtTab 真实扩展名 / 命令行参数。

不需要显示窗口的部分直接在这里跑；命令行 `--export` 的端到端链路要在独立进程里真实走一遍
（`main()` 会自己创建 QApplication 和窗口），所以用子进程跑一个小探针，跑完自动关窗。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(os.path.dirname(HERE), "appdata_analyzer")
sys.path.insert(0, APP_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fsutil import allocated_size  # noqa: E402
from model import Analysis, DirNode, F_HARDLINK_DUP, describe  # noqa: E402
from panels import ExtTab  # noqa: E402
from scanner import Scanner  # noqa: E402
import main as entry  # noqa: E402
from mainwindow import preset_paths  # noqa: E402

FAILS = []
app = QApplication(sys.argv)

# 子进程里跑的命令行探针：真实调用 main()，扫描结束后导出并自动关窗。
# 结果写到 result.json（UTF-8），避免走控制台编码把中文路径弄坏。
CLI_PROBE = r'''
import json, os, sys
sys.path.insert(0, os.environ["APP_DIR"])          # 由调用方传进来，探针自己不认识工作区结构
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QMessageBox
import mainwindow

HERE = os.path.dirname(os.path.abspath(__file__))
mainwindow._open_settings = lambda: QSettings(os.path.join(HERE, "cli.ini"), QSettings.Format.IniFormat)


class _FakeMessageBox:
    """顶掉“导出完成”对话框：否则 box.exec() 会把探针卡住等人点。"""

    Icon = QMessageBox.Icon
    StandardButton = QMessageBox.StandardButton
    ButtonRole = QMessageBox.ButtonRole

    def __init__(self, *_args, **_kwargs):
        self._action = None

    def addButton(self, button, *_role):
        self._action = button
        return button

    def exec(self):
        return QMessageBox.StandardButton.Ok

    def clickedButton(self):
        return None                    # 不点“打开所在文件夹”

    @staticmethod
    def information(*_args, **_kwargs):
        return QMessageBox.StandardButton.Ok

    @staticmethod
    def warning(*_args, **_kwargs):
        return QMessageBox.StandardButton.Ok


mainwindow.QMessageBox = _FakeMessageBox
state = {}


class Window(mainwindow.MainWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sig_exported.connect(self._done)
        self.sig_export_failed.connect(self._failed)
        QTimer.singleShot(120000, self._timeout)

    def _done(self, payload):
        state["rows"], state["path"] = payload[1], payload[2]
        QTimer.singleShot(50, self.close)

    def _failed(self, text):
        state["failed"] = text
        QTimer.singleShot(50, self.close)

    def _timeout(self):
        if self.isVisible():
            state["timeout"] = True
            self.close()


mainwindow.MainWindow = Window
import main as entry
argv = ["main.py", sys.argv[1], "--export", "dirs"]
if len(sys.argv) > 2:
    argv += ["--export-path", sys.argv[2]]
sys.argv = argv
state["code"] = entry.main()
with open(os.path.join(HERE, "result.json"), "w", encoding="utf-8") as f:
    json.dump(state, f, ensure_ascii=False)
print("CLI_PROBE_DONE")
'''


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def scan(root, **kwargs):
    holder = {}
    Scanner(root, on_finished=lambda r: holder.update(r=r), **kwargs).run()
    return holder["r"]


def test_cli_end_to_end(workdir: str, explicit_path: bool = False) -> None:
    """真实跑一遍 main() 的命令行导出链路（子进程里起一个真实窗口，扫完自动退出）。"""
    probe = os.path.join(workdir, "cli_probe.py")
    with open(probe, "w", encoding="utf-8") as f:
        f.write(CLI_PROBE)
    target = os.path.join(workdir, "scan_me")
    os.makedirs(target, exist_ok=True)
    for i in range(3):
        with open(os.path.join(target, f"f{i}.log"), "wb") as f:
            f.write(b"y" * (i + 1) * 1024)
    # 把导出目录钉在工作区里，避免写到用户的“文档”目录；cli.ini 就是探针自己的设置文件
    exports = os.path.join(workdir, "exports")
    os.makedirs(exports, exist_ok=True)
    with open(os.path.join(workdir, "cli.ini"), "w", encoding="utf-8") as f:
        f.write("[General]\nexportDir=" + exports.replace("\\", "\\\\") + "\n")
    env = dict(os.environ)
    env["TEMP"] = workdir
    env["TMP"] = workdir
    env["APP_DIR"] = APP_DIR
    explicit = os.path.join(exports, "explicit.csv")
    cmd = [sys.executable, probe, target] + ([explicit] if explicit_path else [])
    proc = subprocess.run(cmd, cwd=APP_DIR,
                          env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)
    out = proc.stdout or ""
    check("CLI_PROBE_DONE" in out, f"命令行探针跑完了（退出码 {proc.returncode}）")
    result_file = os.path.join(workdir, "result.json")
    if not os.path.exists(result_file):
        print("     stdout:", out[-600:])
        print("     stderr:", (proc.stderr or "")[-600:])
        return
    with open(result_file, encoding="utf-8") as f:
        state = json.load(f)
    path = state.get("path", "")
    check(state.get("code") == 0 and not state.get("timeout") and "failed" not in state,
          f"扫描 + 导出结束后正常退出（{ {k: v for k, v in state.items() if k != 'path'} }）")
    check(bool(path) and os.path.exists(path), f"导出的 CSV 真的写出来了：{path or '(没有路径)'}")
    if explicit_path:
        check(os.path.normcase(os.path.abspath(path)) == os.path.normcase(explicit),
              f"--export-path 指定的位置就是落盘位置：{path}")
    else:
        check(bool(path) and os.path.dirname(os.path.abspath(path)) == os.path.abspath(exports),
              "导出的 CSV 落在设置里的导出目录（没有写到用户的“文档”目录）")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = f.read().splitlines()
        check(len(rows) >= 2 and rows[0].startswith("路径"), f"CSV 有表头和数据行（{len(rows) - 1} 行数据）")


def main():
    print("== 磁盘占用与硬链接阈值 ==")
    base = tempfile.mkdtemp(prefix="appdata_analyzer_features_")
    try:
        path = os.path.join(base, "a.bin")
        with open(path, "wb") as f:
            f.write(b"x" * (2 * 1024 * 1024))
        logical = os.path.getsize(path)
        allocated = allocated_size(path, logical)
        check(allocated >= logical, f"普通文件的磁盘占用 >= 逻辑大小（{allocated:,} / {logical:,}）")

        os.link(path, os.path.join(base, "b.bin"))
        r1 = DirNode("x", base)
        scan(r1, dedupe_min_size=1024 * 1024)
        r2 = DirNode("x", base)
        scan(r2, dedupe_min_size=10 * 1024 * 1024)
        check(r2.size > r1.size, f"可调去重阈值生效（1 MB 阈值 {r1.size:,}，10 MB 阈值 {r2.size:,}）")

        r3 = DirNode("x", base)
        res3 = scan(r3, use_allocated_size=True)
        check(r3.size > 0 and res3.stats.files == 2, f"按磁盘占用统计可运行（{r3.size:,} 字节）")

        # 硬链接计数记到了节点上（悬浮提示要用）：a.bin 是第一次出现，b.bin 是重复引用，两个都 stat 过
        first = next(f for f in r1.files if f.name == "a.bin")
        dup = next(f for f in r1.files if f.name == "b.bin")
        check(first.nlink == 2 and not first.flags & F_HARDLINK_DUP,
              f"第一次出现的硬链接记录了引用数（nlink={first.nlink}）且不标“未重复计入”")
        check(bool(dup.flags & F_HARDLINK_DUP) and dup.nlink == 2 and dup.size == 0,
              f"重复引用标了 F_HARDLINK_DUP、大小为 0、引用数 {dup.nlink}")
        check("2 个引用" in describe(dup) and "硬链接引用" in describe(first),
              "悬浮提示写出了硬链接引用数（两个视角都有）")
        r4 = DirNode("x", base)
        scan(r4, dedupe_hardlinks=False)
        check(all(f.nlink is None for f in r4.files), "关闭去重时不做额外 stat，nlink 保持 None")

        print("\n== ExtTab 双击发真实扩展名 ==")
        ext = ExtTab()
        ext.show_analysis(Analysis([(".txt", 100, 2), ("", 50, 1)], {}, 150, 3), 20)
        got = []
        ext.activated.connect(got.append)
        for i in range(ext.tree.topLevelItemCount()):
            ext.tree.itemDoubleClicked.emit(ext.tree.topLevelItem(i), 0)
        check(got == [".txt", ""], f"双击扩展名行发出真实扩展名：{got}")

        print("\n== 默认目录与下拉预设 ==")
        expect_first = os.path.join(os.path.expandvars("%USERPROFILE%"), "AppData")
        presets = preset_paths()
        check(bool(presets) and os.path.normcase(presets[0]) == os.path.normcase(expect_first),
              f"下拉预设第一项是整个 AppData 目录（前两项：{presets[:2]}）")

        print("\n== CLI 参数 ==")
        check(entry._parse_cli(["main.py", r"C:\Temp", "--export", "dirs"]) == (r"C:\Temp", "dirs", None),
              "解析位置参数和 --export")
        check(entry._parse_cli(["main.py"]) == (None, None, None), "无参数时返回默认值")
        check(entry._parse_cli(["main.py", r"C:\Temp", "--export=files"]) == (r"C:\Temp", "files", None),
              "支持 --export=files 写法")
        # --export-path：自动补 .csv、解析成绝对路径；单独出现、目录不存在都要报错
        target_csv = os.path.join(base, "cli", "out.csv")
        os.makedirs(os.path.dirname(target_csv), exist_ok=True)
        parsed = entry._parse_cli(["main.py", r"C:\Temp", "--export", "dirs", "--export-path", target_csv])
        check(parsed[2] == os.path.normpath(os.path.abspath(target_csv)), f"--export-path 解析成绝对路径：{parsed[2]}")
        parsed = entry._parse_cli(["main.py", "--export=dirs", "--export-path=" + os.path.join(base, "cli", "noext")])
        check(parsed[2].lower().endswith(".csv"), f"没有后缀时自动补 .csv：{parsed[2]}")
        for bad_args, why in ((["--export-path", "x.csv"], "只有 --export-path 没有 --export"),
                              (["--export", "dirs", "--export-path", os.path.join(base, "nope", "x.csv")],
                               "--export-path 的父目录不存在")):
            try:
                entry._parse_cli(["main.py"] + bad_args)
                check(False, f"应当报错：{why}")
            except ValueError:
                check(True, f"参数错误能报出来：{why}")

        print("\n== 命令行导出的端到端链路（真实窗口，扫完自动关） ==")
        workdir = tempfile.mkdtemp(prefix="appdata_analyzer_cli_")
        try:
            test_cli_end_to_end(workdir)
            print("\n== --export-path 指定导出文件 ==")
            test_cli_end_to_end(workdir, explicit_path=True)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print(f"\n{len(FAILS)} 项失败")
    for f in FAILS:
        print("   -", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
