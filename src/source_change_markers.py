"""Shared, presentation-only source state for card edges and the overview."""

NEW = 1
CHANGED = 2
DISABLED = 3

COLOR_ROLES = {
    NEW: "diff.inline.added",
    CHANGED: "status.warning_icon",
    DISABLED: "status.disabled_entry",
}


def source_marker_kind(row):
    kind = row.get("kind", "ENTRY")
    if kind == "DISABLED_ENTRY":
        return DISABLED
    if kind != "ENTRY" or row.get("section") != "CURRENT" or row.get("new_text") is None:
        return 0
    accepted = row.get("accepted_source_text")
    if accepted == row["new_text"]:
        return 0
    if accepted is not None:
        return CHANGED if row.get("needs_review") else 0
    # NEW is the result of the latest source comparison. Revision 1 is the
    # initial import, even when OLD EN was supplied and the overview is enabled.
    # Missing legacy revision metadata is not proof of a later addition.
    if (row.get("current_revision_id", 1) > 1 and row.get("source_status") == "NEW"
            and not row.get("restored_from_archive") and row.get("translation_status") != "OK"):
        return NEW
    return 0
