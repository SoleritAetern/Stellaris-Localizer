"""Immutable source imports and entry identity reconciliation."""

from PySide6.QtCore import QCoreApplication

from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4
from pathlib import Path

from src.diff import compare_indexes
from src.parser import build_key_index, canonical_entries
from src.translation_baseline import initialize_baseline, refresh_baseline
from src.view_model import build_localization_rows
from src.history import restore_translation
from src.languages import DEFAULT_TARGET_LANGUAGE


def revision_record(revision_id, snapshot, label=None):
    return {"revision_id": revision_id, "created_at": datetime.now(timezone.utc).isoformat(),
            "snapshot": snapshot, "label": label}


def reconcile_entries(previous, new_entries, revision_id, *, rename_matches=None, archive_matches=None,
                      occurrence_matches=None, new_entry_ids=None, evidence=None, stable_locations=(),
                      target_language=DEFAULT_TARGET_LANGUAGE):
    from src.initial_import import location, normalized_file
    from src.source_occurrences import SourceOccurrencePlan, PAYLOAD_FIELDS

    previous = list(previous)
    new_entries = [dict(e, file=str(e["relative_path"])) for e in canonical_entries(new_entries)]
    by_id = {r["entry_id"]: r for r in previous}
    if len(by_id) != len(previous):
        raise ValueError(QCoreApplication.translate("source_revisions", "В результатах анализа повторяется идентификатор записи. Повторите обновление источников."))
    if occurrence_matches is None:
        projected = [m for mapping in (rename_matches, archive_matches) if mapping is not None
                     for m in mapping.values() if "occurrences" in m]
        if projected:
            occurrence_matches = {}
            for match in projected:
                for target, binding in match["occurrences"].items():
                    if target in occurrence_matches:
                        raise ValueError(QCoreApplication.translate("source_revisions", "Несколько решений для одного вхождения."))
                    occurrence_matches[target] = binding
            # Projection maps contain chosen transfers only. Exact current
            # occurrences still need their proven links for older API callers.
            base = SourceOccurrencePlan(previous, new_entries, current_only=True, stable_locations=stable_locations)
            for target, binding in base.automatic.items():
                occurrence_matches.setdefault(target, binding)
        elif rename_matches is None and archive_matches is None:
            plan = SourceOccurrencePlan(previous, new_entries, evidence=evidence, stable_locations=stable_locations)
            occurrence_matches = plan.resolve({})
            new_entry_ids = new_entry_ids or plan.new_ids
        else:
            plan = SourceOccurrencePlan(previous, new_entries, current_only=True, stable_locations=stable_locations)
            for key, match in (rename_matches or {}).items():
                targets = [e for e in new_entries if e["key"] == key and location(e) not in plan.automatic]
                candidates = [dict(key=r["key"], text=r["new_text"], line=r["new_line"],
                                   relative_path=r["new_file"], kind=r.get("kind", "ENTRY"), entry_id=r["entry_id"])
                              for r in previous if r["section"] == "CURRENT" and r["key"] == match["old_key"]]
                left, right = plan.match_group(targets, candidates, score=match.get("score"))
                if left and right:
                    raise ValueError(QCoreApplication.translate("source_revisions", "Выберите конкретное прежнее вхождение."))
            claimed = [m["entry_id"] for m in (archive_matches or {}).values()]
            if len(claimed) != len(set(claimed)):
                raise ValueError(QCoreApplication.translate("source_revisions", "Одна старая запись не может быть назначена двум новым вхождениям."))
            for key, match in (archive_matches or {}).items():
                old = by_id.get(match["entry_id"])
                if old is None or old["section"] != "REMOVED":
                    raise ValueError(QCoreApplication.translate("source_revisions", "Некорректное архивное сопоставление."))
                targets = [e for e in new_entries if e["key"] == key and location(e) not in plan.automatic]
                candidate = dict(key=old["key"], text=old.get("old_text"), line=old.get("old_line"),
                                 relative_path=old.get("old_file") or Path(""), kind=old.get("kind", "ENTRY"), entry_id=old["entry_id"])
                left, right = plan.match_group(targets, [candidate], archived=True, score=match.get("score"))
                if left and right:
                    raise ValueError(QCoreApplication.translate("source_revisions", "Выберите конкретное прежнее вхождение."))
            if plan.reviews:
                raise ValueError(QCoreApplication.translate("source_revisions", "Выберите действие для каждой записи, требующей решения."))
            occurrence_matches = plan.automatic
    targets = {location(e) for e in new_entries}
    if not occurrence_matches.keys() <= targets:
        raise ValueError(QCoreApplication.translate("source_revisions", "Решение относится к отсутствующему новому вхождению."))
    used, identities = set(), set()
    for binding in occurrence_matches.values():
        if binding is None:
            continue
        old = by_id.get(binding["entry_id"])
        if old is None or bool(binding.get("archive")) != (old["section"] == "REMOVED"):
            raise ValueError(QCoreApplication.translate("source_revisions", "Некорректное вхождение в плане обновления."))
        identity = binding.get("clone_id") or old["entry_id"]
        if identity in identities or (binding.get("clone_id") and (identity in by_id
                or old.get("translation_origin") != "initial_ru" or old.get("removed_revision_id") != 1
                or old.get("ignored_diagnostics") or "snapshot_ru_file" not in binding)):
            raise ValueError(QCoreApplication.translate("source_revisions", "Одна старая запись не может быть назначена двум новым вхождениям."))
        identities.add(identity)
    # Fresh source rows are built per physical occurrence, independently of the
    # key-level rename comparison (a renamed occurrence may share its old key).
    new_index = build_key_index(new_entries)
    results = compare_indexes({}, new_index, {}, has_old_source=False)
    fresh = build_localization_rows(new_entries, {}, new_index, {}, results, target_language=target_language)
    rows = []
    for row in fresh:
        target = (row["key"], row.get("kind", "ENTRY"), str(row["new_file"]), row["new_line"])
        binding = occurrence_matches.get(target)
        old = by_id[binding["entry_id"]] if binding is not None else None
        if old is not None:
            if not binding.get("clone_id"):
                if old["entry_id"] in used:
                    raise ValueError(QCoreApplication.translate("source_revisions", "Одна старая запись не может быть назначена двум новым вхождениям."))
                used.add(old["entry_id"])
            if old["section"] == "REMOVED":
                restore_translation(row, old, revision_id, force_review=binding.get("force_review", False))
                if binding.get("clone_id"):
                    row.update(entry_id=binding["clone_id"], ru_file=Path(binding["snapshot_ru_file"]),
                               ru_line=binding["snapshot_ru_line"])
                row.update(source_status="NEW", old_text=None, old_file=None, old_line=None,
                           old_key=old["key"], rename_score=binding.get("score"))
            else:
                for name in ("entry_id", "ru_file", "ru_line", *PAYLOAD_FIELDS):
                    if name in old:
                        row[name] = deepcopy(old[name])
                row.update(old_key=old["key"], rename_score=binding.get("score"), old_text=old["new_text"],
                           old_file=old["new_file"], old_line=old["new_line"])
                changed = old["new_text"] != row["new_text"]
                if old["key"] != row["key"]:
                    status = "RENAMED_CHANGED" if changed else "RENAMED"
                elif normalized_file(old["new_file"]) != normalized_file(row["new_file"]):
                    status = "MOVED_CHANGED" if changed else "MOVED"
                else:
                    status = "CHANGED" if changed else "UNCHANGED"
                row["source_status"] = status
                refresh_baseline(row, revision_id)
        else:
            row.update(entry_id=(new_entry_ids or {}).get(target) or str(uuid4()), old_key=None, rename_score=None,
                       source_status="NEW", translation_state="untranslated", translation_origin="en_fallback", needs_review=False)
            initialize_baseline(row, revision_id)
        # Import-only input for initialize_baseline(), not a persisted row field.
        # Confirmed author comments live in accepted_source_comment.
        row.pop("old_comment", None)
        rows.append(row)
    for old in previous:
        if old["entry_id"] in used:
            continue
        row = deepcopy(old)
        if old["section"] == "CURRENT":
            row.update(old_text=old["new_text"], old_file=old["new_file"], old_line=old["new_line"],
                       old_key=old["key"], new_text=None, new_file=None, new_line=None, target_ru_file=None,
                       section="REMOVED", source_status="REMOVED", position=None, removed_revision_id=revision_id)
        refresh_baseline(row, revision_id)
        row.pop("old_comment", None)
        rows.append(row)
    if len({r["entry_id"] for r in rows}) != len(rows):
        raise ValueError(QCoreApplication.translate("source_revisions", "После обновления повторяется идентификатор записи."))
    return rows
