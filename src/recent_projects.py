"""Application-local references to projects, never translation data."""

from PySide6.QtCore import QCoreApplication

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import QIODevice, QSaveFile, QStandardPaths

from .languages import DEFAULT_TARGET_LANGUAGE, is_valid_target_language


_PROJECT_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],:]|[^\s{}\[\],:"]+')


def _project_metadata_tokens(stream):
    """Stream JSON tokens without building translation/revision objects."""
    for line in stream:
        end = 0
        for match in _PROJECT_JSON_TOKEN.finditer(line):
            if line[end:match.start()].strip():
                raise ValueError("Invalid project JSON")
            yield match.group()
            end = match.end()
        if line[end:].strip():
            raise ValueError("Invalid project JSON")


def _skip_project_metadata_value(tokens, first):
    if first not in ("{", "["):
        json.loads(first)
        return
    closing = {"{": "}", "[": "]"}
    stack = [closing[first]]
    while stack:
        token = next(tokens)
        if token in closing:
            stack.append(closing[token])
        elif token in ("}", "]") and token != stack.pop():
            raise ValueError("Invalid project JSON")


def project_target_language(file_path):
    """Read only language metadata; never load a Project or its source files.

    Manifests put scalar metadata before paths, entries and revision data.
    Legacy schemas default to Russian at that payload boundary; do not scan
    their records merely to establish the absence of target_language. An
    explicit language in the header is still validated against the registry.
    """
    try:
        with Path(file_path).open(encoding="utf-8-sig") as stream:
            tokens = _project_metadata_tokens(stream)
            if next(tokens) != "{":
                return None
            metadata = {}
            token = next(tokens)
            while token != "}":
                key = json.loads(token)
                if not isinstance(key, str) or next(tokens) != ":":
                    return None
                value = next(tokens)
                if key in ("schema_version", "target_language"):
                    metadata[key] = json.loads(value)
                    if "schema_version" in metadata:
                        schema = metadata["schema_version"]
                        if type(schema) is not int or schema not in (1, 2, 3):
                            return None
                elif metadata.get("schema_version") in (1, 2) and value in ("{", "["):
                    return DEFAULT_TARGET_LANGUAGE
                else:
                    _skip_project_metadata_value(tokens, value)
                token = next(tokens)
                if token not in ("}", ","):
                    return None
                if "schema_version" in metadata and "target_language" in metadata:
                    language = metadata["target_language"]
                    return language if is_valid_target_language(language) else None
                if token == "}":
                    break
                token = next(tokens)
                if token == "}":
                    return None
            if next(tokens, None) is not None:
                return None
            schema = metadata.get("schema_version")
            if type(schema) is int and schema in (1, 2) and "target_language" not in metadata:
                return DEFAULT_TARGET_LANGUAGE
    except (OSError, ValueError, TypeError, StopIteration, RecursionError):
        pass
    return None


class RecentProjectsError(ValueError):
    pass


def path_identity(path):
    return os.path.normcase(str(Path(path).resolve()))


def is_available(entry):
    try:
        return Path(entry["path"]).is_file()
    except OSError:
        return False


class RecentProjects:
    def __init__(self, file_path=None):
        if file_path is None:
            directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
            if not directory:
                raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Не найден каталог данных приложения."))
            file_path = Path(directory) / "recent-projects.json"
        self.file_path = Path(file_path)
        self.entries = []
        self.error = None
        try:
            self.entries = self._read()
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            # Do not overwrite an unreadable list with an empty one.
            self.error = QCoreApplication.translate("recent_projects", "Не удалось прочитать список недавних проектов: {0}").format(error)

    def _read(self):
        if not self.file_path.exists():
            return []
        document = json.loads(self.file_path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("schema_version") != 1:
            raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Неподдерживаемый формат списка."))
        entries = document["projects"]
        if not isinstance(entries, list):
            raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Некорректный список проектов."))
        result = []
        ids, paths = set(), set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"project_id", "name", "path", "last_opened"}:
                raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Некорректная ссылка на проект."))
            if not all(isinstance(value, str) and value for value in entry.values()):
                raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Неполная ссылка на проект."))
            UUID(entry["project_id"])
            if not Path(entry["path"]).is_absolute() or "\0" in entry["path"]:
                raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Некорректный путь проекта."))
            identity = path_identity(entry["path"])
            if entry["project_id"] not in ids and identity not in paths:
                result.append(entry)
                ids.add(entry["project_id"])
                paths.add(identity)
        return result[:20]

    def _save(self, entries):
        if self.error:
            raise RecentProjectsError(self.error)
        payload = (json.dumps({"schema_version": 1, "projects": entries},
                              ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        output = QSaveFile(str(self.file_path))
        output.setDirectWriteFallback(False)
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            raise RecentProjectsError(output.errorString())
        if output.write(payload) != len(payload):
            output.cancelWriting()
            raise RecentProjectsError(output.errorString())
        if not output.commit():
            raise RecentProjectsError(output.errorString())
        self.entries = entries

    def record(self, project):
        path = project.file_path.resolve()
        if not path.is_file():
            raise RecentProjectsError(QCoreApplication.translate("recent_projects", "Файл проекта недоступен."))
        entry = {
            "project_id": project.project_id, "name": project.name, "path": str(path),
            "last_opened": datetime.now(timezone.utc).isoformat(),
        }
        identity = path_identity(path)
        remaining = [item for item in self.entries if item["project_id"] != project.project_id
                     and path_identity(item["path"]) != identity]
        self._save([entry, *remaining][:20])

    def remove(self, project_id):
        self._save([item for item in self.entries if item["project_id"] != project_id])

    def get(self, project_id):
        return next((item for item in self.entries if item["project_id"] == project_id), None)
