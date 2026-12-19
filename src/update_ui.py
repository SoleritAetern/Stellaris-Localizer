"""Localized update presentation. Release Markdown cannot load any resources."""

from PySide6.QtCore import QByteArray, QCoreApplication, QEvent, QLocale, QObject, QPoint, QRectF, QSize, Qt, QTimer, Signal, Slot, QT_TRANSLATE_NOOP
from PySide6.QtGui import QIcon, QPainter, QPixmap, QTextDocument
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QStatusBar, QTextBrowser, QVBoxLayout, QWidget
from shiboken6 import isValid

from . import theme
from . import app_info
from .i18n import current_ui_language
from .icons import paint_warning
from .resources import themed_svg_icon
from .update_releases import UpdateStatus
from .update_download import DownloadState


_ERROR_MESSAGES = {
    "network_error": QT_TRANSLATE_NOOP("updates", "Нет соединения с сервером обновлений. Проверьте подключение к интернету."),
    "dns_error": QT_TRANSLATE_NOOP("updates", "Не удалось найти сервер обновлений. Проверьте подключение к интернету."),
    "request_timeout": QT_TRANSLATE_NOOP("updates", "Сервер обновлений не ответил вовремя. Повторите проверку позже."),
    "deadline_exceeded": QT_TRANSLATE_NOOP("updates", "Сервер обновлений не ответил вовремя. Повторите проверку позже."),
    "tls_error": QT_TRANSLATE_NOOP("updates", "Не удалось установить защищённое соединение с сервером обновлений."),
    "unsafe_redirect": QT_TRANSLATE_NOOP("updates", "Не удалось установить защищённое соединение с сервером обновлений."),
    "rate_limited": QT_TRANSLATE_NOOP("updates", "GitHub временно ограничил число запросов. Повторите проверку позже."),
    "http_error": QT_TRANSLATE_NOOP("updates", "Сервер обновлений временно недоступен. Повторите проверку позже."),
    "invalid_json": QT_TRANSLATE_NOOP("updates", "Не удалось прочитать сведения о выпусках. Повторите проверку позже."),
    "invalid_response": QT_TRANSLATE_NOOP("updates", "Не удалось прочитать сведения о выпусках. Повторите проверку позже."),
    "response_too_large": QT_TRANSLATE_NOOP("updates", "Не удалось получить полный список выпусков."),
    "invalid_pagination": QT_TRANSLATE_NOOP("updates", "Не удалось получить полный список выпусков."),
    "pagination_limit": QT_TRANSLATE_NOOP("updates", "Не удалось получить полный список выпусков."),
}


def update_result_message(result):
    """Only structured status/codes cross into UI; never show diagnostic.detail."""
    if result.status == UpdateStatus.AVAILABLE:
        return QCoreApplication.translate("updates", "Доступна версия v{0}. Установлена v{1}.").format(
            result.update.version, result.current_version)
    if result.status == UpdateStatus.UP_TO_DATE:
        if result.reason == "no_releases":
            return QCoreApplication.translate("updates", "Опубликованные выпуски не найдены.")
        return ""
    if result.status == UpdateStatus.NO_COMPATIBLE_UPDATE:
        return QCoreApplication.translate("updates", "Новые выпуски есть, но совместимая сборка для Windows x64 пока недоступна.")
    if result.status == UpdateStatus.CANCELLED:
        return QCoreApplication.translate("updates", "Проверка обновлений отменена.")
    code = result.diagnostic.code if result.diagnostic is not None else ""
    source = _ERROR_MESSAGES.get(code)
    if source is not None:
        return QCoreApplication.translate("updates", source)
    return QCoreApplication.translate("updates", "Не удалось проверить наличие обновлений. Повторите проверку позже.")


def installed_version_text(result, *, checking=False):
    text = app_info.display_version()
    if checking or result is None or result.diagnostic is not None:
        return text
    if result.update is not None and result.update.version > result.current_version:
        return text + QCoreApplication.translate("updates", " (Доступно обновление)")
    if (result.status == UpdateStatus.UP_TO_DATE and result.releases
            and max(release.version for release in result.releases) == result.current_version):
        return text + QCoreApplication.translate("updates", " (Последняя)")
    return text


def download_progress_text(view):
    if view.state != DownloadState.DOWNLOADING or view.total <= 0:
        return ""
    locale = QLocale("en_US" if current_ui_language() == "en" else "ru_RU")
    def megabytes(value):
        return locale.toString(value / 1_000_000, "f", 1).rstrip("0").rstrip(locale.decimalPoint())
    return QCoreApplication.translate("updates", "{0} из {1} МБ").format(
        megabytes(view.received), megabytes(view.total))


def changelog_content(result):
    """Render the selected release interval; errors never display partial or stale notes."""
    if result is None or result.status in (UpdateStatus.ERROR, UpdateStatus.CANCELLED):
        return "", QCoreApplication.translate("updates", "Сведения об изменениях недоступны. Выполните проверку ещё раз.")
    releases = result.changelog if result.update is not None else (
        (result.installed_release,) if result.installed_release is not None else ())
    if not releases:
        return "", QCoreApplication.translate("updates", "Для версии v{0} сведения об изменениях пока отсутствуют.").format(result.current_version)
    sections = []
    for release in releases:
        body = release.body.strip() or QCoreApplication.translate("updates", "Описание изменений отсутствует.")
        sections.append(f"## v{release.version}\n\n{body}")
    return "\n\n---\n\n".join(sections), ""


class _ReleaseNotesDocument(QTextDocument):
    def loadResource(self, resource_type, name):
        # A valid empty QByteArray also prevents falling back to a global
        # resource provider. Never delegate to QTextBrowser or local files.
        return QByteArray()


class ChangelogDialog(QDialog):
    def __init__(self, result, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(self.tr("Изменения"))
        self.resize(640, 480)
        self.setMinimumSize(360, 260)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        self.browser = QTextBrowser()
        self.browser.setProperty("role", "documentation")
        self.browser.setFrameShape(QFrame.Shape.NoFrame)
        self.browser.setAccessibleName(self.tr("Изменения"))
        self.browser.setOpenLinks(False)
        self.browser.setOpenExternalLinks(False)
        document = _ReleaseNotesDocument(self.browser)
        document.setDocumentMargin(12)
        document.setDefaultFont(self.font())
        document.setDefaultStyleSheet(
            f"a {{ color: {theme.css('action.accent')}; }} "
            f"code, pre {{ background-color: {theme.css('surface.control')}; font-family: Consolas; }}")
        self.browser.setDocument(document)
        layout.addWidget(self.browser, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(self.tr("Закрыть"))
        buttons.button(QDialogButtonBox.StandardButton.Close).setProperty("role", "secondary")
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self.set_result(result)

    def set_result(self, result):
        markdown, neutral = changelog_content(result)
        if markdown:
            self.browser.document().setMarkdown(markdown, QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                                                 | QTextDocument.MarkdownFeature.MarkdownNoHTML)
        else:
            self.browser.setPlainText(neutral)
        self.browser.verticalScrollBar().setValue(0)


def show_changelog(result, parent):
    dialog = getattr(parent, "_update_changelog_dialog", None)
    if dialog is None or not isValid(dialog):
        dialog = ChangelogDialog(result, parent)
        parent._update_changelog_dialog = dialog
    else:
        dialog.set_result(result)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()


_PREPARATION_MESSAGES = {
    DownloadState.FETCHING_MANIFEST: QT_TRANSLATE_NOOP("updates", "Получение сведений об обновлении…"),
    DownloadState.VERIFYING_MANIFEST: QT_TRANSLATE_NOOP("updates", "Проверка подлинности…"),
    DownloadState.DOWNLOADING: QT_TRANSLATE_NOOP("updates", "Скачивание обновления…"),
    DownloadState.VERIFYING_ARCHIVE: QT_TRANSLATE_NOOP("updates", "Проверка целостности…"),
    DownloadState.READY: QT_TRANSLATE_NOOP("updates", "Обновление скачано"),
    DownloadState.CANCELLED: QT_TRANSLATE_NOOP("updates", "Подготовка обновления отменена."),
}


def preparation_error_message(diagnostic):
    """Convert structured diagnostics only; filesystem paths/exceptions stay private."""
    code = diagnostic.code if diagnostic is not None else ""
    if code == "active_project":
        return QCoreApplication.translate("updates", "Завершите работу с проектом и вернитесь в стартовое окно для установки обновления.")
    if code in {"critical_operation", "helpers_running"}:
        return QCoreApplication.translate("updates", "Дождитесь завершения текущей операции, затем повторите попытку.")
    if code == "development_mode":
        return QCoreApplication.translate("updates", "Установка обновлений доступна только в собранном приложении.")
    if code == "unsupported_launch_directory":
        return QCoreApplication.translate("updates", "Текущая папка не поддерживает автоматический перезапуск. Установка отложена.")
    if code == "other_instances":
        return QCoreApplication.translate("updates", "Открыты другие экземпляры приложения. Обновление отложено.")
    if code == "update_in_progress":
        return QCoreApplication.translate("updates", "Обновление уже выполняется. Дождитесь его завершения и повторите попытку.")
    if code == "synchronization_busy":
        return QCoreApplication.translate("updates", "Другая операция ещё выполняется. Дождитесь её завершения и повторите попытку.")
    if code in {"installation_not_writable", "installation_read_only"}:
        return QCoreApplication.translate("updates", "Недостаточно прав для изменения файлов приложения. Установка отложена.")
    if code in {"program_inventory_missing", "invalid_program_inventory"}:
        return QCoreApplication.translate("updates", "Не удалось подтвердить состав программных файлов. Установка остановлена.")
    if code == "unknown_program_data":
        return QCoreApplication.translate("updates", "Обнаружены неизвестные программные файлы. Установка остановлена, файлы сохранены.")
    if code == "updater_missing":
        return QCoreApplication.translate("updates", "Не найден компонент установки обновлений. Установка остановлена.")
    if code in _ERROR_MESSAGES:
        return QCoreApplication.translate("updates", _ERROR_MESSAGES[code])
    if code in {"invalid_signature", "trusted_key_missing", "invalid_trusted_key", "verification_unavailable"}:
        return QCoreApplication.translate("updates", "Не удалось подтвердить подлинность обновления. Подготовка остановлена.")
    if code in {"hash_mismatch", "size_mismatch", "archive_changed"}:
        return QCoreApplication.translate("updates", "Архив повреждён или изменён. Повторите скачивание.")
    if code == "prepared_files_busy":
        return QCoreApplication.translate("updates", "Файлы обновления заняты. Установка отложена.")
    if code == "prepared_content_changed":
        return QCoreApplication.translate("updates", "Подготовленные файлы изменились. Установка остановлена. Повторите попытку.")
    if code == "insufficient_space":
        return QCoreApplication.translate("updates", "Недостаточно места на диске. Освободите место и повторите попытку.")
    if code in {"unsafe_url", "invalid_release", "invalid_manifest", "incompatible_manifest", "manifest_size",
                "release_mismatch", "size_limit"}:
        return QCoreApplication.translate("updates", "Данные выпуска не подходят для обновления. Проверьте наличие обновлений ещё раз.")
    if code in {"storage_unavailable", "storage_write", "storage_io", "storage_in_use", "unsafe_storage", "archive_io"}:
        return QCoreApplication.translate("updates", "Не удалось сохранить файлы обновления. Проверьте доступ к диску и повторите попытку.")
    if code in {"service_busy", "preparation_unavailable"}:
        return QCoreApplication.translate("updates", "Подготовка обновления сейчас недоступна. Повторите попытку позже.")
    return QCoreApplication.translate("updates", "Не удалось безопасно подготовить обновление. Повторите попытку или проверьте наличие нового выпуска.")


_PHASE_MESSAGES = {
    "checking": QT_TRANSLATE_NOOP("updates", "Проверка обновлений…"),
    "offline": QT_TRANSLATE_NOOP("updates", "Сервер обновлений недоступен."),
    "handoff": QT_TRANSLATE_NOOP("updates", "Подготовка установки…"),
    "installing": QT_TRANSLATE_NOOP("updates", "Установка обновления…"),
    "confirming": QT_TRANSLATE_NOOP("updates", "Завершение обновления…"),
    "updated": QT_TRANSLATE_NOOP("updates", "Приложение успешно обновлено."),
    "restored": QT_TRANSLATE_NOOP("updates", "Обновление не удалось. Предыдущая версия восстановлена."),
}


def operation_message(view):
    if view.cleaning:
        return QCoreApplication.translate("updates", "Очистка временных файлов…")
    if view.cancelling:
        return QCoreApplication.translate("updates", "Отмена подготовки…")
    if view.blocked in ("active_project", "consent_required"):
        return QCoreApplication.translate("updates", "Обновление отложено, пока открыт проект. Изменения сохранены в текущем сеансе.")
    if view.blocked:
        return QCoreApplication.translate("updates", "Дождитесь завершения текущей операции, затем повторите попытку.")
    if view.phase in _PHASE_MESSAGES:
        return QCoreApplication.translate("updates", _PHASE_MESSAGES[view.phase])
    if view.state == DownloadState.ERROR:
        return preparation_error_message(view.diagnostic)
    source = _PREPARATION_MESSAGES.get(view.state, "")
    return QCoreApplication.translate("updates", source) if source else ""


class UpdateOperationWidget(QWidget):
    """Shared session view for the settings card and compact notice."""
    def __init__(self, parent=None, *, show_versions=True, compact=False):
        super().__init__(parent)
        self._session = None
        self._connections = []
        self._compact = compact
        self._message = ""
        self._error_detail = ""
        self._width_message = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4 if compact else 7)
        self.versions = QLabel(self)
        self.status = QLabel(self)
        for label in (self.versions, self.status):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(False)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(6)
        self.download = QPushButton(self.tr("Обновить"))
        self.cancel = QPushButton(self.tr("Отмена") if compact else self.tr("Отменить"))
        for button in (self.download, self.cancel):
            button.setAutoDefault(False)
            button.setDefault(False)
        self.cancel.setProperty("role", "secondary")
        self.actions.addWidget(self.download)
        if compact:
            self.actions.addWidget(self.cancel)
        else:
            self.cancel.hide()
        if compact:
            row = QHBoxLayout()
            row.setSpacing(8)
            self.available_icon = QLabel(self)
            self.available_icon.setFixedSize(18, 18)
            ratio = self.devicePixelRatioF()
            self._available_pixmap = themed_svg_icon("circle-check.svg", 18, color_role="action.accent").pixmap(
                QSize(18, 18), ratio)
            self._warning_pixmap = QPixmap(round(18 * ratio), round(18 * ratio))
            self._warning_pixmap.setDevicePixelRatio(ratio)
            self._warning_pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(self._warning_pixmap)
            paint_warning(painter, QRectF(0, 0, 18, 18), theme.color("status.warning_icon"))
            painter.end()
            self.available_icon.setPixmap(self._available_pixmap)
            self.available_icon.hide()
            self.status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.status.setStyleSheet("font-size: 13px; font-weight: 600;")
            self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self.status.installEventFilter(self)
            self.versions.hide()
            row.addWidget(self.available_icon, 0, Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(self.status, 1, Qt.AlignmentFlag.AlignVCenter)
            row.addLayout(self.actions)
            self.actions.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            layout.addLayout(row)
        else:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(12)
            details = QVBoxLayout()
            details.setSpacing(3)
            app_name = QLabel("Stellaris Localizer")
            app_name.setObjectName("settingsAppName")
            self.versions.setObjectName("settingsVersion")
            self.status.setProperty("role", "muted")
            self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self.status.installEventFilter(self)
            details.addWidget(app_name)
            version_line = QWidget(self)
            version_labels = QHBoxLayout(version_line)
            version_labels.setContentsMargins(0, 0, 0, 0)
            version_labels.setSpacing(0)
            version_labels.addWidget(self.versions)
            self.error_state = QLabel(self)
            self.error_state.setObjectName("settingsVersion")
            self.error_state.setStyleSheet(f"color: {theme.css('status.warning_text')};")
            self.error_state.setTextFormat(Qt.TextFormat.PlainText)
            version_labels.addWidget(self.error_state)
            version_labels.addStretch()
            self.error_state.hide()
            details.addWidget(version_line)
            row.addLayout(details)
            self.progress_area = QWidget(self)
            policy = self.progress_area.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            self.progress_area.setSizePolicy(policy)
            self.progress_area.setMinimumWidth(96)
            self.progress_layout = QVBoxLayout(self.progress_area)
            self.progress_layout.setContentsMargins(0, 0, 0, 0)
            self.progress_layout.setSpacing(4)
            self.progress_layout.addStretch()
            row.addWidget(self.progress_area, 1)
            row.addLayout(self.actions)
            self.actions.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            layout.addLayout(row)
            layout.addWidget(self.status)
            self.download.setProperty("role", "secondary")
            self.download.ensurePolished()
            widths = []
            for text in (self.tr("Проверить"), self.tr("Обновить"), self.tr("Отмена"), self.tr("Проверка…")):
                self.download.setText(text)
                widths.append(self.download.sizeHint().width())
            self.download.setMinimumWidth(max(widths))
            self.download.setText(self.tr("Проверить"))
            self.versions.setText(app_info.display_version())
            self.versions.ensurePolished()
            version_line.setMinimumWidth(max(self.versions.fontMetrics().horizontalAdvance(
                app_info.display_version() + suffix) for suffix in (
                    QCoreApplication.translate("updates", " (Доступно обновление)"),
                    QCoreApplication.translate("updates", " (Последняя)"),
                    QCoreApplication.translate("updates", " (Обновление скачано)"),
                    self.tr(" (Ошибка проверки)"), self.tr(" (Ошибка загрузки)"),
                    self.tr(" (Закройте проект)"))))
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        self.progress.setAccessibleName(self.tr("Обновление приложения"))
        self.progress.setStyleSheet(
            f"QProgressBar {{ border: none; background: {theme.css('surface.control')}; }}"
            f"QProgressBar::chunk {{ background: {theme.css('action.accent')}; width: 48px; border-radius: 1px; }}")
        if compact:
            layout.addWidget(self.progress)
        else:
            self.progress_layout.addWidget(self.progress)
            self.progress_bytes = QLabel(self)
            self.progress_bytes.setObjectName("settingsVersion")
            self.progress_bytes.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.progress_layout.addWidget(self.progress_bytes)
            self.progress_layout.addStretch()
            self.progress_bytes.hide()
            self.progress_area.hide()
        self.download.clicked.connect(self._download)
        self.cancel.clicked.connect(self._cancel)
        self.hide()

    def bind(self, session):
        self.unbind()
        self._session = session
        self._connections = [session.preparationChanged.connect(self.set_view),
                             session.service.checkingChanged.connect(self.refresh),
                             session.service.finished.connect(self.refresh)]
        self.set_view(session.preparation)

    def unbind(self):
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections.clear()
        self._session = None

    def _download(self):
        if self._session is None:
            return
        view = self._session.preparation
        if view.busy:
            self._session.cancel_download()
        elif self._session.service.is_checking:
            return
        elif view.prepared is not None:
            self._session.request_installation()
        elif view.result is not None:
            self._session.request_update()
        elif not self._compact and not self._session.request_check():
            self.show_check_error()

    def show_check_error(self):
        self._show_version_error(self.tr(" (Ошибка проверки)"), self.tr("Проверка обновлений сейчас недоступна."))
        self._message = ""
        self.status.hide()

    def _show_version_error(self, state, message):
        self.versions.setText(app_info.display_version())
        self.error_state.setText(state)
        self.error_state.setToolTip(message)
        self.error_state.setAccessibleDescription(message)
        self.error_state.show()

    def _cancel(self):
        if self._session is not None:
            self._session.cancel_download()

    def refresh(self, *args):
        if self._session is not None:
            self.set_view(self._session.preparation)

    @Slot(object)
    def set_view(self, view):
        if self._session is None:
            return
        service = self._session.service
        checking = service.is_checking and not view.busy
        ready = view.prepared is not None and not view.busy
        preparation_error = view.state == DownloadState.ERROR and (ready or view.phase == "preparation_failed")
        project_warning = view.blocked == "active_project"
        download_error = (view.state == DownloadState.ERROR and view.prepared is None
                          and view.result is not None and not view.phase)
        self._error_detail = ""
        self._width_message = ""
        self.setVisible(not self._compact or view.result is not None or bool(view.phase))
        self.versions.setVisible(not self._compact)
        self.versions.setText(installed_version_text(service.last_result, checking=service.is_checking))
        message = operation_message(view)
        version = str(view.result.update.version) if view.result is not None else ""
        if view.result is not None and getattr(view.result.update, "prerelease", False):
            version += " beta"
        if self._compact:
            if ready and view.state == DownloadState.READY:
                message = self.tr("v{0} скачана").format(version)
            self._message = message or (self.tr("Доступна v{0}").format(version) if version else "")
            self.available_icon.setVisible(view.result is not None and not view.busy and (ready or not message))
            self.download.setText(self.tr("Обновить"))
            if download_error:
                self._error_detail = preparation_error_message(view.diagnostic)
                self._message = self.tr("Не удалось скачать обновление")
                self.download.setText(self.tr("Повторить"))
            elif preparation_error:
                self._error_detail = message
                self._message = self.tr("Ошибка подготовки к установке")
                self.download.setText(self.tr("Повторить"))
            elif project_warning:
                self._message = self.tr("Открыт проект. Обновление отложено")
                self._error_detail = QCoreApplication.translate("updates",
                    "Обновление отложено, пока открыт проект.")
            elif view.busy and view.state == DownloadState.DOWNLOADING and view.total > 0:
                percent = max(0, min(100, view.received * 100 // view.total))
                self._message = self.tr("Скачивание обновления… {0}%").format(percent)
                self._width_message = self.tr("Скачивание обновления… {0}%").format(100)
            self.available_icon.setPixmap(self._warning_pixmap if download_error or preparation_error or project_warning else self._available_pixmap)
            if download_error or preparation_error or project_warning:
                self.available_icon.show()
            self.download.setEnabled(not checking)
            self.download.setVisible(view.result is not None and not view.busy and not checking and not project_warning)
            self.cancel.setVisible(view.busy and view.phase not in ("installing", "confirming"))
            self.cancel.setEnabled(not view.cancelling and not view.cleaning)
        else:
            self.error_state.hide()
            self.error_state.setToolTip("")
            self.error_state.setAccessibleDescription("")
            if ready and view.state == DownloadState.READY:
                self.versions.setText(app_info.display_version() + QCoreApplication.translate(
                    "updates", " (Обновление скачано)"))
            if not (view.blocked or view.diagnostic or view.warning
                    or view.state in (DownloadState.ERROR, DownloadState.CANCELLED)
                    or view.phase in ("offline", "updated", "restored", "handoff", "installing")):
                message = ""
            if not view.busy and not checking and service.last_result is not None:
                if service.last_result.status in (UpdateStatus.ERROR, UpdateStatus.CANCELLED, UpdateStatus.NO_COMPATIBLE_UPDATE):
                    message = update_result_message(service.last_result)
                elif not ready and view.result is None:
                    message = update_result_message(service.last_result)
            if preparation_error:
                message = preparation_error_message(view.diagnostic)
            elif download_error:
                self._show_version_error(self.tr(" (Ошибка загрузки)"), preparation_error_message(view.diagnostic))
                message = ""
            elif (not view.busy and not checking and view.result is None
                  and service.last_result is not None and service.last_result.status == UpdateStatus.ERROR):
                self._show_version_error(self.tr(" (Ошибка проверки)"), message)
                message = ""
            elif project_warning:
                self._show_version_error(self.tr(" (Закройте проект)"), QCoreApplication.translate("updates",
                    "Обновление отложено, пока открыт проект."))
                message = ""
            self._message = message
            self.progress_bytes.setText(download_progress_text(view) if view.busy else "")
            self.progress_bytes.setVisible(bool(self.progress_bytes.text()))
            self.progress_area.setVisible(view.busy or checking)
            self.progress.setAccessibleDescription(operation_message(view))
            if view.busy:
                text = (self.tr("Обновить") if view.phase in ("installing", "confirming")
                        else self.tr("Отмена"))
            elif checking:
                text = self.tr("Проверка…")
            elif view.result is not None:
                text = self.tr("Обновить")
            else:
                text = self.tr("Проверить")
            self.download.setText(text)
            self.download.setEnabled(not checking and (not view.busy or (
                view.phase not in ("installing", "confirming") and not view.cancelling and not view.cleaning)))
        self.status.setAccessibleName(self._message)
        self.status.setAccessibleDescription(self._error_detail)
        self.status.setVisible(bool(self._message))
        self._elide_message()
        if view.busy and view.state == DownloadState.DOWNLOADING and view.total > 0:
            self.progress.setRange(0, view.total)
            self.progress.setValue(view.received)
        else:
            self.progress.setRange(0, 0)
        self.progress.setVisible(view.busy or checking)

    def _elide_message(self):
        text = self.status.fontMetrics().elidedText(self._message, Qt.TextElideMode.ElideRight,
                                                   max(0, self.status.contentsRect().width()))
        self.status.setText(text)
        self.status.setToolTip(self._error_detail or (self._message if text != self._message else ""))

    def eventFilter(self, watched, event):
        if watched is self.status and event.type() == QEvent.Type.Resize:
            self._elide_message()
        return super().eventFilter(watched, event)

    def compact_width(self):
        self.status.ensurePolished()
        # Show/hide changes can reach us before the posted layout request.
        self.actions.invalidate()
        # Leave room for fractional glyph advances at Windows 125/150% DPI.
        return (self.status.fontMetrics().horizontalAdvance(self._width_message or self._message) + 2
                + (self.available_icon.width() + 8 if not self.available_icon.isHidden() else 0)
                + 8 + self.actions.sizeHint().width())


class UpdateNotice(QFrame):
    changesRequested = Signal()
    dismissed = Signal()

    def __init__(self, parent=None, *, bottom_boundaries=()):
        super().__init__(parent)
        self._session = None
        self._home_parent = parent
        self._editor_parent = None
        self._routing = False
        self._project_warning = False
        self._host_boundaries = ()
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._bottom_boundaries = bottom_boundaries
        for widget in bottom_boundaries:
            widget.installEventFilter(self)
        self.setObjectName("updateNotice")
        self.setStyleSheet(
            f"QFrame#updateNotice {{ background: {theme.css('surface.sidebar')}; "
            f"border: 1px solid {theme.css('border.subtle')}; border-radius: {theme.RADIUS}px; }}"
            f"QPushButton#updatePrimary {{ background: {theme.css('action.primary.bg')}; "
            f"border: 1px solid {theme.css('border.hover')}; }}"
            f"QPushButton#updatePrimary:hover {{ background: {theme.css('surface.selected')}; }}"
            f"QPushButton#updatePrimary:pressed {{ background: {theme.css('surface.pressed')}; }}"
            f"QPushButton#updateChanges, QPushButton#updateLater {{ background: transparent; "
            f"border: 1px solid transparent; color: {theme.css('text.secondary')}; }}"
            f"QPushButton#updateChanges:hover, QPushButton#updateLater:hover {{ "
            f"background: {theme.css('surface.hover')}; color: {theme.css('text.primary')}; }}"
            f"QPushButton#updateChanges:pressed, QPushButton#updateLater:pressed {{ "
            f"background: {theme.css('surface.pressed')}; }}"
            f"QPushButton#updatePrimary:focus, QPushButton#updateChanges:focus, QPushButton#updateLater:focus {{ "
            f"border-color: {theme.css('border.focus')}; }}"
            "QPushButton#updateLater { padding: 0; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        self.operation = UpdateOperationWidget(self, compact=True)
        self.operation.download.setObjectName("updatePrimary")
        self._download_icon = themed_svg_icon("download.svg", 14, color_role="icon.toolbar")
        self.operation.download.setIcon(self._download_icon)
        self.operation.download.setIconSize(QSize(14, 14))
        layout.addWidget(self.operation)
        self.changes = QPushButton(self.tr("Изменения"))
        self.changes.setObjectName("updateChanges")
        self.later = QPushButton()
        self.later.setObjectName("updateLater")
        self.later.setToolTip(self.tr("Позже"))
        self.later.setAccessibleName(self.tr("Позже"))
        self.later.setIcon(themed_svg_icon("x.svg", 15))
        self.later.setIconSize(QSize(15, 15))
        for button in (self.changes, self.later):
            button.setProperty("role", "secondary")
            self.operation.actions.addWidget(button)
        for button in (self.operation.download, self.operation.cancel, self.changes, self.later):
            # Tab/Space navigation remains standard; Return elsewhere must never
            # activate an update action through QDialog's default-button rules.
            button.setAutoDefault(False)
            button.setDefault(False)
        self.changes.clicked.connect(self.changesRequested.emit)
        self.later.clicked.connect(self.dismissed.emit)
        self.hide()

    def bind(self, session):
        self._session = session
        self.operation.bind(session)
        session.preparationChanged.connect(self.refresh)
        session.noticeChanged.connect(self.refresh)
        self.refresh()

    def set_editor_window(self, window):
        self._editor_parent = window
        if self._session is not None:
            self.refresh()

    @Slot(object)
    def refresh(self, *args):
        view = self._session.preparation
        self._project_warning = view.blocked == "active_project" and not view.busy
        # Background checks stay silent here; Settings displays their status.
        visible = (view.phase not in ("checking", "no_update", "offline")
                   and (bool(view.phase) or (view.result is not None and self._session.notice is not None)))
        app = QApplication.instance()
        self._routing = visible
        if visible:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        editor = self._editor_parent if self._editor_parent is not None and isValid(self._editor_parent) else None
        active = app.activeModalWidget() or app.activeWindow()
        host = editor if editor is not None and editor.isVisible() else self._home_parent
        if active is self._home_parent.window():
            host = self._home_parent
        self._set_host(host)
        dialog_active = (active is not None and active.isVisible()
                         and active is not self._home_parent.window() and active is not editor)
        self.setVisible(visible and not dialog_active)
        self.changes.setVisible(not self._project_warning and view.result is not None and view.prepared is None and not view.busy and view.phase != "checking")
        self.later.setVisible(view.result is not None and not view.busy and view.phase != "checking")
        self.later.setToolTip(self.tr("Закрыть") if self._project_warning else self.tr("Позже"))
        self.later.setAccessibleName(self.later.toolTip())
        if self.operation.download.isVisible():
            icon = QIcon() if view.prepared is not None else self._download_icon
            if self.operation.download.icon().cacheKey() != icon.cacheKey():
                self.operation.download.setIcon(icon)
        if visible and not dialog_active:
            self.reposition()
            self.raise_()

    def _set_host(self, host):
        if host is self.parentWidget():
            return
        self.setParent(host)
        self._host_boundaries = tuple(widget for widget in (host.findChild(QStatusBar),)
            if widget is not None and widget.window() is host.window())

    def reposition(self):
        self.ensurePolished()
        square = max(self.operation.download.sizeHint().height(), self.changes.sizeHint().height(),
                     self.operation.cancel.sizeHint().height())
        self.later.setFixedSize(square, square)
        margins = self.layout().contentsMargins()
        width = self.operation.compact_width() + margins.left() + margins.right() + 2 * self.frameWidth()
        self.setFixedWidth(min(width, max(1, self.parentWidget().width() - 36)))
        self.adjustSize()
        self.layout().activate()
        bottom = self.parentWidget().height() - 18
        boundaries = self._bottom_boundaries if self.parentWidget() is self._home_parent else self._host_boundaries
        for widget in boundaries:
            if not widget.isHidden():
                bottom = min(bottom, widget.mapTo(self.parentWidget(), QPoint()).y() - 6)
        self.move(max(8, self.parentWidget().width() - self.width() - 18),
                  max(8, bottom - self.height()))

    def eventFilter(self, watched, event):
        if self._routing:
            if watched is self.parentWidget() and event.type() == QEvent.Type.Hide and watched is not self._home_parent:
                self._set_host(self._home_parent)
                QTimer.singleShot(0, self, self.refresh)
            elif isinstance(watched, QWidget) and watched.isWindow() and event.type() in (
                    QEvent.Type.WindowActivate, QEvent.Type.Show, QEvent.Type.Hide):
                QTimer.singleShot(0, self, self.refresh)
            elif (watched is self.parentWidget() or watched in self._host_boundaries) and event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
                self.reposition()
        if watched in self._bottom_boundaries and event.type() in (
                QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide):
            # Layout changes (including the language restart hint) move the
            # boundary after the parent's resizeEvent has already been delivered.
            self.reposition()
        return super().eventFilter(watched, event)
