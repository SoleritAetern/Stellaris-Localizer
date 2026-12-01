"""Lazy per-entry cache and a single click-opened diagnostics panel."""

from PySide6.QtCore import QCoreApplication
from .ui_messages import stored_message

from weakref import ref

from PySide6.QtCore import QAbstractProxyModel, QEvent, QModelIndex, QObject, QPersistentModelIndex, QRect, QSize, Qt
from PySide6.QtGui import QFont, QFontDatabase, QPainter, QUndoCommand
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QLayout, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from . import theme
from .icons import paint_warning
from .row_diagnostics import analyze_ru, ignored_ids
from .localization_view import ROW_APPEARANCE_ROLE
from .languages import DEFAULT_TARGET_LANGUAGE, get_language_labels
from .callout_tooltip import hide_tooltip


class RowDiagnosticsCache(QObject):
    def __init__(self, model):
        super().__init__(model)
        self.model = model
        self.cache = {}
        model.dataChanged.connect(self.changed)

    def warnings(self, number, *, calculate=True):
        target_language = getattr(self.model, "target_language", DEFAULT_TARGET_LANGUAGE)
        if not calculate:
            previous = self.cache.get(number)
            return previous[1] if previous is not None and previous[0][2] == target_language else ()
        row = self.model.rows[number]
        if row.get("section") != "CURRENT" or row.get("kind", "ENTRY") not in ("ENTRY", "DISABLED_ENTRY"):
            return ()
        text = row.get("ru_text") or ""
        ignored = tuple(ignored_ids(row.get("ignored_diagnostics", [])))
        signature = (row.get("entry_id"), text, target_language, ignored)
        previous = self.cache.get(number)
        if previous is None or previous[0] != signature:
            raw = (previous[2] if previous is not None and previous[0][:3] == signature[:3]
                   else analyze_ru(row.get("entry_id"), text, target_language=target_language))
            warnings = tuple(item for item in raw
                             if not item.can_ignore or item.diagnostic_id not in ignored)
            self.cache[number] = (signature, warnings, raw)
        return self.cache[number][1]

    def changed(self, first, last, roles=None):
        for number in range(first.row(), last.row() + 1):
            if number in self.cache:
                self.warnings(number)


def warnings_for(index, *, calculate=True):
    while index.isValid() and isinstance(index.model(), QAbstractProxyModel):
        index = index.model().mapToSource(index)
    if not index.isValid():
        return ()
    cache = getattr(index.model(), "row_diagnostics", None)
    return cache.warnings(index.row(), calculate=calculate) if cache is not None else ()


class IgnoreWarning(QUndoCommand):
    def __init__(self, model, number, diagnostic_id):
        super().__init__(QCoreApplication.translate("row_diagnostics_ui", "Игнорировать предупреждение {0}").format(getattr(model, "language_labels", get_language_labels())[1]))
        self.model, self.number = model, number
        self.entry_id = model.rows[number].get("entry_id")
        self.before = ignored_ids(model.rows[number].get("ignored_diagnostics", []))
        self.after = sorted(set(self.before) | {diagnostic_id})

    def apply(self, value):
        self.model.rows[self.number]["ignored_diagnostics"] = list(value)
        index = self.model.index(self.number, 0)
        self.model.dataChanged.emit(index, index, [Qt.ItemDataRole.UserRole, ROW_APPEARANCE_ROLE])

    def redo(self):
        self.apply(self.after)

    def undo(self):
        self.apply(self.before)


class WarningMark(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(18, 18)

    def paintEvent(self, event):
        painter = QPainter(self)
        paint_warning(painter, self.rect(), theme.color("status.warning_icon"))
        painter.end()


def warning_explanation(warning, target_language=DEFAULT_TARGET_LANGUAGE):
    if warning.code == "ESCAPED_QUOTES":
        if target_language != "russian":
            return QCoreApplication.translate("row_diagnostics_ui", "Экранированные кавычки допустимы.")
        return QCoreApplication.translate("row_diagnostics_ui", "Экранированные кавычки допустимы. Их можно оставить или заменить на «ёлочки», если это безопасно.")
    if not warning.fixes:
        return QCoreApplication.translate("row_diagnostics_ui", "Безопасное автоматическое исправление недоступно. Проверьте фрагмент вручную.")
    if warning.code == "STRAIGHT_QUOTES":
        if target_language != "russian":
            return QCoreApplication.translate("row_diagnostics_ui", "Экранируйте прямые кавычки.")
        return QCoreApplication.translate("row_diagnostics_ui", "Добавьте обратную косую черту перед прямыми кавычками (\\\") или замените их на «ёлочки».")
    return QCoreApplication.translate("row_diagnostics_ui", "Конструкция не закрыта. Проверьте фрагмент или добавьте недостающий символ.")


class DiagnosticActionsLayout(QLayout):
    """Center each row of buttons, wrapping without adding visible containers."""

    def __init__(self):
        super().__init__()
        self.items = []
        self.setContentsMargins(0, 3, 0, 0)
        self.setSpacing(6)

    def addItem(self, item):
        self.items.append(item)

    def count(self):
        return len(self.items)

    def itemAt(self, index):
        return self.items[index] if 0 <= index < len(self.items) else None

    def takeAt(self, index):
        return self.items.pop(index) if 0 <= index < len(self.items) else None

    def expandingDirections(self):
        return Qt.Orientation.Horizontal

    def hasHeightForWidth(self):
        return True

    def minimumSize(self):
        margins = self.contentsMargins()
        return QSize(max((item.minimumSize().width() for item in self.items), default=0) + margins.left() + margins.right(),
                     max((item.minimumSize().height() for item in self.items), default=0) + margins.top() + margins.bottom())

    def sizeHint(self):
        margins = self.contentsMargins()
        width = sum(item.sizeHint().width() for item in self.items) + self.spacing() * max(0, len(self.items) - 1)
        return QSize(width + margins.left() + margins.right(), self.minimumSize().height())

    def heightForWidth(self, width):
        return self.arrange(QRect(0, 0, width, 0))

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self.arrange(rect, place=True)

    def arrange(self, rect, *, place=False):
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        rows, row, used = [], [], 0
        for item in self.items:
            width = item.sizeHint().width()
            if row and used + self.spacing() + width > area.width():
                rows.append((row, used))
                row, used = [], 0
            used += (self.spacing() if row else 0) + width
            row.append(item)
        if row:
            rows.append((row, used))
        height = max((item.sizeHint().height() for item in self.items), default=0)
        y = area.y()
        for row, width in rows:
            x = area.x() + max(0, (area.width() - width) // 2)
            for item in row:
                if place:
                    item.setGeometry(QRect(x, y, item.sizeHint().width(), height))
                x += item.sizeHint().width() + self.spacing()
            y += height + self.spacing()
        return margins.top() + margins.bottom() + len(rows) * height + max(0, len(rows) - 1) * self.spacing()


class RowDiagnosticsPopover(QFrame):
    def __init__(self, window):
        super().__init__(window)
        self.owner = ref(window)
        self.disposed = False
        self.app = None
        self.view = None
        self.display = QPersistentModelIndex()
        self.source = QPersistentModelIndex()
        self.snapshot = ""
        self.actions = {}
        self.applying = False
        self.display_connections = []
        self.setObjectName("rowDiagnostics")
        self.setStyleSheet(f"""
            QFrame#rowDiagnostics {{ background: {theme.css('surface.popover')};
                border: 1px solid {theme.css('border.subtle')}; border-radius: 6px; }}
            QFrame#rowDiagnostics QScrollArea, QWidget#diagnosticContents {{
                background: {theme.css('surface.popover')}; border: none; }}
            QFrame#rowDiagnostics QLabel {{ background: transparent; border: none; color: {theme.css('text.primary')}; }}
            QFrame#rowDiagnostics QLabel[role="muted"] {{ color: {theme.css('text.secondary')}; }}
            QLabel#diagnosticFragment {{ background: {theme.css('surface.control')}; border-radius: 4px; padding: 5px 6px; }}
            QFrame#diagnosticSeparator {{ background: {theme.css('border.subtle')}; border: none; }}
            QFrame#rowDiagnostics QPushButton {{ background: {theme.css('surface.control')};
                border: 1px solid {theme.css('border.hover')}; border-radius: 4px; padding: 4px 9px; }}
            QFrame#rowDiagnostics QPushButton:hover {{ background: {theme.css('surface.hover')};
                border-color: {theme.css('border.focus')}; }}
            QFrame#rowDiagnostics QPushButton:pressed {{ background: {theme.css('surface.pressed')}; }}
            QFrame#rowDiagnostics QPushButton:focus {{ border-color: {theme.css('border.focus')}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(10, 8, 10, 8)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.contents = QWidget()
        self.contents.setObjectName("diagnosticContents")
        self.contents.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.blocks = QVBoxLayout(self.contents)
        self.blocks.setContentsMargins(0, 0, 0, 0)
        self.blocks.setSpacing(8)
        self.scroll.setWidget(self.contents)
        layout.addWidget(self.scroll)
        self.connections = [window.model.dataChanged.connect(self.changed)]
        weak_self = ref(self)
        def destroyed(*args):
            popup = weak_self()
            if popup is not None:
                popup.dispose()
        self.connections.append(window.destroyed.connect(destroyed))
        self.hide()

    def alive(self):
        owner = self.owner() if self.owner else None
        return not self.disposed and isValid(self) and owner is not None and isValid(owner)

    def dispose(self):
        if self.disposed:
            return
        self.close_panel()
        self.disposed = True
        for connection in self.connections:
            if connection:
                QObject.disconnect(connection)
        self.connections.clear()
        self.owner = None

    def close_panel(self):
        for connection in self.display_connections:
            QObject.disconnect(connection)
        self.display_connections.clear()
        if self.app is not None and isValid(self.app) and isValid(self):
            self.app.removeEventFilter(self)
        self.app = None
        if self.alive():
            self.hide()
        self.view = None
        self.display = self.source = QPersistentModelIndex()
        self.actions.clear()

    def open(self, view, index):
        if not self.alive():
            return
        if self.isVisible() and self.view is view and self.display == index:
            self.close_panel()
            return
        self.close_panel()
        source = index
        while isinstance(source.model(), QAbstractProxyModel):
            source = source.model().mapToSource(source)
        source = QPersistentModelIndex(source)
        display = QPersistentModelIndex(index)
        view.finish_editing()
        if not source.isValid() or not display.isValid() or source.model() is not self.owner().model:
            return
        self.view, self.display, self.source = view, display, source
        self.display_connections = [
            index.model().rowsAboutToBeRemoved.connect(self.display_rows_removed),
            index.model().modelAboutToBeReset.connect(self.close_panel),
            index.model().layoutAboutToBeChanged.connect(self.close_panel),
        ]
        self.refresh()
        self.app = QApplication.instance()
        self.app.installEventFilter(self)
        hide_tooltip()
        self.show()
        self.raise_()

    def display_rows_removed(self, parent, first, last):
        if self.display.isValid() and first <= self.display.row() <= last:
            self.close_panel()

    def refresh(self):
        if not self.alive() or not self.source.isValid():
            return
        model = self.source.model()
        self.snapshot = model.rows[self.source.row()].get("ru_text") or ""
        warnings = model.row_diagnostics.warnings(self.source.row())
        self.actions = {}
        while self.blocks.count():
            widget = self.blocks.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        if not warnings:
            label = QLabel(QCoreApplication.translate("row_diagnostics_ui", "Предупреждений нет"))
            label.setProperty("role", "muted")
            self.blocks.addWidget(label)
        for number, warning in enumerate(warnings):
            if number:
                separator = QFrame()
                separator.setObjectName("diagnosticSeparator")
                separator.setFixedHeight(1)
                self.blocks.addWidget(separator)
            block = QWidget()
            box = QVBoxLayout(block)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(5)
            heading = QHBoxLayout()
            heading.setSpacing(5)
            heading.addWidget(WarningMark(), 0, Qt.AlignmentFlag.AlignTop)
            title = self.text_label(stored_message(warning.message))
            font = title.font()
            font.setWeight(QFont.Weight.DemiBold)
            title.setFont(font)
            heading.addWidget(title, 1)
            box.addLayout(heading)
            explanation = self.text_label(warning_explanation(
                warning, getattr(model, "target_language", DEFAULT_TARGET_LANGUAGE)))
            explanation.setProperty("role", "muted")
            font = explanation.font()
            if font.pointSizeF() > 0:
                font.setPointSizeF(max(8, font.pointSizeF() - 1))
                explanation.setFont(font)
            box.addWidget(explanation)
            fragment = self.text_label(self.snapshot[warning.start:warning.end][:220])
            fragment.setObjectName("diagnosticFragment")
            font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
            if fragment.font().pointSizeF() > 0:
                font.setPointSizeF(fragment.font().pointSizeF())
            elif fragment.font().pixelSize() > 0:
                font.setPixelSize(fragment.font().pixelSize())
            fragment.setFont(font)
            fragment.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
            box.addWidget(fragment)
            buttons = DiagnosticActionsLayout()
            choices = (*warning.fixes, None) if warning.can_ignore else warning.fixes
            for action_number, fix in enumerate(choices):
                identity = f"{warning.diagnostic_id}:{action_number}"
                self.actions[identity] = (warning.diagnostic_id, fix)
                button = QPushButton(fix[0] if fix else QCoreApplication.translate("row_diagnostics_ui", "Игнорировать"))
                button.setAutoDefault(False)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(lambda checked=False, key=identity: self.apply_action(key))
                buttons.addWidget(button)
            if choices:
                height = max(buttons.itemAt(i).widget().sizeHint().height() for i in range(buttons.count()))
                for i in range(buttons.count()):
                    buttons.itemAt(i).widget().setFixedHeight(height)
                box.addLayout(buttons)
            self.blocks.addWidget(block)
        for number in range(self.blocks.count()):
            self.blocks.itemAt(number).widget().show()
        self.reposition()

    @staticmethod
    def text_label(text):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        label.setWordWrap(True)
        label.setMinimumWidth(0)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return label

    def reposition(self):
        if not self.alive() or self.view is None or not isValid(self.view) or not self.display.isValid():
            return
        owner = self.owner()
        index = QModelIndex(self.display)
        option = self.view._option(index)
        area = self.view.itemDelegate().row_layout(option, index).actions["diagnostics"].translated(option.rect.topLeft())
        viewport = self.view.viewport()
        point = owner.mapFromGlobal(viewport.mapToGlobal(area.bottomLeft()))
        bounds = owner.rect().adjusted(8, 8, -8, -8)
        self.ensurePolished()
        self.contents.ensurePolished()
        self.blocks.invalidate()
        self.blocks.activate()
        width = min(440, bounds.width())
        margins = self.layout().contentsMargins()
        frame = self.contentsMargins()
        padding_x = margins.left() + margins.right() + frame.left() + frame.right()
        padding_y = margins.top() + margins.bottom() + frame.top() + frame.bottom()
        text_width = max(1, width - padding_x - self.scroll.verticalScrollBar().sizeHint().width())
        natural = self.blocks.totalHeightForWidth(text_width)
        if natural < 0:
            natural = self.blocks.sizeHint().height()
        self.contents.setMinimumHeight(natural)
        self.resize(width, min(bounds.height(), 380, max(40, natural + padding_y)))
        self.layout().activate()
        y = point.y() + 4
        if y + self.height() > bounds.bottom():
            y = point.y() - area.height() - self.height() - 4
        self.move(max(bounds.left(), min(point.x(), bounds.right() - self.width())), max(bounds.top(), y))

    def changed(self, first, last, roles=None):
        if self.alive() and self.isVisible() and not self.applying and self.source.isValid():
            if first.row() <= self.source.row() <= last.row():
                self.refresh()

    def apply_action(self, identity):
        if not self.alive() or not self.source.isValid():
            return
        action = self.actions.get(identity)
        model, number = self.source.model(), self.source.row()
        if action is None:
            return
        if (model.rows[number].get("ru_text") or "") != self.snapshot:
            self.refresh()
            return
        diagnostic_id, fix = action
        warning = next((item for item in model.row_diagnostics.warnings(number) if item.diagnostic_id == diagnostic_id), None)
        if warning is None or (fix is not None and fix not in warning.fixes):
            self.refresh()
            return
        self.applying = True
        try:
            if fix is None:
                if warning.can_ignore:
                    model.undo_stack.push(IgnoreWarning(model, number, diagnostic_id))
            else:
                label, start, end, replacement = fix
                model.setData(model.index(number, 0), self.snapshot[:start] + replacement + self.snapshot[end:], Qt.ItemDataRole.EditRole)
        finally:
            self.applying = False
        self.refresh()

    def eventFilter(self, watched, event):
        if not self.alive():
            return False
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()  # Keep Escape for this panel, ahead of window shortcuts.
            return True
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.close_panel()
            return True
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and not self.rect().contains(self.mapFromGlobal(event.globalPosition().toPoint()))):
            # Native window events reach this filter before the viewport event.
            # Only the row's press/release action should toggle its panel.
            if self.view is not None and isValid(self.view):
                local = self.view.viewport().mapFromGlobal(event.globalPosition().toPoint())
                if event.button() == Qt.MouseButton.LeftButton and self.view.viewport().rect().contains(local):
                    _, action = self.view._action_at(local)
                    if action == "diagnostics":
                        return False
            self.close_panel()
        elif event.type() == QEvent.Type.Resize and watched is self.owner():
            self.reposition()
        return False
