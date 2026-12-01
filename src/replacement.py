"""Literal replacement match offsets."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReplaceMatch:
    row: int
    start: int
    text: str


def find_matches(rows, query, file_path=None, *, include_untranslated=True, row_indexes=None):
    """Offsets use Python characters; escapes such as literal \\n are untouched."""
    if not query:
        return []
    matches = []
    for index, row in enumerate(rows):
        if row_indexes is not None and index not in row_indexes:
            continue
        if file_path is not None and (row["new_file"] or row["old_file"]) != file_path:
            continue
        if not include_untranslated and (
            row.get("translation_origin") == "en_fallback"
            or row.get("translation_state") == "untranslated"
        ):
            continue
        text = row["ru_text"] or ""
        start = text.find(query)
        while start >= 0:
            matches.append(ReplaceMatch(index, start, text))
            start = text.find(query, start + len(query))
    return matches
