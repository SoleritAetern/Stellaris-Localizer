"""Per-file user data compared with the last project save, independent of Undo."""

from collections import Counter, defaultdict
from itertools import product
from pathlib import Path
from weakref import ref

from PySide6.QtCore import QObject, Signal
from shiboken6 import isValid

from .recovery import FIELDS, user_state
from .row_diagnostics import ignored_ids
from .translation_baseline import refresh_baseline


_IGNORED = FIELDS.index("ignored_diagnostics")


def file_identity(value):
    return Path(value).as_posix() if value is not None else None


def entry_file(row):
    return file_identity(row.get("new_file") or row.get("old_file"))


def saved_user_state(row):
    # Recovery already defines the editable user payload. needs_review is also
    # serialized by Project.to_document(); visual status/diff are not.
    values = list(user_state(row))
    values[_IGNORED] = tuple(ignored_ids(row.get("ignored_diagnostics", [])))
    return (*values, row.get("needs_review", False))


def document_user_states(document):
    """Freeze the bytes' meaning before load migrations or Recovery touch rows."""
    result = {}
    for entry in (*document["entries"], *document.get("removed_entries", [])):
        translation = entry["translation"]
        row = dict(entry, ru_text=translation["text"], translation_state=translation["state"],
                   translation_origin=translation["origin"], needs_review=translation["needs_review"])
        result[entry["entry_id"]] = (entry_file(row), saved_user_state(row))
    return result


class FileDirtyTracker(QObject):
    fileChanged = Signal(str, bool)

    def __init__(self, model, saved_entries=None, parent=None):
        super().__init__(parent)
        self.model = model
        self.active = True
        self._project = None
        self._drafts = {}
        self._owners = defaultdict(set)
        self._dirty_entries = {}
        self._counts = Counter()
        self._batch_depth = 0
        self._pending = set()
        self.reset_saved(saved_entries)
        self._connections = [model.dataChanged.connect(self.model_changed),
                             model.translationBatchAboutToChange.connect(self.begin_batch),
                             model.translationBatchChanged.connect(self.end_batch)]

    @property
    def dirty_files(self):
        return frozenset(self._counts)

    def is_dirty(self, file):
        return file_identity(file) in self._counts

    def any_dirty(self, files=None):
        """None represents a tab displaying all project files."""
        return bool(self._counts) if files is None else any(self.is_dirty(file) for file in files)

    def reset_saved(self, saved_entries=None):
        """Full snapshot work belongs only to initialization/successful Save."""
        before = set(self._counts)
        self._rows = {row["entry_id"]: row for row in self.model.rows if row.get("entry_id")}
        self._saved = (dict(saved_entries) if saved_entries is not None else
                       {identity: (entry_file(row), saved_user_state(row)) for identity, row in self._rows.items()})
        self._dirty_entries.clear()
        self._counts.clear()
        self._refresh(self._rows, notify=False)
        self._notify(before, set(self._counts))
        self._saved_source = saved_entries

    def bind_project(self, project):
        self._project = ref(project)
        project.observe_saves(self)

    def project_saved(self, project):
        # An inherited observer on a copied candidate must never update the old
        # window. Each model compares only with its own committed Project.
        if self.active and isValid(self) and self._project is not None and self._project() is project:
            self.saved()

    def saved(self):
        """Also support standalone windows with a generic save callback."""
        project = self._project() if self._project is not None else None
        if project is None:
            self.reset_saved()
        elif self._saved_source is not project._saved_entry_states:
            self.reset_saved(project._saved_entry_states)

    def _differs(self, identity, row):
        baseline = self._saved.get(identity)
        if baseline is None or baseline[0] != entry_file(row):
            return True
        drafts = [self._drafts[owner][1] for owner in self._owners.get(identity, ())]
        ru = [draft["ru_text"] for draft in drafts if "ru_text" in draft] or [row.get("ru_text")]
        comments = [draft["ru_comment"] for draft in drafts if "ru_comment" in draft] or [row.get("ru_comment")]
        # At most the live editors contribute variants, never per-row widgets.
        # Conflicting buffers in the two panels must not hide each other's edits.
        for text, comment in product(ru, comments):
            effective = row
            pending_ru = text != row.get("ru_text")
            if pending_ru:
                effective = dict(row, ru_text=text)
                if any(name in row for name in ("translation_state", "translation_origin", "needs_review")):
                    effective.update(translation_state="edited", translation_origin="manual")
            if comment != row.get("ru_comment"):
                effective = dict(effective, ru_comment=comment,
                                 ru_comment_trailing=" # " + comment if comment is not None else "")
            state = saved_user_state(effective)
            if pending_ru and state[:-1] != baseline[1][:-1]:
                # A differing draft is already unsaved. Do not rebuild its EN
                # diff on every keystroke just to establish the same result.
                return True
            if pending_ru and "accepted_source_text" in row:
                # Only a possible return to clean needs the commit's derived
                # needs_review/whitespace semantics; the live row is untouched.
                refresh_baseline(effective)
                state = saved_user_state(effective)
            if state != baseline[1]:
                return True
        return False

    def _refresh(self, identities, *, notify=True):
        before = {}
        for identity in identities:
            row = self._rows.get(identity)
            old = self._dirty_entries.get(identity)
            new = entry_file(row) if row is not None and self._differs(identity, row) else None
            if old == new:
                continue
            for file in (old, new):
                if file is not None:
                    before.setdefault(file, file in self._counts)
            if old is not None:
                self._counts[old] -= 1
                if not self._counts[old]:
                    del self._counts[old]
                self._dirty_entries.pop(identity, None)
            if new is not None:
                self._counts[new] += 1
                self._dirty_entries[identity] = new
        if notify:
            for file, was_dirty in before.items():
                if was_dirty != (file in self._counts):
                    self.fileChanged.emit(file, not was_dirty)

    def _notify(self, before, after):
        for file in before ^ after:
            self.fileChanged.emit(file, file in after)

    def model_changed(self, first, last, roles=()):
        if not self.active:
            return
        identities = set()
        for number in range(first.row(), last.row() + 1):
            row = self.model.rows[number]
            identity = row.get("entry_id")
            if identity:
                self._rows[identity] = row
                identities.add(identity)
        if self._batch_depth:
            self._pending.update(identities)
        else:
            self._refresh(identities)

    def begin_batch(self):
        self._batch_depth += 1

    def end_batch(self):
        self._batch_depth -= 1
        if not self._batch_depth:
            pending, self._pending = self._pending, set()
            self._refresh(pending)

    def draft_changed(self, owner, source, values):
        if not self.active:
            return
        affected = set()
        previous = self._drafts.pop(owner, None)
        if previous is not None:
            affected.add(previous[0])
            self._owners[previous[0]].discard(owner)
            if not self._owners[previous[0]]:
                del self._owners[previous[0]]
        if values is not None and source.isValid() and source.model() is self.model:
            identity = self.model.rows[source.row()].get("entry_id")
            if identity:
                self._drafts[owner] = (identity, values)
                self._owners[identity].add(owner)
                affected.add(identity)
        self._refresh(affected)

    def dispose(self):
        self.active = False
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections.clear()
        self._drafts.clear()
        self._owners.clear()
