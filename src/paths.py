
from PySide6.QtCore import QCoreApplication
from concurrent.futures import CancelledError
from pathlib import Path
import os
import stat
from .languages import DEFAULT_TARGET_LANGUAGE, SOURCE_LANGUAGE, get_language, get_target_language


class PreviousLocalisationNotFound(ValueError):
    pass


class AmbiguousLocalisationRoot(ValueError):
    def __init__(self, count):
        self.count = count
        super().__init__(QCoreApplication.translate(
            "paths", "В выбранной папке обнаружено несколько каталогов локализации Stellaris ({0}).").format(count))


def _check_localisation_roots(selected, cancelled):
    # Nested localisation folders inside one localisation tree are not
    # independent mod roots. Language-folder names have no special meaning.
    if selected.name.casefold() == "localisation":
        return
    count = 0

    def scan_error(error):
        raise error

    for folder, directories, _ in os.walk(selected, onerror=scan_error):
        if cancelled():
            raise CancelledError()
        nested = []
        for name in directories:
            if cancelled():
                raise CancelledError()
            if name.casefold() == "localisation":
                count += 1
            else:
                nested.append(name)
        directories[:] = nested
    if count > 1:
        raise AmbiguousLocalisationRoot(count)


def previous_localisation(selected, *, cancelled=lambda: False):
    """Prefer a direct localisation child with EN files, then the selected root.

    Only the existing EN filename mask is searched; file contents are not read.
    """
    selected = Path(selected).resolve()
    # Unlike rglob, scandir reports missing/inaccessible roots to both callers.
    with os.scandir(selected):
        pass
    _check_localisation_roots(selected, cancelled)
    candidates = []
    standard = selected / "localisation"
    try:
        if stat.S_ISDIR(standard.stat().st_mode):
            candidates.append(standard)
    except (FileNotFoundError, NotADirectoryError):
        pass
    candidates.append(selected)
    for folder in candidates:
        if cancelled():
            raise CancelledError()
        with os.scandir(folder):
            pass
        for path in folder.rglob("*_l_english.yml"):
            if cancelled():
                raise CancelledError()
            if stat.S_ISREG(path.stat().st_mode):
                return folder.resolve()
    raise PreviousLocalisationNotFound(
        QCoreApplication.translate("paths", "Файлы английской локализации не найдены"))


def english_to_target_path(relative_path, target_language=DEFAULT_TARGET_LANGUAGE):
    language = get_target_language(target_language)
    source_suffix = get_language(SOURCE_LANGUAGE).file_pattern.removeprefix("*")
    relative_path = Path(relative_path)

    file_name = relative_path.name

    if file_name.casefold().endswith(source_suffix.casefold()):
        target_name = file_name[:-len(source_suffix)] + language.file_pattern.removeprefix("*")

    else:
        target_name = file_name

    return Path(*(language.id if part == SOURCE_LANGUAGE else part for part in relative_path.parent.parts)) / target_name


def english_to_russian_path(relative_path):
    """Compatibility rule for Russian callers, including the existing Deploy."""
    return english_to_target_path(relative_path, DEFAULT_TARGET_LANGUAGE)


def legacy_localisation_root(path):
    """Infer a mod root lexically, even if an old external folder is offline."""
    path = Path(path)
    for folder in (path, *path.parents):
        if folder.name.casefold() == "localisation":
            return folder.parent, path.relative_to(folder).as_posix()
    return None, ""


def mod_localisation(root):
    root = Path(root).resolve()
    localisation = root / "localisation"
    if not root.is_dir() or not localisation.is_dir():
        raise ValueError(QCoreApplication.translate("paths", "Не найдена папка localisation внутри исходного мода: {0}").format(root))
    if not localisation.resolve().is_relative_to(root):
        raise ValueError(QCoreApplication.translate("paths", "Папка localisation не должна ссылаться за пределы исходного мода."))
    return localisation
