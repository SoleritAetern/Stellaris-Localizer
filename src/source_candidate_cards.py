"""Small read-only candidate controls for the currently inspected occurrence."""

from math import ceil
from pathlib import Path
from difflib import SequenceMatcher
import re

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetricsF, QPainter, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QLayout, QMenu, QRadioButton,
    QScrollArea, QSizePolicy, QTextEdit, QToolButton, QVBoxLayout, QWidget,
)
from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

from src import theme
from src.icons import paint_comment
from src.initial_import import location
from src.source_occurrences import source_entry
from src.text_diff import build_source_diff
from src.syntax_highlighting import syntax_ranges
from src.text_overlays import DiffTextBrowser
from src.text_context_menu import standard_text_menu
from src.ui_messages import stored_message
from src.languages import DEFAULT_TARGET_LANGUAGE, get_language_labels


_CONFLICT_CAPTIONS = {
    "Неоднозначное соответствие вхождений одного ключа": QT_TRANSLATE_NOOP("source_candidate_cards", "Не удалось подобрать прежнюю запись"),
    "Неоднозначное восстановление архивных вхождений": QT_TRANSLATE_NOOP("source_candidate_cards", "Несколько архивных переводов"),
    "Возможное возвращение удалённой записи: несколько записей с этим ключом": QT_TRANSLATE_NOOP("source_candidate_cards", "Несколько архивных переводов"),
    "Несколько новых ключей претендуют на одну запись": QT_TRANSLATE_NOOP("source_candidate_cards", "Одна прежняя запись подходит нескольким новым"),
    "Несколько вхождений ключа требуют сопоставления": QT_TRANSLATE_NOOP("source_candidate_cards", "Ключ повторяется"),
    "Новый ключ встречается несколько раз": QT_TRANSLATE_NOOP("source_candidate_cards", "Ключ повторяется"),
    "Низкая уверенность совпадения": QT_TRANSLATE_NOOP("source_candidate_cards", "Нужно проверить соответствие"),
    "Несколько близких кандидатов": QT_TRANSLATE_NOOP("source_candidate_cards", "Найдено несколько подходящих записей"),
    "Есть другие варианты сопоставления": QT_TRANSLATE_NOOP("source_candidate_cards", "Несколько вариантов сопоставления"),
    "В архивной записи нет перевода для автоматического восстановления": QT_TRANSLATE_NOOP("source_candidate_cards", "Прежняя запись без перевода"),
    "Найден прежний перевод, соответствие исходнику не проверено": QT_TRANSLATE_NOOP("source_candidate_cards", "Нужно выбрать прежний перевод"),
    "Прежний английский исходник отсутствует": QT_TRANSLATE_NOOP("source_candidate_cards", "Прежний исходный текст неизвестен"),
    "Вернувшийся ключ — текст сильно изменён": QT_TRANSLATE_NOOP("source_candidate_cards", "Исходный текст изменился"),
    "Возможное возвращение удалённой записи": QT_TRANSLATE_NOOP("source_candidate_cards", "Возможный прежний перевод"),
}


def conflict_caption(reason):
    caption = _CONFLICT_CAPTIONS.get(reason)
    return QCoreApplication.translate("source_candidate_cards", caption) if caption else stored_message(reason)


def preview_line(key, value, trailing="", comment=None):
    """Compose parsed fields for display only; never escape or reparse a value."""
    tail = trailing or ""
    if "#" not in tail and comment is not None:
        tail += " #" + comment
    prefix = f'{key}: "'
    text = prefix + value + '"' + tail
    comment_start = len(prefix) + len(value) + 1
    comment_start += tail.index("#") if "#" in tail else len(tail)
    return text, len(prefix), comment_start


def source_trailing(analysis, key, text, where, *, old=False):
    """Read only the exact source entry's inline tail, never adjacent comments."""
    if analysis is None or where is None:
        return ""
    index = analysis.old_by_key if old else analysis.new_by_key
    prefix = analysis.old_prefix if old else analysis.prefix
    found = [entry for entry in index.get(key, ())
             if entry["text"] == text and entry["line"] == where[1]
             and Path(prefix) / entry["relative_path"] == Path(where[0])]
    return found[0].get("trailing", "") if len(found) == 1 else ""


def key_diff(old, new):
    """Display-only identifier diff; underscore-delimited words stay whole."""
    before, after = re.findall(r"[^_]+|_+", old), re.findall(r"[^_]+|_+", new)
    segments = []
    for operation, a, b, c, d in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if operation == "equal":
            segments.append(dict(type="equal", text="".join(before[a:b])))
        else:
            if a < b:
                segments.append(dict(type="removed", text="".join(before[a:b])))
            if c < d:
                segments.append(dict(type="added", text="".join(after[c:d])))
    return segments


class RawTextReader(DiffTextBrowser):
    """Exact source text, with display-only wrapping and optional diff formats."""

    def __init__(self, text, parent=None, *, lines=None, segments=None, preview=False, key=None,
                 trailing="", comment=None):
        super().__init__(parent)
        self.localization_key = key
        self.localization_trailing, self.localization_comment = trailing, comment
        self.max_lines = lines
        self._fitting_height = False
        self._preview = preview
        if preview:
            font = QFont(self.font())
            font.setPixelSize(13)
            self.setFont(font)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setOpenLinks(False)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth if lines is None else QTextEdit.LineWrapMode.NoWrap)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        if lines is None:
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setTabChangesFocus(True)
        self.setMinimumSize(0, 0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.document().setDocumentMargin(0)
        self.setStyleSheet(f"QTextBrowser {{ background:transparent; border:none; padding:0; color:{theme.css('text.primary')};"
                           f"selection-background-color:{theme.css('selection.text.bg')}; selection-color:{theme.css('selection.text.fg')}; }}")
        self.set_text(text, segments)
        self.document().documentLayout().documentSizeChanged.connect(self.fit_height)
        self.horizontalScrollBar().rangeChanged.connect(self.fit_height)
        self.fit_height()

    def set_text(self, text, segments=None, *, key_segments=None):
        self._key_segments = key_segments
        if text != getattr(self, "_syntax_text", None):
            self._syntax_text = text
            self._syntax_formats = syntax_ranges(text) if self._preview else ()
        self.localization_value = text
        display, self._value_start, self._comment_start = (
            preview_line(self.localization_key, text, self.localization_trailing, self.localization_comment)
            if self.localization_key else (text, 0, len(text)))
        self._value_end = self._value_start + len(text)
        if display != self._source_text or not hasattr(self, "_diff_offsets"):
            body = QTextCharFormat()
            body.setFont(self.font())
            self._diff_offsets = self.set_source_text(display, body)
            if self._preview:
                # Display formatting only; keep the literal source/clipboard map.
                block = QTextBlockFormat()
                block.setLineHeight(110, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
                cursor = QTextCursor(self.document())
                cursor.select(QTextCursor.SelectionType.Document)
                cursor.mergeBlockFormat(block)
        self.set_diff(segments)

    def set_diff(self, segments=None):
        # Formatting never rebuilds the source mapping or the current selection.
        body = QTextCharFormat()
        body.setFont(self.font())
        body.setForeground(theme.color("text.primary"))
        cursor = QTextCursor(self.document())
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.setCharFormat(body)
        if self.localization_key:
            for start, end, color in (
                (0, len(self._source_text), "text.secondary"),
                (0, len(self.localization_key), "row.key"),
                (self._value_start, self._value_end, "text.primary"),
                (self._comment_start, len(self._source_text), "row.file"),
            ):
                fmt = QTextCharFormat()
                fmt.setForeground(theme.color(color))
                self._format_range(start, end, fmt)
        for item in self._syntax_formats:
            start = self._value_start + item.start
            self._format_range(start, start + item.length, item.format)
        self._apply_diff(segments, self._value_start)
        self._apply_key_diff()
        self.fit_height()

    def _apply_diff(self, segments, position):
        if segments is not None:
            for segment in segments:
                end = position + len(segment["text"])
                if segment["type"] != "equal":
                    fmt = QTextCharFormat()
                    kind = segment["type"]
                    fmt.setForeground(theme.color(f"diff.preview.{kind}.fg"))
                    fmt.setBackground(theme.color(f"diff.preview.{kind}.bg"))
                    fmt.setFontStrikeOut(kind == "removed")
                    self._format_range(position, end, fmt)
                position = end

    def set_key_diff(self, segments=None):
        if self._key_segments != segments:
            self._key_segments = segments
            self._apply_key_diff()  # Only the key prefix changes on selection.

    def _apply_key_diff(self):
        if self.localization_key:
            base = QTextCharFormat()
            base.setFont(self.font())
            base.setForeground(theme.color("row.key"))
            self._format_range(0, len(self.localization_key), base, replace=True)
            self._apply_diff(self._key_segments, 0)

    def _format_range(self, start, end, fmt, *, replace=False):
        if start < end:
            cursor = QTextCursor(self.document())
            cursor.setPosition(self._diff_offsets[start])
            cursor.setPosition(self._diff_offsets[end], QTextCursor.MoveMode.KeepAnchor)
            if replace:
                cursor.setCharFormat(fmt)
            else:
                cursor.mergeCharFormat(fmt)

    def fit_height(self, *args):
        if self._fitting_height:
            return
        self._fitting_height = True
        try:
            if self.max_lines is None:
                self.document().setTextWidth(max(1, self.viewport().width()))
                margins = self.contentsMargins()
                height = ceil(self.document().size().height()) + margins.top() + margins.bottom() + 2
            else:
                rows = max(1, min(self.max_lines, self.document().blockCount()))
                height = ceil(QFontMetricsF(self.font()).lineSpacing() * rows) + 3
                if self.horizontalScrollBar().maximum() > 0:
                    height += self.horizontalScrollBar().sizeHint().height()
            if self.minimumHeight() != height or self.maximumHeight() != height:
                self.setFixedHeight(height)
        finally:
            self._fitting_height = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "max_lines"):
            self.fit_height()

    def wheelEvent(self, event):
        if self.max_lines is None:
            parent = self.parentWidget()
            while parent is not None:
                if isinstance(parent, QScrollArea):
                    parent.wheelEvent(event)  # Keep Qt's native wheel handling.
                    return
                parent = parent.parentWidget()
            event.ignore()
        else:
            super().wheelEvent(event)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        event.accept()  # Text gestures never reach a selectable parent card.

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        super().mouseDoubleClickEvent(event)
        event.accept()

    def contextMenuEvent(self, event):
        menu = standard_text_menu(self)
        try:
            if self.localization_key:
                menu.addSeparator()
                for caption, text in (
                    (QCoreApplication.translate("gui", "Копировать ключ"), self.localization_key),
                    (QCoreApplication.translate("gui", "Копировать текст"), self.localization_value),
                    (QCoreApplication.translate("gui", "Копировать строку"), self._source_text),
                ):
                    action = menu.addAction(caption)
                    action.triggered.connect(lambda checked=False, value=text: QApplication.clipboard().setText(value))
            menu.exec(event.globalPos())
        finally:
            menu.deleteLater()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()  # Reading a version must not activate the dialog's default button.
        else:
            super().keyPressEvent(event)


class MetaLabel(QLabel):
    def __init__(self, text, parent=None, *, right=False, wrap=False, secondary=False):
        super().__init__(text, parent)
        font = QFont(self.font())
        font.setPixelSize(11)
        self.setFont(font)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setToolTip(text)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred if wrap else QSizePolicy.Policy.Fixed)
        self.setWordWrap(wrap)
        policy = self.sizePolicy()
        policy.setHeightForWidth(wrap)
        self.setSizePolicy(policy)
        self.setAlignment(Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft)
        self._color_role = "text.secondary" if secondary else "row.file" if right else "legacy_row.key"
        self.setStyleSheet(f"color:{theme.css(self._color_role)}; background:transparent;")

    def sizeHint(self):
        return QSize(min(210, self.fontMetrics().horizontalAdvance(self.text())), self.fontMetrics().height() + 2)

    def minimumSizeHint(self):
        return QSize(0, self.fontMetrics().height() + 2)

    def heightForWidth(self, width):
        if self.wordWrap():
            return self.fontMetrics().boundingRect(
                QRect(0, 0, max(1, width), 16777215),
                Qt.TextFlag.TextWrapAnywhere, self.text()).height() + 2
        return super().heightForWidth(width)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(theme.color(self._color_role))
        if self.wordWrap():
            painter.drawText(self.rect(), self.alignment() | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWrapAnywhere,
                             self.text())
        else:
            painter.drawText(self.rect(), self.alignment() | Qt.AlignmentFlag.AlignVCenter,
                             self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, self.width()))


class CardIconButton(QToolButton):
    def __init__(self, kind, tooltip, parent=None):
        super().__init__(parent)
        self.kind = kind
        self._copied = False
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.setInterval(350)
        self._copy_timer.timeout.connect(self._finish_copy)
        self.setFixedSize(22, 22)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._copied or self.underMouse():
            painter.fillRect(self.rect(), theme.color("surface.selected" if self._copied else "action.row_hover"))
        painter.setPen(theme.color("icon.hover" if self._copied or self.underMouse() else "icon.default"))
        if self.kind == "comment":
            paint_comment(painter, self.rect(), painter.pen().color(), True)
        else:
            point = self.rect().center()
            painter.drawRoundedRect(QRect(point.x() - 5, point.y() - 5, 8, 9), 1, 1)
            painter.drawLine(point.x() - 2, point.y() - 7, point.x() + 5, point.y() - 7)
            painter.drawLine(point.x() + 5, point.y() - 7, point.x() + 5, point.y() + 2)

    def flash_copy(self):
        self._copied = True
        self._copy_timer.start()
        self.update()

    def _finish_copy(self):
        self._copied = False
        self.update()


class EntryHeader(QWidget):
    def __init__(self, path, parent=None):
        super().__init__(parent)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(5)
        self.row = QHBoxLayout()
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(3)
        self.path = MetaLabel(path, right=True, wrap=True)
        self.row.addWidget(self.path, 1)
        box.addLayout(self.row)
        separator = QFrame(self)
        separator.setFixedHeight(1)
        separator.setStyleSheet(f"background:{theme.css('row.separator')}; border:none;")
        separator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        box.addWidget(separator)

    def sizeHint(self):
        # Ignored path width permits shrinking, but must not make the preferred
        # height measure a wrapped path in a zero-width column.
        width = self.row.sizeHint().width() + self.path.sizeHint().width()
        return QSize(width, self.layout().heightForWidth(max(1, width)))


class LanguageText(QFrame):
    def __init__(self, language, text, parent=None, *, segments=None, caption=None, key=None,
                 trailing="", comment=None):
        super().__init__(parent)
        self.language, self._text = language, text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        tooltip = (QCoreApplication.translate("gui", "Копировать строку") if key else
                   QCoreApplication.translate("gui", "Копировать текст"))
        if caption:
            box.setContentsMargins(10, 8, 10, 8)
            self.setObjectName("sourceTextPreview")
            self.setStyleSheet(f"QFrame#sourceTextPreview {{background:{theme.css('surface.window')};"
                               "border:none; border-radius:4px;}")
            heading = QHBoxLayout()
            heading.setContentsMargins(0, 0, 0, 0)
            heading.setSpacing(5)
            title = MetaLabel(caption, self, wrap=True, secondary=True)
            font = QFont(title.font())
            font.setWeight(QFont.Weight.DemiBold)
            title.setFont(font)
            self.label = CardIconButton("copy", tooltip, self)
            heading.addWidget(title, 1)
            heading.addWidget(self.label, 0, Qt.AlignmentFlag.AlignTop)
            box.addLayout(heading)
        else:
            heading = QHBoxLayout()
            heading.setContentsMargins(0, 0, 0, 0)
            heading.setSpacing(5)
            heading.addWidget(MetaLabel(language, self, secondary=True), 1)
            self.label = CardIconButton("copy", tooltip, self)
            heading.addWidget(self.label)
            box.addLayout(heading)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(7)
        self.label.clicked.connect(lambda: QApplication.clipboard().setText(self.reader._source_text))
        self.label.clicked.connect(self.label.flash_copy)
        self.reader = RawTextReader(text, self, segments=segments, preview=True, key=key,
                                    trailing=trailing, comment=comment)
        row.addWidget(self.reader, 1)
        box.addLayout(row)

    def set_text(self, text, segments=None, *, key_segments=None):
        self._text = text
        self.reader.set_text(text, segments, key_segments=key_segments)


class SourceEntryPanel(QScrollArea):
    """The same compact header/text controls for ordinary source changes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumWidth(0)
        contents = QWidget()
        contents.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.box = QVBoxLayout(contents)
        self.box.setContentsMargins(8, 6, 8, 8)
        self.box.setSpacing(10)
        self.setWidget(contents)
        self.signature = None

    def clear(self):
        while self.box.count():
            widget = self.box.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self.signature = None

    def set_entry(self, item, *, analysis=None):
        if self.signature == item["identity"]:
            return
        self.clear()
        self.signature = item["identity"]
        key = item.get("source_location", (item["key"],))[0]
        where = item.get("new_location") or item.get("old_location")
        path = (f"{where[0]}:{where[1]}" if where[1] is not None else where[0]) if where else item["file"]
        old_where, new_where = item.get("old_location"), item.get("new_location")
        if old_where and new_where and old_where[0] != new_where[0]:
            path = (f"{old_where[0]}:{old_where[1]}" if old_where[1] is not None else old_where[0]) + " → " + path
        self.header = EntryHeader(path, self)
        self.box.addWidget(self.header)
        old, new = item.get("old_text"), item.get("new_text")
        old_key = item.get("old_key") or key
        old_tail = source_trailing(analysis, old_key, old, old_where, old=True)
        new_tail = source_trailing(analysis, key, new, new_where)
        if old is not None and new is not None and old != new:
            segments = build_source_diff(old, new)
            previous = [p for p in segments if p["type"] != "added"]
            current = [p for p in segments if p["type"] != "removed"]
            self.previous = LanguageText("EN", old, self, segments=previous, key=old_key, trailing=old_tail,
                                        caption=QCoreApplication.translate("source_update_dialog", "Прежний EN"))
            self.box.addWidget(self.previous)
            self.en = LanguageText("EN", new, self, segments=current, key=key, trailing=new_tail,
                                   caption=QCoreApplication.translate("source_update_dialog", "Новый EN"))
            self.box.addWidget(self.en)
        elif new is not None or old is not None:
            caption = (QCoreApplication.translate("source_update_dialog", "Новый EN") if new is not None else
                       QCoreApplication.translate("source_update_dialog", "Прежний EN"))
            text_key = key if new is not None else item.get("old_key") or key
            self.en = LanguageText("EN", new if new is not None else old, self, caption=caption, key=text_key,
                                   trailing=new_tail if new is not None else old_tail)
            self.box.addWidget(self.en)
        self.box.addStretch()


class CandidateCommentPopover(QFrame):
    """One read-only popup shared by this preview, with no editor/model binding."""

    def __init__(self, parent):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        self.setObjectName("candidateComments")
        self.setStyleSheet(f"QFrame#candidateComments {{ background:{theme.css('surface.comment_popover')};"
                           f" border:1px solid {theme.css('border.subtle')}; border-radius:6px; }}")
        self.box = QVBoxLayout(self)
        self.box.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.box.setContentsMargins(10, 8, 10, 8)
        self.box.setSpacing(4)
        self.readers = []

    def open(self, anchor, sections):
        while self.box.count():
            widget = self.box.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.readers = []
        for caption, text in sections:
            self.box.addWidget(MetaLabel(caption))
            reader = RawTextReader(text, self, lines=4)
            self.readers.append(reader)
            self.box.addWidget(reader)
        available = anchor.screen().availableGeometry().adjusted(8, 8, -8, -8)
        self.setMaximumSize(available.size())
        self.resize(min(480, available.width()), self.box.sizeHint().height())
        self.box.activate()
        self.resize(self.width(), min(available.height(), self.box.sizeHint().height()))
        point = anchor.mapToGlobal(QPoint(0, anchor.height() + 3))
        if point.y() + self.height() > available.bottom():
            point.setY(anchor.mapToGlobal(QPoint(0, 0)).y() - self.height() - 3)
        self.move(max(available.left(), min(point.x(), available.right() - self.width() + 1)),
                  max(available.top(), min(point.y(), available.bottom() - self.height() + 1)))
        self.show()
        self.readers[0].setFocus(Qt.FocusReason.PopupFocusReason)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            event.accept()
        else:
            super().keyPressEvent(event)


def comment_sections(row):
    sections = []
    author, accepted = row.get("new_comment"), row.get("accepted_source_comment")
    if author:
        sections.append((QCoreApplication.translate("comment_popover", "Комментарий автора"), author))
    if row.get("ru_comment"):
        sections.append((QCoreApplication.translate("comment_popover", "Комментарий перевода"), row["ru_comment"]))
    if accepted and accepted != author:
        sections.append((QCoreApplication.translate("source_candidate_cards", "Подтверждённый комментарий автора"), accepted))
    return sections


class CandidateCard(QFrame):
    chosen = Signal(object)
    comment_requested = Signal(object, object)

    def __init__(self, row, new_en, path, *, baseline_help=False, parent=None,
                 target_language=DEFAULT_TARGET_LANGUAGE, new_entry=None):
        super().__init__(parent)
        # False is the existing "treat as new" decision, not a synthetic entry ID.
        self.entry_id, self.selected, self._press = row["entry_id"] if row is not None else False, False, None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(8, 7, 8, 7)
        self.box.setSpacing(8)
        if row is None:
            self.header = QWidget(self)
            self.header.row = QHBoxLayout(self.header)
            self.header.row.setContentsMargins(0, 0, 0, 0)
            self.header.row.setSpacing(3)
            title = MetaLabel(QCoreApplication.translate("source_update_dialog", "Считать новым"), wrap=True)
            title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.header.row.addWidget(title, 1)
        else:
            self.header = EntryHeader(path, self)
        sections = comment_sections(row) if row is not None else []
        self.comment_button = None
        if sections:
            tooltip = "\n".join(f"{label}: {text}" for label, text in sections)[:220]
            self.comment_button = CardIconButton("comment", tooltip)
            self.comment_button.setAccessibleName(QCoreApplication.translate("source_candidate_cards", "Просмотреть комментарии"))
            self.comment_button.clicked.connect(lambda: self.comment_requested.emit(self.comment_button, sections))
            self.header.row.addWidget(self.comment_button)
        self.radio = QRadioButton()
        self.radio.setAutoExclusive(False)  # Authoritative selection belongs to the preview plan.
        self.radio.setFixedSize(18, 20)
        self.radio.setStyleSheet(f"QRadioButton {{background:transparent; padding:0; spacing:0;}}"
                                f"QRadioButton::indicator {{width:12px; height:12px; border:1px solid {theme.css('icon.default')}; border-radius:7px; background:transparent;}}"
                                f"QRadioButton::indicator:checked {{background:{theme.css('action.accent')}; border-color:{theme.css('action.accent')};}}"
                                f"QRadioButton::indicator:hover {{border-color:{theme.css('icon.hover')};}}")
        self.radio.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.radio.setCursor(Qt.CursorShape.PointingHandCursor)
        caption = (QCoreApplication.translate("source_update_dialog", "Считать новым") if row is None else
                   QCoreApplication.translate("source_candidate_cards", "Перенести этот перевод"))
        self.radio.setToolTip(caption)
        self.radio.setAccessibleName(caption)
        if row is None:
            self.radio.clicked.connect(lambda: self.chosen.emit(False))
            self.header.row.addWidget(self.radio)
            self.box.addWidget(self.header)
            explanation = MetaLabel(QCoreApplication.translate(
                "source_candidate_cards", "Не переносить перевод из предыдущих записей"), wrap=True)
            explanation.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.box.addWidget(explanation)
            return
        archive = row["section"] == "REMOVED"
        origin = QCoreApplication.translate("source_update_dialog", "Архив") if archive else QCoreApplication.translate("source_update_dialog", "Текущая запись")
        if archive:
            origin += f" #{row.get('removed_revision_id', '—')}"
        state = (QCoreApplication.translate("source_candidate_cards", "Нет подтверждённого исходного текста") if row.get("accepted_source_text") is None else
                 QCoreApplication.translate("source_candidate_cards", "Подтверждённый исходный текст"))
        self.header.path.setToolTip(path + "\n" + origin + "\n" + state)
        self.radio.setToolTip(self.radio.toolTip() + "\n" + state)
        self.radio.clicked.connect(lambda: self.chosen.emit(self.entry_id))
        self.header.row.addWidget(self.radio)
        self.box.addWidget(self.header)
        self.translation_note = MetaLabel("", wrap=True)
        self.box.addWidget(self.translation_note)
        self.translation_note.hide()
        self.reference_translation = None
        self.old_key_segments, self.new_key_segments = None, None
        if new_entry is not None:
            comparison = key_diff(row["key"], new_entry["key"])
            self.old_key_segments = [p for p in comparison if p["type"] != "added"]
            self.new_key_segments = [p for p in comparison if p["type"] != "removed"]
        self.ru = LanguageText(get_language_labels(target_language)[1], row.get("ru_text") or "", self, key=row["key"],
                               trailing=row.get("ru_comment_trailing", ""), comment=row.get("ru_comment"))
        self.ru.reader.set_key_diff(self.old_key_segments)
        self.box.addWidget(self.ru)
        self.extra_toggle, self.extra = None, None
        old_en = row.get("old_text") if row["section"] == "REMOVED" else row.get("new_text")
        accepted = row.get("accepted_source_text")
        differs = old_en is not None and old_en != new_en
        if differs or baseline_help or (accepted is not None and accepted != old_en):
            self.extra_toggle = QToolButton()
            self.extra_toggle.setText(QCoreApplication.translate("source_candidate_cards", "Сравнение исходного текста") if differs else
                                      QCoreApplication.translate("source_candidate_cards", "Подтверждённый исходный текст"))
            self.extra_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            self.extra_toggle.setArrowType(Qt.ArrowType.RightArrow)
            self.extra_toggle.setAutoRaise(True)
            self.extra_toggle.setCheckable(True)
            self.extra_toggle.setStyleSheet(f"QToolButton {{color:{theme.css('text.secondary')}; border:none; padding:1px;}}")
            self.box.addWidget(self.extra_toggle, 0, Qt.AlignmentFlag.AlignLeft)
            self.extra = QWidget()
            extra_box = QVBoxLayout(self.extra)
            extra_box.setContentsMargins(4, 2, 0, 2)
            extra_box.setSpacing(6)
            if differs:
                segments = build_source_diff(old_en, new_en)
                old_tail = source_entry(row)["trailing"]
                previous_en = LanguageText("EN", old_en, self.extra, key=row["key"], trailing=old_tail,
                    caption=QCoreApplication.translate("source_update_dialog", "Прежний EN"),
                    segments=[p for p in segments if p["type"] != "added"])
                previous_en.reader.set_key_diff(self.old_key_segments)
                extra_box.addWidget(previous_en)
                current_en = LanguageText("EN", new_en, self.extra,
                    key=new_entry["key"] if new_entry is not None else None,
                    trailing=new_entry.get("trailing", "") if new_entry is not None else "",
                    caption=QCoreApplication.translate("source_update_dialog", "Новый EN"),
                    segments=[p for p in segments if p["type"] != "removed"])
                current_en.reader.set_key_diff(self.new_key_segments)
                extra_box.addWidget(current_en)
            if baseline_help or accepted != old_en:
                caption = QCoreApplication.translate("source_candidate_cards", "Подтверждённый исходный текст")
                if accepted is None:
                    caption = QCoreApplication.translate("source_candidate_cards", "Нет подтверждённого исходного текста")
                elif row.get("accepted_revision_id") is not None:
                    caption += " · " + QCoreApplication.translate("source_candidate_cards", "версия исходного текста {0}").format(row["accepted_revision_id"])
                if accepted is not None and accepted != new_en:
                    confirmed_en = LanguageText("EN", accepted, self.extra, key=row["key"],
                                                comment=row.get("accepted_source_comment"), caption=caption)
                    confirmed_en.reader.set_key_diff(self.old_key_segments)
                    extra_box.addWidget(confirmed_en)
                else:
                    extra_box.addWidget(MetaLabel(caption))
                if row.get("restored_needs_confirmation"):
                    extra_box.addWidget(MetaLabel(QCoreApplication.translate("source_candidate_cards", "Требует проверки")))
            self.box.addWidget(self.extra)
            self.extra.hide()
            self.extra_toggle.toggled.connect(self.show_extra)

    def show_extra(self, visible):
        self.extra.setVisible(visible)
        self.extra_toggle.setArrowType(Qt.ArrowType.DownArrow if visible else Qt.ArrowType.RightArrow)

    def set_selected(self, selected):
        self.selected = selected
        self.radio.setChecked(selected)
        self.update()

    def set_translation_diff(self, segments, *, note="", reference=None, previous=None, reference_key=None,
                             reference_trailing="", reference_comment=None, reference_key_segments=None):
        self.translation_note.setText(note)
        self.translation_note.setToolTip(note)
        self.translation_note.setVisible(bool(note))
        self.ru.reader.set_diff(segments)
        if reference is not None:
            if self.reference_translation is None:
                self.reference_translation = LanguageText(self.ru.language, reference, self, key=reference_key,
                                                           trailing=reference_trailing, comment=reference_comment)
                self.box.insertWidget(self.box.indexOf(self.ru), self.reference_translation)
            self.reference_translation.reader.localization_key = reference_key
            self.reference_translation.reader.localization_trailing = reference_trailing
            self.reference_translation.reader.localization_comment = reference_comment
            self.reference_translation.set_text(reference, previous, key_segments=reference_key_segments)
            self.reference_translation.show()
        elif self.reference_translation is not None:
            self.reference_translation.hide()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), theme.color("selection.row.bg" if self.selected else "surface.window"))
        if self.selected:
            painter.setPen(theme.color("border.selector_focus"))
            painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        else:
            painter.setPen(theme.color("row.separator"))
            painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position().toPoint()
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press is not None:
            if self.rect().contains(event.position().toPoint()) and (event.position().toPoint() - self._press).manhattanLength() < QApplication.startDragDistance():
                self.chosen.emit(self.entry_id)
            self._press = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.chosen.emit(self.entry_id)
            event.accept()
        else:
            super().keyPressEvent(event)


class SourceCandidatePanel(QScrollArea):
    chosen = Signal(object)
    occurrence_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumWidth(0)
        self.contents = QWidget()
        self.contents.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.box = QVBoxLayout(self.contents)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(8)
        self.setWidget(self.contents)
        self.cards, self.signature = {}, None
        self.new_card = None
        self._translation_reference = None
        self.comments = CandidateCommentPopover(self.window())
        self.verticalScrollBar().valueChanged.connect(self.comments.hide)

    def set_entry(self, analysis, review_key, selected):
        review = analysis.reviews[review_key]
        signature = (review_key, review["new"]["text"], tuple(review["candidates"]))
        if signature != self.signature:
            self.comments.hide()
            self.signature = signature
            while self.box.count():
                widget = self.box.takeAt(0).widget()
                if widget is not None:
                    widget.hide()
                    widget.deleteLater()
            self.cards = {}
            self._translation_reference = None
            new = review["new"]
            path = (Path(analysis.prefix) / new["relative_path"]).as_posix() + f":{new['line']}"
            self.source = QWidget()
            source_box = QVBoxLayout(self.source)
            source_box.setContentsMargins(0, 6, 0, 8)
            source_box.setSpacing(10)
            self.source_header = EntryHeader(path)
            self.source_header.layout().setContentsMargins(8, 0, 8, 0)
            self.en = LanguageText("EN", new["text"], key=new["key"],
                                   trailing=new.get("trailing", ""),
                                   caption=QCoreApplication.translate("source_update_dialog", "Новый EN"))
            self.en.layout().setContentsMargins(8, 8, 8, 8)
            source_box.addWidget(self.source_header)
            source_box.addWidget(self.en)
            self.box.addWidget(self.source)
            self.box.addWidget(MetaLabel(conflict_caption(review["reason"]), wrap=True))
            others = [e for e in analysis.new_by_key[new["key"]] if location(e) != location(new)
                      and analysis.review_for_location.get(location(e)) != review_key]
            self.other_occurrences = None
            if others:
                button = QToolButton()
                self.other_occurrences = button
                button.setText(QCoreApplication.translate("source_update_dialog", "Другие вхождения в новом EN"))
                button.setAutoRaise(True)
                menu = QMenu(button)
                theme.style_menu(menu)
                for entry in others:
                    name = (Path(analysis.prefix) / entry["relative_path"]).as_posix() + f":{entry['line']}"
                    action = menu.addAction(name)
                    action.setToolTip(entry["text"])
                    key = analysis.review_for_location.get(location(entry))
                    action.setEnabled(key is not None)
                    action.triggered.connect(lambda checked=False, target=key: self.occurrence_requested.emit(target))
                button.setMenu(menu)
                button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
                self.box.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
            rows = [analysis.previous_by_id[i] for i in review["candidates"]]
            signatures = {(r.get("accepted_source_text"), r.get("accepted_revision_id"),
                           bool(r.get("restored_needs_confirmation"))) for r in rows}
            for row in rows:
                archive = row["section"] == "REMOVED"
                file, line = (row.get("old_file"), row.get("old_line")) if archive else (row["new_file"], row["new_line"])
                if file is None:
                    file, line = row.get("ru_file"), row.get("ru_line")
                else:
                    file = Path(row.get("last_source_prefix", "") if archive else analysis.old_prefix) / file
                card = CandidateCard(row, new["text"], f"{Path(file).as_posix() if file else '—'}:{line or '—'}",
                                     baseline_help=len(signatures) > 1, parent=self.contents,
                                     target_language=analysis.target_language, new_entry=new)
                card.chosen.connect(self.chosen)
                card.comment_requested.connect(self.comments.open)
                self.cards[row["entry_id"]] = card
                self.box.addWidget(card)
            self.new_card = CandidateCard(None, new["text"], "", parent=self.contents)
            self.new_card.chosen.connect(self.chosen)
            self.box.addWidget(self.new_card)
            self.box.addStretch()
        self.set_selected(selected)

    def set_selected(self, selected):
        for identity, card in self.cards.items():
            card.set_selected(identity == selected)
        if self.new_card is not None:
            self.new_card.set_selected(selected is False)
        chosen = self.cards.get(selected) if isinstance(selected, str) else None
        self.en.reader.set_key_diff(chosen.new_key_segments if chosen is not None else None)
        if len(self.cards) < 2:
            return
        identities = list(self.cards)
        reference = identities[0] if len(identities) == 2 or selected not in self.cards else selected
        if reference == self._translation_reference:
            return
        self._translation_reference = reference
        base = self.cards[reference].ru._text
        if len(identities) == 2:
            segments = build_source_diff(base, self.cards[identities[1]].ru._text)
            self.cards[identities[0]].set_translation_diff([p for p in segments if p["type"] != "added"])
            self.cards[identities[1]].set_translation_diff([p for p in segments if p["type"] != "removed"])
        else:
            number = identities.index(reference) + 1
            self.cards[reference].set_translation_diff(None, note=QCoreApplication.translate(
                "source_candidate_cards", "Опорный вариант {0}").format(number))
            for identity, card in self.cards.items():
                if identity == reference:
                    continue
                segments = build_source_diff(base, card.ru._text)
                differs = any(p["type"] != "equal" for p in segments)
                card.set_translation_diff(
                    [p for p in segments if p["type"] != "removed"],
                    note=(QCoreApplication.translate("source_candidate_cards", "Сравнение с вариантом {0}").format(number)
                          if differs else ""),
                    reference=base if differs else None,
                    reference_key=self.cards[reference].ru.reader.localization_key,
                    reference_trailing=self.cards[reference].ru.reader.localization_trailing,
                    reference_comment=self.cards[reference].ru.reader.localization_comment,
                    reference_key_segments=self.cards[reference].old_key_segments,
                    previous=[p for p in segments if p["type"] != "added"])

    def hideEvent(self, event):
        self.comments.hide()
        super().hideEvent(event)
