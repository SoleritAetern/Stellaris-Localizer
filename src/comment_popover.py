"""One reusable comment overlay per view; no per-row widgets or layout changes."""

from PySide6.QtCore import QCoreApplication

import re
from math import ceil

from PySide6.QtCore import QAbstractProxyModel, QEvent, QModelIndex, QPersistentModelIndex, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QFont, QKeySequence, QTextCursor, QTextOption

from . import theme
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QLayout, QPlainTextEdit, QVBoxLayout


def single_line(text):
    return re.sub(r'[\r\n\u2028\u2029]+', ' ', text)


class CommentTextEdit(QPlainTextEdit):
    accepted = Signal()
    cancelled = Signal()

    def insertFromMimeData(self, source):
        if not self.isReadOnly():
            self.insertPlainText(single_line(source.text()))

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride:
            if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape)
                    or any(event.matches(key) for key in (
                        QKeySequence.StandardKey.Copy, QKeySequence.StandardKey.Cut,
                        QKeySequence.StandardKey.Paste, QKeySequence.StandardKey.SelectAll,
                        QKeySequence.StandardKey.Undo, QKeySequence.StandardKey.Redo))):
                event.accept()
                return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.accepted.emit()  # Shift+Enter also saves; never inserts a newline.
        elif event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
        else:
            super().keyPressEvent(event)


class CommentPopover(QFrame):
    draftChanged = Signal(object, object, object)

    def __init__(self, view, working_model):
        # A child overlay, not a top-level window: no taskbar entry or modality.
        super().__init__(view.window())
        self.view, self.working_model = view, working_model
        self.display_index = QPersistentModelIndex()
        self.source_index = QPersistentModelIndex()
        self.pending_index = QPersistentModelIndex()
        self.action = "comment"
        self.pending_action = "comment"
        self.anchor_rect = QRect()
        self.pinned = self.editable = False
        self.original = None
        self._finishing = False
        self._loading = False
        self.setObjectName("commentPopover")
        self.setStyleSheet(f"""
            QFrame#commentPopover {{
                background: {theme.css('surface.comment_popover')};
                border: 1px solid {theme.css('border.subtle')};
                border-radius: 8px;
            }}
            QFrame#commentPopover QLabel {{
                background: transparent; border: none; color: {theme.css('text.secondary')};
            }}
            QFrame#commentPopover QPlainTextEdit {{
                color: {theme.css('text.primary')};
                selection-background-color: {theme.css('selection.text.bg')};
                selection-color: {theme.css('selection.text.fg')};
            }}
            QPlainTextEdit#authorComment {{ background: transparent; border: none; padding: 0; }}
            QPlainTextEdit#translationComment {{
                background: {theme.css('surface.control')};
                border: 1px solid {theme.css('border.subtle')}; border-radius: 4px; padding: 2px;
            }}
            QPlainTextEdit#translationComment:hover {{ border-color: {theme.css('border.hover')}; }}
            QPlainTextEdit#translationComment:focus {{ border-color: {theme.css('border.focus')}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)
        self.author_label = QLabel(QCoreApplication.translate("comment_popover", "Комментарий автора"), self)
        self.author = CommentTextEdit(self)
        self.author.setObjectName("authorComment")
        self.author.setFrameShape(QFrame.Shape.NoFrame)
        self.author.document().setDocumentMargin(0)
        self.author.setReadOnly(True)
        self.translation_label = QLabel(QCoreApplication.translate("comment_popover", "Комментарий перевода"), self)
        self.translation = CommentTextEdit(self)
        self.translation.setObjectName("translationComment")
        self.translation.document().setDocumentMargin(2)
        self.translation.setPlaceholderText(QCoreApplication.translate("comment_popover", "Добавить комментарий…"))
        label_font = QFont(self.font())
        if label_font.pointSizeF() > 0:
            label_font.setPointSizeF(max(8, label_font.pointSizeF() - 1))
        else:
            label_font.setPixelSize(max(8, label_font.pixelSize() - 1))
        for label in (self.author_label, self.translation_label):
            label.setFont(label_font)
        for editor in (self.author, self.translation):
            editor.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            editor.setTabChangesFocus(True)
            editor.cancelled.connect(self.cancel)
            editor.accepted.connect(self.accept)
        for widget in (self.author_label, self.author, self.translation_label, self.translation):
            layout.addWidget(widget)
        self.hover_timer = QTimer(self)
        self.hover_timer.setSingleShot(True)
        self.hover_timer.setInterval(350)
        self.hover_timer.timeout.connect(self._show_preview)
        self.exit_timer = QTimer(self)
        self.exit_timer.setSingleShot(True)
        self.exit_timer.setInterval(180)
        self.exit_timer.timeout.connect(self._leave_preview)
        self.pointer_timer = QTimer(self)
        self.pointer_timer.setInterval(100)
        self.pointer_timer.timeout.connect(self._check_pointer)
        self.geometry_timer = QTimer(self)
        self.geometry_timer.setSingleShot(True)
        self.geometry_timer.timeout.connect(self.reposition)
        self.translation.textChanged.connect(self.schedule_geometry)
        self.translation.textChanged.connect(self.notify_draft)
        self.view.verticalScrollBar().valueChanged.connect(self.schedule_geometry)
        self.view.verticalScrollBar().rangeChanged.connect(self.schedule_geometry)
        working_model.dataChanged.connect(self._model_changed)
        QApplication.instance().installEventFilter(self)
        self.hide()

    def hover(self, index, action):
        if self.pinned:
            return
        self.hover_timer.stop()
        if action != "comment":
            self.pending_index = QPersistentModelIndex()
            return
        row = index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None
        if not row or (row.get("new_comment") is None and row.get("ru_comment") is None):
            return
        if self.isVisible() and self.display_index == index and self.action == action:
            self.exit_timer.stop()
        else:
            if self.isVisible():
                self.finish()
            self.pending_index, self.pending_action = QPersistentModelIndex(index), action
            self.hover_timer.start()

    def _show_preview(self):
        index, action = self.view._action_at(self.view.viewport().mapFromGlobal(QCursor.pos()))
        if self.pending_index.isValid() and self.pending_index == index and self.pending_action == action:
            self.open(QModelIndex(self.pending_index), self.pending_action, edit=False)

    def toggle(self, index, action="comment"):
        if self.isVisible() and self.pinned and self.display_index == index and self.action == action:
            self.finish()
        else:
            self.open(index, action, edit=True)

    def open(self, index, action="comment", *, edit=True):
        if not index.isValid():
            return
        source = index
        while isinstance(source.model(), QAbstractProxyModel):
            source = source.model().mapToSource(source)
        source = QPersistentModelIndex(source)
        display = QPersistentModelIndex(index)
        if self.isVisible() and self.display_index == index and self.pinned:
            self.translation.setFocus()
            return
        self.finish()
        if edit:
            self.view.finish_editing()
        if not source.isValid() or not display.isValid():
            return
        row = source.data(Qt.ItemDataRole.UserRole)
        self.display_index, self.source_index, self.action = display, source, action
        self.pinned = edit
        self.editable = edit and source.model() is self.working_model
        self.original = row.get("ru_comment")
        self._loading = True
        self._set_author(row)
        self.translation.setPlainText(self.original or "")
        self.translation.setReadOnly(not self.editable)
        self._loading = False
        if not self.reposition(opening=True):
            return
        self.show()
        self.notify_draft()
        self.raise_()
        self.pointer_timer.start()
        if self.editable:
            self.translation.setFocus(Qt.FocusReason.OtherFocusReason)
            if self.original:
                self.translation.moveCursor(QTextCursor.MoveOperation.End)

    def _set_author(self, row):
        changed = "accepted_source_comment" in row and row.get("accepted_source_comment") != row.get("new_comment")
        self.author_label.setText(QCoreApplication.translate("comment_popover", "Комментарий автора") + (" *" if changed else ""))
        self.author_label.setVisible(row.get("new_comment") is not None)
        self.author.setVisible(row.get("new_comment") is not None)
        self.author.setPlainText(row.get("new_comment") or "")
        self.author_label.setToolTip(QCoreApplication.translate("comment_popover", "Комментарий автора изменён после подтверждения") if changed else "")

    def notify_draft(self):
        if self._loading:
            return
        value = single_line(self.translation.toPlainText())
        values = ({"ru_comment": value if value.strip() else None}
                  if self.editable and value != (self.original or "") else None)
        self.draftChanged.emit(self, self.source_index, values)

    def _anchor(self):
        index = QModelIndex(self.display_index)
        if not index.isValid() or index.model() is not self.view.model() or not self.view.isVisible():
            return QRect()
        visible = self.view.viewport().rect()
        rect = self.view.visualRect(index)
        if not rect.intersects(visible):
            return QRect()
        # Exactly one visible row; this does not invalidate its layout or height.
        option = self.view._option(index)
        delegate = self.view.itemDelegate()
        anchor = delegate.row_layout(option, index).actions["comment"].translated(rect.topLeft())
        if anchor.isEmpty():
            return QRect()
        # A tall partially visible entry may have its header above the viewport.
        anchor.moveTop(max(visible.top(), min(anchor.top(), visible.bottom() - anchor.height())))
        return QRect(self.view.viewport().mapToGlobal(anchor.topLeft()), anchor.size())

    def schedule_geometry(self, *args):
        if self.isVisible() and not self._loading and not self.geometry_timer.isActive():
            self.geometry_timer.start(0)

    def reposition(self, *, opening=False):
        if not opening and not self.isVisible():
            return False
        anchor = self._anchor()
        if anchor.isEmpty():
            self.finish()
            return False
        self.anchor_rect = anchor
        bounds = self.parentWidget().rect().adjusted(8, 8, -8, -8)
        width = min(400, max(1, bounds.width()))
        self.ensurePolished()
        self.resize(width, self.height())
        self.layout().activate()
        heights = []
        for editor, maximum in ((self.author, 120), (self.translation, 160)):
            if editor.isHidden():
                continue
            # Measure native wrapping at the actual field width. Ignore the
            # previous scrollbar while sizing; capped long fields keep theirs.
            editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            document = editor.document()
            block = document.begin()
            text_height = document.documentMargin()
            while block.isValid():
                text_height += document.documentLayout().blockBoundingRect(block).height()
                block = block.next()
            margins = editor.contentsMargins()
            # QPlainTextEdit also needs one pixel for the final caret; without
            # it even a single line gets an unnecessary vertical scrollbar.
            heights.append((editor, min(maximum, ceil(text_height) + margins.top() + margins.bottom() + 1)))
            editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        widgets = (self.author_label, self.author, self.translation_label, self.translation)
        visible = [widget for widget in widgets if not widget.isHidden()]
        margins = self.layout().contentsMargins()
        fixed = (margins.top() + margins.bottom() + self.layout().spacing() * (len(visible) - 1)
                 + sum(label.sizeHint().height() for label in (self.author_label, self.translation_label)
                       if not label.isHidden()))
        budget = max(len(heights), min(380, max(1, bounds.height())) - fixed)
        total = max(1, sum(height for _, height in heights))
        for editor, height in heights:
            editor.setFixedHeight(max(1, int(height * min(1, budget / total))))
        self.layout().activate()
        height = min(380, self.sizeHint().height(), max(1, bounds.height()))
        self.resize(width, height)
        local = self.parentWidget().mapFromGlobal(anchor.bottomRight())
        left_top = self.parentWidget().mapFromGlobal(anchor.topLeft())
        x, y = local.x() + 6, local.y() + 6
        if x + width > bounds.right():
            x = left_top.x() - width - 6
        if y + height > bounds.bottom():
            y = left_top.y() - height - 6
        self.move(max(bounds.left(), min(x, bounds.right() - width + 1)),
                  max(bounds.top(), min(y, bounds.bottom() - height + 1)))
        return True

    def _pointer_inside(self):
        point = QCursor.pos()
        return self._contains_point(point) or self.anchor_rect.contains(point)

    def _contains_point(self, point):
        if self.rect().contains(self.mapFromGlobal(point)):
            return True
        # Qt's standard editor menu is a child popup outside the panel bounds.
        # Keep previews and drafts alive while selecting its Copy action.
        popup = QApplication.activePopupWidget()
        parent = popup
        while parent is not None:
            if parent is self:
                return popup.rect().contains(popup.mapFromGlobal(point))
            parent = parent.parentWidget()
        return False

    def _check_pointer(self):
        if not self.display_index.isValid() or not self.view.isVisible():
            self.finish()
        elif not self.pinned:
            if self._pointer_inside():
                self.exit_timer.stop()
            elif not self.exit_timer.isActive():
                self.exit_timer.start()

    def _leave_preview(self):
        if not self.pinned and not self._pointer_inside():
            self.finish()

    def _model_changed(self, top, bottom, roles):
        if (self.isVisible() and self.source_index.isValid() and not self._finishing
                and self.source_index.model() is self.working_model
                and top.row() <= self.source_index.row() <= bottom.row()):
            row = self.source_index.data(Qt.ItemDataRole.UserRole)
            self._set_author(row)
            if not self.editable:
                self.original = row.get("ru_comment")
                self.translation.setPlainText(self.original or "")
            self.schedule_geometry()

    def finish(self):
        self._dismiss(save=True)

    def accept(self):
        self.finish()
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)

    def cancel(self):
        self._dismiss(save=False)
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _dismiss(self, *, save):
        if self._finishing:
            return
        self._finishing = True
        try:
            for timer in (self.hover_timer, self.exit_timer, self.pointer_timer, self.geometry_timer):
                timer.stop()
            if save and self.editable and self.source_index.isValid():
                value = single_line(self.translation.toPlainText())
                if value != (self.original or ""):
                    self.working_model.set_comment(QModelIndex(self.source_index), value if value.strip() else None)
            self.editable = self.pinned = False
            self.draftChanged.emit(self, None, None)
            self.hide()
            self.display_index = QPersistentModelIndex()
            self.source_index = QPersistentModelIndex()
            self.anchor_rect = QRect()
        finally:
            self._finishing = False

    def eventFilter(self, watched, event):
        if not self.isVisible():
            return False
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick) and not self._contains_point(event.globalPosition().toPoint()):
            # Application filters also see the native window's event, before
            # the viewport. Leave icon presses to its press/release action.
            local = self.view.viewport().mapFromGlobal(event.globalPosition().toPoint())
            if event.button() == Qt.MouseButton.LeftButton and self.view.viewport().rect().contains(local):
                _, action = self.view._action_at(local)
                if action == "comment":
                    return False
            unrelated_close = getattr(self.view.window(), "is_unrelated_tab_close", None)
            if unrelated_close is not None and unrelated_close(self.view, event.globalPosition().toPoint()):
                return False
            self.finish()
        elif kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.cancel()
            return True
        elif watched in (self.view, self.view.viewport(), self.parentWidget()):
            if kind in (QEvent.Type.Resize, QEvent.Type.Move):
                self.schedule_geometry()
            elif kind in (QEvent.Type.Hide, QEvent.Type.Close, QEvent.Type.WindowDeactivate):
                self.finish()
        return False
