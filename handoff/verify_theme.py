"""深浅色的离线验证：不显示窗口，量“按钮文字像素”而不是只比较 QPalette。

- 用 WA_DontShowOnScreen 创建窗口：grab() 出来的像素和真实显示一致（此前逐像素核对过）
- 覆盖“窗口创建之前就是深色”和“运行中浅 ↔ 深切换”两条路径
- 带样式表的按钮（“开始扫描”）palette 可能跟着变但绘制颜色不跟着变，所以必须量像素

用法（在任何目录下都可以）：python handoff/verify_theme.py
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(os.path.dirname(HERE), "appdata_analyzer")
sys.path.insert(0, APP_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from PySide6.QtCore import QSettings, Qt  # noqa: E402
from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QStyleFactory  # noqa: E402

FAILS = []
SETTINGS = os.path.join(tempfile.gettempdir(), "appdata_analyzer_verify_theme.ini")

app = QApplication(sys.argv)
if "windows11" in QStyleFactory.keys():
    app.setStyle("windows11")

import mainwindow  # noqa: E402
import theme as theme_mod  # noqa: E402
from mainwindow import MainWindow  # noqa: E402

mainwindow._open_settings = lambda: QSettings(SETTINGS, QSettings.Format.IniFormat)


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def pump(seconds=0.5):
    import time
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def text_pixels(widget, light: bool) -> int:
    """统计按钮上“浅色文字”（或深色文字）像素的个数。"""
    img = widget.grab().toImage()
    count = 0
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if light:
                hit = c.red() >= 240 and c.green() >= 240 and c.blue() >= 240
            else:
                hit = c.red() <= 60 and c.green() <= 60 and c.blue() <= 60
            count += hit
    return count


def palettes_out_of_sync(win) -> list:
    """文字色没有跟着应用调色板走的工具栏按钮。"""
    bad = []
    for button in (win.browse_btn, win.scan_btn, win.stop_btn, win.export_btn, win.open_btn, win.copy_btn):
        group = QPalette.ColorGroup.Disabled if not button.isEnabled() else QPalette.ColorGroup.Normal
        if (button.palette().color(group, QPalette.ColorRole.ButtonText)
                != app.palette().color(group, QPalette.ColorRole.ButtonText)):
            bad.append(button.text())
    return bad


def main():
    hints = app.styleHints()
    original = hints.colorScheme()
    # original 是系统真实主题；模拟切换只在中间两节做，结束时恢复它

    print("== 窗口创建之前就是深色 ==")
    hints.setColorScheme(Qt.ColorScheme.Dark)
    pump(0.6)
    win = MainWindow(auto_scan=False)
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    win.show()
    pump(0.6)
    check(theme_mod.current().dark, "创建窗口前就是深色：Theme 是深色")
    light = text_pixels(win.scan_btn, light=True)
    check(light >= 20, f"深色下“开始扫描”按钮有浅色文字像素（{light} 个）")
    stale = palettes_out_of_sync(win)
    check(not stale, "深色下 6 个工具栏按钮的文字色都等于应用调色板"
          + (f"（不同步：{'、'.join(stale)}）" if stale else ""))

    print("\n== 运行中切到浅色 ==")
    hints.setColorScheme(Qt.ColorScheme.Light)
    pump(0.8)
    check(not theme_mod.current().dark, "运行中切到浅色：Theme 已重算")
    dark = text_pixels(win.scan_btn, light=False)
    # 浅色模式下按钮背景本身就是接近白色的，所以这里只要求“出现深色文字像素”，
    # 不能像深色模式那样断言另一种像素为 0（背景会误入统计）
    check(dark >= 20, f"浅色下“开始扫描”按钮的文字变成深色（深色像素 {dark} 个）")
    stale = palettes_out_of_sync(win)
    check(not stale, "浅色下 6 个工具栏按钮的文字色也正确"
          + (f"（不同步：{'、'.join(stale)}）" if stale else ""))

    print("\n== 再切回深色 ==")
    hints.setColorScheme(Qt.ColorScheme.Dark)
    pump(0.8)
    check(theme_mod.current().dark and text_pixels(win.scan_btn, light=True) >= 20,
          "切回深色后浅色文字像素恢复")

    # 把模拟值恢复成系统真实主题，后面的检查才是在“真实主题”下做的
    hints.setColorScheme(original)
    pump(0.8)

    print("\n== 真实系统主题（不调用 setColorScheme）==")
    win.close()
    pump(0.1)
    real_win = MainWindow(auto_scan=False)
    real_win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    real_win.show()
    pump(0.8)
    real_scheme = hints.colorScheme()
    expect_light = real_scheme == Qt.ColorScheme.Dark
    check(theme_mod.current().dark == expect_light,
          f"真实系统主题是{'深' if expect_light else '浅'}色，Theme 判断一致")
    real_light = text_pixels(real_win.scan_btn, light=True)
    real_dark = text_pixels(real_win.scan_btn, light=False)
    if expect_light:
        check(real_light >= 20, f"真实深色下“开始扫描”按钮有浅色文字像素（{real_light} 个）")
    else:
        check(real_dark >= 20, f"真实浅色下“开始扫描”按钮有深色文字像素（{real_dark} 个）")
    real_stale = palettes_out_of_sync(real_win)
    check(not real_stale, "真实主题下 6 个工具栏按钮的文字色都等于应用调色板"
          + (f"（不同步：{'、'.join(real_stale)}）" if real_stale else ""))
    real_win.close()
    pump(0.1)

    win.close()
    pump(0.1)
    try:
        os.remove(SETTINGS)
    except OSError:
        pass
    hints.setColorScheme(original)
    pump(0.3)
    print(f"\n{len(FAILS)} 项失败")
    for f in FAILS:
        print("   -", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
