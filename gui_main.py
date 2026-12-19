import argparse
import sys
from contextlib import nullcontext

from src.loading_splash import HELPER_FLAG, LoadingSplash, cancel_all, run_helper
from src.update_installation import (InstallationError, InstallationLock,
                                     identify_installation, startup_refusal)


def main():
    # Registration precedes Qt, splash creation, settings and project work.
    helper = len(sys.argv) > 1 and sys.argv[1] == HELPER_FLAG
    pending_startup = len(sys.argv) > 1 and sys.argv[1] == "--sl-update-startup"
    registration = None
    startup = None
    log = None
    stage = "entry"
    if pending_startup and len(sys.argv) > 2:
        try:
            from src.update_handoff import OperationLog
            log = OperationLog.for_startup(sys.argv[2])
        except Exception:
            pass
        if log is not None:
            log.safe_event("client_entry", stage=stage)
            log.safe_event("client_startup_mode_recognized")
    try:
        stage = "identify_installation"
        installation = identify_installation()
        if installation.mode != "development":
            stage = "open_registration"
            registration = InstallationLock(installation)
            if pending_startup:
                if len(sys.argv) != 5:
                    raise InstallationError("invalid_startup_protocol")
                from src.update_restart import StartupClient
                from src.update_process import Channel
                from src.app_info import APP_VERSION
                stage = "create_startup_client"
                startup = StartupClient(sys.argv[2], Channel(int(sys.argv[3]), int(sys.argv[4])),
                                        installation, registration, APP_VERSION, log=log)
                startup.connect()
            else:
                registration.register("helper" if helper else "user")
        elif pending_startup:
            raise InstallationError("development_mode")
    except (InstallationError, OSError, ValueError) as error:
        if startup is not None:
            startup.diagnostic("client_startup_failed", error=error)
        elif log is not None:
            log.safe_event("client_startup_failed", stage=stage, error=error)
        if registration is not None:
            registration.close()
        if startup is not None:
            startup.close()
        if not helper and not pending_startup:
            if isinstance(error, InstallationError) and error.reason.code == "installation_recovery_required":
                try:
                    from src.update_recovery import resume_on_start
                    if resume_on_start(installation):
                        return 0
                except Exception:
                    pass  # An ambiguous journal must keep the startup barrier closed.
            from src.update_installation import InstallationReason
            startup_refusal(error.reason if isinstance(error, InstallationError)
                            else InstallationReason("registration_unavailable"))
        return 3
    except BaseException as error:
        if log is not None:
            log.safe_event("client_unhandled_exception", stage=stage, error=error)
        raise
    if startup is not None:
        previous_hook = sys.excepthook
        def startup_exception_hook(kind, error, tb):
            if not startup.committed:
                startup.diagnostic("client_unhandled_exception", error=error)
            previous_hook(kind, error, tb)
        sys.excepthook = startup_exception_hook
    try:
        if helper:
            return run_helper(sys.argv[2:])
        return _run_application(installation, registration, startup=startup)
    except BaseException as error:
        if startup is not None:
            startup.diagnostic("client_unhandled_exception", error=error)
        raise
    finally:
        if startup is not None:
            sys.excepthook = previous_hook
            startup.diagnostic("client_main_finishing")
        cancel_all()
        if registration is not None:
            registration.close()
            if startup is not None:
                startup.diagnostic("client_registration_released")
        if startup is not None:
            startup.close()
            startup.diagnostic("client_finished")


def _run_application(installation, registration, *, startup=None):
    parser = argparse.ArgumentParser(description="Stellaris Localizer")
    parser.add_argument("project", nargs="?", help="Путь к project.slproj")
    arguments = parser.parse_args([] if startup is not None else None)
    with (nullcontext(None) if startup is not None else LoadingSplash(installation=installation)) as loading:
        if startup is not None:
            startup.stage = "qt_initialization"
            startup.diagnostic("client_qt_initializing")
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication
        from src.app_settings import AppSettings
        from src.app_info import APP_VERSION
        from src.i18n import initialize_ui_language
        from src.resources import set_application_icon

        app = QApplication(sys.argv)
        if startup is not None:
            startup.diagnostic("client_qt_initialized")
            startup.stage = "ui_initialization"
        app.setOrganizationName("StellarisLocalizer")
        app.setApplicationName("StellarisLocalizer")
        app.setApplicationVersion(APP_VERSION)
        app.aboutToQuit.connect(cancel_all)
        initialize_ui_language(app, AppSettings().ui_language)
        if loading is not None:
            loading.set_status(QCoreApplication.translate("loading_splash", "Подготовка приложения…"))
        set_application_icon(app)
        from src.gui import apply_dark_theme
        from src.app_controller import AppController
        apply_dark_theme(app)

        if startup is not None:
            startup.stage = "controller_creation"
            startup.diagnostic("client_controller_creating")
        controller = AppController(parent=app, loading=loading, installation=installation,
                                   installation_registration=registration, update_startup=startup)
        controller.launch(arguments.project)
        result = app.exec()
        if startup is not None:
            startup.diagnostic("client_event_loop_finished", process_exit_code=result)
        return result


if __name__ == "__main__":
    raise SystemExit(main())
