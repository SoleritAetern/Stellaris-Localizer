"""Review synchronisation decisions; no filesystem changes in the dialog."""

from PySide6.QtCore import QCoreApplication

from pathlib import Path

from PySide6.QtCore import QElapsedTimer, QEvent, QModelIndex, QPointF, QPersistentModelIndex, QSignalBlocker, QSize, Qt, QUrl, QVariantAnimation
from PySide6.QtGui import QColor, QCursor, QDesktopServices, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QFrame, QHeaderView, QHBoxLayout,
    QLabel, QMenu, QMessageBox, QSizePolicy, QStackedWidget, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)

from . import theme
from .confirmation_dialogs import exec_confirmation


class _ElidedPathLabel(QLabel):
    """A single-line path that never sets the dialog's minimum width."""

    def __init__(self, text):
        super().__init__(text)
        self._full_text = text
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("role", "muted")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.setToolTip(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideMiddle, self.contentsRect().width()))


class _CategoryButton(QToolButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked() and self.isEnabled():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(theme.color("border.selector_focus"), 2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            half = min(12, self.width() / 6)
            center = self.width() / 2
            painter.drawLine(QPointF(center - half, self.height() - 2.5),
                             QPointF(center + half, self.height() - 2.5))


class _ReviewFileTree(QTreeWidget):
    """Native tree interaction with quiet directory guides and chevrons."""

    _FADE_MS = 170

    def __init__(self, parent=None):
        super().__init__(parent)
        self._guide_clock = QElapsedTimer()
        self._guide_clock.start()
        self._guide_targets = set()
        self._guide_values = {}
        self._guide_fades = {}
        self._guide_ends = {}
        self._guide_animation = QVariantAnimation(self)
        self._guide_animation.setDuration(self._FADE_MS)
        self._guide_animation.setStartValue(0.0)
        self._guide_animation.setEndValue(1.0)
        self._guide_animation.valueChanged.connect(self._advance_guides)
        self._guide_animation.finished.connect(self._finish_guides)
        self._hover_index = QPersistentModelIndex()
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.itemSelectionChanged.connect(self._update_guides)
        self.expanded.connect(self._branches_changed)
        self.collapsed.connect(self._branches_changed)
        for signal in (self.model().rowsInserted, self.model().rowsRemoved,
                       self.model().modelReset, self.model().layoutChanged):
            signal.connect(self._branches_changed)

    def _set_hover(self, index):
        index = index.siblingAtColumn(0) if index.isValid() else QModelIndex()
        if index != self._hover_index:
            self._hover_index = QPersistentModelIndex(index)
            self._update_guides()

    def _refresh_hover(self, *args):
        viewport = self.viewport()
        point = viewport.mapFromGlobal(QCursor.pos())
        widget = QApplication.widgetAt(QCursor.pos())
        inside = (viewport.isVisible() and viewport.rect().contains(point)
                  and widget is not None and (widget is viewport or viewport.isAncestorOf(widget)))
        self._set_hover(self.indexAt(point) if inside else QModelIndex())

    def viewportEvent(self, event):
        result = super().viewportEvent(event)
        if hasattr(self, "_hover_index"):
            if event.type() in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
                self._set_hover(self.indexAt(event.position().toPoint()))
            elif event.type() in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Show, QEvent.Type.Resize):
                self._refresh_hover()
            elif event.type() == QEvent.Type.Hide:
                self._set_hover(QModelIndex())
        return result

    def doItemsLayout(self):
        super().doItemsLayout()
        if hasattr(self, "_hover_index"):
            self._branches_changed()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        if hasattr(self, "_hover_index"):
            self._refresh_hover()
            self.viewport().update()

    def _branches_changed(self, *args):
        self._guide_ends.clear()
        self._refresh_hover()
        self._update_guides()
        self.viewport().update()

    def _active_guides(self):
        guides = set()
        targets = [QModelIndex(self._hover_index)]
        targets.extend(self.indexFromItem(item) for item in self.selectedItems())
        for index in targets:
            # A selected descendant of a collapsed folder keeps only the
            # visible part of its path. Hidden categories contribute nothing.
            while index.isValid() and self.visualRect(index).isEmpty():
                index = index.parent()
            if not index.isValid():
                continue
            parent = index if self.model().hasChildren(index) else index.parent()
            while parent.isValid():
                if self.isExpanded(parent):
                    guides.add(QPersistentModelIndex(parent))
                parent = parent.parent()
        return guides

    def _update_guides(self, *args):
        targets = self._active_guides()
        if targets == self._guide_targets:
            return
        self._advance_guides()
        self._guide_targets = targets
        now = self._guide_clock.elapsed()
        for index in set(self._guide_values) | set(self._guide_fades) | targets:
            start = self._guide_values.get(index, 0.0)
            target = 1.0 if index in targets else 0.0
            previous_target = self._guide_fades.get(index, (start, start, now))[1]
            if previous_target != target:
                self._guide_fades[index] = (start, target, now)
        # One frame driver for the tree, not an animation per file. Existing
        # fade-out timestamps survive rapid retargeting and cannot be prolonged.
        self._guide_animation.stop()
        if self._guide_fades:
            self._guide_animation.start()

    def _advance_guides(self, *args):
        now = self._guide_clock.elapsed()
        for index, (start, target, began) in list(self._guide_fades.items()):
            if not index.isValid():
                self._guide_fades.pop(index, None)
                self._guide_values.pop(index, None)
                continue
            progress = min(1.0, max(0.0, (now - began) / self._FADE_MS))
            eased = 1 - (1 - progress) ** 3
            value = start + (target - start) * eased
            if progress == 1.0:
                self._guide_fades.pop(index, None)
            if value > 0:
                self._guide_values[index] = value
            else:
                self._guide_values.pop(index, None)
        if not self._guide_fades:
            self._guide_animation.stop()
        self.viewport().update()

    def _finish_guides(self):
        # Resolve the exact endpoint even if elapsed integer milliseconds round
        # slightly differently from the animation driver's final frame.
        for index, (_, target, _) in self._guide_fades.items():
            if target and index.isValid():
                self._guide_values[index] = target
            else:
                self._guide_values.pop(index, None)
        self._guide_fades.clear()
        self.viewport().update()

    def _last_visible_descendant(self, index):
        key = QPersistentModelIndex(index)
        cached = self._guide_ends.get(key)
        if cached is not None and cached.isValid():
            return QModelIndex(cached)
        last = index
        while self.isExpanded(last):
            for row in range(self.model().rowCount(last) - 1, -1, -1):
                child = self.model().index(row, 0, last)
                if not self.itemFromIndex(child).isHidden():
                    last = child
                    break
            else:
                break
        self._guide_ends[key] = QPersistentModelIndex(last)
        return last

    def _guide_segments(self):
        segments = []
        for persistent, opacity in self._guide_values.items():
            index = QModelIndex(persistent)
            if not index.isValid() or not self.isExpanded(index):
                continue
            rect = self.visualRect(index)
            if rect.isEmpty():
                continue
            last = self._last_visible_descendant(index)
            end_rect = self.visualRect(last)
            start, end = rect.center().y() + 4.5, end_rect.center().y() + 0.5
            if start < end:
                segments.append((rect.left() - self.indentation() / 2 - 0.5, start, end, opacity))
        return segments

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self.viewport())
        painter.setClipRegion(event.region())
        for x, start, end, opacity in self._guide_segments():
            guide = QColor("#526070")
            guide.setAlphaF(0.55 * opacity)
            painter.setPen(QPen(guide, 1))
            painter.drawLine(QPointF(x, start), QPointF(x, end))

    def drawBranches(self, painter, rect, index):
        painter.save()
        step = self.indentation()
        center = rect.right() - step / 2 + 0.5
        if self.model().hasChildren(index):
            y = rect.center().y() + 0.5
            expanded = self.isExpanded(index)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(theme.color("text.secondary"), 1.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            if expanded:
                points = (QPointF(center - 3, y - 1.5), QPointF(center, y + 1.5), QPointF(center + 3, y - 1.5))
            else:
                points = (QPointF(center - 1.5, y - 3), QPointF(center + 1.5, y), QPointF(center - 1.5, y + 3))
            painter.drawLine(points[0], points[1])
            painter.drawLine(points[1], points[2])
        painter.restore()


class DeployPreviewDialog(QDialog):
    def __init__(self, plan, parent=None):
        super().__init__(parent)
        self.plan = plan
        self.setWindowTitle(QCoreApplication.translate("deploy_dialog", "Загрузка в мод перевода"))
        self.resize(900, 570)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.setSpacing(16)
        information = QVBoxLayout()
        information.setSpacing(4)
        explanation = QLabel(QCoreApplication.translate(
            "deploy_dialog", "Проверьте изменения перед загрузкой файлов в мод перевода"))
        explanation.setWordWrap(True)
        explanation.setProperty("role", "muted")
        information.addWidget(explanation)
        self.target_label = _ElidedPathLabel(QCoreApplication.translate("deploy_dialog", "Папка: {0}").format(plan['target']))
        information.addWidget(self.target_label)
        header.addLayout(information, 1)
        self.categories = QFrame()
        self.categories.setObjectName("deployCategories")
        segments = QHBoxLayout(self.categories)
        segments.setContentsMargins(1, 1, 1, 1)
        segments.setSpacing(0)
        self.category_buttons = {}
        self.category_group = QButtonGroup(self)
        self.category_group.setExclusive(True)
        self.category_labels = {
            "updated": QCoreApplication.translate("deploy_dialog", "Будут обновлены"),
            "stale": QCoreApplication.translate("deploy_dialog", "Будут удалены устаревшие"),
            "custom": QCoreApplication.translate("deploy_dialog", "Пользовательские файлы"),
            "decisions": QCoreApplication.translate("deploy_dialog", "Требуют решения"),
        }
        for key, text in (("updated", QCoreApplication.translate("deploy_dialog", "Будут обновлены")),
                          ("stale", QCoreApplication.translate("deploy_dialog", "Будут удалены")),
                          ("custom", QCoreApplication.translate("deploy_dialog", "Пользовательские")),
                          ("decisions", QCoreApplication.translate("deploy_dialog", "Требуют решения"))):
            if self.category_buttons:
                divider = QFrame()
                divider.setObjectName("deployCategoryDivider")
                divider.setFixedSize(1, 12)
                segments.addWidget(divider, 0, Qt.AlignmentFlag.AlignVCenter)
            button = _CategoryButton()
            if key == "updated":
                button.setObjectName("firstDeployCategory")
            elif key == "decisions":
                button.setObjectName("lastDeployCategory")
            button.setText(text)
            button.setCheckable(True)
            self.category_group.addButton(button)
            segments.addWidget(button)
            self.category_buttons[key] = button
            button.clicked.connect(lambda checked, category=key: self.select_category(category))
        self.categories.setStyleSheet(f"""
            QFrame#deployCategories {{ background: {theme.css('surface.sidebar')};
                border: 1px solid {theme.css('border.subtle')}; border-radius: 6px; }}
            QFrame#deployCategoryDivider {{ border: none; background: {theme.css('divider')}; }}
            QFrame#deployCategories QToolButton {{ color: {theme.css('text.secondary')};
                background: transparent; border: none; border-bottom: 2px solid transparent;
                padding: 5px 10px 4px; }}
            QFrame#deployCategories QToolButton:hover {{ background: {theme.css('surface.hover')}; }}
            QToolButton#firstDeployCategory {{ border-top-left-radius: 4px; border-bottom-left-radius: 4px; }}
            QToolButton#lastDeployCategory {{ border-top-right-radius: 4px; border-bottom-right-radius: 4px; }}
            QFrame#deployCategories QToolButton:checked {{ color: {theme.css('text.primary')};
                background: {theme.css('surface.selected')}; }}
            QFrame#deployCategories QToolButton:disabled {{ color: {theme.css('text.disabled')};
                background: transparent; border-bottom-color: transparent; }}
        """)
        header.addWidget(self.categories, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)
        list_header = QHBoxLayout()
        self.category_title = QLabel()
        self.category_count = QLabel()
        font = QFont(self.category_title.font())
        font.setWeight(QFont.Weight.DemiBold)
        self.category_title.setFont(font)
        self.category_count.setFont(font)
        list_header.addWidget(self.category_title, 1)
        list_header.addWidget(self.category_count)
        layout.addLayout(list_header)
        container = QFrame()
        container.setObjectName("deployFileContainer")
        container.setStyleSheet(f"""
            QFrame#deployFileContainer {{ background: {theme.css('surface.window')};
                border: 1px solid {theme.css('border.subtle')}; border-radius: 6px; }}
            QStackedWidget#deployFileContents {{ background: transparent; border: none; }}
        """)
        file_layout = QVBoxLayout(container)
        file_layout.setContentsMargins(1, 6, 1, 6)
        self.contents = QStackedWidget()
        self.contents.setObjectName("deployFileContents")
        file_layout.addWidget(self.contents)
        self.tree = _ReviewFileTree()
        self.tree.setObjectName("deployFileTree")
        self.tree.setProperty("role", "review")
        self.tree.setStyleSheet("""
            QTreeWidget#deployFileTree::item { padding: 1px 1px; }
            QTreeWidget#deployFileTree QComboBox { padding: 0px 6px; }
        """)
        self.tree.setMouseTracking(True)
        self.tree.setRootIsDecorated(True)
        self.tree.setIndentation(9)
        self._file_row_size = QSize(0, max(22, self.tree.fontMetrics().height() + 2))
        self.tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.tree.setHeaderLabels([QCoreApplication.translate("deploy_dialog", "Файл"), QCoreApplication.translate("deploy_dialog", "Действие")])
        self.tree.setHeaderHidden(True)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tree.header().setMinimumSectionSize(120)
        self.tree.setColumnWidth(1, 330)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.show_file_menu)
        self.contents.addWidget(self.tree)
        self.empty_label = QLabel(QCoreApplication.translate("deploy_dialog", "Нет файлов для проверки."))
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setProperty("role", "muted")
        self.contents.addWidget(self.empty_label)
        layout.addWidget(container, 1)
        self.items = {name: [] for name in self.category_buttons}
        self.roots = {name: [] for name in self.category_buttons}
        self._folders = {name: {} for name in self.category_buttons}
        self._category = None
        self._category_state = {}
        self.decisions = {}
        custom = set(plan["custom"])
        stale = set(plan["stale"])
        for name in plan["updated"]:
            if name not in custom:
                self._add_file("updated", name)
        for name in plan["stale"]:
            self._add_file("stale", name, QCoreApplication.translate("deploy_dialog", "Устаревший — будет удалён"))
        for name in plan["custom"]:
            self._add_file("custom", name, QCoreApplication.translate("deploy_dialog", "Пользовательский — будет сохранён"))
        for name, candidate in sorted(plan["candidates"].items()):
            # Existing stale GENERATED use the same keep/delete/leave controls
            # as unclassified files; missing stale files need no decision.
            if name in stale or name in custom:
                continue
            item = self._add_file("decisions", name)
            item.setData(0, Qt.ItemDataRole.UserRole, name)
            detail = name + "\n" + str(candidate["path"])
            if candidate["origin"] == "initial RU":
                detail += QCoreApplication.translate("deploy_dialog", "\nФайл из сохранённой исходной локализации; в папке мода перевода его сейчас нет.")
            if name in plan.get("stale_candidates", ()):
                detail += QCoreApplication.translate("deploy_dialog", "\nФайл больше не создаётся текущим проектом.")
            item.setToolTip(0, detail)
            choice = QComboBox()
            choice.addItem(QCoreApplication.translate("deploy_dialog", "Выберите действие…"), None)
            choice.addItem(QCoreApplication.translate("deploy_dialog", "Сохранить как пользовательский"), "keep")
            choice.addItem(QCoreApplication.translate("deploy_dialog", "Удалить"), "delete")
            choice.addItem(QCoreApplication.translate("deploy_dialog", "Оставить без изменений"), "leave")
            if name in plan.get("stale_candidates", ()):
                choice.setCurrentIndex(2)  # Proposed deletion, still requires Deploy confirmation.
            if candidate["origin"] != "Deploy target":
                deletion = choice.model().item(2)
                deletion.setEnabled(False)
                deletion.setToolTip(QCoreApplication.translate("deploy_dialog", "В папке мода перевода этого файла нет. Сохранённая копия исходных файлов проекта не удаляется."))
            choice.setItemData(1, QCoreApplication.translate("deploy_dialog", "Копия сохранится в проекте и будет включаться в следующие загрузки в мод перевода."),
                               Qt.ItemDataRole.ToolTipRole)
            choice.setItemData(3, QCoreApplication.translate("deploy_dialog", "Файл не будет изменён или скопирован в проект."), Qt.ItemDataRole.ToolTipRole)
            self.tree.setItemWidget(item, 1, choice)
            choice.ensurePolished()
            item.setSizeHint(0, QSize(0, max(self._file_row_size.height(), choice.sizeHint().height() + 2)))
            self.decisions[name] = choice
        for key, items in self.items.items():
            button = self.category_buttons[key]
            button.setEnabled(bool(items))
            button.setCursor(Qt.CursorShape.PointingHandCursor if items else Qt.CursorShape.ArrowCursor)
            for item in items:
                item.setForeground(1, theme.color("text.secondary"))
                if not item.toolTip(0):
                    item.setToolTip(0, item.text(0))
                item.setToolTip(1, item.text(1))
        footer = QFrame()
        footer.setProperty("role", "dialogFooter")
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(0, 12, 0, 0)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(QCoreApplication.translate("deploy_dialog", "Отмена"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setProperty("role", "secondary")
        self.deploy_button = buttons.addButton(QCoreApplication.translate("deploy_dialog", "Загрузить"), QDialogButtonBox.ButtonRole.AcceptRole)
        self.deploy_button.setProperty("role", "primary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        footer_layout.addWidget(buttons, 0, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(footer)
        for choice in self.decisions.values():
            choice.currentIndexChanged.connect(self.update_summary)
        self.update_summary()
        first = ("decisions" if self.items["decisions"] else
                 next((key for key, items in self.items.items() if items), None))
        if first is not None:
            self.select_category(first)
        else:
            self.category_title.setText(QCoreApplication.translate("deploy_dialog", "Нет изменений"))
            self.category_count.setText(QCoreApplication.translate("deploy_dialog", "Файлов: {0}").format(0))
            self.contents.setCurrentWidget(self.empty_label)

    def _add_file(self, category, name, action=""):
        parts = Path(name).parts
        parent = self.tree
        for depth, part in enumerate(parts[:-1], 1):
            path = Path(*parts[:depth])
            folder = self._folders[category].get(path)
            if folder is None:
                folder = QTreeWidgetItem(parent, [part, ""])
                folder.setToolTip(0, path.as_posix())
                font = QFont(self.tree.font())
                font.setWeight(QFont.Weight.DemiBold)
                folder.setFont(0, font)
                folder.setForeground(0, theme.color("text.secondary"))
                folder.setSizeHint(0, self._file_row_size)
                folder.setExpanded(True)
                self._folders[category][path] = folder
                if parent is self.tree:
                    self.roots[category].append(folder)
            parent = folder
        item = QTreeWidgetItem(parent, [parts[-1], action])
        item.setSizeHint(0, self._file_row_size)
        item.setToolTip(0, name)
        self.items[category].append(item)
        if parent is self.tree:
            self.roots[category].append(item)
        return item

    def select_category(self, key):
        if not self.category_buttons[key].isEnabled() or key == self._category:
            return
        if self._category is not None:
            current = self.tree.currentItem()
            self._category_state[self._category] = (
                current, current is not None and current.isSelected(), self.tree.verticalScrollBar().value(),
                [(folder, folder.isExpanded()) for folder in self._folders[self._category].values()])
        self._category = key
        self.category_buttons[key].setChecked(True)
        self.category_title.setText(self.category_labels[key])
        self.category_count.setText(QCoreApplication.translate("deploy_dialog", "Файлов: {0}").format(len(self.items[key])))
        with QSignalBlocker(self.tree):
            self.tree.clearSelection()
            self.tree.setCurrentItem(None)
            for category, roots in self.roots.items():
                for item in roots:
                    item.setHidden(category != key)
            self.tree.setColumnHidden(1, key == "updated")
            self.tree.doItemsLayout()
            current, selected, scroll, expanded = self._category_state.get(key, (None, False, 0, ()))
            if current is not None:
                self.tree.setCurrentItem(current)
                current.setSelected(selected)
            # Restoring a hidden current file can make Qt open its ancestors.
            for folder, was_expanded in expanded:
                if folder.isExpanded() != was_expanded:
                    folder.setExpanded(was_expanded)
            self.tree.doItemsLayout()
            self.tree.verticalScrollBar().setValue(scroll)
        self.contents.setCurrentWidget(self.tree)

    def selected_custom(self):
        return sorted(name for name, choice in self.decisions.items() if choice.currentData() == "keep")

    def selected_decisions(self):
        return {
            "custom_paths": self.selected_custom(),
            "unknown_delete_paths": sorted(name for name, choice in self.decisions.items()
                                           if choice.currentData() == "delete"),
            "unchanged_paths": sorted(name for name, choice in self.decisions.items()
                                      if choice.currentData() == "leave"),
        }

    def update_summary(self, *args):
        unresolved = sum(choice.currentData() not in ("keep", "delete", "leave") for choice in self.decisions.values())
        self.deploy_button.setEnabled(unresolved == 0)

    def accept(self):
        if self.deploy_button.isEnabled():
            super().accept()

    def show_file_menu(self, position):
        item = self.tree.itemAt(position)
        name = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        if name not in self.decisions:
            return
        path = Path(self.plan["candidates"][name]["path"])
        menu = QMenu(self)
        menu.addAction(QCoreApplication.translate("deploy_dialog", "Открыть файл")).triggered.connect(lambda: self.open_path(path))
        menu.addAction(QCoreApplication.translate("deploy_dialog", "Показать в проводнике")).triggered.connect(lambda: self.open_path(path.parent))
        menu.exec(self.tree.viewport().mapToGlobal(position))
        menu.deleteLater()

    def open_path(self, path):
        if not path.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(self, QCoreApplication.translate("deploy_dialog", "Не удалось открыть"), QCoreApplication.translate("deploy_dialog", "Не удалось открыть: {0}").format(path))


def review_deploy(plan, parent):
    # An empty decision list is not consent to deploy. Even ordinary updates
    # must be reviewed and explicitly accepted in the modal dialog.
    dialog = DeployPreviewDialog(plan, parent)
    result = dialog.selected_decisions() if dialog.exec() == QDialog.DialogCode.Accepted else None
    dialog.deleteLater()
    return result


def review_takeover(plan, parent):
    box = QMessageBox(parent)
    box.setWindowTitle(QCoreApplication.translate("deploy_dialog", "Привязка папки перевода к проекту"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(QCoreApplication.translate("deploy_dialog", "Проект Stellaris Localizer, связанный с этой папкой перевода, не найден.\n\nПапку можно привязать к текущему проекту.\nПользовательские файлы будут сохранены."))
    box.setInformativeText(str(plan["target"]))
    accept = box.addButton(QCoreApplication.translate("deploy_dialog", "Продолжить"), QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QCoreApplication.translate("deploy_dialog", "Отмена"), QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    exec_confirmation(box)
    accepted = box.clickedButton() == accept
    box.deleteLater()
    return accepted
