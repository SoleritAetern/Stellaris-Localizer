"""Occurrence matching for new projects only; revision matching stays separate."""

from collections import Counter, defaultdict
from pathlib import Path

from src.localization_syntax import is_whitespace_text
from src.diagnostics import Diagnostic
from src.languages import DEFAULT_TARGET_LANGUAGE, SOURCE_LANGUAGE, get_language


def location(entry):
    if entry is None:
        return None
    return (entry["key"], entry.get("kind", "ENTRY"), str(entry["relative_path"]), entry["line"])


def normalized_file(path, target_language=DEFAULT_TARGET_LANGUAGE):
    source, target = get_language(SOURCE_LANGUAGE), get_language(target_language)
    parts = [part.casefold() for part in Path(path).parts if part.casefold() not in (source.id, target.id)]
    for suffix in (source.file_pattern.removeprefix("*"), target.file_pattern.removeprefix("*")):
        if parts[-1].endswith(suffix):
            parts[-1] = parts[-1][:-len(suffix)]
            break
    return tuple(parts)


def file_pairs(left, right, *, target_language=DEFAULT_TARGET_LANGUAGE):
    """Use normalized paths and sparse unique-key anchors, never all file pairs."""
    target_language = get_language(target_language).id
    left_files = {str(e["relative_path"]) for entries in left.values() for e in entries}
    right_files = {str(e["relative_path"]) for entries in right.values() for e in entries}
    normalized_left, normalized_right = defaultdict(list), defaultdict(list)
    for path in left_files:
        normalized_left[normalized_file(path, target_language)].append(path)
    for path in right_files:
        normalized_right[normalized_file(path, target_language)].append(path)
    pairs, used = {}, set()
    for name, paths in normalized_left.items():
        candidates = normalized_right.get(name, [])
        if len(paths) == len(candidates) == 1:
            pairs[paths[0]] = (candidates[0], True)
            used.add(candidates[0])
    votes, reverse = defaultdict(Counter), defaultdict(Counter)
    for key in left.keys() & right.keys():
        if len(left[key]) != 1 or len(right[key]) != 1:
            continue
        a, b = left[key][0], right[key][0]
        if a.get("kind", "ENTRY") != b.get("kind", "ENTRY"):
            continue
        a, b = str(a["relative_path"]), str(b["relative_path"])
        if a not in pairs and b not in used:
            votes[a][b] += 1
            reverse[b][a] += 1

    def unique_best(counts):
        best = max(counts.values())
        candidates = [key for key, count in counts.items() if count == best]
        return candidates[0] if len(candidates) == 1 else None

    for path, counts in votes.items():
        candidate = unique_best(counts)
        if candidate is not None and unique_best(reverse[candidate]) == path:
            pairs[path] = (candidate, True)
            used.add(candidate)
    remaining_left, remaining_right = left_files - pairs.keys(), right_files - used
    if len(remaining_left) == len(remaining_right) == 1:
        pairs[next(iter(remaining_left))] = (next(iter(remaining_right)), False)
    return pairs


def pair_occurrences(targets, candidates, pairs, *, english=False):
    """Return one-to-one matches plus evidence strength within a single key."""
    matched = {}
    for kind in ("ENTRY", "DISABLED_ENTRY"):
        left = {location(e): e for e in targets if e.get("kind", "ENTRY") == kind}
        right = {location(e): e for e in candidates if e.get("kind", "ENTRY") == kind}
        original_counts_equal = len(left) == len(right)

        def take(a, b, certain):
            matched[a] = (right.pop(b), certain)
            del left[a]

        if len(left) == len(right) == 1:
            take(next(iter(left)), next(iter(right)), True)
            continue
        if english:
            by_text_left, by_text_right = defaultdict(list), defaultdict(list)
            for identity, e in left.items():
                by_text_left[e["text"]].append(identity)
            for identity, e in right.items():
                by_text_right[e["text"]].append(identity)
            for text in by_text_left.keys() & by_text_right.keys():
                a, b = by_text_left[text], by_text_right[text]
                if len(a) == len(b) == 1:
                    take(a[0], b[0], True)
        by_file_left, by_file_right = defaultdict(list), defaultdict(list)
        for identity, e in left.items():
            by_file_left[str(e["relative_path"])].append(identity)
        for identity, e in right.items():
            by_file_right[str(e["relative_path"])].append(identity)
        same_en = len({e["text"] for e in left.values()}) == 1
        for path, identities in by_file_left.items():
            candidate_file, certain = pairs.get(path, (None, False))
            choices = by_file_right.get(candidate_file, [])
            if not identities or len(identities) != len(choices):
                continue
            # File association, equal multiplicity and local occurrence order
            # are combined evidence. Raw line distance alone is never used.
            for a, b in zip(sorted(identities, key=lambda i: i[-1]), sorted(choices, key=lambda i: i[-1])):
                take(a, b, certain or (same_en and not english))
        if original_counts_equal and len(left) == len(right) == 1 and any(certain for _, certain in matched.values()):
            take(next(iter(left)), next(iter(right)), False)
        if left and len(left) == len(right) and len({(e["text"], e.get("trailing", "")) for e in right.values()}) == 1:
            # Equivalent RU payloads have no competing user data. Equal OLD EN
            # alone cannot prove which distinct translation belongs to a file.
            for a, b in zip(sorted(left), sorted(right)):
                take(a, b, not english)
    return matched


def result_identity(result):
    if result["new"] is not None:
        return ("CURRENT", location(result["new"]))
    return ("REMOVED", location(result["old"]), location(result["ru"]))


def row_identity(row):
    def at(prefix):
        path = row.get(prefix + "_file")
        return ((row["key"], row.get("kind", "ENTRY"), str(path), row[prefix + "_line"])
                if path is not None else None)
    return (("CURRENT", at("new")) if row["section"] == "CURRENT"
            else ("REMOVED", at("old"), at("ru")))


def initial_comparisons(new_index, old_index, ru_index, comparisons, *, has_old_source,
                        target_language=DEFAULT_TARGET_LANGUAGE):
    """Expand the key-level comparison into a lossless initial-import plan."""
    old_new_files = file_pairs(new_index, old_index, target_language=target_language)
    new_ru_files = file_pairs(new_index, ru_index, target_language=target_language)
    old_ru_files = file_pairs(old_index, ru_index, target_language=target_language)
    old_ru = {key: pair_occurrences(entries, ru_index.get(key, []), old_ru_files)
              for key, entries in old_index.items()}
    by_key = {result["key"]: result for result in comparisons}
    results, used_old, used_ru = [], set(), set()

    def make(new, old, ru, uncertain=False, rename_score=None):
        if new is None:
            status = "REMOVED" if old is not None and has_old_source else "NO_SOURCE"
        elif not has_old_source:
            status = "NO_HISTORY"
        elif old is None:
            status = "NEW"
        else:
            changed = old["text"] != new["text"]
            if old["key"] != new["key"]:
                status = "RENAMED_CHANGED" if changed else "RENAMED"
            elif normalized_file(old["relative_path"], target_language) != normalized_file(new["relative_path"], target_language):
                status = "MOVED_CHANGED" if changed else "MOVED"
            else:
                status = "CHANGED" if changed else "UNCHANGED"
        translation = ("ORPHAN" if ru is not None else "NONE") if new is None else (
            "NEEDS_REVIEW" if ru is not None and (uncertain or (old is not None and old["text"] != new["text"])) else
            "OK" if ru is not None else "UNTRANSLATED" if status == "NEW" else "MISSING")
        return dict(key=(new or old or ru)["key"], new=new, old=old, ru=ru,
                    old_key=old["key"] if old is not None else None,
                    rename_score=rename_score, source_status=status, translation_status=translation,
                    import_uncertain=uncertain)

    for key, entries in new_index.items():
        comparison = by_key[key]
        old_key = comparison["old_key"] or key
        previous = old_index.get(old_key, [])
        previous_matches = pair_occurrences(entries, previous, old_new_files, english=True)
        direct_ru = pair_occurrences(entries, ru_index.get(key, []), new_ru_files)
        for new in entries:
            old, old_certain = previous_matches.get(location(new), (None, False))
            if previous and old_key == key:
                ru, ru_certain = old_ru[old_key].get(location(old), (None, False))
                if old is None:
                    ru, ru_certain = direct_ru.get(location(new), (None, False))
            else:
                ru, ru_certain = direct_ru.get(location(new), (None, False))
                if ru is None and old is not None and old_key != key:
                    ru, ru_certain = old_ru.get(old_key, {}).get(location(old), (None, False))
            if ru is not None and location(ru) in used_ru:
                ru = None
            # Keep the ordinary blank-source policy, without discarding an
            # imported duplicate's distinct RU. Retain that RU below as an orphan.
            if (ru is not None and len(entries) > 1 and is_whitespace_text(new["text"])
                    and ru["text"] != new["text"]):
                ru = None
            uncertain = ru is not None and (not ru_certain or (bool(previous) and not old_certain))
            results.append(make(new, old, ru, uncertain, comparison["rename_score"]))
            if old is not None:
                used_old.add(location(old))
            if ru is not None:
                used_ru.add(location(ru))
    for key, entries in old_index.items():
        for old in entries:
            if location(old) in used_old:
                continue
            ru, certain = old_ru[key].get(location(old), (None, False))
            if ru is not None and location(ru) in used_ru:
                ru = None
            results.append(make(None, old, ru, ru is not None and not certain))
            if ru is not None:
                used_ru.add(location(ru))
    for entries in ru_index.values():
        for ru in entries:
            if location(ru) not in used_ru:
                results.append(make(None, None, ru, True))
    return results


def initial_diagnostics(results, new_index):
    for result in results:
        new, ru = result["new"], result["ru"]
        if new is not None and ru is not None and result["import_uncertain"]:
            yield Diagnostic("AMBIGUOUS_INITIAL_IMPORT", "warning", Path(new["relative_path"]).as_posix(),
                             new["line"], new["key"],
                             "Соответствие EN и RU при импорте неоднозначно; перевод сохранён без подтверждённого исходника.",
                             "new_en")
        elif new is None and ru is not None and ru["key"] in new_index:
            yield Diagnostic("UNMATCHED_INITIAL_RU", "warning", Path(ru["relative_path"]).as_posix(),
                             ru["line"], ru["key"],
                             "RU-вхождение не сопоставлено с текущим EN и сохранено в архиве без потери перевода и комментария.",
                             "ru")


def benign_duplicates(results, old_index, ru_index):
    groups = defaultdict(list)
    for result in results:
        if result["new"] is not None and result["new"].get("kind", "ENTRY") == "ENTRY":
            groups[result["key"]].append(result)
    benign = {key for key, values in groups.items() if len(values) > 1
              and len({v["new"]["text"] for v in values}) == 1
              and all(v["ru"] is not None and not v["import_uncertain"] for v in values)
              and len({v["ru"]["text"] for v in values}) == 1}
    return {"new_en": benign,
            "ru": {key for key in benign if len({e["text"] for e in ru_index.get(key, [])}) == 1},
            "old_en": {key for key in benign if len({e["text"] for e in old_index.get(key, [])}) == 1}}
