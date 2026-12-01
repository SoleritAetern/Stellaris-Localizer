from collections import defaultdict
from pathlib import Path
import re

from src.parser import parse_localization_folder
from src.paths import english_to_target_path
from src.languages import DEFAULT_TARGET_LANGUAGE, get_target_language


def validate_build(new_en_path, output_ru_path, *, target_language=DEFAULT_TARGET_LANGUAGE, source_prefix=""):
    language = get_target_language(target_language)
    issues = []

    new_files, new_entries = parse_localization_folder(
        new_en_path,
        language="english",
        )
    ru_files, ru_entries = parse_localization_folder(
        output_ru_path,
        language=language.id,
        )

    # Expected target files retain the EN template's relative structure.
    expected_files = {
        english_to_target_path(
            Path(source_prefix) / file_path.relative_to(new_en_path), language.id
        )
        for file_path in new_files
    }

    actual_files = {
        file_path.relative_to(output_ru_path)
        for file_path in ru_files
    }

    header_pattern = re.compile(re.escape(language.header) + r"\s*(?:#.*)?")
    for file_path in ru_files:
        with file_path.open("r", encoding="utf-8-sig") as stream:
            header = next((line.strip() for line in stream
                           if line.strip() and not line.lstrip().startswith("#")), "")
        if not header_pattern.fullmatch(header):
            issues.append(f"WRONG HEADER | {file_path.relative_to(output_ru_path)} | expected {language.header}")

    missing_files = expected_files - actual_files
    extra_files = actual_files - expected_files

    for file_path in sorted(missing_files):
        issues.append(
            f"MISSING FILE | {file_path}"
        )

    for file_path in sorted(extra_files):
        issues.append(
            f"EXTRA FILE | {file_path}"
        )

    expected_keys = defaultdict(list)

    for entry in new_entries:
        russian_path = english_to_target_path(
            Path(source_prefix) / entry["relative_path"], language.id
        )

        expected_keys[russian_path].append(
            entry["key"]
        )

    actual_keys = defaultdict(list)

    for entry in ru_entries:
        actual_keys[entry["relative_path"]].append(
            entry["key"]
        )

    for file_path in sorted(expected_files):
        expected = expected_keys[file_path]
        actual = actual_keys[file_path]

        if expected == actual:
            continue

        expected_set = set(expected)
        actual_set = set(actual)

        missing_keys = expected_set - actual_set
        extra_keys = actual_set - expected_set

        for key in sorted(missing_keys):
            issues.append(
                f"MISSING KEY | {file_path} | {key}"
            )

        for key in sorted(extra_keys):
            issues.append(
                f"EXTRA KEY | {file_path} | {key}"
            )

        if (
            not missing_keys
            and not extra_keys
            and expected != actual
        ):
            issues.append(
                f"WRONG ORDER | {file_path}"
            )

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "new_files": len(new_files),
        "ru_files": len(ru_files),
        "new_entries": len(new_entries),
        "ru_entries": len(ru_entries),
    }
