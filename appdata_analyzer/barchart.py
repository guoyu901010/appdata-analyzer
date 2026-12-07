"""右侧的“内部占用 Top N”横向条形图。

自绘控件：每一行是“名次 + 名称 + 比例条 + 大小和百分比”。点击某一行会发出 clicked(节点)。
"""
from __future__ import annotations

from PySide6.QtCore import QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import QToolTip, QWidget

from model import describe, format_size
from theme import current

MIN_ROW, MAX_ROW = 22, 44
_ALIGN_CENTER = int(Qt.AlignmentFlag.AlignCenter)
_ALIGN_LEFT_MID = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
_ALIGN_RIGHT_MID = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


class BarChart(QWidget):
    clicked = Signal(object)       # 被点击的那一行对应的节点

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme = current()
        self._items = []           # [(名称, 大小, 节点 或 None, 名次, 是否 Top N)]；节点为 None 表示“其余 N 项”汇总行
        self._total = 0
        self._top_n = 20
        self._hover = -1
        self._rows = []            # [(行的矩形, 节点 或 None)]，用于命中测试
        self._empty_text = "在左侧选择一个目录，这里会显示它内部谁最占空间。"
        self.setMouseTracking(True)
        self.setMinimumHeight(110)

    # ------------------------------------------------------------ 对外接口

    def set_data(self, items, total: int) -> None:
        self._items = list(items)
        self._total = total
        self._hover = -1
        self.update()

    def set_top_n(self, n: int) -> None:
        self._top_n = n

    def set_empty_text(self, text: str) -> None:
        self._empty_text = text

    def minimumSizeHint(self):  # noqa: N802
        return QSize(280, 110)

    # ------------------------------------------------------------ 绘制

    def paintEvent(self, event: QPaintEvent):  # noqa: N802
        painter = QPainter(self)
        theme = self.theme
        w, h = self.width(), self.height()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self._items:
            painter.setPen(theme.dim)
            painter.drawText(self.rect(), _ALIGN_CENTER, self._empty_text)
            return

        # 行高在范围内自适应；放不下的行不画（把窗口或面板拉大就能看到）
        fit = max(1, (h - 4) // MIN_ROW)
        items = self._items[:fit]
        row_h = max(MIN_ROW, min(MAX_ROW, (h - 4) // len(items)))
        label_w = max(120, min(int(w * 0.40), 320))
        value_w = 136
        track_x = label_w
        track_w = max(30, w - label_w - value_w - 8)
        total = self._total or 1
        fm = painter.fontMetrics()
        self._rows = []

        for i, (label, size, node, rank, top) in enumerate(items):
            y = 2 + i * row_h
            row = QRectF(0, y, w, row_h)
            cy = y + row_h / 2.0
            clickable = node is not None
            self._rows.append((row, node))
            if clickable and i == self._hover:
                painter.fillRect(row, theme.hover_bg)

            painter.setPen(theme.text if top else theme.dim)   # 非 Top N 行的序号用次要文字色，避免和主树的名次徽标混淆
            painter.drawText(QRect(8, y, 22, row_h), _ALIGN_RIGHT_MID, str(i + 1))

            painter.setPen(theme.text if clickable else theme.dim)
            name = fm.elidedText(label, Qt.TextElideMode.ElideMiddle, label_w - 46)
            painter.drawText(QRect(38, y, label_w - 46, row_h), _ALIGN_LEFT_MID, name)

            bar_h = min(12.0, row_h * 0.45)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.track)
            painter.drawRoundedRect(QRectF(track_x, cy - bar_h / 2.0, track_w, bar_h), bar_h / 2.0, bar_h / 2.0)
            if size > 0:
                painter.setBrush(theme.chart_color(top, rank, self._top_n) if clickable else theme.rest)
                painter.drawRoundedRect(
                    QRectF(track_x, cy - bar_h / 2.0, max(bar_h, track_w * size / total), bar_h),
                    bar_h / 2.0, bar_h / 2.0)

            painter.setPen(theme.text if clickable else theme.dim)
            painter.drawText(QRect(track_x + track_w + 10, y, value_w, row_h), _ALIGN_LEFT_MID,
                             f"{format_size(size)}    {size * 100.0 / total:.1f}%")

    # ------------------------------------------------------------ 鼠标

    def _row_at(self, pos):
        for i, (row, node) in enumerate(self._rows):
            if row.contains(pos):
                return i if node is not None else -1
        return -1

    def mouseMoveEvent(self, event: QMouseEvent):  # noqa: N802
        hover = self._row_at(event.position())
        if hover != self._hover:
            self._hover = hover
            self.setCursor(Qt.CursorShape.PointingHandCursor if hover >= 0 else Qt.CursorShape.ArrowCursor)
            self.update()
        if hover >= 0:
            QToolTip.showText(event.globalPosition().toPoint(), describe(self._rows[hover][1]), self)

    def leaveEvent(self, event):  # noqa: N802
        if self._hover != -1:
            self._hover = -1
            self.update()

    def mousePressEvent(self, event: QMouseEvent):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            i = self._row_at(event.position())
            if i >= 0:
                self.clicked.emit(self._rows[i][1])
