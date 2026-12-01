
from PySide6.QtCore import QCoreApplication
import re
import shutil
import os
import time
from pathlib import Path

from src.localization_document import read_documents
from src.localization_syntax import parse_entry_line, disabled_entry_parts, is_whitespace_text, escape_localization_text
from src.paths import english_to_target_path
from src.languages import DEFAULT_TARGET_LANGUAGE, get_target_language
from src.export_cleanup import ExportStaging


def _replace_export_path(source, destination):
    """Retry short-lived Windows sharing/access failures; never remove a target."""
    for attempt in range(4):
        try:
            os.replace(source, destination)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 3:
                raise
            time.sleep(0.05 * (2 ** attempt))


def _publication_error(output_path, error, *, recovery=None):
    if getattr(error, "winerror", None) in (5, 32, 33):
        message = (
            QCoreApplication.translate("exporter", "Не удалось заменить файлы экспорта. Папка или один из файлов используется другой программой. Закройте использующую их программу и повторите экспорт.")
        )
        if error.winerror == 5:
            message += QCoreApplication.translate("exporter", "\nWindows также может возвращать этот отказ при недостаточных правах доступа к папке.")
    else:
        message = QCoreApplication.translate("exporter", "Не удалось заменить файлы экспорта. Новые файлы не сохранены.")
    message += (QCoreApplication.translate("exporter", "\n\nПредыдущий результат сохранён: {0}").format(recovery) if recovery is not None
                else QCoreApplication.translate("exporter", "\n\nПредыдущий результат не изменён."))
    message += QCoreApplication.translate("exporter", "\nПапка: {0}\nДетали: {1}").format(output_path, error)
    return OSError(message)


def build_russian_localization(new_en_path, ru_index, output_path, *, documents=None, rows=(), source_prefix="",
                               target_language=DEFAULT_TARGET_LANGUAGE, cleanup_warning=None):
    """Build completely before replacing OUTPUT; retain the previous result on failure."""
    target_language = get_target_language(target_language).id
    output_path = Path(output_path).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    maintenance = ExportStaging(output_path.parent, cleanup_warning)
    temporary = maintenance.path
    backup, staged = temporary / "previous", temporary / "result"
    preserve_backup = False
    try:
        result = _build_russian_localization(Path(new_en_path), ru_index, staged, documents=documents, rows=rows,
                                             source_prefix=source_prefix, target_language=target_language)
        publication_attempted = False
        try:
            # Keep backups until publication or rollback has fully completed,
            # including interruptions immediately after a successful rename.
            preserve_backup = True
            if output_path.exists():
                _replace_export_path(output_path, backup)
            publication_attempted = True
            _replace_export_path(staged, output_path)
        except BaseException as publication_error:
            try:
                # A missing staged directory proves that its rename completed,
                # even if the call was interrupted before returning to Python.
                if publication_attempted and not staged.exists() and output_path.exists():
                    shutil.rmtree(output_path)
                if backup.exists():
                    _replace_export_path(backup, output_path)
            except BaseException as rollback_error:
                failure = _publication_error(output_path, publication_error, recovery=backup)
                failure.args = (str(failure) + QCoreApplication.translate("exporter", "\nАвтоматическое восстановление не удалось: {0}").format(rollback_error),)
                if not isinstance(publication_error, Exception):
                    publication_error.add_note(str(failure))
                    raise publication_error from rollback_error
                if not isinstance(rollback_error, Exception):
                    rollback_error.add_note(str(failure))
                    raise
                raise failure from rollback_error
            preserve_backup = False
            if isinstance(publication_error, OSError):
                raise _publication_error(output_path, publication_error) from publication_error
            raise
        preserve_backup = False
        return result
    finally:
        maintenance.finish(not preserve_backup)


def export_to_directory(new_en_path, ru_index, output_path, *, documents=None, rows=(), source_prefix="",
                        confirm_overwrite=None, target_language=DEFAULT_TARGET_LANGUAGE, cleanup_warning=None):
    """Standalone export: stage fully, replace exact output files, leave other files alone."""
    target_language = get_target_language(target_language).id
    from .deployment import target_file, file_hash

    output_path = Path(output_path).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    maintenance = ExportStaging(output_path.parent, cleanup_warning)
    temporary = maintenance.path
    staged, backup = temporary / "result", temporary / "previous"
    keep_backup = False
    try:
        result = _build_russian_localization(Path(new_en_path), ru_index, staged, documents=documents,
                                             rows=rows, source_prefix=source_prefix, target_language=target_language)
        names = [path.relative_to(staged).as_posix() for path in staged.rglob("*") if path.is_file()]
        expected = {}
        for name in names:
            destination = target_file(output_path, name)
            if destination.exists() and not destination.is_file():
                raise ValueError(QCoreApplication.translate("exporter", "Вместо файла экспорта найдена папка: {0}").format(name))
            expected[name] = file_hash(destination) if destination.exists() else None
        existing = [name for name, digest in expected.items() if digest is not None]
        if existing and (confirm_overwrite is None or not confirm_overwrite(existing)):
            return None
        written, moved, created = [], [], []

        def ensure_directory(path):
            missing = []
            while not path.exists():
                missing.append(path)
                path = path.parent
            for path in reversed(missing):
                # Record intent first; mkdir may complete before an interrupt.
                created.append(path)
                path.mkdir()

        try:
            # Fail closed: only a completed publication/rollback permits cleanup.
            keep_backup = True
            for name in names:
                destination = target_file(output_path, name)
                digest = file_hash(destination) if destination.is_file() else None
                if digest != expected[name] or (destination.exists() and not destination.is_file()):
                    raise ValueError(QCoreApplication.translate("exporter", "Файл изменился после выбора экспорта: {0}. Повторите экспорт.").format(name))
                ensure_directory(destination.parent)
                if digest is not None:
                    saved = backup / name
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    # Record moves before calling into the OS; rollback checks
                    # which renames actually completed instead of trusting returns.
                    moved.append((saved, destination))
                    _replace_export_path(destination, saved)
                source = staged / name
                written.append((source, destination))
                _replace_export_path(source, destination)
        except BaseException as error:
            try:
                for source, path in reversed(written):
                    # Do not remove a destination unless the staged file moved.
                    if not source.exists() and path.exists():
                        path.unlink()
                for saved, destination in reversed(moved):
                    if saved.exists():
                        _replace_export_path(saved, destination)
                for path in reversed(created):
                    if path.exists():
                        path.rmdir()
            except BaseException as rollback_error:
                failure = OSError(QCoreApplication.translate("exporter", "Экспорт не завершён. Резервные файлы для восстановления: {0}\nНе удалось сохранить новые файлы: {1}\nНе удалось восстановить прежние файлы: {2}").format(backup, error, rollback_error))
                if not isinstance(error, Exception):
                    error.add_note(str(failure))
                    raise error from rollback_error
                if not isinstance(rollback_error, Exception):
                    rollback_error.add_note(str(failure))
                    raise
                raise failure from error
            keep_backup = False
            if not isinstance(error, Exception):
                raise
            raise OSError(QCoreApplication.translate("exporter", "Не удалось сохранить файлы экспорта. Предыдущие файлы сохранены.\nПроверьте права доступа и закройте программы, использующие папку.\n{0}\n{1}").format(output_path, error)) from error
        keep_backup = False
        return result
    finally:
        maintenance.finish(not keep_backup)


def _build_russian_localization(new_en_path, ru_index, output_path, *, documents=None, rows=(), source_prefix="",
                                target_language=DEFAULT_TARGET_LANGUAGE):
    language = get_target_language(target_language)
    missing_keys = []
    output_path.mkdir(parents=True, exist_ok=False)
    documents = documents if documents is not None else read_documents(new_en_path)
    by_id = {row["entry_id"]: row for row in rows if row.get("entry_id")}
    english_files = []
    outputs = set()
    for document in documents:
        relative_path = Path(document.file)
        if relative_path.is_absolute() or relative_path.drive or ".." in relative_path.parts:
            raise ValueError(QCoreApplication.translate("exporter", "Документ выходит за пределы папки экспорта"))
        english_files.append(new_en_path / relative_path)
        source_relative = Path(source_prefix) / relative_path
        if source_relative.is_absolute() or source_relative.drive or ".." in source_relative.parts:
            raise ValueError(QCoreApplication.translate("exporter", "Путь localisation выходит за пределы экспорта"))
        russian_relative_path = english_to_target_path(source_relative, language.id)
        identity = russian_relative_path.as_posix().casefold()
        if identity in outputs:
            raise ValueError(QCoreApplication.translate("exporter", "Несколько исходных файлов преобразуются в один файл перевода: {0}").format(russian_relative_path))
        outputs.add(identity)
        russian_file = output_path / russian_relative_path
        russian_file.parent.mkdir(parents=True, exist_ok=True)
        output_lines = []
        for element in document.elements:
            raw = element.raw
            if element.kind == "HEADER":
                output_lines.append(re.sub(r"l_english(?=:)", language.header.removesuffix(":"), raw, count=1))
                continue
            if element.kind not in ("ENTRY", "DISABLED_ENTRY"):
                output_lines.append(raw)
                continue
            body = raw.rstrip("\r\n")
            ending = raw[len(body):]
            disabled = disabled_entry_parts(body) if element.kind == "DISABLED_ENTRY" else None
            match = disabled[1] if disabled else parse_entry_line(body)[0]
            if match is None:
                output_lines.append(raw)
                continue
            row = by_id.get(element.entry_id)
            if row is not None and row.get("section") == "REMOVED":
                continue
            candidates = ru_index.get(match["key"], [])
            translation = row["ru_text"] if row is not None else (candidates[0]["text"] if candidates else None)
            if is_whitespace_text(match["text"]):
                translation = match["text"]
            if translation is None:
                translation = match["text"]
                missing_keys.append({"key": match["key"], "file": russian_relative_path})
            trailing = match["trailing"]
            if row is not None and "ru_comment" in row:
                trailing = (row.get("ru_comment_trailing") or "") if row["ru_comment"] is not None else ""
            elif candidates and "comment" in candidates[0]:
                trailing = candidates[0].get("comment_trailing") or ""
            # Versions are insignificant; preserve indentation, comments and line endings.
            prefix = disabled[0] if disabled else ""
            translation = escape_localization_text(translation)
            output_lines.append(prefix + f'{match["indent"]}{match["key"]}: "{translation}"' + trailing + ending)
        with russian_file.open("w", encoding="utf-8-sig", newline="") as stream:
            stream.writelines(output_lines)
    return english_files, missing_keys


def build_ru_index_from_rows(rows):
    ru_index = {}

    for row in rows:
        if row["new_text"] is None:
            continue

        if row["ru_text"] is None:
            continue

        key = row["key"]

        ru_index[key] = [
            {
                "key": key,
                "text": row["ru_text"],
                **({"comment": row["ru_comment"], "comment_trailing": row.get("ru_comment_trailing", "")}
                   if "ru_comment" in row else {}),
            }
        ]

    return ru_index
