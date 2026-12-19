"""Transient one-to-one source-update plans; no project schema fields live here."""

from collections import Counter, defaultdict
from PySide6.QtCore import QCoreApplication

from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

from src.deployment import file_hash
from src.diff import find_renamed_keys
from src.initial_import import location, normalized_file as _normalized_file, file_pairs, pair_occurrences
from src.languages import DEFAULT_TARGET_LANGUAGE, get_language
from src.localization_document import inline_comment
from src.parser import build_key_index, canonical_entries, parse_localization_folder
from src.translation_baseline import BASELINE_FIELDS, has_translation


PAYLOAD_FIELDS = ("ru_text", "translation_state", "translation_origin", "ru_comment", "ru_comment_trailing",
                  *BASELINE_FIELDS, "restored_from_archive", "restored_needs_confirmation", "needs_review", "ignored_diagnostics")


def normalized_file(path):
    return _normalized_file(path) if Path(path).parts else ()


def payload(row):
    return tuple(tuple(row.get(name) or ()) if name == "ignored_diagnostics" else
                 bool(row.get(name)) if name in ("restored_from_archive", "restored_needs_confirmation", "needs_review") else row.get(name)
                 for name in PAYLOAD_FIELDS)


def empty_fallback(row):
    return (row.get("translation_origin") == "en_fallback" and row.get("translation_state") == "untranslated"
            and row.get("ru_text") == row.get("new_text")
            and all(row.get(name) is None for name in BASELINE_FIELDS)
            and row.get("ru_comment") is None and not row.get("ru_comment_trailing")
            and not row.get("ignored_diagnostics") and not row.get("restored_from_archive")
            and not row.get("restored_needs_confirmation") and not row.get("needs_review"))


def source_entry(row):
    current = row["section"] == "CURRENT"
    prefix = "new" if current else "old"
    path = row.get(prefix + "_file")
    trailing = row.get("new_comment_trailing", "")
    if (not current and not trailing and row.get("accepted_source_text") == row.get("old_text")
            and row.get("accepted_source_comment") is not None):
        trailing = " #" + row["accepted_source_comment"]
    return dict(key=row["key"], text=row.get(prefix + "_text"), line=row.get(prefix + "_line"),
                relative_path=Path(path) if path is not None else Path(""), file=str(path or ""),
                kind=row.get("kind", "ENTRY"), entry_id=row["entry_id"],
                trailing=trailing)


def review_identity(entry, counts):
    return entry["key"] if counts[entry["key"]] == 1 else "occurrence:" + json.dumps(location(entry), ensure_ascii=False)


def contexts(entries):
    files = defaultdict(list)
    for entry in entries:
        files[str(entry["relative_path"])].append(entry)
    result = {}
    for values in files.values():
        values.sort(key=lambda e: e["line"] or 0)
        before, previous = {}, None
        for entry in values:
            if previous is not None and previous["key"] != entry["key"]:
                anchor = (previous["key"], previous["text"])
            elif previous is None:
                anchor = None
            before[location(entry)] = anchor
            previous = entry
        after, following = {}, None
        for entry in reversed(values):
            if following is not None and following["key"] != entry["key"]:
                anchor = (following["key"], following["text"])
            elif following is None:
                anchor = None
            after[location(entry)] = anchor
            following = entry
        for entry in values:
            result[location(entry)] = (before[location(entry)], after[location(entry)])
    return result


def stable_source_locations(project, entries, staged, prefix=""):
    counts = Counter(e["key"] for e in entries)
    duplicates = {key for key, count in counts.items() if count > 1}
    duplicates.update(key for key, count in Counter(r["key"] for r in getattr(project, "entries", [])).items() if count > 1)
    if not duplicates:
        return set()
    documents = defaultdict(list)
    for document in getattr(project, "documents", []):
        if document.elements:
            documents[normalized_file(Path(getattr(project, "current_source_prefix", "")) / document.file)].append(document)
    files = defaultdict(list)
    for entry in entries:
        if entry["key"] in duplicates:
            files[str(entry["relative_path"])].append(entry)
    stable = set()
    for name, values in files.items():
        old = documents.get(normalized_file(Path(prefix) / name), [])
        if len(old) != 1:
            continue
        before = "".join(e.raw for e in old[0].elements).splitlines()
        try:
            with (Path(staged) / name).open("r", encoding="utf-8-sig", newline="") as stream:
                after = stream.read().splitlines()
        except (OSError, UnicodeError):
            continue  # Optional identity evidence; hashes still validate the staged source.
        if before and after[:len(before)] == before:
            stable.update(location(e) for e in values if e["line"] <= len(before))
    return stable


class ArchiveEvidence:
    """Read immutable initial snapshots only when legacy multiplicity needs proof."""
    def __init__(self, project=None):
        self.project = project
        self.hashes = {}
        self.indexes = {}
        self.roots = {}

    def index(self, name, language):
        if name not in self.indexes:
            root = self.project.snapshot_path(name) if hasattr(self.project, "snapshot_path") else None
            if root is None:
                self.indexes[name] = {}
            else:
                try:
                    pattern = get_language(language).file_pattern
                    before = {path: file_hash(path) for path in root.rglob(pattern)}
                    files, entries = parse_localization_folder(root, language, collect_diagnostics=False)
                    hashes = {path: file_hash(path) for path in files}
                except (OSError, UnicodeError):
                    self.indexes[name] = {}
                else:
                    if before != hashes:
                        self.indexes[name] = {}
                    else:
                        self.hashes.update(hashes)
                        self.roots[name] = (root, pattern)
                        self.indexes[name] = build_key_index(entries)
        return self.indexes[name]

    def recover(self, rows, targets):
        if not rows or not targets or len({e["text"] for e in targets}) != 1:
            return None
        if any(r.get("removed_revision_id") != 1 or r.get("translation_origin") != "initial_ru"
               or r.get("translation_state") != "translated" or r.get("restored_from_archive")
               or r.get("restored_needs_confirmation") or r.get("ignored_diagnostics")
               or r.get("kind", "ENTRY") != targets[0].get("kind", "ENTRY") for r in rows):
            return None
        if any(payload(row) != payload(rows[0]) for row in rows[1:]):
            return None
        target_language = getattr(self.project, "target_language", DEFAULT_TARGET_LANGUAGE)
        snapshot = self.index("initial_ru", target_language).get(rows[0]["key"], [])
        snapshot = [e for e in snapshot if e.get("kind", "ENTRY") == targets[0].get("kind", "ENTRY")]
        if len(snapshot) != max(len(rows), len(targets)):
            return None
        old_locations = {(str(r.get("ru_file")), r.get("ru_line")) for r in rows}
        if (not old_locations <= {(str(e["relative_path"]), e["line"]) for e in snapshot}
                or any(e["text"] != rows[0].get("ru_text")
                       or e.get("trailing", "") != (rows[0].get("ru_comment_trailing") or "")
                       or inline_comment(e.get("trailing", "")) != rows[0].get("ru_comment") for e in snapshot)):
            return None
        baseline = rows[0].get("accepted_source_text")
        if baseline is not None:
            old = self.index("old_en", "english").get(rows[0]["key"], [])
            if (len(old) != len(snapshot) or any(e["text"] != baseline
                    or inline_comment(e.get("trailing", "")) != rows[0].get("accepted_source_comment") for e in old)):
                return None
        pairs = file_pairs(build_key_index(targets), build_key_index(snapshot), target_language=target_language)
        aligned = pair_occurrences(targets, snapshot, pairs)
        return aligned if len(aligned) == len(targets) else None

    def validate(self):
        for root, pattern in self.roots.values():
            expected = {path: digest for path, digest in self.hashes.items() if path.is_relative_to(root)}
            actual = {path: file_hash(path) for path in root.rglob(pattern)}
            if actual != expected:
                raise ValueError(QCoreApplication.translate("source_occurrences", "Исторический снимок изменился после анализа. Повторите обновление источников."))


class SourceOccurrencePlan:
    def __init__(self, previous, entries, *, evidence=None, stable_locations=(), current_only=False):
        self.previous = previous
        self.entries = canonical_entries(entries)
        self.by_id = {r["entry_id"]: r for r in previous}
        if len(self.by_id) != len(previous):
            raise ValueError(QCoreApplication.translate("source_occurrences", "В результатах анализа повторяется идентификатор записи. Повторите обновление источников."))
        self.new_index = build_key_index(self.entries)
        self.new_by_location = {location(e): e for e in self.entries}
        if len(self.new_by_location) != len(self.entries):
            raise ValueError(QCoreApplication.translate("source_occurrences", "Повторяющееся физическое вхождение в новом источнике."))
        self.counts = Counter(e["key"] for e in self.entries)
        self.new_ids = {location(e): str(uuid4()) for e in self.entries}
        self.automatic, self.reviews, self.guards = {}, {}, {}
        self.evidence = evidence or ArchiveEvidence()
        self.stable_locations = set(stable_locations)
        self.current = canonical_entries([source_entry(r) for r in previous if r["section"] == "CURRENT"])
        self.archived = [source_entry(r) for r in previous if r["section"] == "REMOVED"]
        self.current_index = build_key_index(self.current)
        self.archived_index = build_key_index(self.archived)
        self.old_context = contexts(self.current)
        self.new_context = contexts(self.entries)
        self.used = set()
        self.current_only = current_only
        self._build()

    def binding(self, old_id, *, score=None):
        row = self.by_id[old_id]
        return dict(entry_id=old_id, archive=row["section"] == "REMOVED", score=score,
                    force_review=row.get("old_text") is None and row.get("accepted_source_text") is None
                    if row["section"] == "REMOVED" else False)

    def take(self, entry, old, *, score=None):
        if old["entry_id"] in self.used:
            raise ValueError(QCoreApplication.translate("source_occurrences", "Одна запись назначена нескольким вхождениям."))
        self.automatic[location(entry)] = self.binding(old["entry_id"], score=score)
        self.used.add(old["entry_id"])

    def guard(self, rows):
        for row in rows:
            self.guards[row["entry_id"]] = (payload(row), str(row.get("ru_file")), row.get("ru_line"))

    def review(self, entry, candidates, reason, *, score=None):
        candidates = list(dict.fromkeys(e["entry_id"] for e in candidates))
        if not candidates:
            return
        identity = review_identity(entry, self.counts)
        self.reviews[identity] = dict(new=entry, candidates=candidates, reason=reason, score=score,
                                      occurrence_choice=True, old_key=self.by_id[candidates[0]]["key"],
                                      entry_id=candidates[0], archive_return=all(self.by_id[i]["section"] == "REMOVED" for i in candidates),
                                      bulk_eligible=False)

    def match_group(self, targets, candidates, *, archived=False, score=None):
        left = {location(e): e for e in targets}
        right = {e["entry_id"]: e for e in candidates if e["entry_id"] not in self.used}

        def assign(a, b):
            self.take(left.pop(a), right.pop(b), score=score)

        if len(left) == len(right) == 1:
            a, b = next(iter(left)), next(iter(right))
            # A unique key/occurrence can be enabled or disabled by the mod.
            # Preserve its identity/RU; the new source still owns the kind.
            assign(a, b)
            return [], []
        # Unique EN wins before any positional evidence, even across files.
        by_text_new, by_text_old = defaultdict(list), defaultdict(list)
        for a, e in left.items():
            by_text_new[(e.get("kind", "ENTRY"), e["text"])].append(a)
        for b, e in right.items():
            if e["text"] is not None:
                by_text_old[(e.get("kind", "ENTRY"), e["text"])].append(b)
        for text in by_text_new.keys() & by_text_old.keys():
            if len(by_text_new[text]) == len(by_text_old[text]) == 1:
                assign(by_text_new[text][0], by_text_old[text][0])

        def unique_signature(new_signature, old_signature):
            a_groups, b_groups = defaultdict(list), defaultdict(list)
            for a, e in left.items():
                signature = new_signature(e)
                if signature is not None:
                    a_groups[signature].append(a)
            for b, e in right.items():
                signature = old_signature(e)
                if signature is not None:
                    b_groups[signature].append(b)
            for signature in a_groups.keys() & b_groups.keys():
                if len(a_groups[signature]) == len(b_groups[signature]) == 1:
                    assign(a_groups[signature][0], b_groups[signature][0])

        if not archived:
            def signature(e, old=False):
                comment = inline_comment(e.get("trailing", ""))
                context = (self.old_context if old else self.new_context).get(location(e))
                if comment is None and not any(context or ()):
                    return None
                return (normalized_file(e["relative_path"]), e.get("kind", "ENTRY"), e["text"], comment, context)
            unique_signature(signature, lambda e: signature(e, True))
            # A byte/line-preserving source prefix is independent evidence that
            # an existing physical occurrence did not move; distance alone is not.
            physical = defaultdict(list)
            def physical_signature(e):
                return (e["key"], e.get("kind", "ENTRY"), normalized_file(e["relative_path"]), e["line"], e["text"])
            for b, old in right.items():
                physical[physical_signature(old)].append(b)
            for a, entry in list(left.items()):
                if a not in self.stable_locations:
                    continue
                same = physical.get(physical_signature(entry), ())
                if len(same) == 1:
                    assign(a, same[0])
            unique_signature(lambda e: (normalized_file(e["relative_path"]), e.get("kind", "ENTRY")),
                             lambda e: (normalized_file(e["relative_path"]), e.get("kind", "ENTRY")))
            if len(left) == len(right) == 1:
                a, b = next(iter(left)), next(iter(right))
                if left[a]["text"] == right[b]["text"] and left[a].get("kind", "ENTRY") == right[b].get("kind", "ENTRY"):
                    assign(a, b)
        elif len({self.by_id[i].get("removed_revision_id") for i in right}) == 1:
            # Contemporaneous archived occurrences can be distinguished by
            # their own source file/comment. Different generations keep their
            # alternatives unless the EN itself uniquely identifies one.
            def archive_signature(e):
                comment = inline_comment(e.get("trailing", ""))
                return ((normalized_file(e["relative_path"]), e.get("kind", "ENTRY"), e["text"], comment)
                        if e["text"] is not None and comment is not None else None)
            unique_signature(archive_signature, archive_signature)
            unique_signature(lambda e: (normalized_file(e["relative_path"]), e.get("kind", "ENTRY"), e["text"]),
                             lambda e: (normalized_file(e["relative_path"]), e.get("kind", "ENTRY"), e["text"]))
        # Equal EN and equal meaningful payloads can be distributed without
        # choosing between different translations/baselines. Every ID stays unique.
        if left and right:
            old_rows = [self.by_id[i] for i in right]
            known_equal = (len({e["text"] for e in left.values()}) == 1
                           and len({e.get("kind", "ENTRY") for e in left.values()}) == 1
                           and all(e["text"] == next(iter(left.values()))["text"]
                                   and e.get("kind", "ENTRY") == next(iter(left.values())).get("kind", "ENTRY")
                                   for e in right.values()))
            equivalent = all(payload(r) == payload(old_rows[0]) for r in old_rows)
            recovered = self.evidence.recover(old_rows, list(left.values())) if archived and equivalent else None
            if equivalent and (known_equal or recovered is not None):
                self.guard(old_rows)
                if recovered is not None:
                    by_ru = {(str(self.by_id[i].get("ru_file")), self.by_id[i].get("ru_line")): i for i in right}
                    for a, entry in list(left.items()):
                        ru = recovered[a][0]
                        old_id = by_ru.get((str(ru["relative_path"]), ru["line"]))
                        if old_id in right:
                            assign(a, old_id)
                    # Missing legacy occurrences are reconstructed only from a
                    # matching immutable RU snapshot, never by blindly cloning RU.
                    if left and len(old_rows) == 1:
                        source = old_rows[0]
                        for a in list(left):
                            ru = recovered[a][0]
                            binding = self.binding(source["entry_id"], score=score)
                            binding.update(clone_id=self.new_ids[a], snapshot_ru_file=ru["relative_path"], snapshot_ru_line=ru["line"])
                            self.automatic[a] = binding
                            del left[a]
                if known_equal:
                    for a, b in zip(sorted(left), sorted(right)):
                        assign(a, b)
        return list(left.values()), list(right.values())

    def _remaining(self):
        blocked = {location(r["new"]) for r in self.reviews.values()}
        return [e for e in self.entries if location(e) not in self.automatic and location(e) not in blocked]

    def _rename_candidates(self):
        old = [e for e in self.current if e["entry_id"] not in self.used]
        # A newly added duplicate of a still-active key is not a key rename.
        new = [e for e in self._remaining() if e["key"] not in self.current_index]
        reviews = {}
        auto = find_renamed_keys(build_key_index(old), build_key_index(new), review_candidates=reviews)
        return old, build_key_index(new), auto, reviews

    def _build(self):
        for key in self.current_index.keys() & self.new_index.keys():
            left, right = self.match_group(self.new_index[key], self.current_index[key])
            for entry in left:
                self.review(entry, right, "Неоднозначное соответствие вхождений одного ключа")
        if self.current_only:
            return
        _, _, preliminary_auto, preliminary_reviews = self._rename_candidates()
        competing = {**preliminary_auto, **preliminary_reviews}
        for key, targets in build_key_index(self._remaining()).items():
            old = [e for e in self.archived_index.get(key, []) if e["entry_id"] not in self.used]
            if not old:
                continue
            suggestion = competing.get(key)
            competitor_rows = []
            if suggestion:
                keys = suggestion.get("candidate_old_keys", [suggestion["old_key"]])
                competitor_rows = [self.by_id[e["entry_id"]] for k in keys for e in self.current_index.get(k, [])
                                   if e["entry_id"] not in self.used]
            usable = all(has_translation(self.by_id[e["entry_id"]]) and self.by_id[e["entry_id"]].get("ru_text") is not None for e in old)
            if usable and all(empty_fallback(r) for r in competitor_rows):
                self.guard(competitor_rows)
                left, right = self.match_group(targets, old, archived=True)
                for entry in left:
                    self.review(entry, right, "Неоднозначное восстановление архивных вхождений")
            else:
                for entry in targets:
                    self.review(entry, [*old, *(source_entry(r) for r in competitor_rows)],
                                "Есть другие варианты сопоставления" if competitor_rows else
                                "В архивной записи нет перевода для автоматического восстановления")
        for review in self.reviews.values():
            if any(self.by_id[i]["section"] == "CURRENT" for i in review["candidates"]):
                review["candidates"].extend(e["entry_id"] for e in self.archived_index.get(review["new"]["key"], [])
                                             if e["entry_id"] not in self.used and e["entry_id"] not in review["candidates"])
        old, new_index, auto, reviews = self._rename_candidates()
        old_index = build_key_index(old)
        for key, match in {**auto, **reviews}.items():
            keys = match.get("candidate_old_keys", [match["old_key"]])
            candidates = [e for k in keys for e in old_index.get(k, [])]
            targets = new_index[key]
            if key in auto or match.get("occurrence_only"):
                left, right = self.match_group(targets, old_index[match["old_key"]], score=match["score"])
                for entry in left:
                    self.review(entry, right, "Неоднозначное соответствие вхождений одного ключа", score=match["score"])
            else:
                for entry in targets:
                    self.review(entry, candidates, match["reason"], score=match["score"])
        # Reuse the established archived-key rename scores for leftover keys.
        from src.archive_matching import find_archive_returns
        blocked_ids = {i for r in self.reviews.values() for i in r["candidates"]}
        archived = [self.by_id[e["entry_id"]] for e in self.archived
                    if e["entry_id"] not in self.used and e["entry_id"] not in blocked_ids]
        fuzzy_targets = [e for e in self._remaining() if e["key"] not in self.current_index]
        archive_auto, archive_reviews = find_archive_returns(archived, fuzzy_targets, {})
        remaining = build_key_index(fuzzy_targets)
        for key, match in {**archive_auto, **archive_reviews}.items():
            candidate_keys = set(match.get("candidate_old_keys", [match["old_key"]]))
            candidates = [source_entry(row) for row in archived if row["key"] in candidate_keys]
            if key in archive_auto:
                left, right = self.match_group(remaining[key], candidates, archived=True, score=match["score"])
                for entry in left:
                    self.review(entry, right, match["reason"], score=match["score"])
            else:
                for entry in remaining[key]:
                    self.review(entry, candidates, match["reason"], score=match["score"])
        # Never lock an automatic identity that is also an explicit alternative
        # in a different unresolved transfer.
        claims = Counter(i for r in self.reviews.values() for i in r["candidates"])
        for target, binding in list(self.automatic.items()):
            if not binding.get("clone_id") and claims[binding["entry_id"]]:
                self.review(self.new_by_location[target], [source_entry(self.by_id[binding["entry_id"]])],
                            "Несколько новых ключей претендуют на одну запись", score=binding.get("score"))
                del self.automatic[target]
                self.used.remove(binding["entry_id"])

    def resolve(self, decisions, *, complete=True):
        if not decisions.keys() <= self.reviews.keys() or (complete and decisions.keys() != self.reviews.keys()):
            raise ValueError(QCoreApplication.translate("source_occurrences", "Выберите действие для каждой записи, требующей решения."))
        result = deepcopy(self.automatic)
        decided_targets = set()
        for key, value in decisions.items():
            review = self.reviews[key]
            target = location(review["new"])
            if target in decided_targets:
                raise ValueError(QCoreApplication.translate("source_occurrences", "Несколько решений для одного вхождения."))
            decided_targets.add(target)
            if value is False:
                result[location(review["new"])] = None
                continue
            if value is True and len(review["candidates"]) == 1:
                value = review["candidates"][0]
            if not isinstance(value, str) or value not in review["candidates"]:
                raise ValueError(QCoreApplication.translate("source_occurrences", "Выберите конкретное прежнее вхождение."))
            result[location(review["new"])] = self.binding(value, score=review.get("score"))
        used, output_ids = set(), set()
        for binding in result.values():
            if binding is None:
                continue
            identity = binding.get("clone_id") or binding["entry_id"]
            if identity in output_ids or (not binding.get("clone_id") and binding["entry_id"] in used):
                raise ValueError(QCoreApplication.translate("source_occurrences", "Одна старая запись не может быть назначена двум новым вхождениям."))
            output_ids.add(identity)
            if not binding.get("clone_id"):
                used.add(binding["entry_id"])
        return result

    def validate_payloads(self, previous):
        rows = {r["entry_id"]: r for r in previous}
        if any(i not in rows or (payload(rows[i]), str(rows[i].get("ru_file")), rows[i].get("ru_line")) != expected
               for i, expected in self.guards.items()):
            raise ValueError(QCoreApplication.translate("source_occurrences", "Данные сопоставления изменились после анализа. Повторите обновление источников."))
        self.evidence.validate()
