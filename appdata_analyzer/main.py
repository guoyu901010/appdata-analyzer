"""程序入口：python main.py

依赖：Python 3.10+ 和 PySide6（pip install PySide6）。

命令行用法：

    python main.py                                     自动扫描整个 AppData
    python main.py <目录>                              启动后扫描指定目录（支持环境变量）
    python main.py <目录> --export dirs                扫描结束后导出到默认导出目录
    python main.py <目录> --export dirs --export-path D:/out.csv
                                                       导出到指定文件（不弹保存框）
    python main.py --help                              显示用法

指定了 --export / --export-path 时按“批处理”模式运行：不弹任何对话框，
导出成功打印路径并以 0 退出，导出失败写给 stderr 并以 1 退出，参数错误以 2 退出。
"""
from __future__ import annotations

import os
import sys

EXPORT_KINDS = ("dirs", "files", "exts")
USAGE = (
    "用法：python main.py [目录] [--export dirs|files|exts] [--export-path <文件>]\n"
    "\n"
    "  目录            要扫描的目录，支持环境变量；省略时扫描整个 AppData\n"
    "  --export, -e    扫描结束后导出 CSV：dirs（目录汇总）/ files（文件明细）/ exts（文件类型统计）\n"
    "  --export-path   导出到这个文件；不指定时写到设置里的导出目录\n"
    "  --help, -h      显示这段说明\n"
    "\n"
    "指定 --export 后按批处理模式运行：不弹对话框，成功退出码 0、失败 1。"
)


def _native_message(title: str, text: str) -> None:
    """还没有 Qt 可用时（或参数错误时），用系统自带的消息框报错。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        print(f"{title}\n{text}", file=sys.stderr)


def _resolve_export_path(text: str) -> str:
    """把 --export-path 的值解析成规范化的绝对路径，并要求父目录已存在、后缀是 .csv。"""
    path = os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser(text.strip().strip('"')))))
    if not path.lower().endswith(".csv"):
        path += ".csv"
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        raise ValueError(f"--export-path 的目录不存在：\n{parent}")
    return path


def _parse_cli(argv: list) -> tuple:
    """解析命令行，返回 (目录, 导出类型, 导出路径)，没用到的项是 None。"""
    path = None
    export = None
    export_path = None
    args = argv[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--help", "-h"):
            print(USAGE)
            raise SystemExit(0)
        if arg in ("--export", "-e"):
            if i + 1 >= len(args):
                raise ValueError("--export 后缺少类型（dirs / files / exts）")
            export = args[i + 1].lower()
            i += 2
            continue
        if arg.startswith("--export="):
            export = arg.split("=", 1)[1].lower()
            i += 1
            continue
        if arg == "--export-path":
            if i + 1 >= len(args):
                raise ValueError("--export-path 后缺少文件路径")
            export_path = args[i + 1]
            i += 2
            continue
        if arg.startswith("--export-path="):
            export_path = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("-"):
            raise ValueError(f"未知参数：{arg}")
        if path is not None:
            raise ValueError("只能指定一个目录")
        path = arg
        i += 1
    if export is not None and export not in EXPORT_KINDS:
        raise ValueError("--export 只支持 dirs / files / exts")
    if export_path is not None:
        if export is None:
            raise ValueError("--export-path 要和 --export 一起用（否则不知道该导出哪种 CSV）")
        export_path = _resolve_export_path(export_path)
    return path, export, export_path


def main() -> int:
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QStyleFactory
    except ImportError:
        _native_message("缺少 PySide6",
                        "本工具需要 PySide6。\n\n请在命令行里执行：\n\n"
                        "    pip install PySide6\n\n然后再运行 python main.py")
        return 2

    if sys.platform == "win32":
        try:
            import ctypes
            # 让任务栏图标独立成一组，而不是挂在 python.exe 下面
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AppDataAnalyzer.App")
        except Exception:
            pass

    app = QApplication(sys.argv)
    # Qt 6.7+ 自带的 Windows 11 风格；旧版本自动退回系统默认风格
    if "windows11" in QStyleFactory.keys():
        app.setStyle("windows11")

    from mainwindow import APP_NAME, MainWindow
    app.setApplicationName(APP_NAME)
    try:
        initial_path, export_kind, export_path = _parse_cli(sys.argv)
    except ValueError as exc:
        _native_message("命令行参数错误", str(exc))
        return 2

    if initial_path:
        window = MainWindow(auto_scan=False)   # 指定了目录：先设置路径，再手动启动扫描
        window.path_box.setCurrentText(initial_path)
    else:
        window = MainWindow()                  # 没有参数：沿用默认的自动扫描（整个 AppData）
    if export_kind:
        window._cli_export = True              # 批处理模式：不弹模态框，导出完成后自动退出
        window.sig_finished.connect(
            lambda _result, kind=export_kind, target=export_path: window.export_default(kind, target))
    if initial_path:
        QTimer.singleShot(100, window.start_scan)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
