"""界面的离线验证：真实创建窗口，走一遍扫描、下钻、深浅色切换、表头排序、导出 CSV，最后截图到 %TEMP%。

- 不会弹出任何窗口：对话框（提示、保存文件）被替换成记录器，“打开 / 定位”也只记录、不执行
- 不往程序目录写 settings.ini：设置和导出的 CSV 都在 %TEMP% 下，结束时删除（只保留两张截图）
- 结束后自动关闭窗口

用法（在任何目录下都可以）：python handoff/verify_gui.py
"""
import csv
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(os.path.dirname(HERE), "appdata_analyzer")
sys.path.insert(0, APP_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from PySide6.QtCore import QPoint, QSettings, Qt, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QStyleFactory, QToolButton  # noqa: E402

QT_MSGS = []
qInstallMessageHandler(lambda mode, ctx, msg: QT_MSGS.append(msg))

app = QApplication(sys.argv)
if "windows11" in QStyleFactory.keys():
    app.setStyle("windows11")

import fsutil  # noqa: E402
import mainwindow  # noqa: E402
from mainwindow import MainWindow  # noqa: E402
from model import D_DENIED, D_LINK, DirNode, iter_dirs  # noqa: E402
from panels import ROLE_HIGHLIGHT, USER  # noqa: E402
from theme import current  # noqa: E402
from treemodel import COL_FILES, COL_MTIME, COL_NAME, COL_SHARE, COL_SIZE  # noqa: E402

TEMP = os.environ.get("TEMP") or os.environ.get("LOCALAPPDATA") or os.getcwd()
SETTINGS = os.path.join(TEMP, "appdata_analyzer_verify.ini")
SHOT = os.path.join(TEMP, "appdata_analyzer_verify.png")
TARGET = os.environ.get("APPDATA") or os.path.expanduser("~")
NO_CHILDREN = D_LINK | D_DENIED        # 这两种目录没有可统计的子项
SHOTS = [SHOT]                         # 留在 %TEMP% 里的截图，可以打开目检
FAILS = []
opened = []                            # 界面触发的“打开 / 定位”：[("folder" | "reveal", 路径)]
infos = []                             # 弹出的提示文字
save_path = {"path": ""}               # “保存文件”对话框返回的路径


# ---------------------------------------------------------------- 替身：不弹窗，只记录

class _FakeMessageBox:
    """顶替 mainwindow 命名空间里的 QMessageBox。只实现代码里用到的接口。"""
    Icon = QMessageBox.Icon
    StandardButton = QMessageBox.StandardButton
    ButtonRole = QMessageBox.ButtonRole

    def __init__(self, _icon, _title, text, _buttons=None, _parent=None):
        self.text = text
        self._action = None

    def addButton(self, button, *_role):        # “导出完成”里的“打开所在文件夹”
        self._action = button
        return button

    def exec(self):
        return QMessageBox.StandardButton.Ok

    def clickedButton(self):
        return self._action                     # 模拟用户点了那个自定义按钮

    @staticmethod
    def information(_parent, _title, text, *_args):
        infos.append(text)
        return QMessageBox.StandardButton.Ok

    @staticmethod
    def warning(_parent, _title, text, *_args):
        infos.append(text)
        return QMessageBox.StandardButton.Ok


class _FakeFileDialog:
    @staticmethod
    def getSaveFileName(*_args, **_kwargs):
        return save_path["path"], "CSV 文件 (*.csv)"


class _FakeMenu:
    """右键菜单的替身：不弹出，只记下菜单项，由脚本决定触发哪一个。"""

    def __init__(self, _parent=None):
        self.actions = []
        MENUS.append(self)

    def addAction(self, text, slot):
        self.actions.append((text, slot))

    def addSeparator(self):
        pass

    def exec(self, *_args):
        return None


MENUS = []


mainwindow._open_settings = lambda: QSettings(SETTINGS, QSettings.Format.IniFormat)
mainwindow.QMessageBox = _FakeMessageBox
mainwindow.QFileDialog = _FakeFileDialog
fsutil.open_folder = lambda p: opened.append(("folder", p))
fsutil.reveal_in_explorer = lambda p: opened.append(("reveal", p))
mainwindow.open_folder = fsutil.open_folder          # mainwindow 用的是 from fsutil import …
mainwindow.reveal_in_explorer = fsutil.reveal_in_explorer


# ---------------------------------------------------------------- 小工具

def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def pump(seconds=0.0):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def wait_until(cond, timeout=600):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def luminance(color) -> float:
    def lin(v):
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(color.redF()) + 0.7152 * lin(color.greenF()) + 0.0722 * lin(color.blueF())


def contrast(a, b) -> float:
    """WCAG 对比度：正文要求不低于 4.5。"""
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def breadcrumb_names():
    return [b.text() for b in win.breadcrumb._container.findChildren(QToolButton) if b.isVisible()]


def toolbar_buttons_out_of_sync() -> list:
    """文字色没有跟着应用调色板走的工具栏按钮。带样式表的按钮在切换深浅色之后容易停在旧颜色上，
    而现有的检查只看面包屑和说明文字，所以单独查这一项。"""
    bad = []
    for button in (win.browse_btn, win.scan_btn, win.stop_btn, win.export_btn, win.open_btn, win.copy_btn):
        group = QPalette.ColorGroup.Disabled if not button.isEnabled() else QPalette.ColorGroup.Normal
        if (button.palette().color(group, QPalette.ColorRole.ButtonText)
                != app.palette().color(group, QPalette.ColorRole.ButtonText)):
            bad.append(button.text())
    return bad


def _expected_top_limit(count: int, top_n: int) -> int:
    """验收标准里的 Top N 项数公式；不依赖产品实现，避免测试跟着实现一起错。"""
    return min(top_n, max(1, (count + 1) // 2))


def ext_tab_highlight_counts() -> tuple:
    """“文件类型”页里：(带 Top N 底色的行数, 打了 Top N 标记的行数, 总行数)。两者应该相等。"""
    tree = win.tabs.ext_tab.tree
    top_bg = current().top_bg
    painted = flagged = 0
    for i in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(i)
        painted += item.background(1).color() == top_bg
        flagged += bool(item.data(0, ROLE_HIGHLIGHT))
    return painted, flagged, tree.topLevelItemCount()


def click_header(col):
    header = tree.header()
    x = header.sectionViewportPosition(col) + header.sectionSize(col) // 2
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, header.height() // 2))
    pump(0.15)


def export_csv(kind: str, path: str) -> int:
    """走菜单的同一个入口导出，等导出线程结束，返回 CSV 的数据行数。"""
    save_path["path"] = path
    win._export(kind)
    assert wait_until(lambda: win._export_thread is not None and not win._export_thread.is_alive(), 120), f"导出 {kind} 超时"
    pump(0.3)
    with open(path, encoding="utf-8-sig", newline="") as f:
        return sum(1 for _ in csv.reader(f)) - 1


def attempt(action, what: str) -> bool:
    """执行一个界面动作。槽函数抛了异常算这一项失败，而不是让整个脚本崩溃。"""
    try:
        action()
    except Exception as exc:
        print(f"  FAIL {what}：出错了 {type(exc).__name__}: {exc}")
        FAILS.append(what)
        return False
    return True


def remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------- 开始

win = MainWindow(auto_scan=False)
win.resize(1460, 900)
win.show()
pump(0.3)
model, tree = win.model, win.tree

print("== 还没有扫描结果时导出 ==")
win._export("dirs")
check(infos == ["还没有可用的扫描结果，请先扫描一个目录。"] and win._export_thread is None,
      f"只弹出提示，没有启动导出线程：{infos[-1] if infos else '(没有提示)'}")
infos.clear()

print(f"== 扫描 {TARGET} ==")
win.path_box.setCurrentText(TARGET)
t0 = time.time()
win.start_scan()
assert wait_until(lambda: win.scanner is not None), "扫描线程没有启动"
assert wait_until(lambda: win.scanner is None), "扫描超时"
root = win.result.root
root_index = model.index_of(root)
pump(0.2)
print(f"     用时 {time.time() - t0:.1f} 秒：{root.file_count:,} 个文件，{root.dir_count:,} 个目录")
check(model.rowCount() == 1 and root_index.internalPointer() is root, "根目录是树里唯一的第一行")
check(tree.isExpanded(root_index) and tree.currentIndex().internalPointer() is root, "扫描结束后根目录这一行已展开并选中")
check(model.rowCount(root_index) == len(root.dirs) + len(root.files),
      f"顶级行数 {model.rowCount(root_index)} = 目录 {len(root.dirs)} + 文件 {len(root.files)}")
kids = model.kids(root)
check(bool(kids) and kids[0].size == max(k.size for k in kids) and kids[0].rank == 0, "默认按大小从大到小排，第一行名次为 1")
check(win.progress_frame.isHidden(), "扫描结束后进度条隐藏")
check(wait_until(lambda: root in win._analysis_cache), "根目录的文件类型统计完成")
pump(0.3)
analysis = win._analysis_cache[root]
check(win.tabs.ext_tab.tree.topLevelItemCount() == len(analysis.ext_rows), "“文件类型”标签页已填充")
check(win.tabs.files_tab.tree.topLevelItemCount() == min(100, root.file_count), "“大文件”标签页已填充")
check(bool(win.chart._items) and win.chart._items[0][2] is kids[0], "右侧条形图的第一行是最大的顶级项目")
check("扫描完成" in win.statusBar().currentMessage(), f"状态栏：{win.statusBar().currentMessage()}")
win.grab().save(SHOT)

print("== 下钻两层 ==")
tree.setCurrentIndex(model.index_of(kids[0]))
pump(0.1)
level1 = win._current
deep = None
if isinstance(level1, DirNode) and not level1.flags & NO_CHILDREN and model.kids(level1):
    check(wait_until(lambda: level1 in win._analysis_cache), f"进入第一层：{level1.name}")
    tree.expand(model.index_of(level1))
    level2 = model.kids(level1)[0]
    win.chart.clicked.emit(level2)                       # 相当于点击右侧条形图里的一项
    assert wait_until(lambda: level2 in win._analysis_cache, 60), f"统计 {level2.path} 超时"
    pump(0.2)
    deep = level2
    check(tree.currentIndex().internalPointer() is level2, "点击条形图 -> 树里选中对应的节点")
    check(breadcrumb_names() == [n.name for n in (root, level1, level2)], f"面包屑：{' › '.join(breadcrumb_names())}")
    an = win._analysis_cache[level2]
    if an.ext_rows:
        target = "" if any(e == "" for e, _s, _c in an.ext_rows) else an.ext_rows[0][0]
        win.tabs.ext_tab.activated.emit(target)           # 相当于双击“文件类型”里的一行
        pump(0.2)
        files_tree = win.tabs.files_tab.tree
        exts = {files_tree.topLevelItem(i).data(2, USER) for i in range(files_tree.topLevelItemCount())}
        label = target or "(无扩展名)"
        check(win.tabs.currentIndex() == 1 and bool(exts) and exts == {target},
              f"双击“{label}”后大文件列表只含这一类文件（{files_tree.topLevelItemCount()} 行）：{exts or '(列表为空)'}")
        if files_tree.topLevelItemCount() and win.tabs.currentIndex() == 1:
            # “大文件”里的每一行都要能定位到真正的文件（双击 / 右键菜单）
            row = files_tree.topLevelItem(0)
            expect = row.data(3, USER)
            row.setSelected(True)
            if attempt(lambda: files_tree.itemDoubleClicked.emit(row, 3), "双击“大文件”里的一行不应出错"):
                check(bool(opened) and opened[-1] == ("reveal", expect),
                      f"双击“大文件”里的一行 -> 在资源管理器中定位这个文件：{opened[-1] if opened else None}")
            mainwindow.QMenu = _FakeMenu                 # 只在这一次右键里替身
            try:
                win._files_menu(QPoint(5, 5))
            finally:
                mainwindow.QMenu = QMenu
            locate = [slot for text, slot in MENUS[-1].actions if "定位" in text]
            if attempt(locate[0], "右键菜单“在资源管理器中定位”不应出错"):
                check(bool(opened) and opened[-1] == ("reveal", expect), "右键菜单“在资源管理器中定位” -> 同一个文件")
else:
    print("  (最大的顶级项目不是普通目录，跳过下钻)")

if deep is not None:
    print("== 切换深 / 浅色（模拟系统主题在程序运行中变化）==")
    theme, hints = current(), app.styleHints()
    original = hints.colorScheme()
    other = Qt.ColorScheme.Dark if original != Qt.ColorScheme.Dark else Qt.ColorScheme.Light
    tree.setCurrentIndex(model.index_of(deep))            # 让面包屑里出现“›”分隔符
    pump(0.3)
    before = (theme.dark, theme.dim.name(), theme.top_bg.name())
    hints.setColorScheme(other)
    pump(0.8)
    name = "深" if theme.dark else "浅"
    seps = win.breadcrumb._separators
    check(theme.dark == (other == Qt.ColorScheme.Dark) and theme.dim.name() != before[1], f"切到{name}色后颜色已重算")
    check(bool(seps) and all(theme.dim.name() in s.styleSheet() for s in seps), "面包屑分隔符换成了新配色")
    check(theme.dim.name() in win.tabs.scope.styleSheet() and theme.dim.name() in win._lock_label.styleSheet(),
          "说明文字的样式表换成了新配色")
    stale = toolbar_buttons_out_of_sync()
    check(not stale, f"切到{name}色后工具栏按钮的文字色跟着调色板更新"
          + (f"（还停在旧颜色上：{'、'.join(stale)}）" if stale else ""))
    painted, flagged, n_rows = ext_tab_highlight_counts()
    if n_rows:
        expected = _expected_top_limit(n_rows, win.top_n)
        check(0 < flagged == painted == expected,
              f"切到{name}色后“文件类型”页只有 Top N 的 {flagged}/{n_rows} 行带底色（期望 {expected} 行）"
              if painted == flagged == expected
              else f"切到{name}色后“文件类型”页有 {painted}/{n_rows} 行带底色，"
                   f"Top N 标记 {flagged} 行（期望 {expected} 行）")
    else:
        print("  (“文件类型”页为空，跳过 Top N 底色检查)")
    base = app.palette().color(QPalette.ColorRole.Base)
    c_text, c_top, c_dim = contrast(theme.text, base), contrast(theme.text, theme.top_bg), contrast(theme.dim, base)
    check(min(c_text, c_top, c_dim) >= 4.5,
          f"{name}色下的文字对比度：正文 {c_text:.1f} · Top N 行 {c_top:.1f} · 说明 {c_dim:.1f}（要求 ≥ 4.5）")
    shot_alt = os.path.join(TEMP, f"appdata_analyzer_verify_{'dark' if theme.dark else 'light'}.png")
    win.grab().save(shot_alt)
    SHOTS.append(shot_alt)
    hints.setColorScheme(original)
    pump(0.8)
    check((theme.dark, theme.dim.name(), theme.top_bg.name()) == before
          and all(before[1] in s.styleSheet() for s in win.breadcrumb._separators)
          and not toolbar_buttons_out_of_sync(), "切回原来的配色后完全恢复")

print("== 表头排序 ==")
tree.setCurrentIndex(root_index)
pump(0.1)


def top_names():
    return [model.index(r, COL_NAME, root_index).data() for r in range(model.rowCount(root_index))]


click_header(COL_NAME)
check(top_names() == sorted(top_names(), key=model._name_key), "点“名称”：升序（按系统语言习惯）")
click_header(COL_NAME)
check(top_names() == sorted(top_names(), key=model._name_key, reverse=True), "再点“名称”：降序")
click_header(COL_SIZE)
sizes = [n.size for n in model.kids(root)]
check(sizes == sorted(sizes, reverse=True), "切到“大小”：第一次点击就是从大到小")


def top_values(getter):
    return [getter(model.index(r, 0, root_index).internalPointer()) for r in range(model.rowCount(root_index))]


for col, getter, name in ((COL_SHARE, lambda n: n.size, "占比"),
                          (COL_FILES, lambda n: n.file_count, "文件数"),
                          (COL_MTIME, lambda n: n.mtime, "最新修改")):
    click_header(col)
    values = top_values(getter)
    check(values == sorted(values, reverse=True), f"切到“{name}”：第一次点击就是从大到小")
    click_header(col)
    values = top_values(getter)
    check(values == sorted(values), f"再点“{name}”：升序")
click_header(COL_SIZE)        # 恢复默认的大小降序：后面的下钻 / Top N 检查都假设主树在这个状态
check(tree.isExpanded(root_index) and tree.currentIndex().internalPointer() is root, "排序后展开状态和选中项保持不变")

print("== 标签页的表头排序（方向和主树一致）==")


def tab_header_click(tree, col):
    header = tree.header()
    x = header.sectionViewportPosition(col) + header.sectionSize(col) // 2
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, header.height() // 2))
    pump(0.15)


def column_values(tree, col):
    return [tree.topLevelItem(i).data(col, USER) for i in range(tree.topLevelItemCount())]


ext_tree = win.tabs.ext_tab.tree
files_tree = win.tabs.files_tab.tree
win.tabs.setCurrentWidget(win.tabs.ext_tab)          # 鼠标事件只送得到当前显示的标签页
pump(0.1)
tab_header_click(ext_tree, 0)
labels = column_values(ext_tree, 0)
check(labels == sorted(labels), "“文件类型”点“扩展名”：升序")
tab_header_click(ext_tree, 0)
labels = column_values(ext_tree, 0)
check(labels == sorted(labels, reverse=True), "“文件类型”再点“扩展名”：降序")
tab_header_click(ext_tree, 1)
sizes = column_values(ext_tree, 1)
check(sizes == sorted(sizes, reverse=True), "“文件类型”切到“大小”：第一次点击就是从大到小")
tab_header_click(ext_tree, 2)
sizes = column_values(ext_tree, 2)
check(sizes == sorted(sizes, reverse=True), "“文件类型”切到“占比”：第一次点击就是从大到小")
tab_header_click(ext_tree, 2)
sizes = column_values(ext_tree, 2)
check(sizes == sorted(sizes), "“文件类型”再点“占比”：升序")
tab_header_click(ext_tree, 3)
counts = column_values(ext_tree, 3)
check(counts == sorted(counts, reverse=True), "“文件类型”切到“文件数”：第一次点击就是从大到小")
tab_header_click(ext_tree, 3)
counts = column_values(ext_tree, 3)
check(counts == sorted(counts), "“文件类型”再点“文件数”：升序")
tab_header_click(ext_tree, 4)
hints = column_values(ext_tree, 4)
check(hints == sorted(hints), "“文件类型”点“说明”：升序")
tab_header_click(ext_tree, 4)
hints = column_values(ext_tree, 4)
check(hints == sorted(hints, reverse=True), "“文件类型”再点“说明”：降序")

win.tabs.setCurrentWidget(win.tabs.files_tab)
win.tabs.files_tab.ext_box.setCurrentIndex(0)        # 取消扩展名筛选，各种类型都列出来
win.tabs.files_tab._refill()                         # setCurrentIndex 不会触发 activated，需要手动刷新列表
pump(0.1)
tab_header_click(files_tree, 2)
exts = column_values(files_tree, 2)
check(exts == sorted(exts), "“大文件”点“扩展名”：升序")
tab_header_click(files_tree, 1)
times = column_values(files_tree, 1)
check(times == sorted(times, reverse=True), "“大文件”切到“修改时间”：第一次点击就是从新到旧")
tab_header_click(files_tree, 0)
sizes = column_values(files_tree, 0)
check(sizes == sorted(sizes, reverse=True), "“大文件”切到“大小”：第一次点击就是从大到小")
tab_header_click(files_tree, 3)
paths = column_values(files_tree, 3)
check(paths == sorted(paths), "“大文件”点“文件路径”：升序")
tab_header_click(files_tree, 3)
paths = column_values(files_tree, 3)
check(paths == sorted(paths, reverse=True), "“大文件”再点“文件路径”：降序")

print("== 导出 CSV（范围是扫描根目录）==")
paths = {kind: os.path.join(TEMP, f"appdata_analyzer_verify_{kind}.csv") for kind in ("dirs", "files", "exts")}
n_dirs = export_csv("dirs", paths["dirs"])
check(n_dirs == sum(1 for _ in iter_dirs(root)), f"目录汇总：{n_dirs:,} 行 = 目录数")
check(bool(opened) and opened[-1] == ("reveal", paths["dirs"]), "“导出完成”里的“打开所在文件夹”定位到这个 CSV")
n_files = export_csv("files", paths["files"])
check(n_files == root.file_count, f"文件明细：{n_files:,} 行 = 文件数")
n_exts = export_csv("exts", paths["exts"])
check(n_exts == len(analysis.ext_rows), f"文件类型统计：{n_exts} 行")
saved = str(win._settings.value("exportDir", "") or "")       # 窗口自己的设置对象（已指向 %TEMP% 下的临时文件）
check(os.path.normcase(os.path.normpath(saved)) == os.path.normcase(os.path.normpath(TEMP)), "记住了这次的导出目录")
check(not infos, "导出过程中没有弹出提示" if not infos else f"导出过程中弹出了提示：{infos}")

print("== Top N 与只读操作 ==")
win.topn_spin.setValue(5)
pump(0.1)
check(tree.top_n == 5 and win.chart._top_n == 5, "Top N 同步到树和条形图")

# 半数规则：项目数不到 N 两倍时，主树 / 条形图 / “文件类型”页都只突出较大的一半左右，而且突出的是同一批
if isinstance(level1, DirNode) and not level1.flags & NO_CHILDREN and model.kids(level1):
    tree.setCurrentIndex(model.index_of(level1))
    pump(0.1)
    kids1 = model.kids(level1)
    rows = ext_tree.topLevelItemCount()
    if len(kids1) >= 2 and rows >= 2:
        n = min(500, max(len(kids1), rows))        # N 不小于项目数：这样一定会触发“只标出较大的一半”
        win.topn_spin.setValue(1)
        win.topn_spin.setValue(n)
        pump(0.1)
        tree_top = [k for k in kids1 if tree.is_top(k)]
        check(len(tree_top) == min(n, (len(kids1) + 1) // 2) < len(kids1),
              f"{level1.name} 有 {len(kids1)} 个子项、N={n}：主树高亮 {len(tree_top)} 行（较大的一半）")
        # 条目是 (名称, 大小, 节点, 名次, 是否 Top N)。最后一项是修 Top N 规则时加的；
        # 没有它时按原来的行为处理：列出来的都算橙色
        orange = [it[2] for it in win.chart._items if it[2] is not None and (it[4] if len(it) > 4 else True)]
        listed = sum(1 for it in win.chart._items if it[2] is not None)
        check({id(k) for k in orange} == {id(k) for k in tree_top},
              f"条形图列出 {listed} 条，橙色 {len(orange)} 条，和主树高亮的是同一批")
        # 用显式标记找高亮行。不能用 background().color().isValid()：没设过底色的行它也返回 True
        lit = {i for i in range(rows) if ext_tree.topLevelItem(i).data(0, ROLE_HIGHLIGHT)}
        big = [ext_tree.topLevelItem(i).data(1, USER) for i in lit]
        small = [ext_tree.topLevelItem(i).data(1, USER) for i in range(rows) if i not in lit]
        check(len(lit) == min(n, (rows + 1) // 2) and (not small or min(big) >= max(small)),
              f"“文件类型”{rows} 种类型、N={n}：高亮 {len(lit)} 行（较大的一半）")
    else:
        print("  (子项或文件类型太少，跳过半数规则的检查)")
    win.topn_spin.setValue(5)
    tree.setCurrentIndex(root_index)
    pump(0.1)
else:
    print("  (最大的顶级项目不是普通目录，跳过半数规则的检查)")

win.open_current()
pump(0.1)
check(opened and opened[-1] == ("folder", root.path), f"“打开所在文件夹”对应目录：{opened[-1] if opened else None}")

t0 = time.time()
win.close()
pump(0.2)
check(not win.isVisible(), f"窗口正常关闭（{time.time() - t0:.2f} 秒）")
for path in (SETTINGS, *paths.values()):
    remove(path)
qt_msgs = [m for m in QT_MSGS if "QFont" not in m and "SetProcessDpiAwareness" not in m]
check(not qt_msgs, f"Qt 没有输出警告（{len(qt_msgs)} 条）")
for m in qt_msgs[:5]:
    print("     ", m[:200])
print("\n截图: " + "\n      ".join(SHOTS))
print(f"{len(FAILS)} 项失败")
for f in FAILS:
    print("   -", f)
sys.exit(1 if FAILS else 0)
