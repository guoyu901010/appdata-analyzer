"""主界面的树形视图（目录逐层下钻）。

    TreeModel      把内存中的节点树（model.py）接到 Qt 的 model/view 架构上。
                   扫描的根目录是树里唯一的第一行；每个目录的子节点列表在第一次展开时才生成并缓存，
                   所以几十万行也不会卡。
    TreeDelegate   自定义单元格绘制：大小列里的比例条、名次徽标、“链接 / 无法访问”小标签。
    SizeTreeView   树控件：整行的斑马纹和 Top N 底色、表头点击排序、“定位到某个节点”。

排序为什么不用 QSortFilterProxyModel？
    节点本来就在内存里，直接在模型内部把每个目录的子节点排好序并缓存，比让代理模型通过
    lessThan() 一次次跨语言比较快得多，代码也更直观。
"""
from __future__ import annotations

from bisect import bisect_right
from operator import attrgetter

from PySide6.QtCore import QAbstractItemModel, QCollator, QFileInfo, QModelIndex, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics, QIcon, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFileIconProvider, QHeaderView, QStyle,
                               QStyleOptionViewItem, QStyledItemDelegate, QTreeView)

from model import D_DENIED, D_LINK, DirNode, describe, format_datetime, format_size, top_limit
from theme import current

COL_NAME, COL_SIZE, COL_SHARE, COL_FILES, COL_MTIME = range(5)
COLUMN_COUNT = 5
HEADERS = ("名称", "大小", "占比", "文件数", "最新修改")
HEADER_TIPS = (
    "目录和文件。点击表头可以按任意一列排序。",
    "目录的大小包含其中所有文件（含所有下级目录）。条形长度表示占上一级的比例。",
    "占上一级目录的比例。",
    "目录中的文件总数（含所有下级目录）。",
    "目录：其中最新被修改的文件的时间；文件：自身的修改时间。",
)
_GETTER = {COL_SIZE: attrgetter("size"), COL_SHARE: attrgetter("size"),
           COL_FILES: attrgetter("file_count"), COL_MTIME: attrgetter("mtime")}
_ALIGN = {
    COL_NAME: Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
    COL_SIZE: Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    COL_SHARE: Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    COL_FILES: Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    COL_MTIME: Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
}
_NO_CHILDREN = D_LINK | D_DENIED     # 这两种目录没有（可显示的）子节点
_FIRST_ORDER = {COL_NAME: Qt.SortOrder.AscendingOrder}   # 首次点击某列时的排序方向；没列出的都是降序
MIN_ROW_HEIGHT = 24


def _share_text(node) -> str:
    parent = node.parent
    if parent is None or parent.size <= 0:
        return ""
    return f"{node.size * 100.0 / parent.size:.1f}%"


class _NameKeyer:
    """按系统语言习惯生成名称的排序键（不区分大小写，数字按数值比较，中文按拼音）。

    新版 PySide6 的 QCollator.sortKey() 返回 QCollatorSortKey（自身支持 < 比较），
    旧版返回 QByteArray；这里统一成一种可直接比较的形式，两种版本都能用。
    """

    def __init__(self):
        self._collator = QCollator()
        self._collator.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._collator.setNumericMode(True)
        self._raw = hasattr(type(self._collator.sortKey("a")), "__lt__")

    def __call__(self, name: str):
        key = self._collator.sortKey(name)
        return key if self._raw else bytes(key)


class TreeModel(QAbstractItemModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._root = None
        self._top = []            # 根目录的直接子节点；扫描过程中由 add_top_children() 逐个加入
        self._kids = {}           # DirNode -> 已排序的子节点列表（首次展开时才生成）
        self._rows = {}           # 节点 -> 它在父节点列表里的行号，用来快速生成 parent 索引
        self._name_key = _NameKeyer()
        self._sort_col = COL_SIZE
        self._sort_desc = True

    # ------------------------------------------------------------ 生命周期

    @property
    def root(self):
        return self._root

    def set_root(self, root) -> None:
        """开始一次新的扫描：整棵树替换成新的（还没有子项的）根节点。"""
        self.beginResetModel()
        self._root = root
        self._top = []
        self._kids.clear()
        self._rows.clear()
        if root is not None:
            self._rows[root] = 0
        self.endResetModel()

    def index_of_root(self) -> QModelIndex:
        return self.createIndex(0, 0, self._root) if self._root is not None else QModelIndex()

    def add_top_children(self, nodes) -> None:
        """扫描过程中加入刚刚封存的顶级项目，并各自插到排序后的正确位置。"""
        if self._root is None:
            return
        parent = self.index_of_root()
        for node in nodes:
            if self._sort_col == COL_NAME and self._sort_desc:
                pos = len(self._top)      # 名称降序无法用“升序键”表达：先追加，扫描结束后统一重排
            else:
                pos = bisect_right([self._key(n) for n in self._top], self._key(node))
            self.beginInsertRows(parent, pos, pos)
            self._top.insert(pos, node)
            self.endInsertRows()
        self._refresh_rows(self._top)
        self._rank(self._top)

    def resort(self) -> None:
        """强制按当前排序规则把所有已生成的子节点列表重排一遍（扫描结束时调用）。"""
        if self._root is not None:
            self.sort(self._sort_col,
                      Qt.SortOrder.DescendingOrder if self._sort_desc else Qt.SortOrder.AscendingOrder,
                      force=True)

    # ------------------------------------------------------------ 内部：排序 / 缓存

    def _key(self, node):
        """“升序键”：按键从小到大排列就是当前排序规则下从上到下的顺序。"""
        col = self._sort_col
        if col == COL_NAME:
            return self._name_key(node.name)
        value = _GETTER[col](node)
        return (-value, node.name.casefold()) if self._sort_desc else (value, node.name.casefold())

    def _sort(self, nodes) -> None:
        if self._sort_col == COL_NAME and self._sort_desc:
            nodes.sort(key=lambda n: self._name_key(n.name), reverse=True)
        else:
            nodes.sort(key=self._key)

    @staticmethod
    def _rank(nodes) -> None:
        """计算同级中按大小的名次（0 = 最大）。Top N 高亮据此判断，与当前排序列无关。"""
        order = sorted(nodes, key=lambda n: (-n.size, n.name.casefold()))
        for row, node in enumerate(order):
            node.rank = row

    def is_top(self, node, top_n: int) -> bool:
        """节点是否属于要突出显示的“Top N”：同级里按大小的名次在前 top_limit 项之内（规则见 model.top_limit）。

        条形图也用这个方法决定哪些行涂橙色，所以两处突出显示的始终是同一批。
        """
        rank = node.rank
        parent = getattr(node, "parent", None)
        if rank < 0 or parent is None:
            return False
        count = len(self._top if parent is self._root else self._children(parent))
        return rank < top_limit(count, top_n)

    def _refresh_rows(self, nodes) -> None:
        rows = self._rows
        for row, node in enumerate(nodes):
            rows[node] = row

    def _children(self, node):
        kids = self._kids.get(node)
        if kids is None:
            kids = node.dirs + node.files
            self._rank(kids)
            self._sort(kids)
            self._kids[node] = kids
            self._refresh_rows(kids)
        return kids

    def kids(self, node) -> list:
        """node 的直接子节点，已按当前排序排好。"""
        return self._top if node is self._root else self._children(node)

    def index_of(self, node) -> QModelIndex:
        """任意节点（含根节点）的模型索引，不要求它当前可见。"""
        if node is self._root:
            return self.index_of_root()
        parent = getattr(node, "parent", None)
        if parent is None:
            return QModelIndex()
        self.kids(parent)                       # 确保行号已经算好
        row = self._rows.get(node)
        return QModelIndex() if row is None else self.createIndex(row, 0, node)

    # ------------------------------------------------------------ QAbstractItemModel 必需接口

    def rowCount(self, parent=QModelIndex()):
        if not parent.isValid():                # 视图的不可见根下面只有一行：扫描的根目录
            return 1 if self._root is not None else 0
        node = parent.internalPointer()
        if node is self._root:
            return len(self._top)
        if not isinstance(node, DirNode) or node.flags & _NO_CHILDREN:
            return 0
        return len(self._children(node))

    def columnCount(self, parent=QModelIndex()):
        return COLUMN_COUNT

    def hasChildren(self, parent=QModelIndex()):
        if not parent.isValid():
            return self._root is not None
        node = parent.internalPointer()
        if node is self._root:
            return bool(self._top)
        return (isinstance(node, DirNode) and not node.flags & _NO_CHILDREN
                and bool(node.dirs or node.files))     # 只看有没有，不触发排序

    def index(self, row, column, parent=QModelIndex()):
        if row < 0 or column < 0 or column >= COLUMN_COUNT:
            return QModelIndex()
        if not parent.isValid():
            return self.createIndex(0, column, self._root) if row == 0 and self._root is not None else QModelIndex()
        pnode = parent.internalPointer()
        if not isinstance(pnode, DirNode):
            return QModelIndex()
        kids = self._top if pnode is self._root else self._children(pnode)
        if row >= len(kids):
            return QModelIndex()
        return self.createIndex(row, column, kids[row])

    def parent(self, index=QModelIndex()):  # noqa: N802  (Qt 命名)
        if not index.isValid():
            return QModelIndex()
        node = index.internalPointer()
        if node is self._root:
            return QModelIndex()
        p = getattr(node, "parent", None)
        if p is None:
            return QModelIndex()
        row = self._rows.get(p)
        if row is None:                         # 理论上不会发生：兜底生成一次父节点的兄弟列表
            if p is self._root:
                row = 0
            else:
                self._children(p.parent)
                row = self._rows.get(p, 0)
        return self.createIndex(row, 0, p)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        node = index.internalPointer()
        col = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_NAME:
                return node.name
            if col == COL_SIZE:
                return format_size(node.size)
            if col == COL_SHARE:
                return _share_text(node)
            if col == COL_FILES:
                return f"{node.file_count:,}" if isinstance(node, DirNode) else ""
            return format_datetime(node.mtime)
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == COL_NAME:
                return describe(node)
            if col == COL_SIZE:
                return f"{node.size:,} 字节"
            if col == COL_SHARE:
                root = self._root
                if node.parent is None:
                    return ""
                of_root = "" if root is None or root.size <= 0 else f"；占扫描根目录的 {node.size * 100.0 / root.size:.1f}%"
                return f"占上一级目录的 {(_share_text(node) or '0%')}{of_root}"
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return _ALIGN.get(col)
        return None

    def flags(self, index):
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section]
        if role == Qt.ItemDataRole.ToolTipRole:
            return HEADER_TIPS[section]
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        return None

    def sort(self, column, order=Qt.SortOrder.AscendingOrder, force=False):  # noqa: N802
        if column < 0 or column >= COLUMN_COUNT:
            return
        desc = order == Qt.SortOrder.DescendingOrder
        if not force and (column, desc) == (self._sort_col, self._sort_desc):
            return
        self._sort_col, self._sort_desc = column, desc
        if self._root is None:
            return
        # 行的顺序要变了：先通知视图，再重排缓存，最后把视图持有的“持久索引”改指向新的行号，
        # 这样重新排序之后展开状态和选中项都保持不变
        self.layoutAboutToBeChanged.emit()
        saved = [(idx, idx.internalPointer()) for idx in self.persistentIndexList()]
        self._sort(self._top)
        self._refresh_rows(self._top)
        for kids in self._kids.values():
            self._sort(kids)
            self._refresh_rows(kids)
        for old, node in saved:
            row = self._rows.get(node)
            if row is not None:
                self.changePersistentIndex(old, self.createIndex(row, old.column(), node))
        self.layoutChanged.emit()


# ---------------------------------------------------------------- 绘制辅助

def _draw_pill(painter: QPainter, fm: QFontMetrics, right: float, cy: float, text: str, bg, fg) -> float:
    """在 right 为右边界处画一个圆角小标签，返回新的右边界。"""
    w = fm.horizontalAdvance(text) + 10
    h = fm.height()
    r = QRectF(right - w, cy - h / 2.0, w, h)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(bg)
    painter.drawRoundedRect(r, h / 2.0, h / 2.0)
    painter.setPen(fg)
    painter.drawText(r, int(Qt.AlignmentFlag.AlignCenter), text)
    painter.restore()
    return right - w - 4


def _draw_badge(painter: QPainter, font: QFont, fm: QFontMetrics, x: float, cy: float, label: str, theme) -> float:
    """名次徽标（橙底白字的圆形数字），返回新的左边界。"""
    w = max(18, fm.horizontalAdvance(label) + 8)
    r = QRectF(x, cy - 9, w, 18)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(theme.badge_bg)
    painter.drawRoundedRect(r, 9, 9)
    painter.setFont(font)
    painter.setPen(theme.badge_fg)
    painter.drawText(r, int(Qt.AlignmentFlag.AlignCenter), label)
    painter.restore()
    return x + w + 5


class TreeDelegate(QStyledItemDelegate):
    """主树每个单元格的绘制。

    整行的底色（斑马纹 / Top N）由 SizeTreeView.drawRow 负责；这里只画：选中色、
    大小列里的比例条、名次徽标、图标、名称和状态小标签，以及其它列的文字。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.top_n = 20
        self.theme = current()
        # 用系统自带的文件类型图标（资源管理器里看到的那种），按扩展名缓存
        self._provider = QFileIconProvider()
        self._dir_icon = self._provider.icon(QFileIconProvider.IconType.Folder)
        self._file_icons = {}
        badge_font = QFont(QApplication.font())
        badge_font.setBold(True)
        badge_font.setPointSizeF(max(6.5, badge_font.pointSizeF() - 1.5))
        self._badge_font = badge_font
        self._badge_fm = QFontMetrics(badge_font)

    def sizeHint(self, option, index):  # noqa: N802
        size = super().sizeHint(option, index)
        return QSize(size.width(), max(MIN_ROW_HEIGHT, size.height()))

    def _icon_for(self, node) -> QIcon:
        if isinstance(node, DirNode):
            return self._dir_icon
        ext = node.ext
        icon = self._file_icons.get(ext)
        if icon is None:
            # 只传一个带扩展名的文件名（不带路径）：系统按扩展名给出类型图标，不会去访问磁盘上的文件
            icon = self._file_icons[ext] = self._provider.icon(QFileInfo("x" + ext))
        return icon

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        node = index.internalPointer()
        if node is None:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        col = index.column()
        rect = opt.rect
        theme = self.theme
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)

        painter.save()
        painter.setClipRect(rect)
        painter.setFont(opt.font)
        if selected:
            painter.fillRect(rect, theme.sel_bg)
            color = theme.sel_fg
        else:
            if opt.state & QStyle.StateFlag.State_MouseOver:
                painter.fillRect(rect, theme.hover_bg)
            color = theme.text_color(node)

        if col == COL_NAME:
            self._paint_name(painter, opt, node, color, selected, self._is_top(index, node))
        else:
            if col == COL_SIZE:
                self._paint_bar(painter, rect, node, self._is_top(index, node))
            painter.setPen(color)
            painter.drawText(rect.adjusted(6, 0, -8, 0), _ALIGN[col], opt.text)
        painter.restore()

    def _is_top(self, index: QModelIndex, node) -> bool:
        model = index.model()
        return isinstance(model, TreeModel) and model.is_top(node, self.top_n)

    def _paint_bar(self, painter: QPainter, rect: QRect, node, top: bool) -> None:
        """“大小”列：按占上一级的比例在文字后面画一条圆角比例条（根目录自身画满）。"""
        if node.size <= 0:
            return
        parent = node.parent
        ratio = 1.0 if parent is None or parent.size <= 0 else min(1.0, node.size / parent.size)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.theme.bar(top))
        width = rect.width() - 12
        painter.drawRoundedRect(
            QRectF(rect.left() + 4.0, rect.center().y() - 4.0, max(3.0, width * ratio), 8.0), 4.0, 4.0)
        painter.restore()

    def _paint_name(self, painter: QPainter, opt: QStyleOptionViewItem, node, color, selected: bool, top: bool) -> None:
        rect = opt.rect
        fm = opt.fontMetrics
        cy = rect.center().y()
        right = rect.right() - 6
        for text, bg, fg in reversed(self.theme.pills(node)):    # 标签靠右排列
            right = _draw_pill(painter, fm, right, cy, text, bg, fg)
        x = rect.left() + 3
        if top:
            x = _draw_badge(painter, self._badge_font, self._badge_fm, x, cy, str(node.rank + 1), self.theme)
        icon = self._icon_for(node)
        icon.paint(painter, QRect(int(x), cy - 8, 16, 16), Qt.AlignmentFlag.AlignCenter,
                   QIcon.Mode.Selected if selected else QIcon.Mode.Normal, QIcon.State.Off)
        x += 21
        available = int(right - x)
        if available <= 12:
            return
        name = node.name
        if fm.horizontalAdvance(name) > available:
            name = fm.elidedText(name, Qt.TextElideMode.ElideMiddle, available)
        painter.setPen(color)
        painter.drawText(QRect(int(x), rect.top(), available, rect.height()), _ALIGN[COL_NAME], name)


class SizeTreeView(QTreeView):
    """主树控件。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        self._delegate = TreeDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformRowHeights(True)
        self.setIndentation(18)
        self.setAlternatingRowColors(False)        # 斑马纹由 drawRow 自己画，才能和 Top N 底色叠加
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        header = self.header()
        header.setSectionsMovable(False)
        header.setStretchLastSection(False)
        # 排序不由 Qt 自动触发（不调用 setSortingEnabled），而是走 _on_indicator_changed()：
        # 这样才能控制“第一次点击某一列”的方向。Qt 的默认做法是相对当前指示方向取反，
        # 点一个新列得到的往往是“从小到大”，对大小类的列来说不直观。
        self._sorted_section = COL_SIZE
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.sortIndicatorChanged.connect(self._on_indicator_changed)
        header.setSortIndicator(COL_SIZE, Qt.SortOrder.DescendingOrder)

    def setModel(self, model):  # noqa: N802
        super().setModel(model)
        # 列宽 / 列的伸缩方式必须等模型接上、表头里真的有了列之后再设，否则会被静默忽略
        if isinstance(model, TreeModel):
            header = self.header()
            header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
            for col, width in ((COL_SIZE, 118), (COL_SHARE, 78), (COL_FILES, 96), (COL_MTIME, 128)):
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                self.setColumnWidth(col, width)

    def _on_indicator_changed(self, section: int, order) -> None:
        model = self.model()
        if not isinstance(model, TreeModel):
            return
        if section != self._sorted_section:            # 第一次点某一列：用这一列更直观的方向
            self._sorted_section = section
            wanted = _FIRST_ORDER.get(section, Qt.SortOrder.DescendingOrder)
            if order != wanted:
                self.header().setSortIndicator(section, wanted)     # 会再次进入本槽并按 wanted 排序
                return
        model.sort(section, order)

    @property
    def top_n(self) -> int:
        return self._delegate.top_n

    @top_n.setter
    def top_n(self, value: int) -> None:
        self._delegate.top_n = max(1, int(value))
        self.viewport().update()

    def is_top(self, node) -> bool:
        """这一行是否属于要突出显示的 Top N（规则见 TreeModel.is_top）。"""
        model = self.model()
        return isinstance(model, TreeModel) and model.is_top(node, self._delegate.top_n)

    def drawRow(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        node = index.internalPointer()
        if node is not None:
            painter.save()
            if self.is_top(node):
                painter.fillRect(option.rect, self.theme.top_bg)       # Top N：整行底色，含缩进区
            elif index.row() & 1:
                painter.fillRect(option.rect, self.theme.alt_bg)
            painter.restore()
        super().drawRow(painter, option, index)

    def show_node(self, node) -> None:
        """展开它的所有上级目录、滚动到可见并选中。"""
        model = self.model()
        if not isinstance(model, TreeModel):
            return
        chain = []
        p = getattr(node, "parent", None)
        while p is not None:
            chain.append(p)
            p = p.parent
        for ancestor in reversed(chain):
            self.expand(model.index_of(ancestor))
        idx = model.index_of(node)
        if idx.isValid():
            self.scrollTo(idx, QAbstractItemView.ScrollHint.EnsureVisible)
            self.setCurrentIndex(idx)
