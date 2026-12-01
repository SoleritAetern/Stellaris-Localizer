"""One reusable EN selection control and an on-demand diff panel per view."""

from PySide6.QtCore import QCoreApplication
from math import ceil

from PySide6.QtCore import QEvent, QModelIndex, QPointF, QPersistentModelIndex, QRect, Qt, QTimer
from PySide6.QtGui import QFont, QKeySequence, QMouseEvent, QPalette, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextLine, QTextOption
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QLayout, QPlainTextEdit, QSizePolicy, QTextBrowser, QVBoxLayout

from src.text_selection import TokenSelectionMixin
from src.whitespace_markers import BoundaryWhitespaceMixin
from src.text_context_menu import standard_text_menu
from src.search_selection import SearchSelectionCapture
from src import theme


def forward_mouse(event, source, target, point=None):
    if point is None:
        point = target.mapFromGlobal(source.mapToGlobal(event.position().toPoint()))
    forwarded = QMouseEvent(event.type(), QPointF(point), event.globalPosition(),
                            event.button(), event.buttons(), event.modifiers())
    QApplication.sendEvent(target, forwarded)


class SelectionHighlighter(QSyntaxHighlighter):
    def __init__(self, document, syntax_ranges, *, heading_format=None):
        super().__init__(document)
        self.syntax_ranges = syntax_ranges
        self.heading_format = heading_format

    def highlightBlock(self, text):
        if self.heading_format is not None and text.startswith("# "):
            self.setFormat(0, len(text.encode("utf-16-le")) // 2, self.heading_format)
            return
        for item in self.syntax_ranges(text):
            start = len(text[:item.start].encode("utf-16-le")) // 2
            length = len(text[item.start:item.start + item.length].encode("utf-16-le")) // 2
            self.setFormat(start, length, item.format)


class EnglishSelectionOverlay(BoundaryWhitespaceMixin, TokenSelectionMixin, QPlainTextEdit):
    DRAG_SCROLL_INTERVAL = 30
    DRAG_SCROLL_MAX_STEP = 18

    def __init__(self, view):
        super().__init__(view.viewport())
        self.view = view
        self.search_selection_capture = SearchSelectionCapture(self)
        self.index = QPersistentModelIndex()
        self.dragging = False
        self._drag_point = None
        self._drag_modifiers = Qt.KeyboardModifier.NoModifier
        self._drag_scroll = QTimer(self)
        self._drag_scroll.setInterval(self.DRAG_SCROLL_INTERVAL)
        self._drag_scroll.timeout.connect(self._scroll_selection)
        self._source_rect = QRect()
        self.viewport().setMouseTracking(True)
        self.viewport().installEventFilter(self)
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setUndoRedoEnabled(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # AlwaysOff only hides the bars: Qt still permits selection auto-scroll
        # (including a spare visual line at the bottom of an exact-fit document).
        # This overlay uses the painted EN rectangle, not a scrollable viewport.
        # Pin the ranges synchronously whenever Qt recalculates them, so both
        # drag-selection and cursor ensure-visible keep the document at (0, 0).
        self.verticalScrollBar().rangeChanged.connect(self._pin_scroll_ranges)
        self.horizontalScrollBar().rangeChanged.connect(self._pin_scroll_ranges)
        self._pin_scroll_ranges()
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self.highlighter = SelectionHighlighter(self.document(), view.itemDelegate().syntax_ranges)
        view.occurrences.attach(self)
        if getattr(view, "local_find", None) is not None:
            view.local_find.attach_editor(self)
        view.viewport().installEventFilter(self)
        self.hide()

    def _pin_scroll_ranges(self, *_):
        for bar in (self.verticalScrollBar(), self.horizontalScrollBar()):
            if bar.minimum() != 0 or bar.maximum() != 0:
                bar.setRange(0, 0)

    def _begin_drag(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.index.isValid():
            self._drag_scroll.stop()
            self.dragging = True
            self._drag_point = event.globalPosition().toPoint()
            self._drag_modifiers = event.modifiers()
            self.viewport().grabMouse()

    def _stop_drag(self, *, release_mouse=True):
        self._drag_scroll.stop()
        self.dragging = False
        self._drag_point = None
        if release_mouse and self.mouseGrabber() is self.viewport():
            self.viewport().releaseMouse()

    def _drag_limits(self):
        start = QTextCursor(self.document())
        end = QTextCursor(self.document())
        end.movePosition(QTextCursor.MoveOperation.End)
        return self.cursorRect(start).translated(self.pos()), self.cursorRect(end).translated(self.pos())

    def _extend_drag_selection(self):
        if not self.dragging or self._drag_point is None:
            return
        point = self.view.viewport().mapFromGlobal(self._drag_point)
        height = self.view.viewport().height()
        start, end = self._drag_limits()
        outside_y = point.y()
        # Follow the visible edge, not the distance outside the window.
        # Only scrolling may expose more text to the selection endpoint.
        point.setY(max(0, min(point.y(), height - 1)))
        if point.y() < start.top() or (outside_y < 0 and start.top() >= 0):
            point = start.center()
        elif point.y() > end.bottom() or (outside_y >= height and end.bottom() < height):
            point = end.center()
        point = self.viewport().mapFromGlobal(self.view.viewport().mapToGlobal(point))
        point.setX(max(0, min(point.x(), self.viewport().width() - 1)))
        point.setY(max(0, min(point.y(), self.viewport().height() - 1)))
        # Keep Qt's drag anchor and word selection; never dispatch to the list.
        # An in-widget point also avoids QPlainTextEdit's private autoscroll.
        event = QMouseEvent(QEvent.Type.MouseMove, QPointF(point), QPointF(self._drag_point),
                            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, self._drag_modifiers)
        super().mouseMoveEvent(event)

    def _drag_scroll_delta(self):
        if not self.dragging or self._drag_point is None or not self.index.isValid():
            return 0
        point = self.view.viewport().mapFromGlobal(self._drag_point)
        height = self.view.viewport().height()
        bar = self.view.verticalScrollBar()
        start, end = self._drag_limits()
        position = self.textCursor().position()
        if point.y() < 0 and position > 0:
            step = min(self.DRAG_SCROLL_MAX_STEP, 2 + (-point.y()) // 10)
            limit = max(bar.minimum(), bar.value() + start.top())
            return max(-step, min(0, limit - bar.value()))
        if point.y() >= height and position < self.document().characterCount() - 1:
            step = min(self.DRAG_SCROLL_MAX_STEP, 2 + (point.y() - height + 1) // 10)
            limit = min(bar.maximum(), bar.value() + end.bottom() + 1 - height)
            return min(step, max(0, limit - bar.value()))
        return 0

    def _scroll_selection(self):
        if not self.index.isValid() or not self.view._valid(QModelIndex(self.index)):
            self.dismiss()
            return
        if (not self.dragging or self.mouseGrabber() is not self.viewport()
                or not QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            self._stop_drag()
            return
        delta = self._drag_scroll_delta()
        if not delta:
            self._drag_scroll.stop()
            return
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.value() + delta)
        # Geometry follows synchronously through LocalizationListView. Replaying
        # the stationary pointer now extends the same document's native selection.
        self._extend_drag_selection()
        if not self._drag_scroll_delta():
            self._drag_scroll.stop()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            self._stop_drag()
        super().mousePressEvent(event)
        self._begin_drag(event)

    def mouseDoubleClickEvent(self, event):
        super().mouseDoubleClickEvent(event)
        self._begin_drag(event)

    def mouseMoveEvent(self, event):
        if not self.dragging:
            super().mouseMoveEvent(event)
            return
        if not event.buttons() & Qt.MouseButton.LeftButton:
            self._stop_drag()
            event.accept()
            return
        self._drag_point = event.globalPosition().toPoint()
        self._drag_modifiers = event.modifiers()
        self._extend_drag_selection()
        if self._drag_scroll_delta():
            if not self._drag_scroll.isActive():
                self._drag_scroll.start()
        else:
            self._drag_scroll.stop()
        event.accept()

    def update_geometry(self):
        if not self.index.isValid():
            if self.isVisible():
                self.dismiss()
            return
        index = QModelIndex(self.index)
        if not self.view._valid(index):
            self.dismiss()
            return
        item = self.view.visualRect(index)
        if item.intersects(self.view.viewport().rect()):
            layout = self.view.itemDelegate().row_layout(self.view._option(index), index)
            self._source_rect = QRect(layout.source)
        # Offscreen rows keep their last measured local rectangle. Moving the
        # widget outside its parent clips it without hiding it or losing focus,
        # selection, and the native document. No offscreen text layout is needed.
        rect = QRect(self._source_rect)
        rect.setHeight(min(rect.height(), max(0, item.height() - rect.y())))
        self.setGeometry(rect.translated(item.topLeft()))

    @staticmethod
    def current_position(row, layout, point, *, on_character=False):
        """Map the painted diff hit to current EN, using Qt UTF-16 positions.

        As in TokenInspector.hit_at, removed segments do not advance the current
        offset. A hit inside a removal lands at its boundary in the new text.
        """
        position = 0
        mode = (QTextLine.CursorPosition.CursorOnCharacter if on_character
                else QTextLine.CursorPosition.CursorBetweenCharacters)
        for number in range(layout.source_layout.lineCount()):
            line = layout.source_layout.lineAt(number)
            rect = line.naturalTextRect()
            if point.y() < rect.top():
                position = line.textStart()
                break
            if point.y() < rect.bottom():
                position = line.xToCursor(point.x(), mode)
                break
            position = line.textStart() + line.textLength()
        if layout.large_change:
            return position
        displayed = current = 0
        for segment in row["source_diff"]:
            length = len(segment["text"].encode("utf-16-le")) // 2
            if position <= displayed + length:
                return current if segment["type"] == "removed" else current + position - displayed
            displayed += length
            if segment["type"] != "removed":
                current += length
        return current

    def open(self, index, event, position=None):
        delegate = self.view.itemDelegate()
        option = self.view._option(index)
        layout = delegate.row_layout(option, index)
        row = index.data(Qt.ItemDataRole.UserRole)
        self.index = QPersistentModelIndex(index)
        self.setFont(delegate.body_font(option))
        palette = QPalette(option.palette)
        if self.view.selectionModel().isSelected(index):
            palette.setColor(QPalette.ColorRole.Base, palette.highlight().color())
            palette.setColor(QPalette.ColorRole.Text, palette.highlightedText().color())
        self.setPalette(palette)
        self.setStyleSheet(f"QPlainTextEdit {{ background:{palette.base().color().name()}; "
                          f"color:{palette.text().color().name()}; border:0; padding:0; margin:0; "
                          f"selection-background-color:{theme.css('selection.en.bg')}; }}")
        self._source_rect = QRect(layout.source)
        self.setGeometry(self._source_rect.translated(option.rect.topLeft()))
        self.setPlainText(row["new_text"] if row.get("new_text") is not None else "")
        self.show()
        self.raise_()
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if not self.index.isValid():
            self.dismiss()
            return
        if position is None:
            point = self.viewport().mapFromGlobal(self.view.viewport().mapToGlobal(event.position().toPoint()))
            cursor = self.cursorForPosition(point)
            forward_mouse(event, self.view.viewport(), self.viewport())
        else:
            cursor = self.textCursor()
            cursor.setPosition(min(max(0, position), self.document().characterCount() - 1))
            self.setTextCursor(cursor)
            # Replay at the mapped character, so the native drag anchor and
            # token/word double-click selection agree with the clean document.
            rect = self.cursorRect(cursor)
            forward_mouse(event, self.view.viewport(), self.viewport(), rect.center())
        self.view.reveal_activation_line(self, cursor)

    def dismiss(self, *args):
        self._stop_drag()
        self.index = QPersistentModelIndex()
        self.hide()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._stop_drag()

    def focusOutEvent(self, event):
        self._stop_drag()
        if self.view.preserve_copy_focus(self, event):
            return
        super().focusOutEvent(event)
        if QApplication.focusWidget() not in (self.view.verticalScrollBar(), self.view.horizontalScrollBar()):
            self.dismiss()

    def wheelEvent(self, event):
        # Forward to the outer viewport, preserving this document and selection.
        QApplication.sendEvent(self.view.viewport(), event)

    def contextMenuEvent(self, event):
        self._stop_drag()
        menu = standard_text_menu(self)
        try:
            menu.exec(event.globalPos())
        finally:
            menu.deleteLater()

    def event(self, event):
        if event.type() == QEvent.Type.WindowDeactivate:
            self._stop_drag()
        if event.type() == QEvent.Type.ShortcutOverride and (
                event.key() == Qt.Key.Key_Escape or event.matches(QKeySequence.StandardKey.Copy)
                or event.matches(QKeySequence.StandardKey.SelectAll)):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            self.view.setFocus()
            return
        super().keyPressEvent(event)

    def eventFilter(self, watched, event):
        if watched is self.viewport() and event.type() == QEvent.Type.UngrabMouse:
            self._stop_drag(release_mouse=False)
        elif watched is self.viewport() and event.type() == QEvent.Type.Hide:
            self._stop_drag()
        if watched is self.view.viewport() and event.type() in (QEvent.Type.Resize, QEvent.Type.Hide):
            self.dismiss()
        return super().eventFilter(watched, event)


class DiffTextBrowser(QTextBrowser):
    """A selectable reader with no caret; clipboard text keeps source symbols."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setCursorWidth(0)
        self._source_text = ""
        self._source_positions = [0]

    def set_source_text(self, text, body_format):
        self.clear()
        self._source_text = text
        self._source_positions = [0]
        offsets = [0]
        for position, char in enumerate(text):
            if char == "\n" and position and text[position - 1] == "\r":
                # Qt represents CRLF by one document separator. Only the
                # position mapping changes; the source and diff stay intact.
                offsets.append(offsets[-1])
                self._source_positions[-1] = position + 1
            else:
                wide = ord(char) > 0xffff
                offsets.append(offsets[-1] + (2 if wide else 1))
                if wide:
                    self._source_positions.append(position)
                self._source_positions.append(position + 1)
        QTextCursor(self.document()).insertText(text, body_format)
        self.moveCursor(QTextCursor.MoveOperation.Start)
        return offsets

    def createMimeDataFromSelection(self):
        # QTextDocument's plain-text conversion normalizes NBSP and Unicode
        # separators. Copy the corresponding original source slice instead.
        cursor = self.textCursor()
        mime = super().createMimeDataFromSelection()  # Keep Qt's native clipboard ownership.
        mime.text()  # Materialize Qt's lazy selection data before replacing it.
        mime.clear()
        start = self._source_positions[cursor.selectionStart()]
        end = self._source_positions[cursor.selectionEnd()]
        mime.setText(self._source_text[start:end])
        return mime


class DetailedDiffPopover(QFrame):
    def __init__(self, view):
        super().__init__(view.window())
        self.view = view
        self.index = QPersistentModelIndex()
        self.setObjectName("detailedDiffPopover")
        self.setStyleSheet(f"""
            QFrame#detailedDiffPopover {{ background:{theme.css('surface.popover')};
                border:1px solid {theme.css('border.subtle')}; border-radius:8px; }}
            QFrame#detailedDiffPopover QLabel {{ background:transparent; border:none;
                color:{theme.css('text.secondary')}; }}
            QFrame#detailedDiffPopover QLabel#diffKey {{ color:{theme.css('text.primary')}; }}
            QFrame#diffSeparator {{ background:{theme.css('border.subtle')}; border:none; }}
            QFrame#detailedDiffPopover QTextBrowser {{ background:transparent;
                color:{theme.css('text.primary')}; border:none; padding:0;
                selection-background-color:{theme.css('selection.text.bg')};
                selection-color:{theme.css('selection.text.fg')}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)
        self.key_label = QLabel(self)
        self.key_label.setObjectName("diffKey")
        self.key_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.previous_label = QLabel(QCoreApplication.translate("text_overlays", "Предыдущий EN"), self)
        self.current_label = QLabel(QCoreApplication.translate("text_overlays", "Текущий EN"), self)
        for label in (self.key_label, self.previous_label, self.current_label):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.previous = DiffTextBrowser(self)
        self.current = DiffTextBrowser(self)
        self.readers = (self.previous, self.current)
        for reader in self.readers:
            reader.setReadOnly(True)
            reader.setUndoRedoEnabled(False)
            reader.setOpenLinks(False)
            reader.setFrameShape(QFrame.Shape.NoFrame)
            reader.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                           | Qt.TextInteractionFlag.TextSelectableByKeyboard)
            reader.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            reader.setTabChangesFocus(True)
            reader.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            reader.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            reader.document().setDocumentMargin(0)
            reader.setMinimumSize(0, 0)
            reader.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            reader.customContextMenuRequested.connect(lambda point, target=reader: self._context_menu(target, point))
        self.setTabOrder(self.previous, self.current)
        self.separator = QFrame(self)
        self.separator.setObjectName("diffSeparator")
        self.separator.setFixedHeight(1)
        for widget in (self.key_label, self.previous_label, self.previous,
                       self.separator, self.current_label, self.current):
            layout.addWidget(widget)
        self.hide()
        QApplication.instance().installEventFilter(self)
        view.verticalScrollBar().valueChanged.connect(self.hide)

    def _set_version(self, reader, segments, excluded, body_font):
        reader.setFont(body_font)
        body = QTextCharFormat()
        body.setFont(body_font)
        body.setForeground(theme.color("text.primary"))
        parts = [part for part in segments if part["type"] != excluded]
        text = "".join(part["text"] for part in parts)
        offsets = reader.set_source_text(text, body)

        def apply_format(begin, end, char_format):
            selection = QTextCursor(reader.document())
            selection.setPosition(offsets[begin])
            selection.setPosition(offsets[end], QTextCursor.MoveMode.KeepAnchor)
            selection.mergeCharFormat(char_format)

        for item in self.view.itemDelegate().syntax_ranges(text):
            apply_format(item.start, item.start + item.length, item.format)
        position = 0
        for part in parts:
            end = position + len(part["text"])
            if part["type"] in ("removed", "added"):
                changed = QTextCharFormat()
                removed = part["type"] == "removed"
                changed.setForeground(theme.color("diff.detail.removed" if removed else "diff.detail.added"))
                changed.setBackground(theme.color("diff.detail.removed.bg" if removed else "diff.detail.added.bg"))
                changed.setFontWeight(QFont.Weight.DemiBold)
                changed.setFontStrikeOut(removed)
                apply_format(position, end, changed)
            position = end

    def toggle(self, index):
        if self.isVisible() and self.index == index:
            self.hide()
        else:
            self.open(index)

    def hideEvent(self, event):
        self.index = QPersistentModelIndex()
        self.view.viewport().update()  # Paint-only: no layout/height invalidation.
        super().hideEvent(event)

    def open(self, index):
        target = QPersistentModelIndex(index)
        # Commit an active RU/comment draft before showing this panel: its
        # dataChanged may otherwise immediately hide the newly opened diff.
        self.view.finish_editing()
        if not target.isValid():
            return
        index = QModelIndex(target)
        row = index.data(Qt.ItemDataRole.UserRole)
        option = self.view._option(index)
        delegate = self.view.itemDelegate()
        action = delegate.row_layout(option, index).actions.get("diff")
        if action is None or action.isEmpty():
            return
        self.index = target
        self.key_label.setFont(delegate.meta_font(option, bold=True))
        self.key_label.setToolTip(row["key"])
        body_font = delegate.body_font(option)
        heading_font = delegate.meta_font(option)
        for label in (self.previous_label, self.current_label):
            label.setFont(heading_font)
        self._set_version(self.previous, row["source_diff"], "added", body_font)
        self._set_version(self.current, row["source_diff"], "removed", body_font)
        rect = action.translated(option.rect.topLeft())
        parent = self.parentWidget()
        global_anchor = QRect(self.view.viewport().mapToGlobal(rect.topLeft()), rect.size())
        screen = QApplication.screenAt(global_anchor.center()) or parent.screen()
        visible = QRect(parent.mapToGlobal(parent.rect().topLeft()), parent.size()).intersected(screen.availableGeometry())
        bounds = QRect(parent.mapFromGlobal(visible.topLeft()), visible.size()).adjusted(8, 8, -8, -8)
        if bounds.isEmpty():
            self.hide()
            return
        self.ensurePolished()
        maximum_width, maximum_height = min(500, bounds.width()), min(380, bounds.height())
        self.key_label.setText(row["key"])
        for reader in self.readers:
            reader.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.resize(maximum_width, maximum_height)
        self.layout().setGeometry(self.rect())
        margins = self.layout().contentsMargins()
        frame_margins = self.contentsMargins()
        horizontal_padding = margins.left() + margins.right() + frame_margins.left() + frame_margins.right()
        for reader in self.readers:
            text_margins = reader.contentsMargins()
            # Hidden scroll areas may still have their previous viewport size.
            # Measure at the width allocated by this layout, before showing it.
            reader.document().setTextWidth(max(1, maximum_width - horizontal_padding
                                               - text_margins.left() - text_margins.right()))
        natural_width = max(*(reader.document().idealWidth() for reader in self.readers),
                            *(label.sizeHint().width() for label in (self.key_label, self.previous_label, self.current_label)))
        width = min(maximum_width, max(280, ceil(natural_width) + horizontal_padding))
        self.resize(width, maximum_height)
        self.key_label.setText(self.key_label.fontMetrics().elidedText(
            row["key"], Qt.TextElideMode.ElideMiddle, max(1, width - horizontal_padding)))
        self.layout().setGeometry(self.rect())
        wanted = []
        for reader in self.readers:
            text_margins = reader.contentsMargins()
            reader.document().setTextWidth(max(1, width - horizontal_padding
                                               - text_margins.left() - text_margins.right()))
            wanted.append(ceil(reader.document().size().height()) + text_margins.top() + text_margins.bottom() + 1)
        fixed_height = (margins.top() + margins.bottom() + frame_margins.top() + frame_margins.bottom()
                        + sum(label.sizeHint().height() for label in (self.key_label, self.previous_label, self.current_label))
                        + self.separator.height() + self.layout().spacing() * 5)
        budget = max(2, maximum_height - fixed_height)
        old_height = min(wanted[0], budget // 2)
        new_height = min(wanted[1], budget - old_height)
        old_height = min(wanted[0], budget - new_height)
        for reader, height in zip(self.readers, (old_height, new_height)):
            reader.setFixedHeight(max(1, height))
            reader.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        height = min(maximum_height, fixed_height + old_height + new_height)
        anchor = parent.mapFromGlobal(global_anchor.bottomRight())
        x = anchor.x() if anchor.x() + width <= bounds.right() + 1 else anchor.x() - width
        y = anchor.y() + 4 if anchor.y() + height + 4 <= bounds.bottom() + 1 else anchor.y() - rect.height() - height
        self.setGeometry(max(bounds.left(), min(x, bounds.right() - width + 1)),
                         max(bounds.top(), min(y, bounds.bottom() - height + 1)), width, height)
        self.show()
        self.raise_()
        self.previous.setFocus(Qt.FocusReason.OtherFocusReason)
        self.view.viewport().update(self.view.visualRect(index))

    def _context_menu(self, reader, point):
        menu = standard_text_menu(reader)
        try:
            menu.exec(reader.viewport().mapToGlobal(point))
        finally:
            menu.deleteLater()

    def _contains_point(self, point):
        if self.rect().contains(self.mapFromGlobal(point)):
            return True
        popup = QApplication.activePopupWidget()
        parent = popup
        while parent is not None:
            if parent is self:
                return popup.rect().contains(popup.mapFromGlobal(point))
            parent = parent.parentWidget()
        return False

    def eventFilter(self, watched, event):
        if self.isVisible():
            if (event.type() == QEvent.Type.ShortcutOverride
                    and any(watched in (reader, reader.viewport()) for reader in self.readers)
                    and (event.key() == Qt.Key.Key_Escape or event.matches(QKeySequence.StandardKey.Copy)
                         or event.matches(QKeySequence.StandardKey.SelectAll))):
                event.accept()  # Keep native selection commands ahead of card-level shortcuts.
                return True
            if event.type() == QEvent.Type.MouseButtonPress:
                point = event.globalPosition().toPoint()
                if not self._contains_point(point):
                    local = self.view.viewport().mapFromGlobal(point)
                    if (event.button() == Qt.MouseButton.LeftButton
                            and self.view.viewport().rect().contains(local)):
                        _, action = self.view._action_at(local)
                        if action == "diff":
                            # Native clicks reach QWindow before the viewport.
                            # Only the view's press/release action may toggle the
                            # panel; the outside-click filter must not hide it first.
                            return False
                    self.hide()
            elif event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                self.hide()
                return True
            elif watched in (self.parentWidget(), self.view.viewport()) and event.type() in (
                    QEvent.Type.Resize, QEvent.Type.Hide):
                self.hide()
        return super().eventFilter(watched, event)
