"""主窗口右侧和下方的面板：概览、路径导航，以及“文件类型 / 大文件 / 扫描日志”三个标签页。"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPainter, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel,
                               QPushButton, QPlainTextEdit, QScrollArea, QSizePolicy, QStyledItemDelegate, QTabWidget,
                               QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from model import (D_DENIED, D_LINK, D_PARTIAL, DirNode, EXT_HINTS, format_datetime, format_size, top_files,
                   top_limit)
from theme import current

USER = int(Qt.ItemDataRole.UserRole)
ROLE_RATIO = USER + 1       # “大小”列的比例（0~1），用来画比例线
ROLE_NODE = USER + 2        # “大文件”每一行对应的 FileNode。USER 里存的是用于排序的数值（第 0 列是大小），不是节点
ROLE_HIGHLIGHT = USER + 3   # “文件类型”里属于 Top N 的行（第 0 列）。切换配色时据此重新套用底色——不能用
                            # background().color().isValid() 来判断：没设过底色的行，它也会返回一个合法的黑色
ROLE_EXT = USER + 4         # “文件类型”第 0 列对应的真实扩展名（空串表示无扩展名）；双击时用它而不是显示文字
_LEFT_MID = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
_ALL = "（全部）"


# ---------------------------------------------------------------- 小部件

class ElidedLabel(QLabel):
    """文字过长时中间省略的标签；完整文字放在工具提示里。

    普通的 QLabel 会因为文字长而把窗口撑开，路径一长就失控，所以路径类的文字都用它。
    """

    def __init__(self, text: str = "", parent=None, stretch: bool = False):
        super().__init__(parent)
        self._full = ""
        # 默认不争取空间（适合放在布局里被压缩的路径标签）；stretch=True 时会尽量占满可用宽度
        self.setSizePolicy(QSizePolicy.Policy.Expanding if stretch else QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Preferred)
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self._full = text
        self.setToolTip(text)
        self.update()

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setFont(self.font())
        shown = painter.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideMiddle, self.width())
        painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        painter.drawText(self.rect(), _LEFT_MID, shown)


class NumericItem(QTreeWidgetItem):
    """排序时比较 UserRole 里存的原始值（数字按大小），而不是比较显示出来的文字。"""

    def __lt__(self, other):
        tree = self.treeWidget()
        col = tree.sortColumn() if tree is not None else 0
        a = self.data(col, USER)
        b = other.data(col, USER)
        try:
            return a < b
        except TypeError:
            return super().__lt__(other)


class UnderlineBarDelegate(QStyledItemDelegate):
    """在指定列单元格的底部画一条长度与比例成正比的线；其余完全交给 Qt 默认绘制。"""

    def __init__(self, bar_column: int, theme, parent=None):
        super().__init__(parent)
        self._col = bar_column
        self._theme = theme            # 颜色在绘制时才从主题里取，系统切换深浅色后自动跟着变

    def paint(self, painter: QPainter, option, index) -> None:
        super().paint(painter, option, index)
        if index.column() != self._col:
            return
        ratio = index.data(ROLE_RATIO)
        if not ratio or ratio <= 0:
            return
        r = option.rect
        painter.fillRect(r.left() + 4.0, r.bottom() - 1.0, max(2.0, (r.width() - 8) * min(1.0, ratio)), 2.0,
                         self._theme.bar_top)


# ---------------------------------------------------------------- 右侧：概览 + 路径导航

class OverviewPanel(QWidget):
    """当前选中项目的名称、路径和几个关键数字。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(8)

        self.title = QLabel("尚未扫描")
        font = self.title.font()
        font.setPointSizeF(font.pointSizeF() + 3)
        font.setBold(True)
        self.title.setFont(font)
        self.path = ElidedLabel()

        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        self._tiles = []                 # [(方块, 说明文字)]，切换配色时要重新套用样式
        self._size = self._tile(tiles, "大小")
        self._share = self._tile(tiles, "占扫描总量")
        self._files = self._tile(tiles, "文件数")
        self._dirs = self._tile(tiles, "子目录数")

        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.retheme()

        layout.addWidget(self.title)
        layout.addWidget(self.path)
        layout.addLayout(tiles)
        layout.addWidget(self.info)

    def retheme(self) -> None:
        """系统切换深 / 浅色之后，重新套用和颜色有关的样式表。"""
        dim = self.theme.dim.name()
        self.path.setStyleSheet(f"color: {dim};")
        self.info.setStyleSheet(f"color: {dim};")
        for frame, caption in self._tiles:
            frame.setStyleSheet(self.theme.tile_css)
            caption.setStyleSheet(f"color: {self.theme.caption.name()}; font-size: 8pt;")

    def _tile(self, layout, caption: str) -> QLabel:
        frame = QFrame()
        frame.setObjectName("tile")
        box = QVBoxLayout(frame)
        box.setContentsMargins(10, 7, 10, 7)
        box.setSpacing(1)
        value = QLabel("—")
        font = value.font()
        font.setPointSizeF(font.pointSizeF() + 3)
        font.setBold(True)
        value.setFont(font)
        cap = QLabel(caption)
        box.addWidget(value)
        box.addWidget(cap)
        layout.addWidget(frame, 1)
        self._tiles.append((frame, cap))
        return value

    def set_node(self, node, total_size: int) -> None:
        """total_size：整个扫描根目录的大小，用来计算“占扫描总量”。"""
        self.title.setText(node.name)
        self.path.set_full_text(node.path)
        self._size.setText(format_size(node.size))
        self._size.setToolTip(f"{node.size:,} 字节")
        if node.parent is None:
            share = "100%"
        elif total_size > 0:
            share = f"{node.size * 100.0 / total_size:.1f}%"
        else:
            share = "0%"
        self._share.setText(share)
        if isinstance(node, DirNode):
            self._files.setText(f"{node.file_count:,}")
            self._dirs.setText(f"{node.dir_count:,}")
            info = f"最新修改：{format_datetime(node.mtime) or '—'}"
            if node.error_count:
                info += f"    ·    {node.error_count} 个项目无法访问"
            if node.flags & D_DENIED:
                info += f"    ·    无法访问：{node.err}"
            elif node.flags & D_LINK:
                info += "    ·    目录链接，未跟随"
            if node.flags & D_PARTIAL:
                info += "    ·    未扫完"
        else:
            self._files.setText("—")
            self._dirs.setText("—")
            info = f"修改时间：{format_datetime(node.mtime) or '—'}    ·    类型：{node.ext or '（无扩展名）'}"
        self.info.setText(info)
        self.info.setToolTip(info)


class BreadcrumbBar(QWidget):
    """路径导航条：C: › Users › … › Roaming › Code。点击任何一级就跳到那个目录。"""

    navigate = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 0, 4, 0)
        outer.setSpacing(0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(26)
        self._separators = []            # 分隔符“›”，切换配色时要改颜色
        self._container = QWidget()
        self._row = QHBoxLayout(self._container)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(2)
        self._scroll.setWidget(self._container)
        outer.addWidget(self._scroll)

    def set_node(self, node, root) -> None:
        while self._row.count():
            item = self._row.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        self._separators = []              # 旧的分隔符随上面的控件一起删除了
        chain = []
        p = node
        while p is not None:
            chain.append(p)
            p = p.parent
        chain.reverse()
        if not chain or chain[0] is not root:
            return
        last = len(chain) - 1
        for i, n in enumerate(chain):
            if i:
                sep = QLabel("›")
                sep.setStyleSheet(f"color: {self.theme.dim.name()};")
                self._separators.append(sep)
                self._row.addWidget(sep)
            button = QToolButton()
            button.setText(n.name)
            button.setAutoRaise(True)
            if i == last:
                font = button.font()
                font.setBold(True)
                button.setFont(font)              # 当前这一级：加粗，不可点击
            else:
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(lambda _checked=False, target=n: self.navigate.emit(target))
            self._row.addWidget(button)
        self._row.addStretch(1)
        bar = self._scroll.horizontalScrollBar()
        QTimer.singleShot(0, lambda: bar.setValue(bar.maximum()))     # 滚到最右边，露出当前层级

    def retheme(self) -> None:
        """系统切换深 / 浅色之后，重新套用分隔符的颜色。"""
        for sep in self._separators:
            sep.setStyleSheet(f"color: {self.theme.dim.name()};")


# ---------------------------------------------------------------- 底部：三个标签页

def wire_header_sort(tree: QTreeWidget, text_columns: tuple, column: int, order) -> None:
    """让标签页里的表头排序和主树一致：第一次点某一列时，文字类的列（text_columns）升序、其余列降序，
    再点一次才反过来。

    做法和 SizeTreeView._on_indicator_changed 一样，不用 setSortingEnabled(True)：Qt 的默认逻辑是相对
    当前指示方向取反，点一个新列得到的往往是“从小到大”，对大小、时间类的列来说不直观。
    代价是填完数据之后要自己调用 resort(tree)。
    """
    header = tree.header()
    tree._sorted_section = column
    header.setSectionsClickable(True)
    header.setSortIndicatorShown(True)
    header.sortIndicatorChanged.connect(
        lambda section, new_order, tree=tree, text_columns=text_columns: _on_header_sort(tree, text_columns, section, new_order))
    header.setSortIndicator(column, order)       # 会触发一次 _on_header_sort


def _on_header_sort(tree: QTreeWidget, text_columns: tuple, section: int, order) -> None:
    if section != tree._sorted_section:            # 第一次点某一列：用这一列更直观的方向
        tree._sorted_section = section
        wanted = Qt.SortOrder.AscendingOrder if section in text_columns else Qt.SortOrder.DescendingOrder
        if order != wanted:
            tree.header().setSortIndicator(section, wanted)     # 会再次进入本槽
            return
    tree.sortItems(section, order)


def resort(tree: QTreeWidget) -> None:
    """按表头当前的排序指示重排所有行（填完数据之后调用）。"""
    header = tree.header()
    tree.sortItems(header.sortIndicatorSection(), header.sortIndicatorOrder())


class ExtTab(QWidget):
    """文件类型统计：按扩展名汇总占用。"""

    activated = Signal(str)      # 双击了某个扩展名（空串表示“无扩展名”）

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 6)
        layout.setSpacing(2)
        self._hint = QLabel("双击某个扩展名，可以跳到“大文件”标签页查看该类型里最大的文件。")
        self._hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["扩展名", "大小", "占比", "文件数", "说明"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setItemDelegate(UnderlineBarDelegate(1, self.theme, self.tree))
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 120), (1, 110), (2, 80), (3, 90)):
            self.tree.setColumnWidth(col, width)
        self.tree.itemDoubleClicked.connect(lambda item, _col: self.activated.emit(item.data(0, ROLE_EXT) or ""))
        # 默认按大小从大到小；“扩展名”“说明”两列是文字，第一次点击时升序
        wire_header_sort(self.tree, text_columns=(0, 4), column=1, order=Qt.SortOrder.DescendingOrder)
        layout.addWidget(self.tree)
        layout.addWidget(self._hint)
        self.retheme()

    def retheme(self) -> None:
        self._hint.setStyleSheet(f"color: {self.theme.dim.name()};")
        top_bg = self.theme.top_bg            # 已填好的列表里，被高亮的行要换成新的底色
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.data(0, ROLE_HIGHLIGHT):  # 只动 Top N 那些行（判断方法的坑见 ROLE_HIGHLIGHT 处的说明）
                for col in range(5):
                    item.setBackground(col, top_bg)
        self.tree.viewport().update()

    def show_analysis(self, analysis, top_n: int) -> None:
        tree = self.tree
        tree.setUpdatesEnabled(False)
        try:
            tree.clear()
            if analysis is None:
                return
            total = analysis.size or 1
            rows = analysis.ext_rows
            limit = top_limit(len(rows), top_n)     # Top N：底色和项数规则都与主树一致
            for rank, (ext, size, count) in enumerate(rows):
                label = ext or "(无扩展名)"
                hint = EXT_HINTS.get(ext, "") if ext else "没有扩展名的文件"
                item = NumericItem([label, format_size(size), f"{size * 100.0 / total:.1f}%", f"{count:,}", hint])
                for col, value in enumerate((label, size, size, count, hint)):
                    item.setData(col, USER, value)
                item.setData(1, ROLE_RATIO, size / total)
                item.setData(0, ROLE_EXT, ext)       # 双击时传真实扩展名；显示文字仍可以是“(无扩展名)”
                item.setToolTip(0, f"{label}：{count:,} 个文件，共 {size:,} 字节")
                if rank < limit:
                    item.setData(0, ROLE_HIGHLIGHT, True)
                    for col in range(5):
                        item.setBackground(col, self.theme.top_bg)
                tree.addTopLevelItem(item)
            resort(tree)                            # 表头排序是自己接管的（见 wire_header_sort），填完要手动排一次
        finally:
            tree.setUpdatesEnabled(True)


class FilesTab(QWidget):
    """当前统计范围内最大的若干个文件。"""

    locate_requested = Signal(object)      # 双击：在资源管理器中定位

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        self._analysis = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 6)
        layout.setSpacing(2)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("扩展名筛选："))
        self.ext_box = QComboBox()
        self.ext_box.setEditable(True)
        self.ext_box.setMinimumWidth(170)
        self.ext_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.ext_box.activated.connect(self._refill)
        self.ext_box.lineEdit().editingFinished.connect(self._refill)
        controls.addWidget(self.ext_box)
        controls.addSpacing(12)
        controls.addWidget(QLabel("显示数量："))
        self.limit_box = QComboBox()
        self.limit_box.addItems(["100", "200", "500", "1000"])
        self.limit_box.currentIndexChanged.connect(self._refill)
        controls.addWidget(self.limit_box)
        controls.addStretch(1)
        self.count_label = QLabel("")
        self.retheme()
        controls.addWidget(self.count_label)
        layout.addLayout(controls)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["大小", "修改时间", "扩展名", "文件路径"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setItemDelegate(UnderlineBarDelegate(0, self.theme, self.tree))
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 110), (1, 140), (2, 90)):
            self.tree.setColumnWidth(col, width)
        self.tree.itemDoubleClicked.connect(lambda item, _col: self.locate_requested.emit(item.data(0, ROLE_NODE)))
        # 默认按大小从大到小；“扩展名”“文件路径”两列是文字，第一次点击时升序
        wire_header_sort(self.tree, text_columns=(2, 3), column=0, order=Qt.SortOrder.DescendingOrder)
        layout.addWidget(self.tree, 1)

    def retheme(self) -> None:
        self.count_label.setStyleSheet(f"color: {self.theme.dim.name()};")

    def set_analysis(self, analysis) -> None:
        self._analysis = analysis
        current_ext = self._current_ext()
        box = self.ext_box
        box.blockSignals(True)
        box.clear()
        box.addItem(_ALL, None)
        if analysis is not None:
            for ext, _size, _count in analysis.ext_rows[:300]:
                box.addItem(ext if ext else "(无扩展名)", ext)
        if current_ext is not None:
            index = box.findData(current_ext)
            if index >= 0:
                box.setCurrentIndex(index)
            else:
                box.setEditText(current_ext)
        box.blockSignals(False)
        self._refill()

    def filter_to(self, ext: str) -> None:
        """从“文件类型”标签页双击跳转过来：只看某一种扩展名。"""
        index = self.ext_box.findData(ext)
        if index >= 0:
            self.ext_box.setCurrentIndex(index)
        else:
            self.ext_box.setEditText(ext)
        self._refill()

    def _current_ext(self):
        text = self.ext_box.currentText().strip()
        if not text or text == _ALL:
            return None
        index = self.ext_box.findText(text)
        if index >= 0:
            return self.ext_box.itemData(index)
        text = text.lower()                     # 手动输入的筛选词
        return text if text.startswith(".") else "." + text

    def _refill(self) -> None:
        tree = self.tree
        tree.setUpdatesEnabled(False)
        try:
            tree.clear()
            self.count_label.setText("")
            if self._analysis is None:
                return
            ext = self._current_ext()
            files = top_files(self._analysis, ext, int(self.limit_box.currentText()))
            largest = files[0].size if files else 0
            for f in files:
                item = NumericItem([format_size(f.size), format_datetime(f.mtime), f.ext or "(无扩展名)", f.path])
                for col, value in enumerate((f.size, f.mtime, f.ext, f.path)):
                    item.setData(col, USER, value)
                item.setData(0, ROLE_NODE, f)         # 节点本身：双击 / 右键“在资源管理器中定位”时要用
                item.setData(0, ROLE_RATIO, f.size / largest if largest else 0)
                item.setToolTip(3, f.path)
                item.setToolTip(0, f"{f.size:,} 字节")
                tree.addTopLevelItem(item)
            resort(tree)                            # 表头排序是自己接管的（见 wire_header_sort），填完要手动排一次
            counts = {e: c for e, _s, c in self._analysis.ext_rows}
            total_of_type = sum(counts.values()) if ext is None else counts.get(ext, 0)
            self.count_label.setText(f"按大小显示前 {len(files):,} 个 / 共 {total_of_type:,} 个文件")
        finally:
            tree.setUpdatesEnabled(True)


class LogTab(QWidget):
    """扫描摘要 + 无法访问的项目清单。"""

    export_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 6)
        layout.setSpacing(2)
        controls = QHBoxLayout()
        self._hint = QLabel("无法访问的目录 / 文件会被跳过并记录在这里，不影响其余部分的扫描。")
        self._hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.retheme()
        controls.addWidget(self._hint)
        controls.addStretch(1)
        copy_btn = QPushButton("复制全部")
        copy_btn.clicked.connect(self._copy)
        export_btn = QPushButton("导出日志…")
        export_btn.clicked.connect(lambda: self.export_requested.emit(self.text.toPlainText()))
        controls.addWidget(copy_btn)
        controls.addWidget(export_btn)
        layout.addLayout(controls)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.text, 1)

    def retheme(self) -> None:
        self._hint.setStyleSheet(f"color: {self.theme.dim.name()};")

    def set_text(self, text: str) -> None:
        self.text.setPlainText(text)

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.text.toPlainText())


class DetailTabs(QTabWidget):
    """底部标签页：文件类型 / 大文件 / 扫描日志。统计范围跟随主树里选中的目录。"""

    ext_activated = Signal(str)
    locate_requested = Signal(object)
    log_export_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        self.ext_tab = ExtTab()
        self.files_tab = FilesTab()
        self.log_tab = LogTab()
        self.addTab(self.ext_tab, "文件类型")
        self.addTab(self.files_tab, "大文件")
        self.addTab(self.log_tab, "扫描日志")
        self.scope = ElidedLabel("统计范围：请先扫描", stretch=True)
        self.scope.setMaximumWidth(640)
        self.retheme()
        self.setCornerWidget(self.scope, Qt.Corner.TopRightCorner)
        self.setMinimumHeight(220)
        self.ext_tab.activated.connect(self.ext_activated)
        self.files_tab.locate_requested.connect(self.locate_requested)
        self.log_tab.export_requested.connect(self.log_export_requested)

    def retheme(self) -> None:
        self.scope.setStyleSheet(f"color: {self.theme.dim.name()}; padding-right: 8px;")

    def reset(self, path: str) -> None:
        """开始新的扫描。"""
        self.scope.set_full_text(f"统计范围：{path}（正在扫描…）")
        self.ext_tab.show_analysis(None, 0)
        self.files_tab.set_analysis(None)
        self.log_tab.set_text("正在扫描…")

    def set_scope(self, node, busy: bool = False) -> None:
        suffix = "（正在统计…）" if busy else ""
        self.scope.set_full_text(f"统计范围：{node.path}{suffix}")

    def show_analysis(self, node, analysis, top_n: int) -> None:
        self.set_scope(node)
        self.ext_tab.show_analysis(analysis, top_n)
        self.files_tab.set_analysis(analysis)

    def show_nothing(self, node) -> None:
        """选中的是文件、链接或无法访问的目录：没有可统计的子项。"""
        self.scope.set_full_text(f"统计范围：{node.path}（没有可统计的子项）")
        self.ext_tab.show_analysis(None, 0)
        self.files_tab.set_analysis(None)

    def show_files_of(self, ext: str) -> None:
        self.setCurrentWidget(self.files_tab)
        self.files_tab.filter_to(ext)
