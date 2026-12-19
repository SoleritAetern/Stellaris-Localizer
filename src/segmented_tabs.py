"""Compact segmented tabs shared by settings and Source Update."""

from PySide6.QtCore import QEasingCurve, QPointF, QPropertyAnimation, QRect, QSize, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QFrame, QSizePolicy, QTabBar

from src import theme


class SegmentIndicator(QFrame):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("searchIndicator")
        self.setStyleSheet(f"QFrame#searchIndicator {{ background: {theme.css('border.selector_focus')}; "
                           "border: none; border-radius: 1px; }")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(0, 0, 0, 2)
        self._target = QRect()
        self.animation = QPropertyAnimation(self, b"geometry", self)
        self.animation.setDuration(240)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)

    def follow(self, rect, *, animate=False, force=False):
        if rect.isEmpty():
            return
        width = max(1, round(rect.width() / 2))
        target = QRect(rect.left() + (rect.width() - width) // 2, rect.bottom() - 2, width, 2)
        if target == self._target and not force:
            return
        self._target = target
        self.animation.stop()
        if animate and self.isVisible() and self.width() > 0:
            self.animation.setStartValue(self.geometry())
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.setGeometry(target)
        self.raise_()


class SegmentedTabBar(QTabBar):
    def __init__(self, parent=None, *, object_name="segmentedTabs", animated=False):
        super().__init__(parent)
        self.indicator = SegmentIndicator(self) if animated else None
        if animated:
            self.currentChanged.connect(self._move_indicator)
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

    def _move_indicator(self, index):
        self.indicator.follow(self.tabRect(index), animate=True)

    def showEvent(self, event):
        super().showEvent(event)
        if self.indicator is not None:
            self.indicator.follow(self.tabRect(self.currentIndex()), force=True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.indicator is not None:
            self.indicator.follow(self.tabRect(self.currentIndex()))

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.indicator is not None or self.currentIndex() < 0 or not self.isTabEnabled(self.currentIndex()):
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
