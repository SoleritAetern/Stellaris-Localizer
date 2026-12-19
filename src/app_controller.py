"""Own the launch screen and at most one active project window."""

from PySide6.QtCore import QCoreApplication

from pathlib import Path
from copy import copy, deepcopy
from contextlib import nullcontext
from weakref import ref

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QVBoxLayout, QLabel, QPushButton, QDialogButtonBox
from shiboken6 import isValid

from src.gui import MainWindow
from src.project import Project
from src.project_dialog import ProjectDialog
from src.project_settings_dialog import ProjectSettingsDialog
from src.mod_selector import ModTargetDialog
from src.deploy_dialog import review_deploy, review_takeover
from src.deploy_recovery import foreign_manifest, prepare_takeover, accept_takeover
from src.translation_ownership import inspect_ownership
from src.source_update_task import SourceUpdateTask, analysis_snapshot, source_state
from src.source_update_dialog import SourceUpdateDialog
from src.recent_projects import RecentProjects, is_available, path_identity
from src.vanilla_reference import VanillaReference
from src.start_window import StartWindow, toolbar_icon
from src.ui_state import ProjectUiState
from src.ui_messages import stored_message
from src.project_deletion import validate_project_deletion, delete_project_directory
from src.app_settings import AppSettings
from src.settings_dialog import SettingsDialog
from src.user_dictionary_dialog import UserDictionaryDialog
from src.about_dialog import show_about
from src.shortcuts import SHORTCUTS
from src.glossary_ui import GlossaryController
from src.recovery import RecoveryManager, RecoveryWrite
from src.project_creation import ProjectCreationJob
from src.languages import is_valid_target_language
from src.confirmation_dialogs import exec_confirmation
from src.loading_splash import LoadingSplash, cancel_all, helper_process_identities
from src.update_service import UpdateService
from src.update_download import UpdateDownloadService
from src.update_session import UpdateSession
from src.update_ui import show_changelog
from src.update_releases import parse_version
from src.update_installation import check_installability, identify_installation
from src.update_handoff import HandoffResult, error_code
from src.update_handoff_task import UpdateHandoffTask, TRANSACTIONAL_INSTALLATION_AVAILABLE
from src.update_startup_task import StartupCleanupTask, StartupConfirmationTask


class AppController(QObject):
    def __init__(self, recents=None, parent=None, *, loading=None, installation=None,
                 installation_registration=None, update_startup=None):
        super().__init__(parent)
        self._loading = loading
        self.installation = installation if installation is not None else identify_installation()
        self.installation_registration = installation_registration
        self._update_startup = update_startup
        self._startup_pending = update_startup is not None
        self._startup_confirmation_task = None
        self._startup_cleanup_task = None
        self._update_handoff_task = None
        self._update_handoff_active = False
        self._update_handoff_exit_requested = False
        self._source_update_job = None
        self._source_update_context = None
        self._source_update_dialog = None
        self._source_update_loading = None
        self._source_update_changed = False
        self._source_update_quitting = False
        self.recents = recents if recents is not None else RecentProjects()
        self.settings = AppSettings()
        self.update_service = UpdateService(self)
        self.update_download = UpdateDownloadService(self)
        self.updates = UpdateSession(self.update_service, self, downloads=self.update_download,
                                     start_guard=self._update_work_blocker)
        app = QCoreApplication.instance()
        # Invalidate queued installation requests before shutdown.
        app.aboutToQuit.disconnect(self.update_download.shutdown)
        app.aboutToQuit.connect(self.updates.shutdown)
        self._update_startup_timer = QTimer(self)
        self._update_startup_timer.setInterval(50)
        self._update_startup_timer.timeout.connect(self._start_automatic_updates)
        QCoreApplication.instance().aboutToQuit.connect(self._update_startup_timer.stop)
        self.recovery = RecoveryManager(self)
        self.project = None
        self.window = None
        if self._update_startup is not None:
            self._update_startup.stage = "start_window_creation"
            self._update_startup.diagnostic("client_window_creating")
        self.start_window = StartWindow(self.recents, settings=self.settings)
        if self._update_startup is not None:
            self._update_startup.diagnostic("client_window_created")
        self.start_window.settingsRequested.connect(self.show_settings)
        self.start_window.newRequested.connect(self.new_project)
        self.start_window.openRequested.connect(self.choose_project)
        self.start_window.recentRequested.connect(self.open_recent)
        self.start_window.locateRequested.connect(self.locate_project)
        self.start_window.removeRequested.connect(self.remove_recent)
        self.start_window.deleteRequested.connect(self.delete_recent_project)
        self.start_window.update_notice.dismissed.connect(self.updates.dismiss_notice)
        self.start_window.update_notice.changesRequested.connect(self._show_start_update_changes)
        self.start_window.update_notice.bind(self.updates)
        self.updates.installationRequested.connect(self._install_prepared_update)
        self.updates.installationCancelRequested.connect(self.cancel_update_installation)

    def launch(self, path=None):
        if self._startup_pending:
            self._update_startup.stage = "window_show"
            self._update_startup.diagnostic("client_window_show_begin")
        self.start_window.show()
        if self._startup_pending:
            self._update_startup.diagnostic("client_window_shown")
            self.start_window.setEnabled(False)
            self.updates._publish(phase="confirming", busy=True)
            def expired():
                if self._startup_pending:
                    self._update_startup.diagnostic("client_startup_deadline", timeout_seconds=55)
                    QCoreApplication.instance().quit()
            QTimer.singleShot(55000, self, expired)
            task = self._startup_confirmation_task = StartupConfirmationTask(self._update_startup, self)
            task.confirmed.connect(self._update_startup_confirmed)
            QCoreApplication.instance().aboutToQuit.connect(task.stop)
            task.start()
            QTimer.singleShot(0, self, self._confirm_update_startup)
            return
        if self.installation.mode == "portable":
            self._schedule_update_cleanup()
        self._continue_launch(path)

    def _continue_launch(self, path=None):
        try:
            self.settings.initialize_mod_sources()
        except OSError as error:
            if self._loading is not None:
                self._loading.cancel()
            QMessageBox.warning(self.start_window,
                                QCoreApplication.translate("settings_dialog", "Не удалось сохранить настройки"), str(error))
        if not self.settings.setup_completed:
            dialog = SettingsDialog(self.settings, self.start_window, first_run=True, updates=self.updates)
            try:
                with (self._loading.dialogs() if self._loading is not None else nullcontext()):
                    dialog.exec()
            finally:
                dialog.deleteLater()
        if path:
            self.open_path(path)
            self._update_startup_timer.start()
        else:
            QTimer.singleShot(0, self, self.offer_startup_recovery)

    @Slot()
    def _confirm_update_startup(self):
        if not self._startup_pending:
            return
        handle = self.start_window.windowHandle()
        if handle is None or not handle.isExposed():
            QTimer.singleShot(50, self, self._confirm_update_startup)
            return
        self._startup_confirmation_task.mark_ready()

    @Slot(bool)
    def _update_startup_confirmed(self, confirmed):
        if not confirmed:
            self._update_startup.diagnostic("client_confirmation_failed")
            QCoreApplication.instance().quit()
            return
        client = self._update_startup
        updater = client.updater.identity
        if client.mode == "restored":
            self.updates.suppress_failed_update(parse_version(client.request.target_version))
        self._startup_pending = False
        client.diagnostic("client_startup_complete")
        self.start_window.setEnabled(True)
        self.updates.show_status(client.mode)
        client.close()
        self._schedule_update_cleanup(client.request.operation_id, updater)
        self._continue_launch()

    def _schedule_update_cleanup(self, operation_id=None, updater=None):
        cleanup = self._startup_cleanup_task = StartupCleanupTask(self.installation, operation_id, updater, self)
        QCoreApplication.instance().aboutToQuit.connect(cleanup.stop)
        cleanup.start()

    def offer_startup_recovery(self):
        loading = self._loading
        try:
            with (loading.dialogs() if loading is not None else nullcontext()):
                for path in self.recovery.startup_paths(self.start_window):
                    if self.window is not None:
                        break
                    self.open_path(path)
            if self.window is None and loading is not None:
                loading.set_status(QCoreApplication.translate("loading_splash", "Подготовка приложения…"))
                loading.finish_when_ready(self.start_window)
        except BaseException:
            if loading is not None:
                loading.cancel()
            raise
        self._update_startup_timer.start()

    @Slot()
    def _start_automatic_updates(self):
        # Wait for setup, Recovery and the initial UI paint before checking updates.
        if QApplication.activeModalWidget() is not None:
            return
        if self._loading is not None and not self._loading.closed:
            return
        if self.window is not None and self.window.ui_state.restoration_pending:
            return
        if self.updates.preparation.phase in ("updated", "restored"):
            return
        self._update_startup_timer.stop()
        self.updates.start_automatic(self.settings.auto_check_updates)

    @Slot()
    def _show_start_update_changes(self):
        result = self.updates.notice
        if result is not None:
            show_changelog(result, self.start_window)

    def _update_work_blocker(self, *, include_handoff=True, include_project=True):
        if self._startup_pending or include_handoff and self._update_handoff_active:
            return "critical_operation"
        if include_project and (self.project is not None or self.window is not None):
            return "active_project"
        app = QCoreApplication.instance()
        modal = QApplication.activeModalWidget()
        if (self._source_update_job is not None
                or self._loading is not None and not self._loading.closed
                or modal is not None and not isinstance(modal, SettingsDialog)
                or any(job.isRunning() for job in app.findChildren(ProjectCreationJob))
                or any(job.isRunning() for job in self.recovery.findChildren(RecoveryWrite))):
            return "critical_operation"
        return ""

    def check_update_installation(self):
        """Advisory check; Updater reserves the installation and repeats critical checks."""
        return check_installability(**self._update_installation_snapshot())

    def _update_installation_snapshot(self):
        blocker = self._update_work_blocker()
        return dict(installation=self.installation, prepared=self.updates.preparation.prepared,
                    registration=self.installation_registration,
                    active_project=blocker == "active_project", critical_operation=blocker == "critical_operation",
                    update_busy=(self.updates.preparation.busy and self.updates.preparation.phase != "handoff")
                                or self.update_download.is_busy)

    def begin_update_installation(self):
        """The single entry point for an explicitly requested prepared update."""
        if not TRANSACTIONAL_INSTALLATION_AVAILABLE:
            return HandoffResult(False, "installation_not_implemented")
        if self._update_handoff_active:
            return HandoffResult(False, "update_in_progress")
        snapshot = self._update_installation_snapshot()
        if snapshot["active_project"] or snapshot["critical_operation"] or snapshot["update_busy"]:
            return HandoffResult(False, "active_project" if snapshot["active_project"] else "critical_operation")
        if self.installation.mode != "portable":
            return HandoffResult(False, "development_mode")
        try:
            task = UpdateHandoffTask(snapshot, helper_process_identities(), self)
        except Exception as error:
            return HandoffResult(False, error_code(error))
        self._update_handoff_active = True
        self._update_handoff_task = task
        self.updates.set_handoff()
        task.ready.connect(self._update_handoff_ready)
        task.committing.connect(self._update_handoff_committing)
        task.completed.connect(self._update_handoff_completed)
        task.finished.connect(self._update_handoff_finished)
        QCoreApplication.instance().installEventFilter(self)
        try:
            task.start()
        except Exception as error:
            self._update_handoff_active = False
            self._update_handoff_task = None
            QCoreApplication.instance().removeEventFilter(self)
            task.deleteLater()
            return HandoffResult(False, error_code(error))
        return HandoffResult(True, "handoff_started")

    @Slot()
    def _install_prepared_update(self):
        result = self.begin_update_installation()
        if not result.ok:
            self.updates.finish_handoff(result)

    @Slot()
    def cancel_update_installation(self):
        task = self._update_handoff_task
        if task is not None:
            if task.cancel():
                self.updates._publish(cancelling=True)
            else:
                self.updates.set_handoff(installing=True)

    @Slot()
    def _update_handoff_committing(self):
        self.updates.set_handoff(installing=True)

    @Slot(object)
    def _update_handoff_ready(self, result):
        task = self._update_handoff_task
        if task is not None:
            blocker = self._update_work_blocker(include_handoff=False)
            if self.update_download.is_busy or self.updates.preparation.prepared is not task.snapshot["prepared"]:
                blocker = "update_in_progress"
            task.approve(TRANSACTIONAL_INSTALLATION_AVAILABLE and not self._update_handoff_exit_requested
                         and not blocker, blocker or "handoff_cancelled")

    @Slot(object)
    def _update_handoff_completed(self, result):
        if result.ok and result.code == "shutdown_agreed":
            self._update_handoff_exit_requested = True
            cancel_all()
        else:
            self.updates.finish_handoff(result)

    @Slot()
    def _update_handoff_finished(self):
        task, self._update_handoff_task = self._update_handoff_task, None
        self._update_handoff_active = False
        app = QCoreApplication.instance()
        app.removeEventFilter(self)
        if task is not None:
            task.deleteLater()
        if self._update_handoff_exit_requested:
            QTimer.singleShot(0, app, app.quit)

    def _begin_loading(self, text):
        if self._source_update_job is not None:
            # A different opening operation takes over the single loading UI.
            # Late source-analysis signals must not affect that new session.
            self._discard_source_update()
        loading = self._loading
        if loading is None or loading.closed:
            loading = self._loading = LoadingSplash(text, installation=self.installation)
        else:
            loading.continue_with(text)
        return loading

    def show_projects(self):
        app = QApplication.instance()
        quit_on_close = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        try:
            if self.window is not None and not self.window.close():
                return False
            self.start_window.show()
            self.start_window.raise_()
            self.start_window.activateWindow()
            return True
        finally:
            app.setQuitOnLastWindowClosed(quit_on_close)

    def _parent_window(self):
        return self.start_window if self.start_window.isVisible() else self.window

    def choose_project(self):
        if self._update_handoff_active or self._startup_pending:
            return
        path, _ = QFileDialog.getOpenFileName(
            self._parent_window(), QCoreApplication.translate("app_controller", "Открыть проект"), "", "Stellaris Localizer (*.slproj)",
        )
        if path:
            self.open_path(path)

    def new_project(self):
        if self._update_handoff_active or self._startup_pending:
            return
        dialog = ProjectDialog(self._parent_window(), create_only=True, settings=self.settings,
                               recents=self.recents,
                               active_project_path=self.project.file_path if self.project is not None else None)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if dialog.existing_project_request is not None:
                path, expected_id = dialog.existing_project_request
                dialog.deleteLater()
                self.open_path(path, expected_id=expected_id)
                return
            project = dialog.project
            # The wizard has already saved the new project, even if the user
            # subsequently cancels switching away from the current one.
            if not self.activate_project(project):
                self._remember(project)
        dialog.deleteLater()

    def show_settings(self):
        dialog = SettingsDialog(self.settings, self._parent_window(), updates=self.updates)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.start_window.set_display_mode(self.settings.view_mode, persist=False)
            self.start_window.refresh_language()
        dialog.deleteLater()

    def show_user_dictionary(self):
        dialog = UserDictionaryDialog(self.settings, self._parent_window())
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def open_path(self, path, expected_id=None):
        if self._update_handoff_active or self._startup_pending:
            return False
        if self.project is not None and path_identity(path) == path_identity(self.project.file_path):
            if expected_id is not None and expected_id != self.project.project_id:
                self._wrong_project()
                return False
            self._remember(self.project)
            if not self.window.ui_state.restoration_pending:
                self.window.raise_()
                self.window.activateWindow()
                self.start_window.hide()
            return True
        with self._begin_loading(QCoreApplication.translate("loading_splash", "Открытие проекта…")) as loading:
            try:
                project = Project.load(path)
            except Exception as error:
                loading.cancel()
                QMessageBox.critical(self._parent_window(), QCoreApplication.translate("app_controller", "Не удалось открыть проект"), str(error))
                self.start_window.refresh()
                return False
            if expected_id is not None and project.project_id != expected_id:
                loading.cancel()
                self._wrong_project()
                return False
            with loading.dialogs():
                session = self.recovery.prepare(project, self._parent_window())
            return self.activate_project(project, recovery_session=session, recovery_checked=True)

    def _wrong_project(self):
        QMessageBox.warning(self._parent_window(), QCoreApplication.translate("app_controller", "Выбран другой проект"),
                            QCoreApplication.translate("app_controller", "Выбран файл другого проекта.\nЧтобы открыть его, используйте «Открыть проект»."))

    def _build_window(self, project):
        deploy_supported = is_valid_target_language(project.target_language)
        vanilla_rows = []
        reference_message = ""
        try:
            self.settings.migrate_legacy_game(project.resolve_path("stellaris"))
        except OSError as error:
            reference_message = QCoreApplication.translate("app_controller", "Не удалось сохранить папку справочника в настройках: {0}").format(error)
        game_root = self.settings.game_directory
        stellaris = game_root / "localisation" if game_root is not None else None
        vanilla_reference = VanillaReference(stellaris) if stellaris is not None else None

        def save_project(rows):
            project.entries = rows
            project.save()
            return {"project_path": project.file_path, "committed": True,
                    "post_save_errors": tuple(project._post_save_errors)}

        window = MainWindow(
            project.entries, save_callback=save_project, vanilla_rows=vanilla_rows,
            export_callback=self.export_current, project_name=project.name,
            documents=project.documents,
            source_revisions=project.source_revisions,
            has_source_history=bool(len(project.source_revisions) > 1 or project.snapshots.get("old_en")),
            source_prefix=project.current_source_prefix,
            target_language=project.target_language,
            deploy_callback=self.deploy_current if deploy_supported else None,
            vanilla_loader=vanilla_reference.load if vanilla_reference is not None else None,
            saved_entry_states=project._saved_entry_states,
        )
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # Record the saved Undo position before later observers can edit rows.
        project.observe_saves(window)
        window.file_dirty.bind_project(project)
        window.explorer_files.bind_project(project)
        window.glossary = GlossaryController(window, project)
        window.open_glossary_tab()
        window.ui_state = ProjectUiState(window, project)
        window.closed.connect(lambda: self._window_closed(window))
        bar = window.menuBar()
        menu = bar.addMenu(QCoreApplication.translate("app_controller", "Проект"))
        menu.addAction(QCoreApplication.translate("app_controller", "Новый проект…")).triggered.connect(self.new_project)
        menu.addAction(QCoreApplication.translate("app_controller", "Открыть проект…")).triggered.connect(self.choose_project)
        menu.addAction(QCoreApplication.translate("app_controller", "К списку проектов…")).triggered.connect(self.show_projects)
        menu.addSeparator()
        window.save_action.setText(QCoreApplication.translate("app_controller", "Сохранить"))
        menu.addAction(window.save_action)
        menu.addSeparator()
        window.update_source_action = menu.addAction(QCoreApplication.translate("app_controller", "Обновить источники…"))
        window.update_source_action.triggered.connect(self.update_source)
        window.update_source_action.setEnabled(self._source_update_job is None)
        menu.addSeparator()
        menu.addAction(QCoreApplication.translate("app_controller", "Экспортировать локализацию…")).triggered.connect(window.export_changes)
        deploy_action = menu.addAction(QCoreApplication.translate("app_controller", "Загрузить в мод перевода…"))
        deploy_action.triggered.connect(window.deploy_changes)
        deploy_action.setEnabled(deploy_supported)
        folders = menu.addMenu(QCoreApplication.translate("app_controller", "Открыть папку"))
        folder_actions = []
        for key, title in (("source_mod_root", QCoreApplication.translate("app_controller", "Исходного мода")),
                           ("deploy_mod_root", QCoreApplication.translate("app_controller", "Перевода"))):
            action = folders.addAction(title)
            action.triggered.connect(lambda checked=False, key=key: self._open_project_folder(project, window, key))
            folder_actions.append((action, key))

        def refresh_folder_actions():
            for action, key in folder_actions:
                action.setEnabled(bool(project.paths.get(key)))

        refresh_folder_actions()
        folders.aboutToShow.connect(refresh_folder_actions)
        menu.addSeparator()
        menu.addAction(QCoreApplication.translate("app_controller", "Настройки проекта…")).triggered.connect(self.show_project_settings)
        edit = bar.addMenu(QCoreApplication.translate("app_controller", "Правка"))
        for action, title in ((window.undo_action, QCoreApplication.translate("app_controller", "Отменить")), (window.redo_action, QCoreApplication.translate("app_controller", "Повторить")),
                              (window.copy_action, QCoreApplication.translate("app_controller", "Копировать")), (window.paste_action, QCoreApplication.translate("app_controller", "Вставить"))):
            if action is window.copy_action:
                edit.addSeparator()
            action.setText(title)
            edit.addAction(action)
        search = bar.addMenu(QCoreApplication.translate("app_controller", "Поиск"))
        for action, title in ((window.local_find.actions_by_shortcut[SHORTCUTS["find"]], QCoreApplication.translate("app_controller", "Найти в текущей вкладке")),
                              (window.replace_file_action, QCoreApplication.translate("app_controller", "Заменить в текущей вкладке")),
                              (window.global_search_action, QCoreApplication.translate("app_controller", "Поиск по проекту")),
                              (window.replace_project_action, QCoreApplication.translate("app_controller", "Замена по проекту"))):
            action.setText(title)
            if action is window.global_search_action:
                search.addSeparator()
            search.addAction(action)
        view = bar.addMenu(QCoreApplication.translate("app_controller", "Вид"))
        window.toggle_sidebar_action.setText(QCoreApplication.translate("app_controller", "Показать / скрыть боковую панель"))
        view.addAction(window.toggle_sidebar_action)
        view.addAction(QCoreApplication.translate("app_controller", "Открыть / скрыть нижнюю панель")).triggered.connect(window.toggle_secondary_panel)
        application_menu = bar.addMenu(QCoreApplication.translate("app_controller", "Приложение"))
        settings_action = application_menu.addAction(QCoreApplication.translate("app_controller", "Настройки…"))
        settings_action.setToolTip(QCoreApplication.translate("app_controller", "Настройки"))
        settings_action.triggered.connect(self.show_settings)
        window.sidebar.settings_button.setDefaultAction(settings_action)
        window.sidebar.settings_button.setIcon(toolbar_icon("settings"))
        application_menu.addAction(QCoreApplication.translate("app_controller", "Пользовательский словарь…")).triggered.connect(self.show_user_dictionary)
        application_menu.addSeparator()
        application_menu.addAction(QCoreApplication.translate("app_controller", "О программе")).triggered.connect(lambda: show_about(window))
        if reference_message:
            window.statusBar().showMessage(reference_message, 15000)
        return window

    def _open_project_folder(self, project, window, key):
        # Only the original mod-root fields are used, never source snapshots.
        try:
            value = project.paths.get(key)
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ValueError("Invalid mod folder path")
            path = project.resolve_path(key)
            if not path.is_dir():
                message = QCoreApplication.translate("app_controller", "Папка не найдена или недоступна:\n{0}").format(path)
            elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                message = QCoreApplication.translate("app_controller", "Не удалось открыть папку:\n{0}").format(path)
            else:
                return
        except (OSError, ValueError, TypeError, RuntimeError):
            message = QCoreApplication.translate("app_controller", "Путь к папке недоступен или некорректен.")
        QMessageBox.warning(window, QCoreApplication.translate("app_controller", "Не удалось открыть папку"), message)

    def show_project_settings(self):
        if self.project is None or self.window is None:
            return
        project, window = self.project, self.window

        def save_settings(name, source, target):
            # Validate paths without copying or mutating the live project.
            candidate = copy(project)
            candidate.paths = dict(project.paths)
            source_changed = source != project.resolve_path("source_mod_root")
            target_changed = target != project.resolve_path("deploy_mod_root")
            if target_changed or target is None:
                candidate.paths["deploy_mod_root"] = str(target) if target else None
                candidate.paths["deploy_ru"] = None  # No legacy fallback after detaching.
            try:
                if source_changed:
                    candidate.set_source_mod_root(source)
                if target_changed and target is not None:
                    if not target.is_dir():
                        raise ValueError(QCoreApplication.translate("app_controller", "Папка мода перевода не найдена. Выберите существующую папку."))
                    candidate.set_deploy_path(target)
            except (OSError, ValueError) as error:
                QMessageBox.warning(dialog, QCoreApplication.translate("app_controller", "Не удалось сохранить настройки проекта"), str(error))
                return False
            previous_name, previous_paths = project.name, project.paths
            project.name, project.paths = name, candidate.paths
            saved = False
            try:
                saved = window.save_changes()
            finally:
                if not saved:
                    project.name, project.paths = previous_name, previous_paths
            if not saved:
                return False
            window.project_title = f"{name} — Stellaris Localizer"
            window.update_dirty_state(window.undo_stack.isClean())
            window.explorer_files.refresh_project_name()
            if name != previous_name:
                self._remember(project)
            message = (QCoreApplication.translate("app_controller", "Настройки сохранены. Для загрузки нового источника выберите «Обновить источники…».")
                       if source_changed else QCoreApplication.translate("app_controller", "Настройки проекта сохранены."))
            window.statusBar().showMessage(message, 10000)
            return True

        dialog = ProjectSettingsDialog(project, self.settings, save_settings, window)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def export_current(self):
        if self.project is None:
            return None
        folder = QFileDialog.getExistingDirectory(self.window, QCoreApplication.translate("app_controller", "Экспортировать локализацию — выберите папку"))
        if not folder:
            return None
        def confirm(names):
            preview = "\n".join(names[:8]) + (QCoreApplication.translate("app_controller", "\n…ещё {0}").format(len(names) - 8) if len(names) > 8 else "")
            box = QMessageBox(self.window)
            box.setWindowTitle(QCoreApplication.translate("app_controller", "Заменить файлы экспорта?"))
            box.setText(QCoreApplication.translate("app_controller", "Совпадающие имена файлов в выбранной папке: {0}.\n{1}\n\nПерезаписать эти файлы? Остальные файлы останутся без изменений.").format(len(names), preview))
            overwrite = box.addButton(QCoreApplication.translate("app_controller", "Перезаписать"), QMessageBox.ButtonRole.AcceptRole)
            cancel = box.addButton(QCoreApplication.translate("app_controller", "Отмена"), QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(cancel)
            box.setEscapeButton(cancel)
            exec_confirmation(box)
            accepted = box.clickedButton() == overwrite
            box.deleteLater()
            return accepted
        return self.project.export(folder, confirm_overwrite=confirm)

    def configure_deploy_path(self):
        if self.project is None or self.window is None:
            return False
        dialog = ModTargetDialog(self.settings.mods_directory, self.window,
                                 current=self.project.resolve_path("deploy_mod_root"), settings=self.settings,
                                 target_language=self.project.target_language)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            path = dialog.selector.path()
        finally:
            dialog.deleteLater()
        previous = self.project.paths.get("deploy_mod_root")
        try:
            self.project.set_deploy_path(path)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self.window, QCoreApplication.translate("app_controller", "Небезопасная папка мода перевода"), str(error))
            return False
        if not self.window.save_changes():
            self.project.paths["deploy_mod_root"] = previous
            return False
        self.window.statusBar().showMessage(QCoreApplication.translate("app_controller", "Папка мода перевода: {0}").format(self.project.resolve_path('deploy_mod_root')), 8000)
        return True

    def configure_source_mod_root(self):
        if self.project is None or self.window is None:
            return
        path = QFileDialog.getExistingDirectory(self.window, QCoreApplication.translate("app_controller", "Корневая папка исходного мода"),
                                                str(self.project.resolve_path("source_mod_root") or ""))
        if not path:
            return
        previous = self.project.paths.get("source_mod_root")
        try:
            self.project.set_source_mod_root(path)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self.window, QCoreApplication.translate("app_controller", "Не удалось изменить папку мода"), str(error))
            return
        if not self.window.save_changes():
            self.project.paths["source_mod_root"] = previous
            return
        self.window.statusBar().showMessage(QCoreApplication.translate("app_controller", "Папка исходного мода сохранена. Для импорта выберите «Обновить источники»."), 10000)

    def deploy_current(self):
        if self.project is None:
            return None
        self.project.ensure_deploy_supported()
        if not self.project.paths.get("deploy_mod_root") and not self.configure_deploy_path():
            return None
        project = self.project
        if foreign_manifest(project) is not None:
            def lookup_owner(target):
                # Re-read the recent list on every check, including after preview.
                recent = RecentProjects(self.recents.file_path)
                if recent.error:
                    return {"state": "error", "detail": recent.error}
                paths = [project.file_path, *(entry["path"] for entry in self.recents.entries),
                         *(entry["path"] for entry in recent.entries)]
                return inspect_ownership(target, paths,
                                         (self.settings.projects_directory, project.root.parent),
                                         lambda: False, manifest_owner_only=True,
                                         target_language=project.target_language)

            plan = prepare_takeover(project, lookup_owner)
            if plan is None:
                return None  # Manifest changed between checks; do not auto-deploy.
            if "owners" in plan:
                owner = plan["owners"][0]
                box = QMessageBox(self.window)
                box.setTextFormat(Qt.TextFormat.PlainText)
                box.setWindowTitle(QCoreApplication.translate("app_controller", "Найден связанный проект"))
                box.setText(QCoreApplication.translate("app_controller", "Эта папка перевода связана с проектом «{0}». Привязать её к текущему проекту нельзя.\n{1}").format(owner["name"], owner["path"]))
                open_button = box.addButton(QCoreApplication.translate("app_controller", "Открыть проект"), QMessageBox.ButtonRole.AcceptRole)
                cancel = box.addButton(QCoreApplication.translate("app_controller", "Отмена"), QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(cancel)
                box.exec()
                if box.clickedButton() == open_button:
                    QTimer.singleShot(0, self, lambda: self.open_path(owner["path"], expected_id=owner["project_id"]))
                box.deleteLater()
                return None
            project.ensure_takeover_supported()
            if not review_takeover(plan, self.window):
                return None
            accept_takeover(project, plan, lookup_owner)
        return project.deploy(review=lambda plan: review_deploy(plan, self.window))

    def update_source(self):
        if self._update_handoff_active or self._startup_pending:
            return
        if self.window is None or self._source_update_job is not None:
            return
        project, window = self.project, self.window
        try:
            self._source_update_loading = self._begin_loading(
                QCoreApplication.translate("loading_splash", "Подготовка обновления…"))
            window.finish_project_editing()
            snapshot = analysis_snapshot(project)
            app = QCoreApplication.instance()
            job = SourceUpdateTask(snapshot, app)
            self._source_update_context = (ref(project), ref(window), source_state(project))
            self._source_update_changed = self._source_update_quitting = False
            self._source_update_job = job
            job.connections = [window.model.dataChanged.connect(self._invalidate_source_update),
                               window.model.modelReset.connect(self._invalidate_source_update)]
            job.prepared.connect(self._source_update_ready)
            job.stage_changed.connect(self._source_update_stage)
            job.failed.connect(self._source_update_failed)
            job.finished.connect(self._source_update_finished)
            app.installEventFilter(self)
            window.update_source_action.setEnabled(False)
            job.start()
        except Exception as error:
            self._cancel_source_update_loading()
            if self._source_update_job is not None:
                self._source_update_finished()
            QMessageBox.critical(window, QCoreApplication.translate("app_controller", "Не удалось обновить источник"), str(error))

    @Slot()
    def _invalidate_source_update(self, *args):
        self._source_update_changed = True
        self._cancel_source_update_loading()

    @Slot(str)
    def _source_update_stage(self, stage):
        loading = self._source_update_loading
        if (loading is None or loading is not self._loading or loading.closed
                or self._source_update_changed or self._source_update_owner() is None):
            return
        captions = {
            "analysis": QCoreApplication.translate("loading_splash", "Анализ источников…"),
            "preview": QCoreApplication.translate("loading_splash", "Подготовка результатов…"),
        }
        if stage in captions:
            loading.set_status(captions[stage])

    def _cancel_source_update_loading(self):
        loading, self._source_update_loading = self._source_update_loading, None
        if loading is not None:
            loading.cancel()

    def _source_update_owner(self):
        if self._source_update_context is None or self._source_update_quitting:
            return None
        project_ref, window_ref, _ = self._source_update_context
        project, window = project_ref(), window_ref()
        if (project is self.project and window is self.window and window is not None
                and isValid(window)):
            return project, window
        return None

    @Slot(object, object)
    def _source_update_ready(self, analysis, initial_preview):
        job = self._source_update_job
        owner = self._source_update_owner()
        if job is None:
            return
        candidate = None
        try:
            if owner is None:
                return
            project, window = owner
            # Commit any draft typed while analysis was running, then reject an
            # outdated preview instead of silently using stale translation data.
            window.finish_project_editing()
            self._validate_source_update_owner(project)
            loading = self._source_update_loading
            if loading is not None:
                loading.set_status(QCoreApplication.translate("loading_splash", "Подготовка окна…"))
            dialog = SourceUpdateDialog(analysis, window, initial_preview=initial_preview)
            self._source_update_dialog = dialog
            try:
                if loading is not None:
                    # Wait for exposure and a completed paint before dismissing the splash.
                    loading.finish_when_ready(dialog)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                decisions = dict(dialog.decisions)
            finally:
                self._source_update_dialog = None
                if isValid(dialog):
                    dialog.deleteLater()
            if self._source_update_owner() is None:
                return
            self._validate_source_update_owner(project)
            analysis.validate(project)
            # Saving/committing working RU and creating a revision are only
            # permitted after the explicit Apply action in Preview.
            if not window.save_changes() or self._source_update_owner() is None:
                return
            updated = project.prepare_source_update(analysis=analysis, rename_decisions=decisions)
            candidate = self._build_window(updated)
            updated.save()
        except Exception as error:
            self._cancel_source_update_loading()
            if candidate is not None:
                candidate.deleteLater()
            if self._source_update_owner() is not None:
                QMessageBox.critical(self.window, QCoreApplication.translate("app_controller", "Не удалось обновить источник"), str(error))
            return
        finally:
            self._cancel_source_update_loading()
            job.release()
        self.activate_project(updated, candidate=candidate)
        if updated.history_cleanup_errors:
            # Keep collected diagnostic text unchanged; localize at display time.
            cleanup_messages = []
            for message in updated.history_cleanup_errors:
                prefix, separator, reason = message.partition(": ")
                cleanup_messages.append(QCoreApplication.translate("history", "Версия источников {0}: {1}").format(
                    prefix.removeprefix("Revision "), stored_message(reason)))
            QMessageBox.warning(self.window, QCoreApplication.translate("app_controller", "Источники обновлены, очистка не завершена"),
                                "\n".join(cleanup_messages))

    def _validate_source_update_owner(self, project):
        if self._source_update_changed or source_state(project) != self._source_update_context[2]:
            raise ValueError(QCoreApplication.translate("source_update_preview", "Источник проекта изменился после анализа. Повторите обновление источников."))

    @Slot(object)
    def _source_update_failed(self, error):
        self._cancel_source_update_loading()
        if self._source_update_owner() is not None:
            QMessageBox.critical(self.window, QCoreApplication.translate("app_controller", "Не удалось обновить источник"), str(error))

    def _discard_source_update(self):
        self._cancel_source_update_loading()
        self._source_update_context = None
        self._source_update_changed = True
        if self._source_update_dialog is not None and isValid(self._source_update_dialog):
            self._source_update_dialog.reject()
        if self._source_update_job is not None:
            self._source_update_job.release()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Quit and self._update_handoff_task is not None:
            self._update_handoff_exit_requested = True
            self._update_handoff_task.cancel()
            event.ignore()
            return True
        if event.type() == QEvent.Type.Quit and self._source_update_job is not None:
            # Let the owned staging context finish on its thread. No wait() in
            # the GUI, no running QThread destroyed during application teardown.
            self._source_update_quitting = True
            self._discard_source_update()
            event.ignore()
            return True
        return super().eventFilter(watched, event)

    @Slot()
    def _source_update_finished(self):
        job, self._source_update_job = self._source_update_job, None
        if job is None:
            return
        self._cancel_source_update_loading()
        for connection in getattr(job, "connections", ()):
            QObject.disconnect(connection)
        job.connections = []
        self._source_update_context = None
        app = QCoreApplication.instance()
        app.removeEventFilter(self)
        if self.window is not None and isValid(self.window):
            self.window.update_source_action.setEnabled(True)
        job.deleteLater()
        if self._source_update_quitting:
            QTimer.singleShot(0, app, app.quit)

    def activate_project(self, project, candidate=None, *, recovery_session=None, recovery_checked=False):
        if self._update_handoff_active or self._startup_pending:
            return False
        # Source Update supplies its prepared candidate and gets no new splash.
        scope = (self._begin_loading(QCoreApplication.translate("loading_splash", "Подготовка редактора…"))
                 if candidate is None else nullcontext(None))
        with scope as loading:
            # With no old window to close, a fresh tracker built after Recovery
            # already compares the final rows against this project's saved state.
            tracker_initialized_after_recovery = candidate is None and recovery_checked and self.window is None
            try:
                candidate = candidate if candidate is not None else self._build_window(project)
            except Exception as error:
                if loading is not None:
                    loading.cancel()
                if recovery_session is not None:
                    recovery_session.finish()
                QMessageBox.critical(self._parent_window(), QCoreApplication.translate("app_controller", "Не удалось открыть проект"), str(error))
                return False
            old = self.window
            if old is not None:
                if self.project is not None and self.project.project_id == project.project_id:
                    # Preserve session history when a source update rebuilds this
                    # project's window; never serialize it or share across projects.
                    candidate.closed_workspace_tabs.extend(deepcopy(old.closed_workspace_tabs))
                # Keep a visible top-level window while closeEvent runs, so Qt does
                # not quit between closing the old project and showing the new one.
                start_was_visible = self.start_window.isVisible()
                self.start_window.show()
                with (loading.dialogs() if loading is not None else nullcontext()):
                    if not old.close():
                        if recovery_session is not None:
                            recovery_session.finish()
                        candidate.deleteLater()
                        if not start_was_visible:
                            self.start_window.hide()
                        old.raise_()
                        old.activateWindow()
                        return False
            self.project = project
            self.window = candidate
            self.start_window.update_notice.set_editor_window(candidate)
            # Cleanup may finish while the old window's close dialog is open,
            # after this candidate was built but before it became active.
            candidate.update_source_action.setEnabled(self._source_update_job is None)
            if not recovery_checked:
                with (loading.dialogs() if loading is not None else nullcontext()):
                    recovery_session = self.recovery.prepare(project, candidate)
            if loading is not None:
                loading.set_status(QCoreApplication.translate("loading_splash", "Восстановление интерфейса…"))
            # Recovery may have changed rows without model signals; Source Update
            # may have saved its candidate after building the new window.
            if not tracker_initialized_after_recovery:
                candidate.file_dirty.reset_saved(project._saved_entry_states)
            if recovery_session is not None:
                recovery_session.bind(candidate)
            candidate.ui_state.revealed.connect(self.start_window.hide)
            candidate.ui_state.show_window(defer_reveal=True)
            candidate.ui_state.restore()
            self._remember(project)
            if loading is not None:
                loading.finish_when_ready(candidate, lambda: not candidate.ui_state.restoration_pending)
            return True

    def _window_closed(self, window):
        if self.window is window:
            self._discard_source_update()
            self.window = None
            self.project = None
            self.start_window.update_notice.set_editor_window(None)
            self.updates.clear_project_warning()

    def _remember(self, project):
        try:
            self.recents.record(project)
        except (OSError, ValueError) as error:
            message = QCoreApplication.translate("app_controller", "Проект открыт, но список недавних не сохранён: {0}").format(error)
            self.start_window.message.setText(message)
            if self.window is not None:
                self.window.statusBar().showMessage(message, 15000)
        else:
            self.start_window.refresh()

    def open_recent(self, project_id):
        entry = self.recents.get(project_id)
        if entry is None:
            return
        if is_available(entry):
            self.open_path(entry["path"], expected_id=project_id)
            return
        self.start_window.refresh()
        box = QMessageBox(self._parent_window())
        box.setWindowTitle(QCoreApplication.translate("app_controller", "Проект недоступен"))
        box.setText(QCoreApplication.translate("app_controller", "Не найден или недоступен файл проекта:\n{0}").format(entry['path']))
        locate = box.addButton(QCoreApplication.translate("app_controller", "Найти .slproj…"), QMessageBox.ButtonRole.ActionRole)
        remove = box.addButton(QCoreApplication.translate("app_controller", "Убрать из недавних"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() == locate:
            self.locate_project(project_id)
        elif box.clickedButton() == remove:
            self.remove_recent(project_id)

    def locate_project(self, project_id):
        entry = self.recents.get(project_id)
        if entry is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self._parent_window(), QCoreApplication.translate("app_controller", "Найти проект «{0}»").format(entry['name']), "",
            "Stellaris Localizer (*.slproj)",
        )
        if path:
            # Loading and UUID validation happen before replacing the old link.
            self.open_path(path, expected_id=project_id)

    def remove_recent(self, project_id):
        try:
            self.recents.remove(project_id)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self._parent_window(), QCoreApplication.translate("app_controller", "Не удалось изменить список"), str(error))
        self.start_window.refresh()

    def delete_recent_project(self, project_id):
        if self._update_handoff_active or self._startup_pending:
            return
        if not self.start_window.isVisible():
            return False
        entry = self.recents.get(project_id)
        if entry is None:
            return False
        entry = dict(entry)
        try:
            root = validate_project_deletion(entry, active_project=self.project)
            if not self.start_window.confirm_deletion(entry["name"], root):
                return False
            delete_project_directory(entry, confirmed_root=root, active_project=self.project)
        except (OSError, ValueError, TypeError, KeyError) as error:
            QMessageBox.warning(self.start_window, QCoreApplication.translate("app_controller", "Не удалось удалить проект"), str(error))
            self.start_window.refresh()
            return False
        # Only remove the shortcut after the entire directory was deleted.
        self.remove_recent(project_id)
        return True
