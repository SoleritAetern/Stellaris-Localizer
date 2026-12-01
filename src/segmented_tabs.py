"""Compact segmented tabs shared by settings and Source Update."""

from PySide6.QtCore import QPointF, QSize, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QTabBar

from src import theme


class SegmentedTabBar(QTabBar):
    def __init__(self, parent=None, *, object_name="segmentedTabs"):
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setExpanding(False)
        self.setUsesScrollButtons(True)
        self.setElideMode(Qt.TextElideMode.ElideNone)
        self.setDrawBase(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setStyleSheet(f"""
            QTabBar#{object_name} {{ background:{theme.css('surface.sidebar')};
                border:1px solid {theme.css('border.subtle')}; border-radius:6px; padding:1px; }}
            QTabBar#{object_name}::tab {{ color:{theme.css('text.secondary')}; background:transparent;
                border:none; border-bottom:2px solid transparent; border-radius:0; padding:5px 10px 4px; margin:0; }}
            QTabBar#{object_name}::tab:first {{ border-top-left-radius:4px; border-bottom-left-radius:4px; }}
            QTabBar#{object_name}::tab:last {{ border-top-right-radius:4px; border-bottom-right-radius:4px; }}
            QTabBar#{object_name}::tab:hover:enabled {{ background:{theme.css('surface.hover')}; color:{theme.css('text.primary')}; }}
            QTabBar#{object_name}::tab:selected {{ background:{theme.css('surface.selected')}; color:{theme.css('text.primary')}; }}
            QTabBar#{object_name}::tab:disabled {{ background:transparent; color:{theme.css('text.disabled')}; }}
        """)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.currentIndex() < 0 or not self.isTabEnabled(self.currentIndex()):
            return
        rect = self.tabRect(self.currentIndex())
        painter = QPainter(self)
        painter.setClipRect(rect.intersected(self.rect()))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(theme.color("border.selector_focus"), 2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        half = min(12, rect.width() / 6)
        center = rect.left() + rect.width() / 2
        painter.drawLine(QPointF(center - half, rect.bottom() - 1.5),
                         QPointF(center + half, rect.bottom() - 1.5))

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())
