"""Shared Explorer/Search sidebar; persistence is owned by the project UI."""

from PySide6.QtCore import QCoreApplication

from PySide6.QtCore import QEvent, QRect, QSize, Qt, Signal, QTimer, QPropertyAnimation, QEasingCurve
from PySide6.QtGui import QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QBoxLayout, QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit, QSplitter,
    QStackedWidget, QToolButton, QVBoxLayout, QWidget, QSizePolicy,
)


from .theme import SURFACE_GAP
from .search_results import SearchResults
from .icon_buttons import HoverToolButton
from .resources import themed_svg_icon
from . import app_actions, theme
from .languages import DEFAULT_TARGET_LANGUAGE, get_language_labels


def activity_icon(page):
    pixmap = QPixmap(24, 24)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(theme.color("icon.default"), 1.5))
    if page == "explorer":
        painter.drawRect(7, 6, 12, 15)
        painter.drawLine(4, 17, 4, 3)
        painter.drawLine(4, 3, 15, 3)
    else:
        painter.drawEllipse(4, 3, 12, 12)
        painter.drawLine(15, 15, 21, 21)
    painter.end()
    return QIcon(pixmap)


class SearchSegments(QFrame):
    """Shared search toggles: first, second, or both; never neither."""
    changed = Signal()

    def __init__(self, choices, accessible_name, *, combined="both"):
        super().__init__()
        self.combined = combined
        self._indicator_target = QRect()
        self._indicator_pending = False
        self.setObjectName("searchScope")
        self.setAccessibleName(accessible_name)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        self.segments = {}
        for number, (scope, title) in enumerate(choices):
            if self.segments:
                divider = QFrame()
                divider.setObjectName("scopeDivider")
                divider.setFixedWidth(1)
                layout.addWidget(divider)
            button = QToolButton()
            button.setObjectName("firstSegment" if number == 0 else "lastSegment")
            button.setText(title)
            button.setAccessibleName(title)
            button.setCheckable(True)
            button.setChecked(number == 0)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            button.clicked.connect(self.segment_clicked)
            button.toggled.connect(self._queue_indicator_sync)
            self.segments[scope] = button
            layout.addWidget(button, 1)
        self.setStyleSheet(f"""
            QFrame#searchScope {{ background: {theme.css('surface.sidebar')};
                border: 1px solid {theme.css('border.subtle')}; border-radius: 6px; }}
            QFrame#scopeDivider {{ background: {theme.css('divider')}; border: none; }}
            QFrame#searchScope QToolButton {{ background: transparent; color: {theme.css('text.secondary')};
                border: none; border-bottom: 2px solid transparent; padding: 2px 5px 0px; }}
            QToolButton#firstSegment {{ border-top-left-radius: 4px; border-bottom-left-radius: 4px; }}
            QToolButton#lastSegment {{ border-top-right-radius: 4px; border-bottom-right-radius: 4px; }}
            QFrame#searchScope QToolButton:hover {{ background: {theme.css('surface.hover')}; color: {theme.css('text.primary')}; }}
            QFrame#searchScope QToolButton:checked {{ background: {theme.css('surface.selected')}; color: {theme.css('text.primary')}; }}
            QFrame#searchScope QToolButton:checked:hover,
            QFrame#searchScope QToolButton:pressed {{ background: {theme.css('surface.pressed')}; color: {theme.css('text.primary')}; }}
            QFrame#searchScope QToolButton:focus {{ border: 1px dotted {theme.css('border.selector_focus')};
                border-bottom: 2px solid transparent; padding: 1px 4px 0px; }}
            QFrame#searchIndicator {{ background: {theme.css('border.selector_focus')};
                border: none; border-radius: 1px; }}
        """)
        self.indicator = QFrame(self)
        self.indicator.setObjectName("searchIndicator")
        self.indicator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.indicator.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.indicator.setGeometry(0, 0, 0, 2)
        self.indicator_animation = QPropertyAnimation(self.indicator, b"geometry", self)
        self.indicator_animation.setDuration(240)
        self.indicator_animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.layout().activate()
        self._sync_indicator()

    def _queue_indicator_sync(self):
        if not self._indicator_pending:
            self._indicator_pending = True
            QTimer.singleShot(0, self, self._sync_indicator)

    def _sync_indicator(self, *, animate=False, force=False):
        self._indicator_pending = False
        rect = QRect()
        active_count = 0
        for button in self.segments.values():
            if button.isChecked():
                rect = rect.united(button.geometry())
                active_count += 1
        if rect.isEmpty():
            return
        width = max(1, round(rect.width() * (0.75 if active_count == 1 else 0.88)))
        target = QRect(rect.left() + (rect.width() - width) // 2, rect.bottom() - 2, width, 2)
        if target == self._indicator_target and not force:
            return
        self._indicator_target = target
        self.indicator_animation.stop()
        if animate and self.isVisible() and self.indicator.width() > 0:
            self.indicator_animation.setStartValue(self.indicator.geometry())
            self.indicator_animation.setEndValue(target)
            self.indicator_animation.start()
        else:
            self.indicator.setGeometry(target)
        self.indicator.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "indicator_animation"):
            self.layout().activate()
            self._sync_indicator(force=True)

    def showEvent(self, event):
        super().showEvent(event)
        self.layout().activate()
        self._sync_indicator(force=True)

    def hideEvent(self, event):
        self.indicator_animation.stop()
        super().hideEvent(event)

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest and hasattr(self, "indicator_animation"):
            self._sync_indicator()
        return result

    def segment_clicked(self):
        # Repair an unchecked last segment before publishing the new scope.
        # Toggling it selects the other source, never an empty search set.
        if not any(button.isChecked() for button in self.segments.values()):
            for button in self.segments.values():
                if button is not self.sender():
                    button.setChecked(True)
        self._sync_indicator(animate=True)
        self.changed.emit()

    def currentData(self):
        if all(button.isChecked() for button in self.segments.values()):
            return self.combined
        return next(scope for scope, button in self.segments.items() if button.isChecked())


class SearchScope(SearchSegments):
    def __init__(self):
        super().__init__((("mod", QCoreApplication.translate("sidebar", "Мод")), ("vanilla", QCoreApplication.translate("sidebar", "Базовая игра"))),
                         QCoreApplication.translate("sidebar", "Область поиска"))
        self.segments["mod"].setToolTip(QCoreApplication.translate("sidebar", "Мод: локализация и текст глоссария."))


class SearchMode(SearchSegments):
    def __init__(self):
        super().__init__((("text", QCoreApplication.translate("sidebar", "Текст")),
                          ("key", QCoreApplication.translate("sidebar", "Ключ"))),
                         QCoreApplication.translate("sidebar", "Режим поиска"), combined="text_key")


class WorkspaceSidebar(QWidget):
    searchRequested = Signal(str, str, str)
    searchChanged = Signal()

    def __init__(self, file_tree, workspace, parent=None, *, target_language=DEFAULT_TARGET_LANGUAGE):
        super().__init__(parent)
        self.language_labels = get_language_labels(target_language)
        self.active_page = "explorer"
        self._sidebar_width = 300
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, SURFACE_GAP // 2, SURFACE_GAP // 2, SURFACE_GAP // 2)
        layout.setSpacing(0)

        activity_bar = QWidget()
        activity_bar.setObjectName("activityBar")
        activity_bar.setProperty("tooltipPlacement", "right")
        activity_bar.setFixedWidth(44)
        buttons_layout = QVBoxLayout(activity_bar)
        buttons_layout.setContentsMargins(4, 6, 4, 0)
        buttons_layout.setSpacing(5)
        self.buttons = {}
        for page, title in (("explorer", "Explorer"), ("search", "Search")):
            button = QToolButton()
            button.setAccessibleName(title)
            button.setToolTip(title)
            button.setCheckable(True)
            button.setFixedSize(36, 36)
            button.setIcon(activity_icon(page))
            button.setIconSize(QSize(22, 22))
            button.clicked.connect(lambda checked=False, page=page: self.activate_page(page))
            buttons_layout.addWidget(button)
            self.buttons[page] = button
        buttons_layout.addStretch()
        self.boosty_button = HoverToolButton(QCoreApplication.translate("sidebar", "Поддержать на Boosty"))
        self.boosty_button.setProperty("role", "action")
        self.boosty_button.setFixedSize(36, 36)
        self.boosty_button.setIconSize(QSize(22, 22))
        self.boosty_button.setIcon(themed_svg_icon("boosty.svg", 22))
        self.boosty_button.clicked.connect(app_actions.open_boosty)
        buttons_layout.addWidget(self.boosty_button)
        self.guide_button = HoverToolButton(QCoreApplication.translate("sidebar", "Инструкция"))
        self.guide_button.setProperty("role", "action")
        self.guide_button.setFixedSize(36, 36)
        self.guide_button.setIconSize(QSize(22, 22))
        self.guide_button.setIcon(themed_svg_icon("guide_book.svg", 22))
        self.guide_button.clicked.connect(lambda: app_actions.show_guide(self.window()))
        buttons_layout.addWidget(self.guide_button)
        # Settings is an action, not a checkable sidebar page.
        self.settings_button = QToolButton()
        self.settings_button.setAccessibleName(QCoreApplication.translate("sidebar", "Настройки"))
        self.settings_button.setToolTip(QCoreApplication.translate("sidebar", "Настройки"))
        self.settings_button.setFixedSize(36, 36)
        self.settings_button.setIconSize(QSize(22, 22))
        self.settings_button.setEnabled(False)
        buttons_layout.addWidget(self.settings_button)
        layout.addWidget(activity_bar)

        self.stack = QStackedWidget()
        self.stack.setObjectName("sidebarStack")
        self.stack.setMinimumWidth(280)
        self.stack.setMaximumWidth(500)
        explorer = QWidget()
        explorer.setProperty("tooltipPlacement", "right")
        explorer_layout = QVBoxLayout(explorer)
        explorer_title = QLabel(QCoreApplication.translate("sidebar", "ФАЙЛЫ"))
        explorer_title.setProperty("role", "section")
        explorer_layout.addWidget(explorer_title)
        file_tree.setMinimumWidth(0)
        explorer_layout.addWidget(file_tree)
        self.stack.addWidget(explorer)

        search = QWidget()
        search_layout = QVBoxLayout(search)
        search_title = QLabel(QCoreApplication.translate("sidebar", "ПОИСК"))
        search_title.setProperty("role", "section")
        search_layout.addWidget(search_title)
        self.search_layout = search_layout
        self.replace_expanded = False
        query_row = QHBoxLayout()
        query_row.setSpacing(4)
        self.replace_toggle = QToolButton()
        self.replace_toggle.setCheckable(True)
        self.replace_toggle.setAutoRaise(True)
        self.replace_toggle.setFixedWidth(22)
        self.replace_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.replace_toggle.setToolTip(QCoreApplication.translate("sidebar", "Раскрыть замену · только {0} текущего мода").format(self.language_labels[1]))
        self.replace_toggle.setAccessibleName(QCoreApplication.translate("sidebar", "Раскрыть замену"))
        query_row.addWidget(self.replace_toggle)
        self.query_box = QLineEdit()
        self.query_box.setPlaceholderText(QCoreApplication.translate("sidebar", "Поиск"))
        self.query_box.setAccessibleName(QCoreApplication.translate("sidebar", "Поисковый запрос"))
        query_row.addWidget(self.query_box, 1)
        search_layout.addLayout(query_row)
        self.replace_controls = QWidget()
        self.replace_controls.setProperty("tooltipPlacement", "bottom")
        self.replace_controls.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        replace_layout = QHBoxLayout(self.replace_controls)
        replace_layout.setContentsMargins(26, 0, 0, 0)
        self.replacement_box = QLineEdit()
        self.replacement_box.setPlaceholderText(QCoreApplication.translate("sidebar", "Заменить на…"))
        self.replacement_box.setAccessibleName(QCoreApplication.translate("sidebar", "Текст замены"))
        replace_layout.addWidget(self.replacement_box)
        search_layout.addWidget(self.replace_controls)
        self.replace_controls.setMaximumHeight(0)
        self.replace_controls.hide()
        self.replace_animation = QPropertyAnimation(self.replace_controls, b"maximumHeight", self)
        self.replace_animation.setDuration(140)
        self.replace_animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.replace_animation.finished.connect(self._finish_replace_animation)
        options_row = QHBoxLayout()
        options_row.setContentsMargins(26, 0, 0, 0)
        options_row.setSpacing(4)
        self.options_stack = QStackedWidget()
        self.options_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.search_options = QWidget()
        self.search_options.setProperty("tooltipPlacement", "bottom")
        options = QBoxLayout(QBoxLayout.Direction.TopToBottom, self.search_options)
        options.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(4)
        self.query_mode = SearchMode()
        self.query_scope = SearchScope()
        control_height = max(self.query_mode.sizeHint().height(), self.query_scope.sizeHint().height())
        self.query_mode.setFixedHeight(control_height)
        self.query_scope.setFixedHeight(control_height)
        options.addWidget(self.query_mode, 1)
        options.addWidget(self.query_scope, 1)
        self.search_options.setMinimumWidth(max(self.query_mode.minimumSizeHint().width(),
                                                self.query_scope.minimumSizeHint().width()))
        self.search_options.installEventFilter(self)
        self.options_stack.addWidget(self.search_options)
        replace_target = QLabel(QCoreApplication.translate("sidebar", "{0} · Мод").format(self.language_labels[1]))
        replace_target.setProperty("role", "muted")
        replace_target.setToolTip(QCoreApplication.translate("sidebar", "Замена в {0} текущего мода, включая непереведённые строки с английским текстом.").format(self.language_labels[1]))
        self.options_stack.addWidget(replace_target)
        options_row.addWidget(self.options_stack, 1)
        self.case_sensitive = QToolButton()
        self.case_sensitive.setText("Aa")
        self.case_sensitive.setCheckable(True)
        self.case_sensitive.setToolTip(QCoreApplication.translate("sidebar", "Учитывать регистр"))
        self.case_sensitive.setAccessibleName(QCoreApplication.translate("sidebar", "Учитывать регистр"))
        self.show_keys = QToolButton()
        self.show_keys.setCheckable(True)
        self.show_keys.setIcon(themed_svg_icon("key.svg", 16, color_role="icon.toolbar"))
        self.show_keys.setIconSize(QSize(16, 16))
        self.show_keys.setToolTip(QCoreApplication.translate("sidebar", "Показывать ключи"))
        self.show_keys.setAccessibleName(self.show_keys.toolTip())
        auxiliary_style = (
            f"QToolButton {{ background: {theme.css('surface.control')}; color: {theme.css('text.primary')}; "
            f"padding: 4px; border: 1px solid {theme.css('border.subtle')}; border-radius: 4px; }}"
            f"QToolButton:hover {{ background: {theme.css('surface.hover')}; border-color: {theme.css('border.hover')}; }}"
            f"QToolButton:focus {{ border-color: {theme.css('border.hover')}; }}"
            f"QToolButton:checked {{ background: {theme.css('surface.selected')}; border-color: {theme.css('border.selector_focus')}; }}"
            f"QToolButton:pressed {{ background: {theme.css('surface.pressed')}; }}")
        for button in (self.case_sensitive, self.show_keys):
            button.setStyleSheet(auxiliary_style)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.ensurePolished()
        auxiliary_size = self.case_sensitive.sizeHint()
        for button in (self.case_sensitive, self.show_keys):
            button.setFixedSize(auxiliary_size)
            options_row.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        search_layout.addLayout(options_row)
        self.search_status = QLabel()
        self.search_status.setWordWrap(True)
        self.search_status.setProperty("role", "muted")
        search_layout.addWidget(self.search_status)
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(300)
        self.search_timer.timeout.connect(self.request_search)
        self.query_box.textChanged.connect(self.schedule_search)
        self.query_mode.changed.connect(self.scope_changed)
        self.query_scope.changed.connect(self.scope_changed)
        self.case_sensitive.toggled.connect(self.schedule_search)
        self.query_box.returnPressed.connect(self.request_search)
        self.replacement_box.returnPressed.connect(self.request_search)
        self.results = SearchResults()
        self.replacement_box.textChanged.connect(
            lambda text: self.results.set_replace_preview(self.replace_expanded, text))
        self.show_keys.toggled.connect(self.results.set_show_keys)
        search_layout.addWidget(self.results)
        self.replace_toggle.toggled.connect(self.set_replace_expanded)
        self.stack.addWidget(search)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("sidebarSplitter")
        self.splitter.setOpaqueResize(False)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self.stack)
        self.splitter.addWidget(workspace)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([self._sidebar_width, 1100])
        self.splitter.splitterMoved.connect(self._remember_width)
        layout.addWidget(self.splitter, 1)
        self._update_buttons()

    def eventFilter(self, watched, event):
        if watched is self.search_options and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            layout = self.search_options.layout()
            width = self.query_mode.minimumSizeHint().width() + self.query_scope.minimumSizeHint().width() + layout.spacing()
            direction = (QBoxLayout.Direction.LeftToRight if self.search_options.width() >= width
                         else QBoxLayout.Direction.TopToBottom)
            if layout.direction() != direction:
                layout.setDirection(direction)
        return super().eventFilter(watched, event)

    def scope_changed(self):
        self.search_timer.stop()
        self.searchChanged.emit()
        self.request_search()

    def schedule_search(self, *args):
        self.search_timer.stop()
        self.searchChanged.emit()
        query = self.query_box.text()
        if query:
            self.search_timer.start()

    def request_search(self):
        self.search_timer.stop()
        if self.replace_expanded:
            self.searchRequested.emit(self.query_box.text(), "ru", "mod")
        else:
            self.searchRequested.emit(self.query_box.text(), self.query_mode.currentData(),
                                      self.query_scope.currentData())

    def set_replace_expanded(self, expanded):
        expanded = bool(expanded)
        if expanded == self.replace_expanded:
            return
        self.replace_expanded = expanded
        self.results.set_replace_preview(expanded, self.replacement_box.text())
        self.replace_toggle.setChecked(expanded)
        self.replace_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.replace_toggle.setToolTip(QCoreApplication.translate("sidebar", "Свернуть замену") if expanded else QCoreApplication.translate("sidebar", "Раскрыть замену · только {0} текущего мода").format(self.language_labels[1]))
        self.options_stack.setCurrentIndex(1 if expanded else 0)
        self.replace_animation.stop()
        height = self.replace_controls.height() if not self.replace_controls.isHidden() else 0
        self.replace_controls.show()
        self.replace_animation.setStartValue(height)
        self.replace_animation.setEndValue(self.replace_controls.sizeHint().height() if expanded else 0)
        self.replace_animation.start()
        self.schedule_search()

    def _finish_replace_animation(self):
        if not self.replace_expanded:
            self.replace_controls.hide()
        else:
            self.replace_controls.setMaximumHeight(16777215)

    def state(self):
        """Return sidebar state without disk access."""
        self._remember_width()
        return {"visible": not self.stack.isHidden(), "page": self.active_page,
                "width": self._sidebar_width, "search_show_keys": self.show_keys.isChecked()}

    def restore_state(self, state):
        self.show_keys.setChecked(state.get("search_show_keys", False))
        self.show_page(state["page"])
        self._sidebar_width = state["width"]
        available = self.splitter.width() - self.splitter.handleWidth()
        self.splitter.setSizes([self._sidebar_width, max(1, available - self._sidebar_width)])
        self.set_sidebar_visible(state["visible"])

    def _remember_width(self, *args):
        if not self.stack.isHidden() and self.splitter.sizes()[0] > 0:
            self._sidebar_width = self.splitter.sizes()[0]

    def _update_buttons(self):
        for page, button in self.buttons.items():
            button.setChecked(page == self.active_page and not self.stack.isHidden())

    def set_sidebar_visible(self, visible):
        if visible == self.stack.isHidden():
            if visible:
                width = self._sidebar_width
                self.stack.show()
                available = self.splitter.width() - self.splitter.handleWidth()
                self.splitter.setSizes([width, max(1, available - width)])
            else:
                self._remember_width()
                self.stack.hide()
        self._update_buttons()

    def toggle(self):
        self.set_sidebar_visible(self.stack.isHidden())

    def show_page(self, page):
        if page not in self.buttons:
            page = "explorer"
        page_index = {"explorer": 0, "search": 1}[page]
        self.active_page = page
        self.stack.setCurrentIndex(page_index)
        self.set_sidebar_visible(True)

    def activate_page(self, page):
        if page == self.active_page and not self.stack.isHidden():
            self.set_sidebar_visible(False)
        else:
            self.show_page(page)
