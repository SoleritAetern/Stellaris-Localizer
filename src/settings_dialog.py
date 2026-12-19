"""Small global Settings form; Cancel leaves preferences untouched."""

from concurrent.futures import ThreadPoolExecutor
import os
import stat
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRectF, Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QAbstractButton, QComboBox, QDialog, QDialogButtonBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QStyle, QStyleOptionComboBox, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QKeySequence, QPainter, QPen

from src.project_dialog import FolderRow, LanguageMenu
from src.mod_discovery import discover_mods
from src.initial_mod_paths import detect_initial_roots
from src.shortcuts import SHORTCUTS, SHORTCUT_LABELS
from src.i18n import current_ui_language
from src.segmented_tabs import SegmentedTabBar
from src import theme
from src.update_ui import UpdateOperationWidget, show_changelog


class _LanguageCombo(QComboBox):
    def __init__(self):
        super().__init__()
        self.setStyleSheet("QComboBox::down-arrow { image: none; }")
        self._menu = LanguageMenu(self)
        for code, name in (("ru", "Русский"), ("en", "English")):
            self.addItem(name, code)
            action = self._menu.addAction(name)
            action.setCheckable(True)
            action.setData(code)
        self._menu.triggered.connect(lambda action: self.setCurrentIndex(self.findData(action.data())))
        self._menu.aboutToHide.connect(super().hidePopup)
        self.setMinimumWidth(max(self.fontMetrics().horizontalAdvance(self.itemText(i))
                                 for i in range(self.count())) + 44)

    def showPopup(self):
        for action in self._menu.actions():
            action.setChecked(action.data() == self.currentData())
        self._menu.setMinimumWidth(self.width())
        self._menu.popup(self.mapToGlobal(QPoint(0, self.height())))

    def hidePopup(self):
        self._menu.hide()
        super().hidePopup()

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter = QPainter(self)
        self.style().drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option, painter, self)
        painter.setPen(self.palette().text().color())
        painter.drawText(self.rect().adjusted(6, 0, -18, 0), Qt.AlignmentFlag.AlignCenter, self.currentText())
        self._menu.draw_arrow(painter)
        painter.end()


class _SettingsSwitch(QAbstractButton):
    """Small native checkable control using the shared theme."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(36, 20)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        active = self.isEnabled() and self.isChecked()
        painter.setPen(QPen(theme.color("border.focus" if self.hasFocus() else "border.subtle"), 1))
        painter.setBrush(theme.color("action.accent" if active else "surface.control"))
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        center = track.right() - track.height() / 2 if self.isChecked() else track.left() + track.height() / 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.color("text.primary" if active else
                                     "text.secondary" if self.isEnabled() else "text.disabled"))
        painter.drawEllipse(QRectF(center - 7, track.center().y() - 7, 14, 14))


class PathHelpLabel(QLabel):
    """Immediate help on the label itself, without a separate help control."""

    def __init__(self, text, explanation):
        super().__init__(text)
        self.setAccessibleDescription(explanation)
        self.setProperty("role", "help")
        self.preview = QLabel(explanation, self, Qt.WindowType.ToolTip)
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setWordWrap(True)
        self.preview.setMargin(8)
        self.preview.setStyleSheet(
            f"background: {theme.css('surface.popover')}; color: {theme.css('text.primary')}; "
            f"border: 1px solid {theme.css('border.subtle')};"
        )
        self.preview.hide()

    def enterEvent(self, event):
        super().enterEvent(event)
        bounds = self.screen().availableGeometry()
        self.preview.setFixedWidth(min(410, bounds.width()))
        self.preview.adjustSize()
        point = self.mapToGlobal(QPoint(0, self.height() + 3))
        if point.y() + self.preview.height() > bounds.bottom():
            point.setY(self.mapToGlobal(QPoint(0, 0)).y() - self.preview.height() - 3)
        point.setX(max(bounds.left(), min(point.x(), bounds.right() - self.preview.width() + 1)))
        point.setY(max(bounds.top(), point.y()))
        self.preview.move(point)
        self.preview.show()

    def event(self, event):
        if event.type() in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.MouseButtonPress):
            preview = getattr(self, "preview", None)
            if preview is not None:
                preview.hide()
        return super().event(event)


def _writable_directory(path):
    if os.name != "nt":
        return os.access(path, os.W_OK | os.X_OK)
    # os.access(W_OK) on Windows does not check the directory ACL. Open the
    # existing directory requesting add-file/add-subdirectory rights instead.
    # OPEN_EXISTING + BACKUP_SEMANTICS creates neither a directory nor a probe file.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                      wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    handle = create(str(path), 0x0002 | 0x0004, 0x1 | 0x2 | 0x4, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        return False
    close(handle)
    return True


def _validation_path(text):
    text = text.strip()
    if not text or any(ord(char) < 32 for char in text):
        raise ValueError("Empty or invalid path")
    path = Path(text).expanduser()
    if os.name == "nt":
        parts = path.parts[1:] if path.anchor else path.parts
        if any(any(char in '<>:"|?*' for char in part)
               or part.endswith((" ", ".")) and part not in (".", "..")
               or Path(part).is_reserved() for part in parts):
            raise ValueError("Invalid Windows path")
    return path.resolve()


def _failure(kind):
    return {"projects": QCoreApplication.translate("settings_dialog", "! Папка недоступна"),
            "mods": QCoreApplication.translate("settings_dialog", "! Папка ваших модов не найдена или недоступна"),
            "workshop": QCoreApplication.translate("settings_dialog", "! Папка Workshop не найдена или недоступна"),
            "game": QCoreApplication.translate("settings_dialog", "! Это не корневая папка Stellaris")}[kind]


def path_status(kind, text):
    """Read-only advisory validation; never creates folders or probe files."""
    if not text.strip() and kind in ("mods", "workshop", "game"):
        return QCoreApplication.translate("settings_dialog", "Путь не указан"), "neutral"
    failure = _failure(kind)
    try:
        path = _validation_path(text)
        if kind == "projects":
            ancestor = path
            while True:
                try:
                    info = ancestor.stat()
                    break
                except FileNotFoundError:
                    if ancestor.parent == ancestor:
                        return failure, "warning"
                    ancestor = ancestor.parent
            if not stat.S_ISDIR(info.st_mode) or not _writable_directory(ancestor):
                return failure, "warning"
            if ancestor == path:
                return QCoreApplication.translate("settings_dialog", "✓ Папка доступна"), "success"
            return QCoreApplication.translate("settings_dialog", "Папка будет создана при необходимости"), "neutral"
        if kind in ("mods", "workshop"):
            if not path.is_dir():
                return failure, "warning"
            count = len(discover_mods(path, workshop=kind == "workshop"))
            if not count:
                return QCoreApplication.translate("settings_dialog", "! Папка существует, но подходящие моды не найдены"), "warning"
            message = (QCoreApplication.translate("settings_dialog", "✓ Папка модов найдена · модов: {0}") if kind == "mods"
                       else QCoreApplication.translate("settings_dialog", "✓ Папка Workshop найдена · модов: {0}"))
            return message.format(count), "success"
        if path.name.casefold() == "localisation" and path.is_dir():
            return QCoreApplication.translate("settings_dialog", "! Выберите корневую папку Stellaris уровнем выше"), "warning"
        if (path / "stellaris.exe").is_file() and (path / "localisation").is_dir():
            return QCoreApplication.translate("settings_dialog", "✓ Stellaris найдена · localisation найдена"), "success"
    except (OSError, ValueError, RuntimeError):
        # Invalid/inaccessible paths (including symlink loops) are advisory.
        pass
    return failure, "warning"


class _FolderChecks:
    """Session cache and bounded jobs, owned exclusively by the GUI thread."""

    def __init__(self):
        self.cache = {}
        self.active = {}
        self.pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="settings-path")

    def submit(self, kind, work, args):
        # Four fields and Save each have room for a replacement while old I/O is stuck.
        jobs = self.active.setdefault(kind, [])
        jobs[:] = [job for job in jobs if not job.done()]
        if len(jobs) >= 2:
            return None
        job = self.pool.submit(work, *args)
        jobs.append(job)
        return job


def _find_root(kind, documents, mods, game):
    local, workshop = detect_initial_roots(documents, mods, game,
                                           find_local=kind == "mods", find_workshop=kind == "workshop")
    return local if kind == "mods" else workshop


def _paths_for_save(projects, mods, game, workshop):
    paths = [path.expanduser().resolve() if path is not None else None for path in (projects, mods, game)]
    if paths[0].exists() and not paths[0].is_dir():
        raise ValueError(QCoreApplication.translate("settings_dialog", "Путь должен указывать на папку: {0}").format(paths[0]))
    return (*paths, workshop.expanduser().resolve() if workshop is not None else None)


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None, *, first_run=False, updates=None):
        super().__init__(parent)
        self.settings = settings
        app = QCoreApplication.instance()
        if not hasattr(app, "_settings_folder_checks"):
            app._settings_folder_checks = _FolderChecks()
        self._checks = app._settings_folder_checks
        self._pending = {}
        self._running = {}
        self._poll = QTimer(self)
        self._poll.setInterval(30)
        self._poll.timeout.connect(self._collect_checks)
        self._updates = updates
        self._update_connections = []
        self._changes_requested = False
        self.setWindowTitle(QCoreApplication.translate("settings_dialog", "Первоначальная настройка") if first_run else QCoreApplication.translate("settings_dialog", "Настройки"))
        self.setObjectName("settingsDialog")
        self.setStyleSheet(f"""
            QTabWidget#settingsTabs::pane {{ border:none; background:transparent; }}
            QTabWidget#settingsTabs::tab-bar {{ alignment:left; }}
            QFrame#settingsSection {{ background:{theme.css('surface.sidebar')};
                border:1px solid {theme.css('border.subtle')}; border-radius:6px; }}
            QLabel#settingsSectionHeading {{ color:{theme.css('text.primary')};
                font-size:15px; font-weight:600; padding:0; }}
            QLabel#settingsAppName {{ color:{theme.css('text.primary')}; font-size:14px; font-weight:600; }}
            QLabel#settingsVersion, QLabel#settingsDescription {{ color:{theme.css('text.secondary')};
                font-size:11px; font-weight:400; }}
            QFrame#settingsSection QPushButton[role="secondary"]:disabled {{
                color:{theme.css('text.disabled')}; background:{theme.css('surface.control')};
                border:1px solid {theme.css('border.subtle')}; }}
            QFrame#settingsFooter QPushButton {{ min-width:84px; padding:6px 14px;
                border:1px solid {theme.css('border.hover')}; }}
            QFrame#settingsFooter QPushButton:focus {{ border-color:{theme.css('border.focus')}; }}
        """)
        self.resize(700, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("settingsTabs")
        self.tabs.setTabBar(SegmentedTabBar(self.tabs, object_name="settingsCategories", animated=True))
        self.tabs.setDocumentMode(False)
        layout.addWidget(self.tabs, 1)
        paths_page = QWidget()
        paths_layout = QVBoxLayout(paths_page)
        paths_layout.setContentsMargins(0, 8, 0, 0)
        paths_layout.setSpacing(10)
        self.tabs.addTab(paths_page, QCoreApplication.translate("settings_dialog", "Пути"))
        if first_run:
            introduction = QLabel(QCoreApplication.translate("settings_dialog", "Укажите основные папки. Их можно изменить позже в настройках."))
            introduction.setWordWrap(True)
            introduction.setProperty("role", "muted")
            paths_layout.addWidget(introduction)
        self.projects = FolderRow(compound=True)
        self.projects.set_path(settings.projects_directory)
        self.mods = FolderRow(compound=True)
        self.mods.set_path(settings.mods_directory)
        self.workshop = FolderRow(compound=True)
        self.workshop.set_path(settings.workshop_directory)
        self.game = FolderRow(QCoreApplication.translate("settings_dialog", "Корневая папка установленной Stellaris"), compound=True)
        self.game.set_path(settings.game_directory)
        self.status_labels = {}
        self.auto_find_buttons = {}
        self.status_rows = {}
        fields = (
            ("projects", self.projects, QCoreApplication.translate("settings_dialog", "Папка проектов по умолчанию"),
             QCoreApplication.translate("settings_dialog", "Здесь Stellaris Localizer будет создавать новые проекты.\nИзменение папки не перемещает существующие проекты.")),
            ("mods", self.mods, QCoreApplication.translate("settings_dialog", "Папка ваших модов"),
             QCoreApplication.translate("settings_dialog", "Папка с вашими локальными модами и переводами Stellaris.\nОбычно: Документы\\Paradox Interactive\\Stellaris\\mod")),
            ("workshop", self.workshop, QCoreApplication.translate("settings_dialog", "Папка модов Steam Workshop"),
             QCoreApplication.translate("settings_dialog", "Папка с модами Stellaris, установленными через Steam Workshop.\nОбычно: steamapps\\workshop\\content\\281990")),
            ("game", self.game, QCoreApplication.translate("settings_dialog", "Папка установленной игры"),
             QCoreApplication.translate("settings_dialog", "Корневая папка установленной Stellaris.\nОбычно: steamapps\\common\\Stellaris")),
        )
        for kind, row, title, explanation in fields:
            group = QVBoxLayout()
            group.setSpacing(3)
            label = PathHelpLabel(title, explanation)
            label.setBuddy(row.line_edit)
            group.addWidget(label, 0, Qt.AlignmentFlag.AlignLeft)
            group.addWidget(row)
            status = QLabel()
            status.setTextFormat(Qt.TextFormat.PlainText)
            status.setWordWrap(True)
            font = status.font()
            font.setPointSizeF(max(8.0, font.pointSizeF() - 1))
            status.setFont(font)
            self.status_labels[kind] = status
            if kind in ("mods", "workshop"):
                status_row = QHBoxLayout()
                status_row.setContentsMargins(0, 0, 0, 0)
                status_row.setSpacing(3)
                status_row.addWidget(status)
                find = QToolButton()
                find.setText(QCoreApplication.translate("settings_dialog", "Найти автоматически"))
                find.setFont(font)
                find.setAutoRaise(True)
                find.setCursor(Qt.CursorShape.PointingHandCursor)
                find.setStyleSheet(
                    f"QToolButton {{ color: {theme.css('action.accent')}; background: transparent; "
                    "border: 1px solid transparent; padding: 0px 2px; }"
                    f"QToolButton:hover {{ color: {theme.css('text.primary')}; background: {theme.css('surface.hover')}; }}"
                    f"QToolButton:pressed {{ background: {theme.css('surface.pressed')}; }}"
                    f"QToolButton:focus {{ border-bottom-color: {theme.css('border.focus')}; }}"
                )
                find.clicked.connect(lambda checked=False, kind=kind: self._find_mod_root(kind))
                self.auto_find_buttons[kind] = find
                status_row.addWidget(find)
                status_row.addStretch()
                self.status_rows[kind] = status_row
                group.addLayout(status_row)
            else:
                group.addWidget(status)
            paths_layout.addLayout(group)
            row.line_edit.textChanged.connect(lambda text, kind=kind: self._validate(kind, text))
            self._validate(kind, row.line_edit.text(), initial=True)
        paths_layout.addStretch()
        help_hint = QLabel(QCoreApplication.translate("settings_dialog", "Для справки наведите курсор на подсвеченные названия полей."))
        help_hint.setWordWrap(True)
        help_hint.setProperty("role", "muted")
        paths_layout.addWidget(help_hint)
        shortcuts_page = QWidget()
        shortcuts_layout = QVBoxLayout(shortcuts_page)
        shortcuts_layout.setContentsMargins(0, 8, 0, 0)
        self.tabs.addTab(shortcuts_page, QCoreApplication.translate("settings_dialog", "Горячие клавиши"))
        shortcuts = QGridLayout()
        shortcuts.setVerticalSpacing(2)
        shortcuts.setHorizontalSpacing(16)
        shortcuts.setColumnStretch(0, 1)
        for row, (key, title) in enumerate(SHORTCUT_LABELS):
            label = QLabel(QCoreApplication.translate("shortcuts", title))
            label.setProperty("role", "muted")
            value = QLabel(QKeySequence(SHORTCUTS[key]).toString(QKeySequence.SequenceFormat.NativeText))
            value.setProperty("role", "muted")
            shortcuts.addWidget(label, row, 0)
            shortcuts.addWidget(value, row, 1, Qt.AlignmentFlag.AlignRight)
        shortcuts_layout.addLayout(shortcuts)
        shortcuts_layout.addStretch()
        application_page = QWidget()
        application_layout = QVBoxLayout(application_page)
        application_layout.setContentsMargins(0, 12, 0, 0)
        application_layout.setSpacing(10)
        self.tabs.addTab(application_page, self.tr("Приложение"))
        language_heading = QLabel(self.tr("Язык"))
        language_heading.setProperty("role", "section")
        language_heading.setObjectName("settingsSectionHeading")
        application_layout.addWidget(language_heading)
        language_section = QFrame()
        language_section.setObjectName("settingsSection")
        language_row = QGridLayout(language_section)
        language_row.setContentsMargins(12, 10, 12, 10)
        language_row.setHorizontalSpacing(16)
        language_row.setVerticalSpacing(6)
        language_label = QLabel(self.tr("Язык интерфейса"))
        self.language_combo = _LanguageCombo()
        self.language_combo.setCurrentIndex(self.language_combo.findData(settings.ui_language))
        language_label.setBuddy(self.language_combo)
        self.language_combo.setAccessibleName(language_label.text())
        language_row.addWidget(language_label, 0, 0)
        language_row.addWidget(self.language_combo, 0, 1)
        language_row.setColumnStretch(0, 1)
        self.language_restart_hint = QLabel(self.tr("Изменение вступит в силу после перезапуска."))
        self.language_restart_hint.setProperty("role", "muted")
        self.language_restart_hint.setWordWrap(True)
        language_row.addWidget(self.language_restart_hint, 1, 0, 1, 2)
        application_layout.addWidget(language_section)
        updates_heading = QLabel(self.tr("Обновление"))
        updates_heading.setProperty("role", "section")
        updates_heading.setObjectName("settingsSectionHeading")
        application_layout.addWidget(updates_heading)
        updates_section = QFrame()
        updates_section.setObjectName("settingsSection")
        updates_section.setMinimumHeight(64)
        version_row = QHBoxLayout(updates_section)
        version_row.setContentsMargins(12, 10, 12, 10)
        version_row.setSpacing(16)
        self.update_operation = UpdateOperationWidget(updates_section)
        self.version_label = self.update_operation.versions
        self.version_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.check_updates_button = self.update_operation.download
        self.changes_button = QPushButton(self.tr("Изменения"))
        for button in (self.check_updates_button, self.changes_button):
            button.setProperty("role", "secondary")
            button.setEnabled(updates is not None)
        self.update_operation.actions.addWidget(self.changes_button)
        version_row.addWidget(self.update_operation)
        application_layout.addWidget(updates_section)
        self.update_result_label = self.update_operation.status
        if updates is not None:
            self.update_operation.bind(updates)
        else:
            self.update_operation.show()
            self.update_operation.status.hide()
            self.update_operation.progress.hide()
        automatic_section = QFrame()
        automatic_section.setObjectName("settingsSection")
        automatic_section.setMinimumHeight(72)
        automatic_row = QHBoxLayout(automatic_section)
        automatic_row.setContentsMargins(12, 12, 12, 12)
        automatic_row.setSpacing(16)
        automatic_text = QVBoxLayout()
        automatic_text.setContentsMargins(0, 0, 0, 0)
        automatic_text.setSpacing(3)
        automatic_text.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        automatic_title = QLabel(self.tr("Проверять обновления автоматически"))
        automatic_title.setWordWrap(True)
        automatic_text.addWidget(automatic_title)
        automatic_description = QLabel(self.tr("Проверять обновления при запуске приложения"))
        automatic_description.setObjectName("settingsDescription")
        automatic_description.setWordWrap(True)
        automatic_text.addWidget(automatic_description)
        automatic_row.addLayout(automatic_text, 1)
        automatic_controls = QHBoxLayout()
        automatic_controls.setContentsMargins(0, 0, 0, 0)
        automatic_controls.setSpacing(8)
        self.update_state_label = QLabel()
        self.update_state_label.setProperty("role", "muted")
        automatic_controls.addWidget(self.update_state_label)
        self.auto_updates = _SettingsSwitch()
        self.auto_updates.setAccessibleName(automatic_title.text())
        self.auto_updates.setAccessibleDescription(automatic_description.text())
        self.auto_updates.setChecked(settings.auto_check_updates)
        self.auto_updates.toggled.connect(self._update_automatic_label)
        self._update_automatic_label(self.auto_updates.isChecked())
        automatic_controls.addWidget(self.auto_updates)
        automatic_row.addLayout(automatic_controls)
        application_layout.addWidget(automatic_section)
        application_layout.addStretch()
        self.language_combo.currentIndexChanged.connect(self._update_language_hint)
        self._update_language_hint()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(QCoreApplication.translate("settings_dialog", "Продолжить") if first_run else QCoreApplication.translate("settings_dialog", "Сохранить"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(QCoreApplication.translate("settings_dialog", "Отмена"))
        buttons.button(QDialogButtonBox.StandardButton.Save).setProperty("role", "primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setProperty("role", "secondary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        footer = QFrame()
        footer.setObjectName("settingsFooter")
        footer.setProperty("role", "dialogFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(0, 10, 0, 0)
        footer_layout.addWidget(buttons, 1, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(footer)
        self.ensurePolished()
        theme.align_form_controls(tuple(row.control for row in (self.projects, self.mods, self.workshop, self.game)))
        theme.align_form_controls((self.language_combo, self.check_updates_button, self.changes_button))
        theme.align_form_controls((), buttons=(buttons.button(QDialogButtonBox.StandardButton.Save),
                                              buttons.button(QDialogButtonBox.StandardButton.Cancel)))

        if updates is not None:
            service = updates.service
            self.changes_button.clicked.connect(self._show_changes)
            self._update_connections = [service.checkingChanged.connect(self._update_checking),
                                        service.finished.connect(self._update_finished)]
            self.finished.connect(self._disconnect_updates)
            if service.is_checking:
                self._update_checking(True)
            elif service.last_result is not None:
                self._update_finished(service.last_result)

    @Slot(bool)
    def _update_automatic_label(self, checked):
        self.update_state_label.setText(self.tr("Вкл.") if checked else self.tr("Выкл."))

    @Slot(bool)
    def _update_checking(self, checking):
        self.update_operation.refresh()

    @Slot()
    def _check_updates(self):
        self._update_checking(True)
        if not self._updates.request_check():
            self._changes_requested = False
            self._update_checking(False)
            self.update_operation.show_check_error()

    @Slot()
    def _show_changes(self):
        service = self._updates.service
        if self._updates.preparation.busy or self._updates.preparation.prepared is not None:
            show_changelog(self._updates.preparation.result, self)
        elif service.last_result is not None and not service.is_checking:
            show_changelog(service.last_result, self)
        else:
            self._changes_requested = True
            self._check_updates()

    @Slot(object)
    def _update_finished(self, result):
        self._update_checking(False)
        requested, self._changes_requested = self._changes_requested, False
        if requested and self.isVisible():
            show_changelog(result, self)

    @Slot(int)
    def _disconnect_updates(self, result):
        self.update_operation.unbind()
        self._changes_requested = False
        for connection in self._update_connections:
            QObject.disconnect(connection)
        self._update_connections.clear()

    def _update_language_hint(self):
        self.language_restart_hint.setVisible(self.language_combo.currentData() != current_ui_language())

    def showEvent(self, event):
        super().showEvent(event)
        # A hidden dialog can be shown again after its old requests were discarded.
        for kind in self.status_labels:
            if kind not in self._pending and kind not in self._running:
                text = getattr(self, kind).line_edit.text()
                if text.strip():
                    self._validate(kind, text, initial=True)
        if self._pending:
            self._poll.start()

    def hideEvent(self, event):
        self._poll.stop()
        self._pending.clear()
        self._running.clear()
        super().hideEvent(event)

    def _queue(self, kind, work, *args, delay=0):
        self._running.pop(kind, None)
        self._pending[kind] = (monotonic() + delay, work, args)
        if self.isVisible() and not self._poll.isActive():
            self._poll.start()

    def _collect_checks(self):
        for kind, (due, work, args) in list(self._pending.items()):
            if monotonic() >= due:
                job = self._checks.submit(kind, work, args)
                if job is not None:
                    del self._pending[kind]
                    self._running[kind] = (job, work, args)
        for kind in list(self._running):
            task = self._running.get(kind)
            if task is None or not task[0].done():
                continue
            job, work, args = self._running.pop(kind)
            if kind == "save":
                self._finish_save(job)
                return
            row = getattr(self, kind)
            if work is _find_root:
                if row.line_edit.text().strip():
                    continue
                if args[2:] != (self.mods.path(), self.game.path()):
                    self._validate(kind, row.line_edit.text())
                    continue
                path = None if job.exception() else job.result()
                if path is not None:
                    row.set_path(path)
                else:
                    self.status_labels[kind].setText(
                        QCoreApplication.translate("settings_dialog", "Не удалось найти папку автоматически.") + " ·")
            elif row.line_edit.text() == args[1]:
                result = (_failure(kind), "warning") if job.exception() else job.result()
                self._checks.cache[kind] = (args[1], result)
                self._render_status(kind, args[1], *result)
        if not self._pending and not self._running:
            self._poll.stop()

    def _validate(self, kind, text, *, initial=False):
        self._pending.pop("save", None)
        self._running.pop("save", None)
        if not text.strip():
            self._pending.pop(kind, None)
            self._running.pop(kind, None)
            result = ((_failure(kind), "warning") if kind == "projects" else
                      (QCoreApplication.translate("settings_dialog", "Путь не указан"), "neutral"))
        else:
            cached = self._checks.cache.get(kind)
            result = (cached[1] if cached and cached[0] == text else
                      (QCoreApplication.translate("settings_dialog", "Проверка папки…"), "neutral"))
            self._queue(kind, path_status, kind, text, delay=0 if initial else .2)
        self._render_status(kind, text, *result)

    def _render_status(self, kind, text, message, state):
        if kind in self.auto_find_buttons:
            empty = not text.strip()
            self.auto_find_buttons[kind].setVisible(empty)
            self.status_rows[kind].setStretch(0, 0 if empty else 1)
            self.status_rows[kind].setStretch(2, 1 if empty else 0)
            self.status_labels[kind].setWordWrap(not empty)
            if empty:
                message = QCoreApplication.translate("settings_dialog", "Путь не указан") + " ·"
        status = self.status_labels[kind]
        color = {"success": theme.css('status.ready'), "neutral": theme.css('text.secondary'),
                 "warning": theme.css("status.warning_text")}[state]
        status.setStyleSheet(f"color: {color};")
        status.setText(message)

    def _find_mod_root(self, kind):
        row = self.mods if kind == "mods" else self.workshop
        if row.line_edit.text().strip():
            return
        self.status_labels[kind].setText(QCoreApplication.translate("settings_dialog", "Проверка папки…") + " ·")
        self._queue(kind, _find_root, kind, self.settings.documents(), self.mods.path(), self.game.path())

    def accept(self):
        if "save" in self._pending or "save" in self._running:
            return
        projects = self.projects.path()
        if projects is None:
            QMessageBox.warning(self, QCoreApplication.translate("settings_dialog", "Не удалось сохранить настройки"),
                                QCoreApplication.translate("settings_dialog", "Укажите папку проектов по умолчанию."))
            return
        self._queue("save", _paths_for_save, projects, self.mods.path(), self.game.path(), self.workshop.path())

    def _finish_save(self, job):
        try:
            projects, mods, game, workshop = job.result()
            self.settings.save(projects, mods, game, self.settings.view_mode, workshop=workshop,
                               ui_language=self.language_combo.currentData(),
                               auto_check_updates=self.auto_updates.isChecked())
        except (OSError, ValueError, RuntimeError) as error:
            QMessageBox.warning(self, QCoreApplication.translate("settings_dialog", "Не удалось сохранить настройки"), str(error))
            return
        super().accept()
