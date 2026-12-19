"""Shared read-only search; display limits belong to the UI, not match semantics."""

from dataclasses import dataclass


RESULT_LIMIT = 150


def prepare_query(text, mode, *, case_sensitive=False):
    query = text
    if len(query) >= 2 and query[0] == query[-1] == '"':
        query = query[1:-1]
    if mode == "auto":
        mode = "text"  # Compatibility for callers; no language heuristic.
    return query if case_sensitive else query.lower(), mode


def is_working_ru(row):
    """A current editable target, including untranslated source fallbacks."""
    return (row.get("kind", "ENTRY") in ("ENTRY", "DISABLED_ENTRY")
            and row.get("section", "CURRENT") == "CURRENT")


def source_text(row):
    return row.get("new_text") if row.get("new_text") is not None else row.get("old_text") or ""


def target_text(row):
    """Search presentation's target accessor; storage still uses the RU field."""
    return row.get("ru_text") or ""


def matching_fields(row, query, mode, *, case_sensitive=False):
    """Neutral field roles, shared by matching and result presentation."""
    if not query:
        return ()
    fields = []
    if mode in ("key", "text_key"):
        fields.append(("key", row.get("key") or ""))
    if mode in ("text", "text_key", "ru"):
        fields.append(("target", target_text(row)))
    if mode in ("text", "text_key", "en"):
        fields.append(("source", source_text(row)))
    return tuple(field for field, text in fields
                 if query in (text if case_sensitive else text.lower()))


def localization_matches(sources, query, mode, *, working_ru_only=False, case_sensitive=False):
    """Yield exact keys before partial keys; callers stop at limit + 1.

    Modes including keys examine exact keys across the chosen sources first.
    The second pass combines partial-key/text matches once per entry. Text-only
    modes can stop without traversing the remainder of the dataset.
    Vanilla's duplicate-definition display policy is retained.
    """
    if not query:
        return
    seen = set()
    yielded = set()
    for exact in ((True, False) if mode in ("key", "text_key") else (None,)):
        for source, rows in sources:
            if working_ru_only and (source != "mod" or mode != "ru"):
                continue
            for row_index, row in enumerate(rows):
                identity = (source, row_index)
                if identity in yielded:
                    continue
                if working_ru_only and not is_working_ru(row):
                    continue
                key = row.get("key") or ""
                if not case_sensitive:
                    key = key.lower()
                if exact is True:
                    matches = key == query
                else:
                    matches = matching_fields(row, query, mode, case_sensitive=case_sensitive)
                if not matches:
                    continue
                if source == "stellaris":
                    fingerprint = (row["key"], str(row.get("new_file") or ""),
                                   row.get("new_text") or "", row.get("ru_text") or "")
                    if fingerprint in seen:
                        continue
                    seen.add(fingerprint)
                if exact is True:
                    yielded.add(identity)
                yield source, row_index, row


@dataclass(frozen=True)
class WorkingRuMatch:
    entry_id: str | None
    row: int
    text: str
    spans: tuple[tuple[int, int], ...]  # Non-overlapping Python character offsets.

    @property
    def occurrence_count(self):
        return len(self.spans)


def match_spans(original, query, *, case_sensitive=False):
    """Exact, non-overlapping source offsets with the shared Aa semantics."""
    if not query:
        return ()
    searched = original if case_sensitive else original.lower()
    needle = query if case_sensitive else query.lower()
    positions = None
    if len(searched) != len(original):
        positions = [i for i, char in enumerate(original) for _ in char.lower()]
    spans = []
    start = searched.find(needle)
    while start >= 0:
        end = start + len(needle)
        span = (positions[start], positions[end - 1] + 1) if positions is not None else (start, end)
        if not spans or span[0] >= spans[-1][1]:
            spans.append(span)
        start = searched.find(needle, end)
    return tuple(spans)


def full_replacement_matches(rows, text, *, case_sensitive=False):
    """Read-only, unlimited RU query for replacement planning.

    Uses live RU search normalization, case matching and eligibility.
    Mutations must revalidate entry_id and text; displayed rows are not a plan.
    """
    query, mode = prepare_query(text, "ru", case_sensitive=case_sensitive)
    result = []
    for _, row_index, row in localization_matches([("mod", rows)], query, mode,
                                                 working_ru_only=True, case_sensitive=case_sensitive):
        original = row.get("ru_text") or ""
        spans = match_spans(original, query, case_sensitive=case_sensitive)
        result.append(WorkingRuMatch(row.get("entry_id"), row_index, original, spans))
    return tuple(result)
