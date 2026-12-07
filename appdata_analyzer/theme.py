"""界面配色：根据系统当前的明 / 暗主题给出一组颜色。

Qt 6.5+ 会自动跟随系统深浅色，而且系统可以在程序运行中切换（例如日落时自动切到深色），
所以 Theme 的颜色不是一成不变的：系统配色变化时会调用 reload() 原地重算，
所有自绘的控件（树、图表）下次绘制就自动用上新颜色；
设置了样式表的控件则通过 retheme() 重新套用。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

from model import D_DENIED, D_LINK, D_PARTIAL, DirNode, F_HARDLINK_DUP, F_LINK

_theme = None
_palette_watch = None


def current() -> "Theme":
    """返回全局主题对象（需要先创建 QApplication）。"""
    global _theme, _palette_watch
    if _theme is None:
        _theme = Theme()
        # 监听应用调色板的变化（系统切换深浅色、换主题色之后 Qt 会更新调色板并发这个事件）。
        # 不用 styleHints().colorSchemeChanged：那个信号发出时调色板往往还没更新，取到的仍是旧颜色。
        _palette_watch = _PaletteWatch()
        QGuiApplication.instance().installEventFilter(_palette_watch)
    return _theme


def _refresh() -> None:
    """调色板变化之后：原地重算颜色，并让设置了样式表的控件重新套用。"""
    _theme.reload()
    for widget in QApplication.allWidgets():
        retheme = getattr(widget, "retheme", None)
        if retheme is not None:
            retheme()
        else:
            widget.update()


class _PaletteWatch(QObject):
    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.ApplicationPaletteChange:
            QTimer.singleShot(0, _refresh)       # 等调色板切换全部完成再刷新
        return False


class Theme:
    def __init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        """按当前系统配色重新计算全部颜色（保持对象不变）。"""
        app = QGuiApplication.instance()
        self.dark = app.styleHints().colorScheme() == Qt.ColorScheme.Dark
        pal = app.palette()
        d = self.dark

        base = pal.color(QPalette.ColorRole.Base)
        window = pal.color(QPalette.ColorRole.Window)
        self.text = pal.color(QPalette.ColorRole.Text)
        self.sel_bg = pal.color(QPalette.ColorRole.Highlight)
        self.sel_fg = pal.color(QPalette.ColorRole.HighlightedText)
        self.dim = QColor("#A6A6A6") if d else QColor("#5F6770")        # 次要文字（链接、未扫完）
        self.danger = QColor("#F4A49C") if d else QColor("#B3261E")     # 无法访问
        self.caption = self.dim
        self.alt_bg = base.lighter(112) if d else base.darker(104)      # 斑马纹
        self.hover_bg = QColor(255, 255, 255, 22) if d else QColor(0, 0, 0, 14)
        self.top_bg = QColor("#4B3D1B") if d else QColor("#FFF2CC")     # Top N 行的底色
        self.track = QColor(255, 255, 255, 36) if d else QColor(0, 0, 0, 26)
        self.rest = QColor(160, 160, 160, 170) if d else QColor(150, 150, 150, 190)   # 条形图里“其余 N 项”
        self.bar_top = QColor(249, 158, 66, 225) if d else QColor(245, 140, 24, 215)
        self.bar_norm = QColor(108, 160, 220, 170) if d else QColor(84, 140, 200, 150)
        self.badge_bg = QColor("#F08C28") if d else QColor("#D9620B")
        self.badge_fg = QColor("#1C1C1C") if d else QColor("#FFFFFF")
        self.pill_link = (QColor("#3A3A3A"), QColor("#C4C4C4")) if d else (QColor("#E8EAED"), QColor("#4B5563"))
        self.pill_denied = (QColor("#5A2626"), QColor("#F5B7B1")) if d else (QColor("#FADAD6"), QColor("#A93226"))
        self.pill_partial = (QColor("#23425B"), QColor("#AED6F1")) if d else (QColor("#D5E8F7"), QColor("#1F5C8B"))
        tile = window.lighter(135) if d else QColor("#F4F5F7")          # 概览里的数字方块
        self.tile_css = f"background:{tile.name()};border-radius:6px;"

    # ---------- 各类元素的颜色 ----------

    def bar(self, top: bool) -> QColor:
        """大小列里的比例条。"""
        return QColor(self.bar_top) if top else QColor(self.bar_norm)

    def chart_color(self, top: bool, rank: int, top_n: int) -> QColor:
        """右侧条形图：Top N 内从橙红过渡到琥珀；列出来了但不属于 Top N 的为蓝色。"""
        if top:
            t = rank / max(1, top_n - 1)
            return QColor.fromHsv(int(18 + 27 * t), 215, 240)
        return QColor("#5C8FC9") if self.dark else QColor("#6C9BD2")

    def pills(self, node) -> list:
        """名称后面要显示的小标签：[(文字, 底色, 文字色), ...]。"""
        out = []
        flags = node.flags
        if isinstance(node, DirNode):
            if flags & D_DENIED:
                out.append(("无法访问", *self.pill_denied))
            if flags & D_PARTIAL:
                out.append(("未扫完", *self.pill_partial))
            if flags & D_LINK:
                out.append(("链接", *self.pill_link))
        elif flags & F_HARDLINK_DUP:
            out.append(("硬链接", *self.pill_link))
        elif flags & F_LINK:
            out.append(("符号链接", *self.pill_link))
        return out

    def text_color(self, node) -> QColor:
        flags = node.flags
        if flags & D_DENIED:
            return self.danger
        if flags & (D_LINK | D_PARTIAL | F_LINK | F_HARDLINK_DUP):
            return self.dim
        return self.text
