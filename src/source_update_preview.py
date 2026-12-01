"""Read-only source analysis. Temporary bytes never become a revision until Apply."""

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

from contextlib import contextmanager
from copy import deepcopy
from collections import Counter, defaultdict
from pathlib import Path
import shutil
import tempfile

from src.deployment import file_hash
from src.parser import build_key_index, parse_localization_folder
from src.paths import legacy_localisation_root
from src.source_revisions import reconcile_entries
from src.initial_import import location
from src.source_occurrences import SourceOccurrencePlan, ArchiveEvidence, stable_source_locations, source_entry, payload
from src.translation_baseline import has_translation


CATEGORIES = {
    "changed": QT_TRANSLATE_NOOP("source_update_preview", "Изменено"), "new": QT_TRANSLATE_NOOP("source_update_preview", "Новое"), "removed": QT_TRANSLATE_NOOP("source_update_preview", "Удалено"),
    "moved": QT_TRANSLATE_NOOP("source_update_preview", "Переименовано/перемещено"), "disabled": QT_TRANSLATE_NOOP("source_update_preview", "Отключено"),
    "enabled": QT_TRANSLATE_NOOP("source_update_preview", "Включено обратно"), "files_added": QT_TRANSLATE_NOOP("source_update_preview", "Добавлены файлы"),
    "files_removed": QT_TRANSLATE_NOOP("source_update_preview", "Удалены файлы"), "returned": QT_TRANSLATE_NOOP("source_update_preview", "Возвращённые записи"), "confirm": QT_TRANSLATE_NOOP("source_update_preview", "Требуют подтверждения"),
    "unverified": QT_TRANSLATE_NOOP("source_update_preview", "Прежний перевод без EN"),
}


def source_identity(rows):
    # Working RU/baseline may be committed on Apply; source identity must not change.
    return [(row.get("entry_id"), row["key"], row["section"], row.get("kind", "ENTRY"),
             row.get("new_text"), row.get("new_file"), row.get("new_line"),
             row.get("old_text"), row.get("old_file"), row.get("old_line")) for row in rows]


class SourceUpdateAnalysis:
    def __init__(self, project, source, staged):
        self.project_id = project.project_id
        self.target_language = project.target_language
        self.project_path = project.file_path
        self.revision_id = project.current_revision_id
        self.previous = deepcopy([*project.entries, *project.removed_entries])
        self.identity = source_identity(self.previous)
        self.source, self.staged = source, staged
        _, prefix = legacy_localisation_root(source)
        self.prefix = "" if prefix == "." else prefix
        self.diagnostics, self.fixes = [], []
        files, self.entries = parse_localization_folder(staged, "english", diagnostics=self.diagnostics,
                                                        source="new_en", auto_fixes=self.fixes)
        self.hashes = {path.relative_to(staged): file_hash(path) for path in files}
        self.previous_by_id = {row["entry_id"]: row for row in self.previous}
        self.plan = SourceOccurrencePlan(self.previous, self.entries, evidence=ArchiveEvidence(project),
            stable_locations=stable_source_locations(project, self.entries, staged, self.prefix))
        self._prepare_review_groups()
        for match in self.reviews.values():
            first = self.previous_by_id[match["candidates"][0]]
            match.update(old=source_entry(first), has_ru=any(self.previous_by_id[i].get("ru_text") is not None
                         for i in match["candidates"]), return_kind="unknown_source" if first["section"] == "REMOVED"
                         and first.get("old_text") is None and first.get("accepted_source_text") is None else "possible")
            match["archive_candidates"] = [source_entry(self.previous_by_id[i]) for i in match["candidates"]
                                            if self.previous_by_id[i]["section"] == "REMOVED"]
        self.automatic_matches = self._project_matches(self.plan.automatic, archive=False, renames_only=True)
        self.automatic_archive = self._project_matches(self.plan.automatic, archive=True)
        # Cache unaffected rows; changing one decision never rebuilds the entire list.
        self.review_keys = {r["new"]["key"] for r in self.reviews.values()}
        self.review_keys.update(self.previous_by_id[i]["key"] for r in self.reviews.values() for i in r["candidates"])
        neighbours = {}
        for target, binding in self.plan.automatic.items():
            old_key = self.previous_by_id[binding["entry_id"]]["key"]
            new_key = self.plan.new_by_location[target]["key"]
            neighbours.setdefault(old_key, set()).add(new_key)
            neighbours.setdefault(new_key, set()).add(old_key)
        pending = list(self.review_keys)
        while pending:
            key = pending.pop()
            for other in neighbours.get(key, ()):
                if other not in self.review_keys:
                    self.review_keys.add(other)
                    pending.append(other)
        self.review_previous = [row for row in self.previous if row["key"] in self.review_keys]
        self.review_entries = [entry for entry in self.entries if entry["key"] in self.review_keys]
        provisional = reconcile_entries(self.previous, self.entries, self.revision_id + 1,
                                        target_language=self.target_language,
            occurrence_matches=self.plan.automatic, new_entry_ids=self.plan.new_ids)
        self.base_rows = [row for row in provisional if row["key"] not in self.review_keys]
        old = [source_entry(row) for row in self.previous if row["section"] == "CURRENT"]
        self.old_by_key = build_key_index(old)
        self.new_by_key = build_key_index(self.entries)
        old_files = {(Path(project.current_source_prefix) / doc.file).as_posix() for doc in project.documents}
        new_files = {(Path(self.prefix) / path).as_posix() for path in self.hashes}
        self.added_files, self.removed_files = sorted(new_files - old_files), sorted(old_files - new_files)
        self.old_prefix = project.current_source_prefix
        self.source_counts, self.source_items = self._source_changes()

    def _prepare_review_groups(self):
        """Present equivalent choices without changing physical 1:1 bindings.

        Every displayed option must supply a distinct old ID to every member.
        Shared candidates, insufficient capacity and differing source evidence
        keep their original individual decisions. Never synthesize a clone.
        """
        physical = self.plan.reviews
        self.reviews = dict(physical)
        self.review_members = {key: (key,) for key in physical}
        self.review_options = {}
        groups = defaultdict(list)
        claims = Counter(identity for review in physical.values() for identity in review["candidates"])
        automatic_ids = {binding["entry_id"] for binding in self.plan.automatic.values()}
        for key, review in physical.items():
            entry = review["new"]
            groups[(entry["key"], entry["text"], entry.get("kind", "ENTRY"), entry.get("trailing", ""))].append(key)
        for members in groups.values():
            candidates = set(physical[members[0]]["candidates"])
            if (any(set(physical[key]["candidates"]) != candidates for key in members)
                    or any(claims[identity] != len(members) or identity in automatic_ids for identity in candidates)):
                continue
            entry = physical[members[0]]["new"]
            options = defaultdict(list)
            previous_text = source_entry(self.previous_by_id[physical[members[0]]["candidates"][0]])["text"]
            for identity in physical[members[0]]["candidates"]:
                row = self.previous_by_id[identity]
                old = source_entry(row)
                # A common old EN may have changed uniformly. That permits a
                # shared manual choice, not automatic acceptance of the change.
                # Unknown/different old sources or key renames stay individual.
                if (previous_text is None or old["text"] != previous_text
                        or (old["key"], old["kind"]) != (entry["key"], entry.get("kind", "ENTRY"))):
                    break
                signature = (row["section"], old["trailing"], row.get("removed_revision_id"),
                             row.get("last_source_prefix"), payload(row))
                options[signature].append(identity)
            else:
                if any(len(values) < len(members) for values in options.values()):
                    continue  # A single selected RU cannot fill two physical rows.
                ordered = sorted(members, key=lambda key: location(physical[key]["new"]))
                choices = {}
                for values in options.values():
                    values.sort(key=lambda identity: (str(source_entry(self.previous_by_id[identity])["relative_path"]),
                                                     source_entry(self.previous_by_id[identity])["line"] or 0, identity))
                    choices[values[0]] = dict(zip(ordered, values))
                automatic = (len(choices) == 1 and previous_text == entry["text"]
                             and all(self.previous_by_id[i]["section"] == "CURRENT"
                                     and has_translation(self.previous_by_id[i])
                                     and self.previous_by_id[i].get("ru_text") is not None for i in candidates))
                if automatic:
                    for key, identity in next(iter(choices.values())).items():
                        review = physical[key]
                        self.plan.automatic[location(review["new"])] = self.plan.binding(identity, score=review.get("score"))
                        self.plan.used.add(identity)
                        del physical[key]
                self.plan.guard([self.previous_by_id[i] for i in candidates])
                first = members[0]
                for key in members:
                    del self.reviews[key], self.review_members[key]
                if not automatic:
                    self.reviews[first] = dict(physical[first], candidates=list(choices))
                    self.review_members[first] = tuple(ordered)
                    self.review_options[first] = choices
        self.reviews = {key: self.reviews[key] for key in physical if key in self.reviews}

    def _expand_decisions(self, decisions):
        if not decisions.keys() <= self.reviews.keys():
            raise ValueError(QCoreApplication.translate("source_occurrences", "Выберите действие для каждой записи, требующей решения."))
        expanded = {}
        for key, value in decisions.items():
            if value is False:
                expanded.update((member, False) for member in self.review_members[key])
            else:
                options = self.review_options.get(key)
                if options is None:
                    expanded[key] = value
                    continue
                if value is True and len(options) == 1:
                    value = next(iter(options))
                if not isinstance(value, str) or value not in options:
                    raise ValueError(QCoreApplication.translate("source_occurrences", "Выберите конкретное прежнее вхождение."))
                expanded.update(options[value])
        return expanded

    def _source_changes(self):
        """Freeze EN changes, independently of RU transfers and their decisions.

        Proven CURRENT links include renames/moves. For unresolved occurrences
        of the same key, multiset counts establish continuity without assigning
        an old identity or its RU. Unproven cross-key suggestions stay separate.
        Only active entries contribute to the three headline counts.
        """
        current = {r["entry_id"]: r for r in self.previous if r["section"] == "CURRENT"}
        links = {target: current[b["entry_id"]] for target, b in self.plan.automatic.items()
                 if not b["archive"] and not b.get("clone_id")}
        used = {row["entry_id"] for row in links.values()}
        counts = dict(new=0, changed=0, removed=0)
        old_groups, new_groups = defaultdict(Counter), defaultdict(Counter)
        for row in current.values():
            if row["entry_id"] not in used and row.get("kind", "ENTRY") == "ENTRY":
                old_groups[row["key"]][row["new_text"]] += 1
        for entry in self.entries:
            target = location(entry)
            active = entry.get("kind", "ENTRY") == "ENTRY"
            old = links.get(target)
            if old is None:
                if active:
                    new_groups[entry["key"]][entry["text"]] += 1
            else:
                old_active = old.get("kind", "ENTRY") == "ENTRY"
                counts["new"] += active and not old_active
                counts["removed"] += old_active and not active
                counts["changed"] += active and old_active and old["new_text"] != entry["text"]
        for key in old_groups.keys() | new_groups.keys():
            old, new = old_groups[key], new_groups[key]
            equal = sum((old & new).values())
            before, after = sum(old.values()) - equal, sum(new.values()) - equal
            counts["changed"] += min(before, after)
            counts["new"] += max(0, after - before)
            counts["removed"] += max(0, before - after)

        reviews_by_location = {location(self.plan.reviews[member]["new"]): key
                               for key, members in self.review_members.items() for member in members}
        self.review_for_location = reviews_by_location
        covered_old = {i for m in self.plan.reviews.values() for i in m["candidates"]}
        items = []
        for entry in self.entries:
            target = location(entry)
            if target in reviews_by_location:
                continue  # All source alternatives are visible in this review.
            old = links.get(target)
            new = dict(key=entry["key"], new_text=entry["text"], new_file=entry["relative_path"],
                       new_line=entry["line"], kind=entry.get("kind", "ENTRY"))
            tags = []
            if old is None:
                tags.append("new" if new["kind"] == "ENTRY" else "disabled")
            else:
                if old.get("kind", "ENTRY") != new["kind"]:
                    tags.append("disabled" if new["kind"] == "DISABLED_ENTRY" else "enabled")
                if old["new_text"] != new["new_text"]:
                    tags.append("changed")
                if (old["key"] != new["key"] or Path(self.old_prefix) / old["new_file"] != Path(self.prefix) / new["new_file"]):
                    tags.append("moved")
            if tags:
                item = self.item(tags[0], old, new)
                item.update(identity=("source", target), tags=tuple(tags), source_location=target)
                items.append(item)
        for row in current.values():
            if row["entry_id"] not in used and row["entry_id"] not in covered_old:
                category = "removed" if row.get("kind", "ENTRY") == "ENTRY" else "disabled"
                item = self.item(category, row, None)
                item.update(identity=("removed", row["entry_id"]), tags=(category,))
                items.append(item)
        for category, paths in (("files_added", self.added_files), ("files_removed", self.removed_files)):
            items.extend(dict(identity=(category, path), category=category, tags=(category,), key="", file=path,
                              old_text=None, new_text=None) for path in paths)
        return counts, tuple(items)

    def display_items(self, decisions):
        """One list record per source change/review; no RU reconciliation for UI."""
        items = list(self.source_items)
        for key, match in self.reviews.items():
            value = decisions.get(key)
            selected = value if isinstance(value, str) else match["candidates"][0] if len(match["candidates"]) == 1 else None
            item = self.candidate_item(key, selected)
            item["identity"] = ("review", key)
            items.append(item)
        return items

    def proposed_decisions(self, decisions, review_keys, restore, *, candidates=None):
        """Validate the whole selected group before publishing any decision."""
        keys = tuple(dict.fromkeys(review_keys))
        if type(restore) is not bool or not keys or any(key not in self.reviews for key in keys):
            raise ValueError(QCoreApplication.translate("source_update_preview", "Выберите записи, требующие решения."))
        proposed = dict(decisions)
        for key in keys:
            if not restore:
                proposed[key] = False
                continue
            options = self.reviews[key]["candidates"]
            chosen = (candidates or {}).get(key, decisions.get(key))
            if chosen is True and len(options) == 1:
                chosen = options[0]
            if not isinstance(chosen, str):
                chosen = options[0] if len(options) == 1 else None
            if chosen not in options:
                raise ValueError(QCoreApplication.translate("source_update_preview", "Выберите прежний вариант для каждой выделенной записи."))
            proposed[key] = chosen
        # Includes automatic links, other individual decisions, and shared IDs.
        self.resolved_occurrences(proposed, complete=False)
        return proposed

    def _project_matches(self, bindings, *, archive, renames_only=False):
        result = {}
        for target, binding in bindings.items():
            if binding is None:
                if not archive and not renames_only:
                    new = self.plan.new_by_location[target]
                    item = result.setdefault(new["key"], dict(old_key=None, occurrences={}))
                    item["occurrences"][target] = None
                continue
            if bool(binding["archive"]) != archive:
                continue
            old = self.previous_by_id[binding["entry_id"]]
            new = self.plan.new_by_location[target]
            if renames_only and old["key"] == new["key"]:
                continue
            item = result.setdefault(new["key"], dict(old_key=old["key"], entry_id=old["entry_id"],
                    score=binding.get("score"), old=source_entry(old), force_review=binding.get("force_review", False),
                    return_kind="unknown_source" if old.get("old_text") is None else "possible", occurrences={}))
            item["occurrences"][target] = deepcopy(binding)
        return result

    def validate(self, project):
        if (project.project_id != self.project_id or project.file_path != self.project_path
                or project.current_revision_id != self.revision_id
                or source_identity([*project.entries, *project.removed_entries]) != self.identity):
            raise ValueError(QCoreApplication.translate("source_update_preview", "Источник проекта изменился после анализа. Повторите обновление источников."))
        self.plan.validate_payloads([*project.entries, *project.removed_entries])
        self.validate_bytes(self.staged)

    def validate_bytes(self, root):
        actual = {path.relative_to(root): file_hash(path) for path in root.rglob("*_l_english.yml")}
        if actual != self.hashes:
            raise ValueError(QCoreApplication.translate("source_update_preview", "Подготовленные файлы изменились после анализа. Повторите обновление источников."))

    def _validate_decisions(self, decisions, complete):
        self.resolved_occurrences(decisions, complete=complete)

    def bulk_archive_keys(self):
        # All safe transfers are automatic. Genuine occurrence conflicts need
        # an explicit old entry_id, so the old group action cannot resolve them.
        return ()

    def bulk_archive_decisions(self, decisions, restore):
        if type(restore) is not bool:
            raise ValueError(QCoreApplication.translate("source_update_preview", "Выберите действие для группы записей."))
        self._validate_decisions(decisions, False)
        return dict(decisions)

    def resolved_occurrences(self, decisions, *, complete=True):
        return self.plan.resolve(self._expand_decisions(decisions), complete=complete)

    def resolved_matches(self, decisions, *, complete=True):
        return self._project_matches(self.resolved_occurrences(decisions, complete=complete), archive=False)

    def resolved_archive_matches(self, decisions, *, complete=True):
        return self._project_matches(self.resolved_occurrences(decisions, complete=complete), archive=True)

    def candidate_item(self, review_key, entry_id=None):
        match = self.reviews[review_key]
        new = match["new"]
        old = self.previous_by_id.get(entry_id) if entry_id in match["candidates"] else None
        if old is None:
            previous_en, old_path, archive = None, "", match["archive_return"]
        else:
            archive = old["section"] == "REMOVED"
            previous_en = old.get("accepted_source_text") if archive else old["new_text"]
            if archive and previous_en is None:
                previous_en = old.get("old_text")
            path = old.get("old_file") if archive else old["new_file"]
            old_path = (Path(old.get("last_source_prefix", "") if archive else self.old_prefix) / path).as_posix() if path else ""
        new_path = (Path(self.prefix) / new["relative_path"]).as_posix()
        # Keep a disputed row in the same filter while its candidate/decision
        # changes. Multiple alternatives are transfer choices, not a single
        # legacy translation whose EN is merely unknown.
        category = "unverified" if len(match["candidates"]) == 1 and match["archive_return"] and match["return_kind"] == "unknown_source" else "confirm"
        return dict(category=category, key=new["key"],
                    file=(old_path + " → " if old_path else "") + new_path + f":{new['line']}",
                    old_text=previous_en, new_text=new["text"], review_key=review_key, reason=match["reason"],
                    new_location=(new_path, new["line"]),
                    score=match.get("score"), archive_return=archive, return_kind=match["return_kind"],
                    source_unknown=archive and previous_en is None, old_ru_text=old.get("ru_text") if old else None,
                    occurrence_choice=True, candidate_ids=match["candidates"], selected_entry_id=entry_id,
                    old_key=old["key"] if old else None,
                    old_ru_comment=old.get("ru_comment") if old else None,
                    accepted_text=old.get("accepted_source_text") if old else None,
                    baseline_known=old is not None and old.get("accepted_source_text") is not None)

    def preview_items(self, decisions):
        bindings = self.resolved_occurrences(decisions, complete=False)
        review_locations = {location(e) for e in self.review_entries}
        rows = self.base_rows + reconcile_entries(self.review_previous, self.review_entries, self.revision_id + 1,
                                                 target_language=self.target_language,
            occurrence_matches={target: binding for target, binding in bindings.items() if target in review_locations},
            new_entry_ids=self.plan.new_ids)
        clone_sources = {binding["clone_id"]: self.previous_by_id[binding["entry_id"]]
                         for binding in bindings.values() if binding is not None and binding.get("clone_id")}
        items = []
        for row in rows:
            old = self.previous_by_id.get(row["entry_id"]) or clone_sources.get(row["entry_id"])
            if row["section"] == "CURRENT" and old and old["section"] == "REMOVED":
                item = self.item("returned", old, row)
                previous_en = old.get("accepted_source_text")
                if previous_en is None:
                    previous_en = old.get("old_text")
                item.update(old_text=previous_en, source_unknown=previous_en is None,
                            old_ru_text=old.get("ru_text"), archive_return=True,
                            old_key=old["key"], baseline_known=old.get("accepted_source_text") is not None)
                items.append(item)
                continue
            old = old if old and old["section"] == "CURRENT" else None
            if row["section"] != "CURRENT":
                if old:
                    items.append(self.item("removed", old, None))
                continue
            if old is None:
                items.append(self.item("new", None, row))
                continue
            if old["new_text"] != row["new_text"]:
                items.append(self.item("changed", old, row))
            if (old["key"] != row["key"] or
                    Path(self.old_prefix) / old["new_file"] != Path(self.prefix) / row["new_file"]):
                items.append(self.item("moved", old, row))
            if old.get("kind", "ENTRY") != row.get("kind", "ENTRY"):
                category = "disabled" if row.get("kind") == "DISABLED_ENTRY" else "enabled"
                items.append(self.item(category, old, row))
        for category, paths in (("files_added", self.added_files), ("files_removed", self.removed_files)):
            items.extend({"category": category, "key": "", "file": path, "old_text": None, "new_text": None}
                         for path in paths)
        for key, match in self.reviews.items():
            value = decisions.get(key)
            selected = value if isinstance(value, str) else match["candidates"][0] if value is True and len(match["candidates"]) == 1 else None
            # A lone candidate can be previewed without accepting it. Multiple
            # alternatives deliberately have no implicit first/last selection.
            if selected is None and len(match["candidates"]) == 1:
                selected = match["candidates"][0]
            items.append(self.candidate_item(key, selected))
        return items

    def item(self, category, old, new):
        old_path = (Path(old.get("last_source_prefix", self.old_prefix)) /
                    (old["new_file"] or old["old_file"])).as_posix() if old and (old["new_file"] or old["old_file"]) else ""
        new_path = (Path(self.prefix) / new["new_file"]).as_posix() if new else ""
        return {"category": category,
                "key": f"{old['key']} → {new['key']}" if category == "moved" and old["key"] != new["key"] else (new or old)["key"],
                "file": f"{old_path} → {new_path}" if old_path and new_path and old_path != new_path else new_path or old_path,
                "old_location": (old_path, old.get("new_line")) if old else None,
                "new_location": (new_path, new.get("new_line")) if new else None,
                "old_key": old["key"] if old else None,
                "old_text": (old["new_text"] if old["section"] == "CURRENT" else old["old_text"]) if old else None,
                "new_text": new["new_text"] if new else None}


@contextmanager
def analyze_source_update(project, new_en=None):
    source, files = project.source_update_files(new_en)
    # Outside the project: cancelling cannot leave a revision or change ui-state.
    with tempfile.TemporaryDirectory(prefix="sl-source-preview-") as temporary:
        staged = Path(temporary).resolve() / "new_en"
        staged.mkdir()
        for file in files:
            target = staged / file.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)
        yield SourceUpdateAnalysis(project, source, staged)
