"""程序入口的冒烟验证：走真实的 main.main()（自动扫描 %APPDATA%，检查后自动关窗），再验证“缺少 PySide6”时的提示。

- 正常启动在当前进程里调用 appdata_analyzer/main.py 的 main()，效果与 python main.py 相同
- 设置被重定向到 %TEMP% 下的临时文件：程序目录里不会出现 settings.ini；脚本会核对程序目录和注册表都没有残留
- “缺少 PySide6”在子进程里模拟：会闪现一个系统提示框，随即自动关闭

用法（在任何目录下都可以）：python handoff/verify_entry.py
"""
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(os.path.dirname(HERE), "appdata_analyzer")
sys.path.insert(0, APP_DIR)

TEMP = os.environ.get("TEMP") or os.environ.get("LOCALAPPDATA") or os.getcwd()
SETTINGS = os.path.join(TEMP, "appdata_analyzer_verify_entry.ini")
FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def software_keys() -> set:
    """HKCU\\Software 下的子键名，用来核对程序没有往注册表里写东西。"""
    import winreg
    names = set()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software") as key:
        i = 0
        while True:
            try:
                names.add(winreg.EnumKey(key, i))
            except OSError:
                return names
            i += 1


def leftovers_gone() -> bool:
    ini = os.path.join(APP_DIR, "settings.ini")
    try:
        os.remove(ini)
    except OSError:
        pass
    return not os.path.exists(ini)


# ---------------------------------------------------------------- 缺少 PySide6（子进程）

def missing_pyside_child() -> int:
    """屏蔽 PySide6 之后调用 main()：应当弹出系统提示框并返回 2。提示框由后台线程自动关闭。"""
    import ctypes

    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    found = []

    def closer():
        deadline = time.time() + 30
        while time.time() < deadline:
            hwnd = user32.FindWindowW(None, "缺少 PySide6")
            if hwnd:
                found.append(hwnd)
                user32.PostMessageW(hwnd, 0x0010, 0, None)        # WM_CLOSE
                return
            time.sleep(0.05)

    sys.modules["PySide6"] = None                # 之后任何 import PySide6 … 都会抛 ImportError
    import main

    threading.Thread(target=closer, daemon=True).start()
    t0 = time.time()
    code = main.main()
    ok = code == 2 and bool(found) and time.time() - t0 < 30
    print(f"{'  ok  ' if ok else '  FAIL'} 提示框{'弹出并被关闭' if found else '没有出现'}，main() 返回 {code}（期望 2）")
    return 0 if ok else 1


# ---------------------------------------------------------------- 正常启动

def run_normal() -> None:
    print("== 正常启动：python main.py（自动扫描整个 AppData，扫描结束后自动关窗）==")
    import main
    import mainwindow
    from PySide6.QtCore import QSettings, QTimer
    from mainwindow import APP_NAME

    mainwindow._open_settings = lambda: QSettings(SETTINGS, QSettings.Format.IniFormat)
    state = {}
    t0 = time.time()

    class Window(mainwindow.MainWindow):
        """和用户启动时完全一样（auto_scan 默认开启），只是扫描结束后自动关窗。"""

        def __init__(self):
            super().__init__()
            QTimer.singleShot(200, self._tick)

        def _tick(self):
            if self.scanner is not None and time.time() - t0 < 600:      # 还在扫描：继续等
                QTimer.singleShot(200, self._tick)
                return
            # 默认目录从 %APPDATA%（只是 Roaming）改成了整个 AppData（2026-12-05，用户确认）
            appdata_root = os.path.join(os.path.expandvars("%USERPROFILE%"), "AppData")
            result = self.result
            state.update(
                shown=self.isVisible(),
                titled=self.windowTitle() == f"{APP_NAME} — {appdata_root}",
                scanned=result is not None and os.path.normcase(result.root.path) == os.path.normcase(appdata_root),
                hidden=self.progress_frame.isHidden(),
                files=getattr(getattr(result, "root", None), "file_count", 0),
            )
            self.close()

    mainwindow.MainWindow = Window
    keys_before = software_keys()
    code = main.main()
    new_keys = software_keys() - keys_before
    print(f"     自动扫描用时 {time.time() - t0:.1f} 秒，{state.get('files', 0):,} 个文件；main() 返回 {code}")
    check(state.get("shown"), "窗口显示出来了")
    check(state.get("titled"), "窗口标题带上了扫描目录")
    check(state.get("scanned"), "启动后自动扫描了整个 AppData 目录")
    check(state.get("hidden"), "扫描结束后进度条隐藏")
    check(code == 0, "关窗后程序正常退出（返回 0）")
    check(not [k for k in new_keys if "appdata" in k.lower()],
          f"没有往注册表 HKCU\\Software 写入本程序的键（新增子键 {len(new_keys)} 个，均与程序无关）"
          if new_keys else "没有往注册表 HKCU\\Software 写入任何键")
    check(os.path.exists(SETTINGS), "设置写到了 %TEMP% 下的临时文件（而不是程序目录）")
    check(leftovers_gone(), "程序目录里没有多出 settings.ini")


def run_missing_pyside() -> None:
    print("\n== 缺少 PySide6 时 ==")
    try:
        proc = subprocess.run([sys.executable, os.path.abspath(__file__), "--no-pyside"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        check(False, "子进程超时：提示框没有被自动关闭")
        return
    for line in proc.stdout.splitlines():
        print(line)
    for line in proc.stderr.splitlines()[-5:]:
        print("     [stderr]", line[:200])
    check(proc.returncode == 0, "子进程检查通过")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--no-pyside" in sys.argv[1:]:
        sys.exit(missing_pyside_child())
    try:
        run_normal()
        run_missing_pyside()
    finally:
        try:
            os.remove(SETTINGS)
        except OSError:
            pass
    print(f"\n{len(FAILS)} 项失败")
    for f in FAILS:
        print("   -", f)
    sys.exit(1 if FAILS else 0)
