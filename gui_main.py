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
    try:
        installation = identify_installation()
        if installation.mode != "development":
            registration = InstallationLock(installation)
            if pending_startup:
                if len(sys.argv) != 5:
                    raise InstallationError("invalid_startup_protocol")
                from src.update_restart import StartupClient
                from src.update_process import Channel
                from src.app_info import APP_VERSION
                startup = StartupClient(sys.argv[2], Channel(int(sys.argv[3]), int(sys.argv[4])),
                                        installation, registration, APP_VERSION)
                startup.connect()
            else:
                registration.register("helper" if helper else "user")
        elif pending_startup:
            raise InstallationError("development_mode")
    except (InstallationError, OSError, ValueError) as error:
        if registration is not None:
            registration.close()
        if startup is not None:
            startup.close()
        if not helper and not pending_startup:
            from src.update_installation import InstallationReason
            startup_refusal(error.reason if isinstance(error, InstallationError)
                            else InstallationReason("registration_unavailable"))
        return 3
    try:
        if helper:
            return run_helper(sys.argv[2:])
        return _run_application(installation, registration, startup=startup)
    finally:
        cancel_all()
        if registration is not None:
            registration.close()
        if startup is not None:
            startup.close()


def _run_application(installation, registration, *, startup=None):
    parser = argparse.ArgumentParser(description="Stellaris Localizer")
    parser.add_argument("project", nargs="?", help="Путь к project.slproj")
    arguments = parser.parse_args([] if startup is not None else None)
    with (nullcontext(None) if startup is not None else LoadingSplash(installation=installation)) as loading:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication
        from src.app_settings import AppSettings
        from src.app_info import APP_VERSION
        from src.i18n import initialize_ui_language
        from src.resources import set_application_icon

        app = QApplication(sys.argv)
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

        controller = AppController(parent=app, loading=loading, installation=installation,
                                   installation_registration=registration, update_startup=startup)
        controller.launch(arguments.project)
        return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
