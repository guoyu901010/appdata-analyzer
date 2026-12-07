"""主窗口：把扫描引擎、树视图、图表和各个面板拼起来，并负责线程之间的信号转发。

线程模型
--------
* 所有界面操作都在主线程。
* 扫描（Scanner）、文件类型统计（_AnalysisWorker）、CSV 导出各在后台线程里运行，
  它们从不直接碰界面，而是 emit 一个 Qt 信号；Qt 的队列连接保证槽函数在主线程里执行。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from operator import attrgetter

from PySide6.QtCore import QSettings, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QMainWindow,
                               QMenu, QMessageBox, QProgressBar, QPushButton, QSpinBox, QSplitter, QVBoxLayout,
                               QWidget)

from barchart import BarChart
from exporter import export_dirs, export_extensions, export_files
from fsutil import open_folder, reveal_in_explorer
from model import D_DENIED, D_LINK, DirNode, analyze, format_size
from panels import ROLE_NODE, BreadcrumbBar, DetailTabs, ElidedLabel, OverviewPanel
from scanner import Scanner, format_summary
from theme import current
from treemodel import SizeTreeView, TreeModel

APP_NAME = "AppData 空间分析器"
APP_VERSION = "1.0.0"      # 和 version_info.txt / PyInstaller 的版本保持一致
EXPORT_KINDS = {"dirs": "目录汇总", "files": "文件明细", "exts": "文件类型统计"}
_NO_CHILDREN = D_LINK | D_DENIED
# “开始扫描”按钮的样式表。单独抽成常量，是因为系统切换深浅色之后要原样重新套用一次（见 retheme）
_PRIMARY_BTN_CSS = "QPushButton#primary { padding: 4px 18px; font-weight: 600; }"


# ---------------------------------------------------------------- 辅助

def resolve_dir(text: str) -> str:
    """把用户输入的目录（可以含 %APPDATA% 之类的环境变量）解析成规范化的绝对路径。"""
    text = (text or "").strip().strip('"')
    if not text:
        raise ValueError("请输入或选择一个要扫描的目录。")
    path = os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser(text))))
    if not os.path.isdir(path):
        raise ValueError(f"目录不存在或无法访问：\n{path}")
    return path


def preset_paths() -> list:
    """下拉框里的常用目录：整个 AppData、Roaming、Local、临时目录、用户目录。

    第一个“整个 AppData”是字面路径（%USERPROFILE% 下的 AppData），不是环境变量；
    %APPDATA% 只是其中的 Roaming，而大头通常在 Local 里。
    """
    out = []
    appdata_root = os.path.join(os.path.expandvars("%USERPROFILE%"), "AppData")
    candidates = [appdata_root, "%APPDATA%", "%LOCALAPPDATA%", "%TEMP%", "%USERPROFILE%"]
    for item in candidates:
        path = os.path.expandvars(item)
        if path and os.path.isdir(path) and path not in out:
            out.append(path)
    return out


def _safe_name(text: str) -> str:
    """把目录名变成能用作文件名的形式。"""
    cleaned = "".join(ch if ch not in '\\/:*?"<>|' and ord(ch) >= 32 else "_" for ch in text).strip(" .")
    return cleaned[:60] or "扫描结果"


def _to_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() == "true"


def _open_settings() -> QSettings:
    """程序的少量设置（窗口位置、上次扫描的目录、Top N 等）保存在程序目录下的 settings.ini。

    有意不写注册表：这是一个给 AppData 瘦身的工具，自己不该再往系统里塞东西；
    放在程序目录里也一目了然，整个文件夹拷走就能用。程序目录不可写时才退回到
    %LOCALAPPDATA%\\AppDataAnalyzer\\settings.ini。
    """
    # 打包成 exe（PyInstaller onefile）时 __file__ 在临时解包目录里，设置要放在 exe 旁边
    app_dir = (os.path.dirname(os.path.abspath(sys.executable))
               if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__)))
    target = app_dir if os.access(app_dir, os.W_OK) else os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "AppDataAnalyzer")
    try:
        os.makedirs(target, exist_ok=True)
    except OSError:
        pass                              # 建不出目录也没关系：只是这次不保存设置而已
    return QSettings(os.path.join(target, "settings.ini"), QSettings.Format.IniFormat)


class _AnalysisWorker(threading.Thread):
    """后台统计线程：永远只处理“最新一次”请求，快速连续点击时不会堆积。"""

    def __init__(self, on_ready):
        super().__init__(name="analysis", daemon=True)
        self._on_ready = on_ready          # 在后台线程里被调用
        self._wakeup = threading.Event()
        self._lock = threading.Lock()
        self._pending = None
        self.start()

    def request(self, node) -> None:
        with self._lock:
            self._pending = node
        self._wakeup.set()

    def run(self) -> None:
        while True:
            self._wakeup.wait()
            self._wakeup.clear()
            with self._lock:
                node = self._pending
                self._pending = None
            if node is None:
                continue
            try:
                result = analyze(node)
            except Exception:              # 统计失败不影响主流程；界面会一直显示“正在统计”
                continue
            with self._lock:
                if self._pending is not None:
                    continue               # 已经有更新的请求，这次的结果作废
            self._on_ready(node, result)


# ---------------------------------------------------------------- 主窗口

class MainWindow(QMainWindow):
    # 后台线程只通过这些信号和主线程通信
    sig_progress = Signal(object)
    sig_ready = Signal(object)
    sig_finished = Signal(object)
    sig_failed = Signal(str)
    sig_analysis = Signal(object, object)
    sig_exported = Signal(object)          # (kind, rows, path)
    sig_export_failed = Signal(str)

    def __init__(self, auto_scan: bool = True):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1460, 900)
        self.setMinimumSize(1000, 640)
        self._settings = _open_settings()
        self.theme = current()

        self.result = None            # 最近一次扫描的结果（扫描结束后才有）
        self.scanner = None           # 正在运行的扫描线程
        self._cancel = threading.Event()
        self._current = None          # 主树里当前选中的节点
        self._analysis_cache = {}     # DirNode -> Analysis
        self._pending_top = []        # 已封存、等待加入主树的顶级项目
        self._export_thread = None
        self._closing = False
        self._cli_export = False     # 命令行导出模式：不弹模态框，导出完成后直接退出

        self.model = TreeModel(self)
        self._build_ui()
        self._build_menus()
        self._connect()
        self._analysis = _AnalysisWorker(self._emit_analysis)
        self._restore_settings()
        if auto_scan:
            QTimer.singleShot(100, self.start_scan)      # 启动后自动扫描一次

    # ------------------------------------------------------------ 界面搭建

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 6)
        root.setSpacing(6)

        # 第一行：目录 + 扫描按钮
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("扫描目录"))
        self.path_box = QComboBox()
        self.path_box.setEditable(True)
        self.path_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.path_box.setMinimumWidth(460)
        self.path_box.setToolTip("可以直接输入路径，也可以用环境变量，例如 %LOCALAPPDATA% 或 %TEMP%")
        for path in preset_paths():
            self.path_box.addItem(path)
        row1.addWidget(self.path_box, 1)
        self.browse_btn = QPushButton("浏览…")
        row1.addWidget(self.browse_btn)
        self.scan_btn = QPushButton("开始扫描")
        self.scan_btn.setObjectName("primary")
        self.scan_btn.setStyleSheet(_PRIMARY_BTN_CSS)
        self.scan_btn.setToolTip("快捷键：F5")
        row1.addWidget(self.scan_btn)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setToolTip("快捷键：Esc。已经扫完的部分会保留下来。")
        row1.addWidget(self.stop_btn)
        root.addLayout(row1)

        # 第二行：选项 + 操作
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.dedupe_box = QCheckBox("硬链接去重")
        self.dedupe_box.setToolTip(
            "同一份数据如果有多个硬链接（conda、pnpm、uv 等工具会这样用），只计入一次。\n"
            "判断硬链接需要额外读取一次文件信息，所以只对不小于“去重阈值”的文件做（默认 1 MB）。")
        self.dedupe_box.setChecked(True)
        row2.addWidget(self.dedupe_box)
        row2.addSpacing(8)
        row2.addWidget(QLabel("去重阈值"))
        self.dedupe_min_spin = QSpinBox()
        self.dedupe_min_spin.setRange(1, 1024)
        self.dedupe_min_spin.setValue(1)
        self.dedupe_min_spin.setSuffix(" MB")
        self.dedupe_min_spin.setToolTip("只对不小于这个大小的文件做硬链接去重。默认 1 MB。")
        row2.addWidget(self.dedupe_min_spin)
        self.alloc_box = QCheckBox("按磁盘占用")
        self.alloc_box.setToolTip("实验性：用 Windows GetCompressedFileSizeW 统计实际磁盘占用，\n"
                                  "对压缩、稀疏、OneDrive 占位文件更接近真实占用；默认关闭，关闭时统计逻辑大小。")
        row2.addWidget(self.alloc_box)
        row2.addSpacing(10)
        row2.addWidget(QLabel("Top N"))
        self.topn_spin = QSpinBox()
        self.topn_spin.setRange(1, 500)
        self.topn_spin.setValue(20)
        self.topn_spin.setToolTip("每一层里占用最大的前 N 项会用底色和名次标记突出显示。\n"
                                  "项目数不到 N 两倍的目录只标出较大的一半左右，免得整层都被高亮。")
        row2.addWidget(self.topn_spin)
        row2.addStretch(1)
        self.export_btn = QPushButton("导出 CSV")
        self.export_btn.setMenu(QMenu(self.export_btn))
        row2.addWidget(self.export_btn)
        self.open_btn = QPushButton("打开所在文件夹")
        self.open_btn.setToolTip("目录：在资源管理器里打开它；文件：打开它所在的文件夹并选中它。")
        row2.addWidget(self.open_btn)
        self.copy_btn = QPushButton("复制路径")
        row2.addWidget(self.copy_btn)
        # 只读承诺放在状态栏右侧（第二行在 1000px 最小宽度下已经排满，放不下）
        self._lock_label = QLabel("只读工具：只分析，不删除任何文件")
        self.retheme()
        root.addLayout(row2)

        # 进度条（只在扫描时显示）
        self.progress_frame = QWidget()
        prow = QHBoxLayout(self.progress_frame)
        prow.setContentsMargins(0, 0, 0, 0)
        prow.setSpacing(10)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(300)
        self.progress.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.progress.setFormat("%v / %m 个顶级项目")
        self.progress_label = ElidedLabel()
        prow.addWidget(self.progress)
        prow.addWidget(self.progress_label, 1)
        self.progress_frame.setVisible(False)
        root.addWidget(self.progress_frame)

        # 路径导航 + 主体（上：树 | 概览和图表；下：标签页）
        self.breadcrumb = BreadcrumbBar()
        root.addWidget(self.breadcrumb)
        self.splitter_v = QSplitter(Qt.Orientation.Vertical)
        self.splitter_h = QSplitter(Qt.Orientation.Horizontal)
        self.tree = SizeTreeView()
        self.tree.setModel(self.model)
        right = QWidget()
        right.setMinimumWidth(380)
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(0, 0, 0, 0)
        rlay.setSpacing(0)
        self.overview = OverviewPanel()
        chart_title = QLabel("内部占用 Top N")
        font = chart_title.font()
        font.setBold(True)
        chart_title.setFont(font)
        chart_title.setContentsMargins(12, 6, 12, 2)
        self.chart = BarChart()
        rlay.addWidget(self.overview)
        rlay.addWidget(chart_title)
        rlay.addWidget(self.chart, 1)
        self.splitter_h.addWidget(self.tree)
        self.splitter_h.addWidget(right)
        self.splitter_h.setStretchFactor(0, 3)
        self.splitter_h.setStretchFactor(1, 2)
        self.splitter_h.setSizes([900, 520])
        self.splitter_h.setChildrenCollapsible(False)
        self.tabs = DetailTabs()
        self.splitter_v.addWidget(self.splitter_h)
        self.splitter_v.addWidget(self.tabs)
        self.splitter_v.setStretchFactor(0, 3)
        self.splitter_v.setStretchFactor(1, 2)
        self.splitter_v.setSizes([560, 340])
        self.splitter_v.setChildrenCollapsible(False)
        root.addWidget(self.splitter_v, 1)

        self.statusBar().showMessage("就绪")
        self.statusBar().addPermanentWidget(self._lock_label)

        # 扫描过程中限制图表 / 顶级项目的刷新频率，避免事件太多拖慢界面
        self._chart_timer = QTimer(self)
        self._chart_timer.setSingleShot(True)
        self._chart_timer.setInterval(150)
        self._chart_timer.timeout.connect(self._render_chart)
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(80)
        self._flush_timer.timeout.connect(self._flush_ready)

    def retheme(self) -> None:
        """系统切换深 / 浅色之后，重新套用和颜色有关的样式表。"""
        self._lock_label.setStyleSheet(f"color: {self.theme.dim.name()}; padding-left: 8px;")
        # 这个按钮的样式表里没有写 color，文字色取自套用样式表那一刻的调色板，之后不再跟随系统深浅色；
        # 所以必须重新套用一次，否则切到深色之后按钮上的文字还是黑色的
        self.scan_btn.setStyleSheet(_PRIMARY_BTN_CSS)

    def _build_menus(self) -> None:
        self._export_actions = []
        tips = {
            "dirs": "当前选中目录及其所有子目录，每个目录一行。快捷键：Ctrl+E",
            "files": "当前选中目录下的所有文件，每个文件一行。",
            "exts": "当前选中目录的文件类型统计。",
        }
        for kind in ("dirs", "files", "exts"):
            act = QAction(f"导出{EXPORT_KINDS[kind]} CSV…", self)
            act.setToolTip(tips[kind])
            act.triggered.connect(lambda _checked=False, k=kind: self._export(k))
            self._export_actions.append(act)
        m_file = self.menuBar().addMenu("文件(&F)")
        m_file.addActions(self._export_actions)
        m_file.addSeparator()
        quit_act = QAction("退出", self)
        quit_act.triggered.connect(self.close)
        m_file.addAction(quit_act)
        self.export_btn.menu().addActions(self._export_actions)
        m_help = self.menuBar().addMenu("帮助(&H)")
        help_act = QAction("使用说明…", self)
        help_act.triggered.connect(self._show_help)
        about_act = QAction("关于…", self)
        about_act.triggered.connect(self._show_about)
        m_help.addAction(help_act)
        m_help.addAction(about_act)

    def _connect(self) -> None:
        self.scan_btn.clicked.connect(self.start_scan)
        self.stop_btn.clicked.connect(self.cancel_scan)
        self.browse_btn.clicked.connect(self.browse)
        self.path_box.lineEdit().returnPressed.connect(self.start_scan)
        self.topn_spin.valueChanged.connect(self._on_top_n_changed)
        self.open_btn.clicked.connect(self.open_current)
        self.copy_btn.clicked.connect(self.copy_path)

        self.sig_progress.connect(self._on_progress)
        self.sig_ready.connect(self._on_node_ready)
        self.sig_finished.connect(self._on_scan_finished)
        self.sig_failed.connect(self._on_scan_failed)
        self.sig_analysis.connect(self._on_analysis)
        self.sig_exported.connect(self._on_exported)
        self.sig_export_failed.connect(self._on_export_failed)

        self.tree.selectionModel().currentChanged.connect(self._on_selection)
        self.tree.doubleClicked.connect(self._on_tree_double_clicked)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        self.chart.clicked.connect(self.tree.show_node)
        self.breadcrumb.navigate.connect(self.tree.show_node)
        self.tabs.ext_activated.connect(self.tabs.show_files_of)
        self.tabs.locate_requested.connect(self.locate_node)
        self.tabs.log_export_requested.connect(self._export_log)
        files_tree = self.tabs.files_tab.tree
        files_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        files_tree.customContextMenuRequested.connect(self._files_menu)

        QShortcut(QKeySequence("F5"), self, activated=self.start_scan)
        QShortcut(QKeySequence("Esc"), self, activated=self.cancel_scan)
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.browse)
        QShortcut(QKeySequence("Ctrl+C"), self.tree, activated=self.copy_path)
        QShortcut(QKeySequence("Ctrl+E"), self, activated=lambda: self._export("dirs"))

    # ------------------------------------------------------------ 设置

    def _restore_settings(self) -> None:
        s = self._settings
        geo = s.value("geometry")
        if geo:
            self.restoreGeometry(geo)
        if s.value("splitH"):
            self.splitter_h.restoreState(s.value("splitH"))
        if s.value("splitV"):
            self.splitter_v.restoreState(s.value("splitV"))
        self.topn_spin.setValue(_to_int(s.value("topN"), 20))
        self.dedupe_box.setChecked(_to_bool(s.value("dedupe"), True))
        self.dedupe_min_spin.setValue(_to_int(s.value("dedupeMinMB"), 1))
        self.alloc_box.setChecked(_to_bool(s.value("allocated"), False))
        last = str(s.value("lastPath", "") or "")
        # 默认扫整个 AppData（含 Local / Roaming / LocalLow）：%APPDATA% 只是其中的 Roaming，
        # 而大头通常在 Local 里——用户反馈过“AppData 60 多 G 只扫出 10 G”，少的全是 Local。
        default = os.path.join(os.path.expandvars("%USERPROFILE%"), "AppData")
        if not os.path.isdir(default):
            default = os.path.expandvars("%APPDATA%")
        self.path_box.setCurrentText(last if last and os.path.isdir(os.path.expandvars(last)) else default)

    def _save_settings(self) -> None:
        s = self._settings
        s.setValue("geometry", self.saveGeometry())
        s.setValue("splitH", self.splitter_h.saveState())
        s.setValue("splitV", self.splitter_v.saveState())
        s.setValue("topN", self.topn_spin.value())
        s.setValue("dedupe", self.dedupe_box.isChecked())
        s.setValue("dedupeMinMB", self.dedupe_min_spin.value())
        s.setValue("allocated", self.alloc_box.isChecked())
        s.setValue("lastPath", self.path_box.currentText().strip())

    @property
    def top_n(self) -> int:
        return self.topn_spin.value()

    # ------------------------------------------------------------ 扫描

    def start_scan(self) -> None:
        """按输入框里的目录开始（重新）扫描。"""
        if self.scanner is not None:
            return
        try:
            path = resolve_dir(self.path_box.currentText())
        except ValueError as exc:
            QMessageBox.warning(self, "无法开始扫描", str(exc))
            return
        self._settings.setValue("lastPath", path)
        self.path_box.setCurrentText(path)

        root = DirNode(os.path.basename(path) or path, path)
        self.result = None
        self._current = root
        self._analysis_cache = {}
        self._pending_top = []
        self._chart_timer.stop()
        self._flush_timer.stop()
        self.model.set_root(root)
        self.tabs.reset(path)
        self.overview.set_node(root, 0)
        self.breadcrumb.set_node(root, root)
        self.chart.set_empty_text("扫描进行中，这里会实时显示已经扫完的顶级目录。")
        self.chart.set_data([], 0)
        self._set_scanning(True)
        self.setWindowTitle(f"{APP_NAME} — {path}")

        self._cancel = threading.Event()
        # 回调在后台线程里执行：只做 emit，由 Qt 转到主线程
        self.scanner = Scanner(
            root,
            on_progress=lambda p: self._emit(self.sig_progress, p),
            on_node_ready=lambda n: self._emit(self.sig_ready, n),
            on_finished=lambda r: self._emit(self.sig_finished, r),
            on_failed=lambda tb: self._emit(self.sig_failed, tb),
            cancel=self._cancel,
            dedupe_hardlinks=self.dedupe_box.isChecked(),
            dedupe_min_size=self.dedupe_min_spin.value() * 1024 * 1024,
            use_allocated_size=self.alloc_box.isChecked(),
        )
        self.scanner.start()
        # 根目录是树的第一行：展开并选中它，右侧的图表就会随着扫描实时生长
        root_index = self.model.index_of(root)
        self.tree.expand(root_index)
        self.tree.setCurrentIndex(root_index)

    def _emit(self, signal, payload) -> None:
        """给后台线程用的发射器：窗口已经关闭时不再发信号。"""
        if not self._closing:
            signal.emit(payload)

    def cancel_scan(self) -> None:
        if self.scanner is not None and self.scanner.is_alive():
            self._cancel.set()
            self.stop_btn.setEnabled(False)
            self.statusBar().showMessage("正在停止扫描…")

    def _set_scanning(self, scanning: bool) -> None:
        for widget in (self.scan_btn, self.browse_btn, self.path_box, self.dedupe_box, self.dedupe_min_spin,
                       self.alloc_box, self.export_btn):
            widget.setEnabled(not scanning)
        self.stop_btn.setEnabled(scanning)
        for act in self._export_actions:
            act.setEnabled(not scanning)
        self.progress_frame.setVisible(scanning)
        if scanning:
            self.progress.setRange(0, 0)             # 还不知道总数：来回滚动
            self.progress_label.set_full_text("正在读取目录…")
            self.statusBar().showMessage("正在扫描…（按 Esc 停止）")
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(100)

    def _on_progress(self, progress) -> None:
        self.progress.setRange(0, max(1, progress.total))
        self.progress.setValue(progress.done)
        speed = f" · {progress.files / progress.elapsed:,.0f} 个文件/秒" if progress.elapsed > 0.5 else ""
        self.progress_label.set_full_text(
            f"已扫描 {progress.files:,} 个文件 · {progress.dirs:,} 个目录 · {format_size(progress.size)}"
            f" · 用时 {progress.elapsed:.1f} 秒{speed}      当前：{progress.path}")
        root = self.model.root
        if root is not None and self._current is root:
            self.overview.set_node(root, root.size)

    def _on_node_ready(self, node) -> None:
        """扫描过程中每扫完一个顶级项目就会收到一次；攒一小批再统一加入主树。"""
        self._pending_top.append(node)
        self._flush_timer.start()

    def _flush_ready(self) -> None:
        nodes, self._pending_top = self._pending_top, []
        self.model.add_top_children(nodes)
        root = self.model.root
        if root is not None:
            root_index = self.model.index_of(root)
            if not self.tree.isExpanded(root_index):
                self.tree.expand(root_index)       # 刚开始时根目录还没有子项，展开状态可能没记上
            if self._current is root:
                if not self.tree.currentIndex().isValid():
                    self.tree.setCurrentIndex(root_index)
                self._chart_timer.start()

    def _on_scan_finished(self, result) -> None:
        self._flush_ready()
        self.result = result
        self.scanner = None
        self.model.resort()
        self._set_scanning(False)
        self.tabs.log_tab.set_text(format_summary(result))
        stats = result.stats
        head = "扫描已取消（部分结果）" if result.cancelled else "扫描完成"
        message = (f"{head}：{stats.files:,} 个文件 · {stats.dirs:,} 个目录 · "
                   f"共 {format_size(result.root.size)} · 用时 {result.elapsed:.1f} 秒")
        if result.errors:
            message += f" · {len(result.errors)} 项无法访问"
        self.statusBar().showMessage(message)
        if result.root.flags & D_DENIED:
            QMessageBox.warning(self, "无法读取目录", f"{result.path}\n\n{result.root.err}")
        # 扫描结束后刷新当前选中节点的各个面板，并开始文件类型统计
        #（扫描过程中节点还在变化，统计一律推迟到这时候做）
        node = self._current if self._current is not None else result.root
        if self.tree.currentIndex().internalPointer() is not node:
            self.tree.show_node(node)               # 会触发 _on_selection -> _activate
        else:
            self._activate(node)                    # 选中项没变就不会有信号，需要主动刷新

    def _on_scan_failed(self, traceback_text: str) -> None:
        self.scanner = None
        self._set_scanning(False)
        self.tabs.log_tab.set_text("扫描引擎出错：\n\n" + traceback_text)
        self.statusBar().showMessage("扫描失败")
        QMessageBox.critical(self, "扫描失败", "扫描过程中出现意外错误，详细信息已写入“扫描日志”标签页。")

    # ------------------------------------------------------------ 选择 / 面板联动

    def _on_selection(self, current, _previous) -> None:
        node = current.internalPointer() if current.isValid() else None
        if node is not None:
            self._activate(node)

    def _activate(self, node) -> None:
        """当前节点变了（或者扫描结束需要重新计算）：同步右侧面板、底部标签页和按钮。"""
        self._current = node
        root = self.result.root if self.result is not None else self.model.root
        self.breadcrumb.set_node(node, self.model.root)
        self.overview.set_node(node, root.size if root is not None else 0)
        self._render_chart()
        self._update_actions(node)
        if self.result is None:                 # 扫描过程中节点还在变化，统计放到扫描结束后做
            self.tabs.set_scope(node, busy=True)
            return
        cached = self._analysis_cache.get(node)
        if cached is not None:
            self.tabs.show_analysis(node, cached, self.top_n)
        else:
            self._request_analysis(node)

    def _request_analysis(self, node) -> None:
        if not isinstance(node, DirNode) or node.flags & _NO_CHILDREN:
            self.tabs.show_nothing(node)
            return
        self.tabs.set_scope(node, busy=True)
        self.tabs.ext_tab.show_analysis(None, self.top_n)      # 先清空，避免新范围下显示旧数据
        self.tabs.files_tab.set_analysis(None)
        self._analysis.request(node)

    def _emit_analysis(self, node, result) -> None:
        if not self._closing:
            self.sig_analysis.emit(node, result)

    def _on_analysis(self, node, result) -> None:
        self._analysis_cache[node] = result
        if node is self._current:
            self.tabs.show_analysis(node, result, self.top_n)

    def _render_chart(self) -> None:
        node = self._current
        if node is None:
            return
        n = self.top_n
        if not isinstance(node, DirNode):
            self.chart.set_empty_text("这是一个文件。双击它可以在资源管理器中定位。")
            self.chart.set_data([], 0)
            return
        if node.flags & _NO_CHILDREN:
            self.chart.set_empty_text("无法访问这个目录，或者它是一个未跟随的链接，没有可显示的内容。")
            self.chart.set_data([], 0)
            return
        kids = self.model.kids(node)
        top = sorted((k for k in kids if 0 <= k.rank < n), key=attrgetter("rank"))
        rest = [k for k in kids if not 0 <= k.rank < n]
        # 最大的前 N 项都列出来，但橙色只给主树里真正高亮的那几项（TreeModel.is_top）：
        # 项目数不到 N 两倍时主树只标出较大的一半左右，这里要是全涂橙色就对不上了
        items = [(k.name, k.size, k, k.rank, self.model.is_top(k, n)) for k in top]
        if rest:
            items.append((f"其余 {len(rest):,} 项", sum(k.size for k in rest), None, -1, False))
        self.chart.set_top_n(n)
        if not items:
            self.chart.set_empty_text("这个目录是空的。")
        self.chart.set_data(items, node.size)

    def _on_top_n_changed(self, value: int) -> None:
        self.tree.top_n = value
        self._render_chart()
        node = self._current
        cached = self._analysis_cache.get(node) if node is not None else None
        if cached is not None:
            self.tabs.show_analysis(node, cached, value)

    def _update_actions(self, node) -> None:
        if isinstance(node, DirNode):
            self.open_btn.setText("打开所在文件夹")
            self.open_btn.setEnabled(not node.flags & D_DENIED)
        else:
            self.open_btn.setText("在资源管理器中定位")
            self.open_btn.setEnabled(True)
        self.copy_btn.setEnabled(True)

    # ------------------------------------------------------------ 操作（全部是只读的）

    def browse(self) -> None:
        try:
            start = resolve_dir(self.path_box.currentText())
        except ValueError:
            start = os.path.expandvars("%USERPROFILE%")
        path = QFileDialog.getExistingDirectory(self, "选择要分析的目录", start)
        if path:
            self.path_box.setCurrentText(path)
            self.start_scan()

    def _scope_node(self):
        """导出 / 统计的范围：当前选中的目录；选中的是文件时取它所在的目录。"""
        node = self._current
        if node is None and self.result is not None:
            return self.result.root
        return node if isinstance(node, DirNode) else getattr(node, "parent", None)

    def locate_node(self, node) -> None:
        """目录：在资源管理器中打开；文件：打开所在文件夹并选中。不会“执行”任何文件。"""
        try:
            if isinstance(node, DirNode):
                open_folder(node.path)
            else:
                reveal_in_explorer(node.path)
        except OSError as exc:
            QMessageBox.warning(self, "无法打开", f"{node.path}\n\n{exc}")

    def open_current(self) -> None:
        if self._current is not None:
            self.locate_node(self._current)

    def _on_tree_double_clicked(self, index) -> None:
        node = index.internalPointer() if index.isValid() else None
        if node is not None and not isinstance(node, DirNode):     # 目录的双击留给 Qt 展开用
            self.locate_node(node)

    def copy_path(self) -> None:
        if self._current is not None:
            self._copy_text(self._current.path)

    def _copy_text(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("已复制到剪贴板", 3000)

    def _tree_menu(self, pos) -> None:
        index = self.tree.indexAt(pos)
        if not index.isValid():
            return
        node = index.internalPointer()
        menu = QMenu(self)
        if isinstance(node, DirNode):
            if not node.flags & D_DENIED:
                menu.addAction("打开所在文件夹", lambda: self.locate_node(node))
        else:
            menu.addAction("在资源管理器中定位", lambda: self.locate_node(node))
        menu.addAction("复制路径", lambda: self._copy_text(node.path))
        menu.addSeparator()
        menu.addAction("复制大小和路径", lambda: self._copy_text(f"{format_size(node.size)}\t{node.path}"))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _files_menu(self, pos) -> None:
        tree = self.tabs.files_tab.tree
        item = tree.itemAt(pos)
        if item is None:
            return
        node = item.data(0, ROLE_NODE)      # USER 里是用于排序的数值，节点单独存在 ROLE_NODE 里
        menu = QMenu(self)
        menu.addAction("在资源管理器中定位", lambda: self.locate_node(node))
        menu.addAction("复制路径", lambda: self._copy_text(node.path))
        menu.exec(tree.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------ 导出

    def _export_dir(self) -> str:
        saved = str(self._settings.value("exportDir", "") or "")
        if saved and os.path.isdir(saved):
            return saved
        return os.path.expandvars("%USERPROFILE%\\Documents")

    def _start_export(self, kind: str, node, path: str) -> None:
        """在后台线程里执行导出；path 已经确定（命令行导出和对话框导出共用）。"""
        root = self.result.root
        self._settings.setValue("exportDir", os.path.dirname(path))
        cache = self._analysis_cache

        def work():
            try:
                if kind == "dirs":
                    rows = export_dirs(node, path, root.size)
                elif kind == "files":
                    rows = export_files(node, path)
                else:
                    rows = export_extensions(cache.get(node) or analyze(node), path)
            except OSError as exc:
                self._emit(self.sig_export_failed, f"{path}\n\n{exc}")
                return
            self._emit(self.sig_exported, (kind, rows, path))

        self.statusBar().showMessage(f"正在导出{EXPORT_KINDS[kind]}…")
        self._export_thread = threading.Thread(target=work, name="export", daemon=True)
        self._export_thread.start()

    def export_default(self, kind: str, path: str | None = None):
        """命令行 --export / --export-path 用：不弹出保存对话框。

        path 为 None 时导出到默认导出目录（设置里的 exportDir，或“文档”）；
        指定 path 时按这个路径写（父目录已由调用方校验过存在）。返回实际路径或 None。
        """
        if self.scanner is not None or self.result is None:
            return None
        node = self._scope_node()
        if node is None:
            return None
        if path is None:
            root = self.result.root
            path = os.path.join(self._export_dir(),
                                f"{_safe_name(root.name)}_{EXPORT_KINDS[kind]}_{time.strftime('%Y%m%d-%H%M')}.csv")
        self._start_export(kind, node, path)
        return path

    def _export(self, kind: str) -> None:
        if self.scanner is not None:
            QMessageBox.information(self, "请稍候", "扫描结束后才能导出。")
            return
        if self.result is None:                 # 扫描引擎出错时没有可用的扫描结果
            QMessageBox.information(self, "没有可导出的内容", "还没有可用的扫描结果，请先扫描一个目录。")
            return
        node = self._scope_node()
        if node is None:
            QMessageBox.information(self, "没有可导出的内容", "请先扫描一个目录。")
            return
        root = self.result.root
        default = os.path.join(self._export_dir(),
                               f"{_safe_name(root.name)}_{EXPORT_KINDS[kind]}_{time.strftime('%Y%m%d-%H%M')}.csv")
        path, _ = QFileDialog.getSaveFileName(self, f"导出{EXPORT_KINDS[kind]} CSV", default, "CSV 文件 (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        self._start_export(kind, node, path)

    def _on_exported(self, payload) -> None:
        kind, rows, path = payload
        self.statusBar().showMessage(f"已导出 {rows:,} 行到 {path}", 10000)
        if self._cli_export:
            # 命令行导出：不弹模态框（否则脚本会一直等人点按钮），打印路径后结束进程
            print(f"已导出 {rows:,} 行到 {path}", flush=True)
            QApplication.exit(0)
            return
        box = QMessageBox(QMessageBox.Icon.Information, "导出完成",
                          f"已导出 {rows:,} 行到：\n{path}", QMessageBox.StandardButton.Ok, self)
        open_btn = box.addButton("打开所在文件夹", QMessageBox.ButtonRole.ActionRole)
        box.exec()
        if box.clickedButton() is open_btn:
            try:
                reveal_in_explorer(path)
            except OSError:
                pass

    def _on_export_failed(self, text: str) -> None:
        self.statusBar().showMessage("导出失败", 10000)
        if self._cli_export:
            # 命令行导出：不弹模态框，写给 stderr（stdout 归成功路径），退出码 1 让脚本能判断
            print(f"导出失败：{text}", file=sys.stderr, flush=True)
            QApplication.exit(1)
            return
        QMessageBox.warning(self, "导出失败", text)

    def _export_log(self, text: str) -> None:
        if not text.strip():
            return
        default = os.path.join(self._export_dir(), f"扫描日志_{time.strftime('%Y%m%d-%H%M')}.txt")
        path, _ = QFileDialog.getSaveFileName(self, "导出扫描日志", default, "文本文件 (*.txt)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(text)
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", f"{path}\n\n{exc}")
            return
        self.statusBar().showMessage(f"日志已导出到 {path}", 10000)

    # ------------------------------------------------------------ 帮助 / 关闭

    def _show_help(self) -> None:
        QMessageBox.information(
            self, "使用说明",
            "1. 在“扫描目录”里填入或选择要分析的目录（支持 %APPDATA%、%LOCALAPPDATA% 等环境变量），"
            "点“开始扫描”。\n\n"
            "2. 左侧的树按大小从大到小列出每个目录里的子目录和文件；每一层里最大的前 N 项带橙色底色和名次标记"
            "（项目很少的目录只标出较大的一半左右）。逐层点开目录下钻，或者直接点击右侧条形图里的一项跳过去。\n\n"
            "3. “占比”是占上一级目录的比例，“大小”列里条形的长度也是这个比例。\n\n"
            "4. 底部标签页：文件类型（按扩展名汇总）、大文件、扫描日志（列出无法访问的项目）。\n\n"
            "5. “导出 CSV”可以保存目录汇总 / 文件明细 / 文件类型统计，Excel 可以直接打开。\n\n"
            "6. “打开所在文件夹”或双击某个文件，会在资源管理器里定位它，方便手动清理。\n\n"
            "本工具只读取目录信息，不会删除或修改任何文件。\n\n"
            "快捷键：F5 开始扫描 · Esc 停止 · Ctrl+O 选择目录 · Ctrl+C 复制路径 · Ctrl+E 导出目录汇总")

    def _show_about(self) -> None:
        QMessageBox.about(self, "关于",
                          f"<b>{APP_NAME} {APP_VERSION}</b><br>"
                          "分析 %APPDATA% 等目录的空间占用，找出“空间大户”。<br>"
                          "Python + PySide6 实现，只读分析，不删除任何文件。")

    def closeEvent(self, event):  # noqa: N802
        self._closing = True
        if self.scanner is not None and self.scanner.is_alive():
            self._cancel.set()
            self.scanner.join(3)               # 等它释放目录句柄，最多 3 秒
        if self._export_thread is not None and self._export_thread.is_alive():
            self.statusBar().showMessage("正在等待导出完成…")
            self._export_thread.join(15)       # 别留下一个只写了一半的 CSV；最多等 15 秒
        self._save_settings()
        super().closeEvent(event)
