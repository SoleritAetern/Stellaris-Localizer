"""Small workspace controls; no dependency on localization layout geometry."""

from PySide6.QtCore import QCoreApplication

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, Slot
from PySide6.QtGui import QCursor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QTabBar, QToolButton, QGraphicsOpacityEffect
from shiboken6 import isValid

from . import theme
from .file_dirty import file_identity
from .callout_tooltip import show_tooltip, hide_tooltip


class DisabledFilterTooltip(QObject):
    """Local tooltip delay using enter/leave, which disabled widgets receive."""

    def __init__(self, button):
        super().__init__(button)
        self.button = button
        button.setProperty("_calloutTooltipManual", True)
        self.shown = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(350)
        self.timer.timeout.connect(self.show_tooltip)
        button.installEventFilter(self)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Leave, QEvent.Type.Hide,
                    QEvent.Type.EnabledChange, QEvent.Type.WindowDeactivate):
            self.timer.stop()
            if self.shown:
                hide_tooltip(self.button)
                self.shown = False
        elif not watched.isEnabled():
            if kind == QEvent.Type.Enter:
                self.timer.start()
            elif kind == QEvent.Type.ToolTip:
                # Suppress Qt's separate default-delay tooltip event.
                return True
        return super().eventFilter(watched, event)

    def show_tooltip(self):
        button = self.button
        position = QCursor.pos()
        if (not button.isEnabled() and button.isVisible()
                and button.window().isActiveWindow()
                and button.rect().contains(button.mapFromGlobal(position))):
            show_tooltip(button, button.toolTip(), button.rect())
            self.shown = True


class QuietTabBar(QTabBar):
    def __init__(self, parent=None, *, file_dirty=None):
        super().__init__(parent)
        self.file_dirty = file_dirty
        self.setMouseTracking(True)
        self.hovered = -1
        self.currentChanged.connect(self.refresh_close_buttons)
        self.tabMoved.connect(self.refresh_close_buttons)
        if file_dirty is not None:
            file_dirty.fileChanged.connect(self.file_changed)

    def tab_is_dirty(self, index):
        data = self.tabData(index) or {}
        files = data.get("files")
        if (self.file_dirty is None or not files or data.get("pinned")
                or data.get("kind") == "glossary" or data.get("source", "mod") != "mod"):
            return False
        return self.file_dirty.is_dirty(files[0]) if len(files) == 1 else self.file_dirty.any_dirty(files)

    def file_changed(self, path, dirty):
        for index in range(self.count()):
            data = self.tabData(index) or {}
            files = data.get("files")
            if (files is not None and data.get("source", "mod") == "mod"
                    and any(file_identity(file) == path for file in files)):
                self.refresh_close_button(index)

    def refresh_close_buttons(self, *args):
        for index in range(self.count()):
            self.refresh_close_button(index)

    def refresh_close_button(self, index):
        dirty = self.tab_is_dirty(index)
        for side in (QTabBar.ButtonPosition.LeftSide, QTabBar.ButtonPosition.RightSide):
            button = self.tabButton(index, side)
            if button is not None:
                if (self.tabData(index) or {}).get("pinned"):
                    self.setTabButton(index, side, None)
                    button.deleteLater()
                    continue
                if button.property("quietTabDirty") is None:
                    button.installEventFilter(self)
                button.setProperty("quietTabDirty", dirty)
                # Use the existing native close button and its reserved space.
                # Dirty dots stay visible even on inactive, unhovered tabs.
                effect = button.graphicsEffect()
                if effect is None:
                    effect = QGraphicsOpacityEffect(button)
                    button.setGraphicsEffect(effect)
                visible = dirty or index in (self.currentIndex(), self.hovered)
                effect.setOpacity(1.0 if visible else 0.0)
                button.setEnabled(visible)
                button.update()

    def eventFilter(self, watched, event):
        if watched.property("quietTabDirty"):
            if event.type() == QEvent.Type.Paint and not watched.underMouse():
                painter = QPainter(watched)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.color("icon.workspace_close"))
                painter.drawEllipse(QRectF(watched.rect()).center(), 2.5, 2.5)
                painter.end()
                return True
            if event.type() in (QEvent.Type.Enter, QEvent.Type.Leave):
                watched.update()
        # Hovered dirty buttons and all saved buttons keep native painting and
        # mouse handling, including the original tabCloseRequested connection.
        return super().eventFilter(watched, event)

    def setTabData(self, index, data):
        super().setTabData(index, data)
        self.refresh_close_button(index)

    def tabInserted(self, index):
        super().tabInserted(index)
        self.refresh_close_buttons()

    def mouseMoveEvent(self, event):
        self.hovered = self.tabAt(event.position().toPoint())
        self.refresh_close_buttons()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.hovered = -1
        self.refresh_close_buttons()
        super().leaveEvent(event)


class ChangeMarkersButton(QToolButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("changeMarkersButton")
        self.setToolTip(QCoreApplication.translate("workspace_chrome", "Показывать метки изменений"))
        self.setAccessibleName(self.toolTip())
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(28, 26)
        pixmap = QPixmap(36, 36)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setPen(QPen(theme.color("icon.default"), 1.4))
        painter.drawLine(13, 3, 13, 15)
        for y, width in ((5, 6), (9, 4), (13, 6)):
            painter.drawLine(4, y, 4 + width, y)
        painter.end()
        self.setIcon(QIcon(pixmap))


class SplitButton(QToolButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("splitPanelButton")
        self.setToolTip(QCoreApplication.translate("workspace_chrome", "Открыть нижнюю панель"))
        self.setAccessibleName(self.toolTip())
        self.setCheckable(True)
        self.setFixedSize(28, 26)
        pixmap = QPixmap(36, 36)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(theme.color('icon.default'), 1.4))
        painter.drawRoundedRect(2, 3, 14, 12, 1, 1)
        painter.drawLine(2, 10, 16, 10)
        painter.end()
        self.setIcon(QIcon(pixmap))

    def watch(self, panel):
        self.panel = panel
        panel.installEventFilter(self)
        self.setChecked(not panel.isHidden())

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            self.setChecked(not watched.isHidden())
        return super().eventFilter(watched, event)


class WorkspaceStatus(QFrame):
    def __init__(self, window):
        viewport = window.list_view.viewport()
        super().__init__(viewport)
        self.window = window
        self.viewport = viewport
        self._active = True
        self._connections = []
        self.setObjectName("workspaceStatus")
        self.setProperty("tooltipPlacement", "top")
        self.setFixedHeight(22)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 0, 7, 0)
        layout.setSpacing(3)
        self.attention = QPushButton()
        self.attention.setObjectName("attentionCount")
        self.attention.clicked.connect(self.select_attention)
        layout.addWidget(self.attention)
        layout.addWidget(QLabel("·"))
        self.saved = QLabel()
        layout.addWidget(self.saved)
        self.flags = [self.needs_attention(number) for number in range(len(window.model.rows))]
        self.count = sum(self.flags)
        self._connections = [
            window.model.dataChanged.connect(self.rows_changed),
            window.undo_stack.cleanChanged.connect(self.update_saved),
            viewport.destroyed.connect(self.dispose),
            window.destroyed.connect(self.dispose),
        ]
        self.update_saved(window.undo_stack.isClean())
        self.update_count()
        window.list_view.set_bottom_content_inset(self.height() + 10)
        # Subscribe only after the complete overlay and its state exist.
        self.viewport.installEventFilter(self)
        self.show()
        self.reposition()

    @Slot()
    def dispose(self):
        """Stop external callbacks before parent/viewport children are deleted."""
        if not self._active:
            return
        self._active = False
        connections, self._connections = self._connections, []
        for connection in connections:
            QObject.disconnect(connection)
        viewport, self.viewport = self.viewport, None
        if viewport is not None and isValid(viewport) and isValid(self):
            viewport.removeEventFilter(self)
        self.window = None

    def _alive(self):
        if not self._active:
            return False
        # Shiboken may invalidate the viewport wrapper before destroyed is
        # delivered, while QUndoStack's destructor still emits cleanChanged.
        if any(obj is None or not isValid(obj) for obj in (
                self, self.viewport, self.window, self.attention, self.saved)):
            self.dispose()
            return False
        return True

    def reposition(self):
        if not self._alive():
            return
        layout = self.layout()
        if layout is None or not isValid(layout):
            self.dispose()
            return
        width = min(layout.sizeHint().width(), max(1, self.viewport.width() - 12))
        self.setFixedWidth(width)
        self.move(max(0, self.viewport.width() - width - 6),
                  max(0, self.viewport.height() - self.height() - 5))
        self.raise_()

    def eventFilter(self, watched, event):
        if not self._alive():
            return False
        if (watched is self.viewport
                and event.type() in (QEvent.Type.Resize, QEvent.Type.Show)):
            self.reposition()
        return super().eventFilter(watched, event)

    def needs_attention(self, number):
        return (self.window.model.rows[number].get("section") == "CURRENT"
                and self.window.model.needs_attention(number))

    def rows_changed(self, first, last, roles=None):
        if not self._alive():
            return
        for number in range(first.row(), last.row() + 1):
            value = self.needs_attention(number)
            self.count += int(value) - int(self.flags[number])
            self.flags[number] = value
        self.update_count()

    def update_count(self):
        if not self._alive():
            return
        self.attention.setText(QCoreApplication.translate("workspace_chrome", "{0} требуют внимания").format(self.count))
        self.reposition()

    @Slot(bool)
    def update_saved(self, clean):
        if not self._alive():
            return
        self.saved.setText(QCoreApplication.translate("workspace_chrome", "Сохранено") if clean else QCoreApplication.translate("workspace_chrome", "● Не сохранено"))
        self.reposition()

    def select_attention(self):
        if not self._alive():
            return
        for button in self.window.button_group.buttons():
            if button.property("filter_mode") == "ATTENTION":
                button.click()
                break
