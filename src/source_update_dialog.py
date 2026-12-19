"""Compact EN change preview and atomic decisions for selected occurrences."""

import html
from collections import Counter
from pathlib import Path
from weakref import ref

from PySide6.QtCore import (
    QAbstractListModel, QCoreApplication, QItemSelection, QItemSelectionModel,
    QModelIndex, QPoint, QSignalBlocker, QSize, QSortFilterProxyModel, Qt,
)
from PySide6.QtGui import QFont, QKeySequence, QPen, QShortcut, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QListView, QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QStackedWidget,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTextEdit, QVBoxLayout, QWidget,
)

from src.source_update_preview import CATEGORIES
from src.source_candidate_cards import SourceCandidatePanel, SourceEntryPanel
from src.text_diff import build_source_diff
from src import theme
from src.shortcuts import SHORTCUTS
from src.segmented_tabs import SegmentedTabBar


_OTHER_CATEGORIES = frozenset(("moved", "disabled", "enabled", "files_added", "files_removed"))
_REVIEW_STATE_ROLE = int(Qt.ItemDataRole.UserRole) + 1
_NO_DECISION = object()


class _DecisionCommand(QUndoCommand):
    """One validated user action; retain only its changed decision values."""

    def __init__(self, dialog, changes):
        super().__init__()
        self.dialog = ref(dialog)
        self.changes = changes

    def undo(self):
        dialog = self.dialog()
        if dialog is not None:
            dialog._restore_decisions(self.changes, 0)

    def redo(self):
        dialog = self.dialog()
        if dialog is not None:
            dialog._restore_decisions(self.changes, 1)


class CategoryTabs(SegmentedTabBar):
    def __init__(self, parent=None):
        super().__init__(parent, object_name="sourceCategories")

    def currentData(self):
        return self.tabData(self.currentIndex()) if self.currentIndex() >= 0 else None

    def findData(self, value):
        return next((i for i in range(self.count()) if self.tabData(i) == value), -1)

    def sync(self, items):
        choices = [(None, QCoreApplication.translate("source_update_dialog", "Все")),
                   ("conflicts", QCoreApplication.translate("source_update_dialog", "Сопоставления"))]
        for key, caption in (("new", QCoreApplication.translate("source_update_dialog", "Добавлено")),
                             ("changed", category_title("changed")), ("removed", category_title("removed"))):
            choices.append((key, caption))
        choices.append(("other", QCoreApplication.translate("source_update_dialog", "Прочее")))
        tags = {tag for item in items for tag in item.get("tags", (item["category"],))}
        has_reviews = any("review_key" in item for item in items)
        selected = self.currentData()
        with QSignalBlocker(self):
            if [self.tabData(i) for i in range(self.count())] != [key for key, _ in choices]:
                while self.count():
                    self.removeTab(self.count() - 1)
                for key, caption in choices:
                    index = self.addTab(caption)
                    self.setTabData(index, key)
            for index, (key, _) in enumerate(choices):
                if key == "conflicts":
                    available = has_reviews
                elif key == "other":
                    available = bool(tags & _OTHER_CATEGORIES)
                else:
                    available = key is None or key in tags
                self.setTabEnabled(index, available)
            index = self.findData(selected)
            self.setCurrentIndex(index if index >= 0 and self.isTabEnabled(index) else 0)


def diff_styles():
    return {
        "equal": f"color:{theme.css('diff.preview.equal')}",
        "added": f"background-color:{theme.css('diff.preview.added.bg')};color:{theme.css('diff.preview.added.fg')}",
        "removed": (f"background-color:{theme.css('diff.preview.removed.bg')};"
                    f"color:{theme.css('diff.preview.removed.fg')};text-decoration:line-through"),
    }


def category_title(category):
    if category in ("confirm", "unverified"):
        return QCoreApplication.translate("source_update_dialog", "Требует решения")
    return QCoreApplication.translate("source_update_preview", CATEGORIES[category])


class SourceChangesModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.items, self.decisions, self.positions = [], {}, {}

    def replace(self, items, decisions):
        self.beginResetModel()
        self.items, self.decisions = items, dict(decisions)
        self.key_counts = Counter(item["key"] for item in items)
        self.positions = {item["identity"]: row for row, item in enumerate(items)}
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.items[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        if role == _REVIEW_STATE_ROLE:
            return item["review_key"] in self.decisions if "review_key" in item else None
        if role == Qt.ItemDataRole.SizeHintRole:
            return QSize(0, 40)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.data(index, Qt.ItemDataRole.DisplayRole)
        if role == Qt.ItemDataRole.DisplayRole:
            if "review_key" in item:
                flag = QCoreApplication.translate("source_update_dialog", "Решение принято") if item["review_key"] in self.decisions else QCoreApplication.translate("source_update_dialog", "Требует решения")
            else:
                flag = " · ".join(category_title(tag) for tag in item.get("tags", (item["category"],)))
            where = item.get("new_location") or item.get("old_location")
            if self.key_counts[item["key"]] > 1 and where:
                flag += f" · {Path(where[0]).name}:{where[1]}"
            return (item["key"] or item["file"]) + "\n" + flag


class SourceChangesDelegate(QStyledItemDelegate):
    """Two compact, elided lines; keep native selection and list navigation."""

    def sizeHint(self, option, index):
        return QSize(0, max(40, option.fontMetrics.height() * 2 + 8))

    def paint(self, painter, option, index):
        styled = QStyleOptionViewItem(option)
        self.initStyleOption(styled, index)
        key, _, status = (index.data(Qt.ItemDataRole.DisplayRole) or "").partition("\n")
        styled.text = ""
        style = styled.widget.style() if styled.widget else QApplication.style()
        painter.save()
        painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, styled, painter, styled.widget)
        if index.row() + 1 < index.model().rowCount(index.parent()):
            painter.setPen(QPen(theme.color("row.separator"), 1))
            painter.drawLine(option.rect.left() + 8, option.rect.bottom(),
                             option.rect.right() - 8, option.rect.bottom())
        resolved = index.data(_REVIEW_STATE_ROLE)
        if resolved is not None:
            color = theme.color("border.selector_focus" if resolved else "diff.legacy_html.removed")
            if not resolved:
                color.setAlphaF(.90)
            painter.fillRect(option.rect.left() + 2, option.rect.top() + 6,
                             2, max(0, option.rect.height() - 12), color)
        rect = option.rect.adjusted(8, 4, -8, -4)
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
        painter.setFont(styled.font)
        height = styled.fontMetrics.height()
        top = rect.center().y() - height + 1
        for text, color, y in ((key, "text.primary", top), (status, "text.secondary", top + height)):
            line = rect.adjusted(0, 0, 0, 0)
            line.setTop(y)
            line.setHeight(height)
            painter.setPen(theme.color(color))
            painter.drawText(line, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             styled.fontMetrics.elidedText(text, Qt.TextElideMode.ElideRight, max(0, rect.width())))
        painter.restore()


class SourceChangesFilter(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.category = None

    def set_category(self, category):
        if self.category != category:
            self.beginFilterChange()
            self.category = category
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def filterAcceptsRow(self, row, parent):
        item = self.sourceModel().items[row]
        if self.category == "conflicts":
            return "review_key" in item
        if self.category == "files":
            return item["category"] in ("files_added", "files_removed")
        if self.category == "other":
            return bool(_OTHER_CATEGORIES.intersection(item.get("tags", (item["category"],))))
        return self.category is None or self.category in item.get("tags", (item["category"],))


class SourceUpdateDialog(QDialog):
    def __init__(self, analysis, parent=None, *, initial_preview=None):
        super().__init__(parent)
        self.analysis, self.decisions = analysis, {}
        self._decision_history = QUndoStack(self)
        self._decision_undo = QShortcut(QKeySequence(SHORTCUTS["undo"]), self)
        self._decision_redo = QShortcut(QKeySequence(SHORTCUTS["redo"]), self)
        for shortcut, redo in ((self._decision_undo, False), (self._decision_redo, True)):
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda redo=redo: self._history_shortcut(redo))
        self._refreshing, self._shown_identity = False, None
        self._expanded_height = 740
        self.setWindowTitle(QCoreApplication.translate("source_update_dialog", "Обновление источника"))
        self.setObjectName("sourceUpdateDialog")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)
        self.summary = QWidget()
        self.summary.setObjectName("sourceSummary")
        self.summary.setStyleSheet(
            f"QWidget#sourceSummary QLabel {{ background:transparent; border:none; color:{theme.css('text.secondary')}; }}"
            f"QWidget#sourceSummary QLabel#sourceMetricValue {{ color:{theme.css('text.primary')}; }}")
        summary_layout = QHBoxLayout(self.summary)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setSpacing(8)
        self.summary_values = {}
        for key, caption, marker_role in (
                ("new", QCoreApplication.translate("source_update_dialog", "Добавлено"), "status.disabled_entry"),
                ("changed", category_title("changed"), "border.selector_focus"),
                ("removed", category_title("removed"), "row.file")):
            if self.summary_values:
                divider = QFrame()
                divider.setFixedSize(1, 18)
                divider.setStyleSheet(f"background:{theme.css('divider')}; border:none;")
                summary_layout.addWidget(divider, 0, Qt.AlignmentFlag.AlignVCenter)
            metric = QWidget()
            metric_layout = QHBoxLayout(metric)
            metric_layout.setContentsMargins(2, 6, 2, 6)
            metric_layout.setSpacing(6)
            marker = QFrame()
            marker.setFixedSize(3, 12)
            marker.setStyleSheet(f"background:{theme.css(marker_role)}; border:none; border-radius:1px;")
            metric_layout.addWidget(marker, 0, Qt.AlignmentFlag.AlignVCenter)
            value = QLabel(str(analysis.source_counts[key]))
            value.setObjectName("sourceMetricValue")
            font = value.font()
            font.setPointSizeF(font.pointSizeF() + 1)
            font.setWeight(QFont.Weight.DemiBold)
            value.setFont(font)
            value.setAccessibleName(caption)
            label = QLabel(caption + ":")
            label.setProperty("role", "muted")
            metric_layout.addWidget(label)
            metric_layout.addWidget(value)
            summary_layout.addWidget(metric)
            self.summary_values[key] = value
        summary_layout.addStretch()
        layout.addWidget(self.summary)
        self.decision_count = QPushButton()
        self.decision_count.setAutoDefault(False)
        self.decision_count.setStyleSheet(
            f"QPushButton {{ color:{theme.css('text.primary')}; background:{theme.css('surface.pressed')};"
            f" border:1px solid {theme.css('border.selector_focus')}; border-radius:5px; padding:7px 11px; }}"
            f"QPushButton:hover:enabled {{ background:{theme.css('surface.selected')}; }}"
            f"QPushButton:disabled {{ color:{theme.css('text.disabled')}; background:{theme.css('surface.sidebar')};"
            f" border-color:{theme.css('border.subtle')}; }}")
        self.decision_count.clicked.connect(self.open_pending_details)
        summary_layout.addWidget(self.decision_count)
        self.details_section = QFrame()
        self.details_section.setObjectName("sourceDetailsSection")
        self.details_section.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.details_section.setStyleSheet(
            f"QFrame#sourceDetailsSection {{ background:{theme.css('surface.sidebar')};"
            f" border:1px solid {theme.css('border.subtle')}; border-radius:6px; }}")
        section_layout = QVBoxLayout(self.details_section)
        section_layout.setContentsMargins(1, 1, 1, 1)
        section_layout.setSpacing(0)
        self.details_toggle = QPushButton()
        self.details_toggle.setObjectName("sourceDetailsToggle")
        self.details_toggle.setText(QCoreApplication.translate("source_update_dialog", "Подробности изменений"))
        self.details_toggle.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowRight))
        self.details_toggle.setIconSize(QSize(10, 10))
        self.details_toggle.setCheckable(True)
        self.details_toggle.setAutoDefault(False)
        self.details_toggle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.details_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_toggle.setStyleSheet(
            f"QPushButton#sourceDetailsToggle {{ color:{theme.css('text.primary')}; background:{theme.css('surface.control')};"
            " border:none; border-radius:5px;"
            " padding:6px 8px; text-align:left; font-weight:600; }"
            f"QPushButton#sourceDetailsToggle:checked {{ border-bottom:1px solid {theme.css('divider')};"
            " border-bottom-left-radius:0; border-bottom-right-radius:0; }"
            f"QPushButton#sourceDetailsToggle:hover {{ background:{theme.css('surface.hover')}; }}")
        section_layout.addWidget(self.details_toggle)
        self.details_panel = QWidget()
        details_layout = QVBoxLayout(self.details_panel)
        details_layout.setContentsMargins(4, 8, 4, 4)
        details_layout.setSpacing(8)
        self.filter = CategoryTabs(self)
        details_layout.addWidget(self.filter, 0, Qt.AlignmentFlag.AlignLeft)
        self.model, self.proxy = SourceChangesModel(self), SourceChangesFilter(self)
        self.proxy.setSourceModel(self.model)
        self.table = QListView()  # One virtual list, not a widget per occurrence.
        self.table.setModel(self.proxy)
        self.table.setItemDelegate(SourceChangesDelegate(self.table))
        self.table.setUniformItemSizes(True)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.setMinimumWidth(190)
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setStyleSheet(f"QListView {{ background: {theme.css('surface.window')}; }}"
                                f"QListView::item {{ padding: 3px 6px; border-radius: 3px; }}"
                                f"QListView::item:hover {{ background: {theme.css('surface.item_hover')}; }}"
                                f"QListView::item:selected {{ background: {theme.css('surface.selected')}; color: {theme.css('selection.row.fg')}; }}")
        self.table.setAccessibleName(QCoreApplication.translate("source_update_dialog", "Изменения исходника"))
        left = QFrame()
        left.setObjectName("sourceChangesPane")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(4, 4, 4, 4)
        left_layout.addWidget(self.table)
        right = QFrame()
        right.setObjectName("sourceDetailPane")
        right.setMinimumWidth(300)
        left.setStyleSheet(f"QFrame#sourceChangesPane {{ border: none; background: {theme.css('surface.window')}; }}")
        right.setStyleSheet(f"QFrame#sourceDetailPane {{ border: none; background: {theme.css('surface.sidebar')}; }}")
        palette = right.palette()
        palette.setColor(palette.ColorRole.Window, theme.color("surface.sidebar"))
        palette.setColor(palette.ColorRole.Base, theme.color("surface.sidebar"))
        right.setPalette(palette)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(4, 4, 4, 4)
        right_layout.setSpacing(6)
        self.detail = SourceEntryPanel(self)
        self.candidates = SourceCandidatePanel(self)
        self.candidates.chosen.connect(self.choose_candidate)
        self.candidates.occurrence_requested.connect(self.show_occurrence)
        self.detail_stack = QStackedWidget()
        self.detail_stack.setObjectName("sourceDetailStack")
        self.detail_stack.setStyleSheet(f"QStackedWidget#sourceDetailStack {{ background: {theme.css('surface.sidebar')}; }}")
        for panel in (self.detail, self.candidates):
            panel.setStyleSheet(f"QScrollArea {{ background: {theme.css('surface.sidebar')}; border: none; }}")
            panel.widget().setObjectName("sourcePreviewContents")
            panel.widget().setStyleSheet(f"QWidget#sourcePreviewContents {{ background: {theme.css('surface.sidebar')}; }}")
        self.detail_stack.addWidget(self.detail)
        self.detail_stack.addWidget(self.candidates)
        right_layout.addWidget(self.detail_stack, 1)
        self.review_controls = QWidget()
        controls = QVBoxLayout(self.review_controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(6)
        self.selection_status = QLabel()
        self.selection_status.setProperty("role", "muted")
        self.selection_status.setWordWrap(True)
        self.selection_status.setFixedHeight(self.fontMetrics().height() * 2 + 2)
        controls.addWidget(self.selection_status)
        actions = QHBoxLayout()
        actions.addStretch()
        self.same_button = QPushButton(QCoreApplication.translate("source_update_dialog", "Перенести переводы"))
        self.new_button = QPushButton(QCoreApplication.translate("source_update_dialog", "Считать новыми"))
        for button in (self.same_button, self.new_button):
            button.setCheckable(True)
            button.setAutoDefault(False)
            actions.addWidget(button)
        theme.align_form_controls((), buttons=(self.same_button, self.new_button))
        controls.addLayout(actions)
        self.same_button.clicked.connect(lambda: self.choose(True))
        self.new_button.clicked.connect(lambda: self.choose(False))
        right_layout.addWidget(self.review_controls)
        self.review_controls.setVisible(bool(analysis.reviews))
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("sourceDetailsSplitter")
        self.splitter.setHandleWidth(1)
        self.splitter.setStyleSheet(f"QSplitter#sourceDetailsSplitter::handle {{ background: {theme.css('divider')}; }}"
                                   f"QSplitter#sourceDetailsSplitter::handle:hover {{ background: {theme.css('border.subtle')}; }}")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(left)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([350, 650])
        self.workspace = QFrame()
        self.workspace.setObjectName("sourceWorkspace")
        self.workspace.setStyleSheet(f"QFrame#sourceWorkspace {{ background: {theme.css('surface.sidebar')};"
                                    " border: none; }")
        workspace_layout = QVBoxLayout(self.workspace)
        workspace_layout.setContentsMargins(4, 4, 4, 4)
        workspace_layout.setSpacing(0)
        workspace_layout.addWidget(self.splitter)
        details_layout.addWidget(self.workspace, 1)
        section_layout.addWidget(self.details_panel, 1)
        layout.addWidget(self.details_section, 1)
        self.details_panel.hide()
        footer = QFrame()
        footer.setProperty("role", "dialogFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(0, 8, 0, 0)
        footer_layout.addStretch()
        self.cancel_button = QPushButton(QCoreApplication.translate("source_update_dialog", "Отмена"))
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setProperty("role", "secondary")
        self.cancel_button.clicked.connect(self.reject)
        footer_layout.addWidget(self.cancel_button)
        self.apply_button = QPushButton(QCoreApplication.translate("source_update_dialog", "Применить обновление"))
        self.apply_button.setProperty("role", "primary")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self.accept)
        footer_layout.addWidget(self.apply_button)
        layout.addWidget(footer)
        self.details_toggle.toggled.connect(self.set_details_expanded)
        self.filter.currentChanged.connect(self.change_filter)
        self.table.selectionModel().currentChanged.connect(self.show_detail)
        self.table.selectionModel().selectionChanged.connect(self.selection_changed)
        self.refresh(prepared=initial_preview)
        self.ensurePolished()
        self.resize(900, self._expanded_height)
        if self.decision_count.isEnabled():
            self.open_pending_details()
        else:
            self.set_details_expanded(False)

    def view_state(self):
        current = self.table.currentIndex().data(Qt.ItemDataRole.UserRole)
        selected = [i.data(Qt.ItemDataRole.UserRole)["identity"] for i in self.table.selectionModel().selectedRows()]
        top = self.table.indexAt(QPoint(1, 1))
        item = top.data(Qt.ItemDataRole.UserRole)
        return (current["identity"] if current else None, selected,
                item["identity"] if item else None, self.table.visualRect(top).top())

    def proxy_index(self, identity):
        row = self.model.positions.get(identity, -1)
        return self.proxy.mapFromSource(self.model.index(row, 0))

    def restore_view_state(self, state):
        current, identities, top, offset = state
        sm = self.table.selectionModel()
        selection = QItemSelection()
        for identity in identities:
            index = self.proxy_index(identity)
            if index.isValid():
                selection.select(index, index)
        index = self.proxy_index(current)
        if selection.isEmpty():
            index = index if index.isValid() else self.proxy.index(0, 0)
            if index.isValid():
                selection.select(index, index)
        if not index.isValid() and not selection.isEmpty():
            index = selection.indexes()[0]
        sm.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        sm.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
        anchor = self.proxy_index(top)
        if anchor.isValid():
            self.table.scrollTo(anchor, QAbstractItemView.ScrollHint.PositionAtTop)
            bar = self.table.verticalScrollBar()
            bar.setValue(bar.value() - offset)

    def refresh(self, review_key=None, *, prepared=None):
        for key, value in self.summary_values.items():
            value.setText(str(self.analysis.source_counts[key]))
        state = self.view_state()
        self._refreshing = True
        try:
            items = self.analysis.display_items(self.decisions) if prepared is None else prepared[0]
            self.model.replace(items, self.decisions)
            self.filter.sync(items)
            self.proxy.set_category(self.filter.currentData())
            self.restore_view_state(state)
        finally:
            self._refreshing = False
        self._shown_identity = None
        pending = len(self.analysis.reviews) - len(self.decisions)
        self.decision_count.setText(QCoreApplication.translate("source_update_dialog", "Требуют решения: {0}").format(pending))
        self.decision_count.setEnabled(pending > 0)
        self.decision_count.setCursor(Qt.CursorShape.PointingHandCursor if pending > 0 else Qt.CursorShape.ArrowCursor)
        if prepared is not None:
            valid, explanation = prepared[1]
        else:
            try:
                self.analysis.resolved_occurrences(self.decisions)
                valid = True
                explanation = ""
            except ValueError as error:
                valid = False
                explanation = str(error)
        self.apply_button.setEnabled(valid)
        self.apply_button.setToolTip(explanation)
        self.show_detail()
        self.update_actions()

    def change_filter(self, *args):
        state = self.view_state()
        self._refreshing = True
        try:
            self.proxy.set_category(self.filter.currentData())
            self.restore_view_state(state)
        finally:
            self._refreshing = False
        self._shown_identity = None
        self.show_detail()
        self.update_actions()

    def selection_changed(self, *args):
        if not self._refreshing:
            self.show_detail()
            self.update_actions()

    def selected_review_keys(self):
        items = [i.data(Qt.ItemDataRole.UserRole) for i in self.table.selectionModel().selectedRows()]
        return [i["review_key"] for i in items] if items and all("review_key" in i for i in items) else []

    def update_actions(self):
        keys = self.selected_review_keys()
        count = len(self.table.selectionModel().selectedRows())
        message = QCoreApplication.translate("source_update_dialog", "Выделено: {0}").format(count) if count > 1 else ""
        error = ""
        allowed = False
        if keys and count > 1:
            try:
                self.analysis.proposed_decisions(self.decisions, keys, True)
                allowed = True
            except ValueError as failure:
                error = str(failure)
        elif count > 1 and self.analysis.reviews:
            error = QCoreApplication.translate("source_update_dialog", "Выберите только записи с неоднозначным сопоставлением.")
        self.same_button.setEnabled(allowed)
        self.same_button.setVisible(count > 1)
        self.same_button.setToolTip(error)
        self.review_controls.setVisible(bool(self.analysis.reviews) and count > 1)
        self.new_button.setVisible(count > 1)
        self.new_button.setEnabled(bool(keys))
        self.same_button.setChecked(bool(keys) and all(isinstance(self.decisions.get(k), str) for k in keys))
        self.new_button.setChecked(bool(keys) and all(self.decisions.get(k) is False for k in keys))
        self.selection_status.setText("\n".join(part for part in (message, error if count > 1 else "") if part))

    def set_details_expanded(self, expanded):
        if not expanded and not self.details_panel.isHidden():
            self._expanded_height = self.height()
        self.details_panel.setVisible(expanded)
        self.details_section.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding if expanded else QSizePolicy.Policy.Fixed)
        self.details_toggle.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_ArrowDown if expanded else QStyle.StandardPixmap.SP_ArrowRight))
        self.candidates.comments.hide()
        self.layout().invalidate()
        self.layout().activate()
        height = self._expanded_height if expanded else self.layout().sizeHint().height()
        keep_position = self.isVisible()
        if expanded and keep_position:
            available = self.screen().availableGeometry()
            frame_extra = max(0, self.frameGeometry().height() - self.height())
            below = available.bottom() - self.frameGeometry().top() + 1 - frame_extra
            keep_position = below >= self.minimumSizeHint().height()
            if keep_position:
                height = min(height, below)
        if keep_position:
            self.resize(self.width(), height)
        else:
            self.resize_bounded(QSize(self.width(), height))
        if expanded:
            self.show_detail()

    def resize_bounded(self, size):
        available = self.screen().availableGeometry().adjusted(16, 16, -16, -16)
        frame_extra = self.frameGeometry().size() - self.size()
        client_space = available.size() - QSize(max(0, frame_extra.width()), max(0, frame_extra.height()))
        self.resize(size.boundedTo(client_space))
        if self.isVisible():
            frame = self.frameGeometry()
            self.move(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)),
                      max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "candidates"):
            self.candidates.comments.hide()

    def showEvent(self, event):
        super().showEvent(event)
        self.update_size_limit()
        handle = self.windowHandle()
        if not getattr(self, "_screen_hooked", False) and handle is not None:
            handle.screenChanged.connect(self.update_size_limit)
            self._screen_hooked = True

    def update_size_limit(self, *args):
        available = self.screen().availableGeometry().adjusted(16, 16, -16, -16)
        frame = self.frameGeometry().size() - self.size()
        self.setMaximumSize(available.size() - QSize(max(0, frame.width()), max(0, frame.height())))

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "candidates"):
            self.candidates.comments.hide()

    def open_pending_details(self):
        self.filter.setCurrentIndex(self.filter.findData("conflicts"))
        pending = set(self.analysis.reviews) - self.decisions.keys()
        row = next((n for n in range(self.proxy.rowCount())
                    if self.proxy.index(n, 0).data(Qt.ItemDataRole.UserRole).get("review_key") in pending), 0)
        self.select_one(self.proxy.index(row, 0))
        self.details_toggle.setChecked(True)
        self.table.setFocus(Qt.FocusReason.OtherFocusReason)

    def select_one(self, index):
        # Programmatic navigation must not inherit held Ctrl/Shift modifiers.
        sm = self.table.selectionModel()
        sm.select(index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        sm.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)

    def show_detail(self, *args):
        if self._refreshing or self.details_panel.isHidden():
            return
        selected_rows = self.table.selectionModel().selectedRows()
        if len(selected_rows) != 1:
            # Candidate radios belong to one occurrence, never to a batch.
            self._shown_identity = None
            self.candidates.comments.hide()
            self.detail_stack.setCurrentWidget(self.detail)
            self.detail.clear()
            return
        item = selected_rows[0].data(Qt.ItemDataRole.UserRole)
        if item is None:
            self._shown_identity = None
            self.detail_stack.setCurrentWidget(self.detail)
            self.detail.clear()
            return
        identity = item["identity"] if item else None
        if identity == self._shown_identity:
            return
        self._shown_identity = identity
        if "review_key" in item:
            self.detail_stack.setCurrentWidget(self.candidates)
            selected = self.decisions.get(item["review_key"])
            self.candidates.set_entry(self.analysis, item["review_key"], selected)
        else:
            self.detail_stack.setCurrentWidget(self.detail)
            self.detail.set_entry(item, analysis=self.analysis)

    def choose_candidate(self, identity):
        if identity is not False and not isinstance(identity, str):
            return
        selected_rows = self.table.selectionModel().selectedRows()
        if len(selected_rows) != 1:
            return
        item = selected_rows[0].data(Qt.ItemDataRole.UserRole)
        if not item or "review_key" not in item:
            return
        key = item["review_key"]
        if key in self.decisions and self.decisions[key] == identity:
            self.candidates.set_selected(identity)
            return
        try:
            proposed = self.analysis.proposed_decisions(
                self.decisions, [key], identity is not False,
                candidates={key: identity} if identity is not False else None)
        except ValueError as error:
            self.candidates.set_selected(self.decisions.get(key))
            QMessageBox.warning(self, QCoreApplication.translate("source_update_dialog", "Не удалось применить действие"), str(error))
            return
        self._record_decisions(proposed)

    def show_occurrence(self, key):
        index = self.proxy_index(("review", key))
        if index.isValid():
            self.select_one(index)

    def comparison_html(self, item):
        def text_block(caption, content):
            return (f'<p style="color:{theme.css("text.secondary")}">{html.escape(caption)}</p>'
                    f'<div style="white-space:pre-wrap;font-family:Consolas">{content}</div>')
        title = html.escape(item["key"] or item["file"])
        if "review_key" not in item and item.get("old_key") and item["old_key"] != item["key"] and " → " not in item["key"]:
            title = html.escape(item["old_key"] + " → " + item["key"])
        body = f"<h3>{title}</h3>"
        old, new = item.get("old_text"), item.get("new_text")
        if item.get("file") and item["key"]:
            body += f'<p style="color:{theme.css("text.secondary")}">{html.escape(item["file"])}</p>'
        if old is not None and new is not None and old != new:
            styles = diff_styles()
            previous, current = [], []
            for segment in build_source_diff(old, new):
                fragment = f'<span style="{styles[segment["type"]]}">{html.escape(segment["text"])}</span>'
                if segment["type"] != "added":
                    previous.append(fragment)
                if segment["type"] != "removed":
                    current.append(fragment)
            body += text_block(QCoreApplication.translate("source_update_dialog", "Прежний EN"), "".join(previous))
            body += text_block(QCoreApplication.translate("source_update_dialog", "Текущий EN"), "".join(current))
        elif new is not None:
            body += text_block(QCoreApplication.translate("source_update_dialog", "Текущий EN"), html.escape(new))
        elif old is not None:
            body += text_block(QCoreApplication.translate("source_update_dialog", "Прежний EN"), html.escape(old))
        return body

    def choose(self, restore):
        keys = self.selected_review_keys()
        try:
            proposed = self.analysis.proposed_decisions(self.decisions, keys, restore)
        except ValueError as error:
            QMessageBox.warning(self, QCoreApplication.translate("source_update_dialog", "Не удалось применить действие"), str(error))
            return
        self._record_decisions(proposed)

    def _record_decisions(self, proposed):
        changes = {}
        for key, after in proposed.items():
            before = self.decisions.get(key, _NO_DECISION)
            if before != after:
                changes[key] = (before, after)
        for key, before in self.decisions.items():
            if key not in proposed:
                changes[key] = (before, _NO_DECISION)
        if changes:
            self._decision_history.push(_DecisionCommand(self, changes))
        else:
            # Re-clicking a checkable batch button must restore its visual state
            # without adding history or discarding an available Redo branch.
            self.refresh()

    def _restore_decisions(self, changes, side):
        # Apply the complete batch before emitting any model/UI notifications.
        for key, values in changes.items():
            value = values[side]
            if value is _NO_DECISION:
                self.decisions.pop(key, None)
            else:
                self.decisions[key] = value
        self.refresh()

    def _history_shortcut(self, redo):
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QPlainTextEdit, QTextEdit)) and not focus.isReadOnly():
            # Qt normally handles ShortcutOverride first; retain the text
            # editor's own history if a shortcut reaches this fallback anyway.
            if redo:
                focus.redo()
            else:
                focus.undo()
            return
        if redo:
            self._decision_history.redo()
        else:
            self._decision_history.undo()

    def done(self, result):
        self._decision_undo.setEnabled(False)
        self._decision_redo.setEnabled(False)
        self._decision_history.clear()  # Keep decisions; only discard local history.
        super().done(result)

    def choose_bulk(self, restore):
        self.choose(restore)

    def accept(self):
        try:
            self.analysis.resolved_occurrences(self.decisions)
        except ValueError as error:
            QMessageBox.warning(self, QCoreApplication.translate("source_update_dialog", "Не все решения приняты"), str(error))
            return
        super().accept()
