"""Match archived entry identities."""

from pathlib import Path
from collections import Counter

from src.diff import find_renamed_keys, similarity
from src.parser import build_key_index
from src.translation_baseline import has_translation


def archived_entry(row):
    path = Path(row.get("last_source_prefix", "")) / row["old_file"] if row.get("old_file") else Path("")
    return {"key": row["key"], "text": row.get("old_text"), "line": row.get("old_line"),
            "file": str(path), "relative_path": path, "entry_id": row["entry_id"]}


def find_archive_returns(previous, new_entries, current_matches, *, prefix="", current_reviews=None):
    current_keys = {row["key"] for row in previous if row["section"] == "CURRENT"}
    archived = sorted((row for row in previous if row["section"] == "REMOVED"),
                      key=lambda row: row.get("removed_revision_id", 0), reverse=True)
    old_index = build_key_index([archived_entry(row) for row in archived])
    by_id = {row["entry_id"]: row for row in archived}
    new_index = build_key_index([dict(entry, file=str(Path(prefix) / entry["relative_path"]),
                                    relative_path=Path(prefix) / entry["relative_path"])
                                for entry in new_entries if entry["key"] not in current_keys])
    automatic, reviews = {}, {}
    competing = {**current_matches, **(current_reviews or {})}

    def classify(key, info, *, needs_decision=False):
        candidates = old_index[info["old_key"]]
        info["archive_candidates"] = candidates
        if key in competing:
            info["current_candidates"] = [dict(competing[key])]
        reason = None
        if len(candidates) > 1:
            reason = "Возможное возвращение удалённой записи: несколько записей с этим ключом"
        elif len(new_index[key]) > 1:
            reason = "Новый ключ встречается несколько раз"
        elif key in competing:
            reason = "Есть другие варианты сопоставления"
        elif (by_id[info["entry_id"]].get("ru_text") is None
              or not has_translation(by_id[info["entry_id"]])):
            reason = "В архивной записи нет перевода для автоматического восстановления"
        if reason:
            info.update(reason=reason, bulk_eligible=False)
        (reviews if needs_decision or reason else automatic)[key] = info

    for key in old_index.keys() & new_index.keys():
        old, new = old_index[key][0], new_index[key][0]
        row = by_id[old["entry_id"]]
        baseline_matches = (row.get("accepted_source_text") is not None
                            and row["accepted_source_text"] == new["text"])
        if old["text"] is None:
            has_ru = row.get("ru_text") is not None and has_translation(row)
            info = {"old_key": key, "entry_id": old["entry_id"], "score": None, "old": old,
                    "force_review": not baseline_matches, "return_kind": "unknown_source", "has_ru": has_ru,
                    "bulk_eligible": has_ru and row.get("accepted_source_text") is None,
                    "reason": ("Найден прежний перевод, соответствие исходнику не проверено" if has_ru
                               else "Прежний английский исходник отсутствует")}
            classify(key, info)
            continue
        # A proven translation baseline takes precedence over the last observed
        # EN (A -> B -> removal -> A). It is not evidence of unique identity.
        # Exact identity is independent from translation freshness. Only score
        # text similarity when the user actually has to compare a disputed pair.
        disputed = (len(old_index[key]) > 1 or len(new_index[key]) > 1
                    or key in competing or row.get("ru_text") is None or not has_translation(row))
        score = (1.0 if baseline_matches or old["text"] == new["text"] else
                 similarity(old["text"], new["text"]) if disputed else None)
        radical = score is not None and score < 0.45
        info = {"old_key": key, "entry_id": old["entry_id"], "score": score, "old": old,
                "force_review": False, "return_kind": "radical" if radical else "possible"}
        if radical:
            info["reason"] = "Вернувшийся ключ — текст сильно изменён"
        classify(key, info)
    claimed = {info["old_key"] for info in [*automatic.values(), *reviews.values()]}
    # Unknown EN cannot participate in text/key similarity matching. Do not turn
    # missing evidence into either an empty EN or a zero similarity score.
    remaining_old = {key: values for key, values in old_index.items()
                     if key not in claimed and all(entry["text"] is not None for entry in values)}
    remaining_new = {key: values for key, values in new_index.items()
                     if key not in automatic and key not in reviews}
    uncertain = {}
    confident = find_renamed_keys(remaining_old, remaining_new, review_candidates=uncertain)
    for destination, matches in ((automatic, confident), (reviews, uncertain)):
        for key, match in matches.items():
            old = remaining_old[match["old_key"]][0]
            info = dict(match, entry_id=old["entry_id"], old=old, force_review=False,
                        return_kind="possible", reason="Возможное возвращение удалённой записи")
            classify(key, info, needs_decision=destination is reviews)
    # The matcher works by keys; corrupt/reused identities must not bypass the
    # same one-to-one guarantee when they occur under different archived keys.
    claims = Counter(info["entry_id"] for info in [*automatic.values(), *reviews.values()])
    for key, info in [*automatic.items(), *reviews.items()]:
        if claims[info["entry_id"]] > 1:
            info.update(reason="Есть другие варианты сопоставления", bulk_eligible=False)
            if key in automatic:
                reviews[key] = automatic.pop(key)
    return automatic, reviews
