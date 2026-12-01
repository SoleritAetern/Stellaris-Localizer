"""Background preparation for one Source Update preview, never its commit."""

from dataclasses import replace
import logging
from threading import Event

from PySide6.QtCore import QThread, Signal

from src.project import Project
from src.source_update_preview import analyze_source_update


def analysis_snapshot(project):
    """Copy mutable containers on the GUI thread; share immutable text/paths."""
    def rows(values):
        result = []
        for row in values:
            item = dict(row)
            for name in ("ignored_diagnostics", "source_diff"):
                if isinstance(item.get(name), list):
                    item[name] = [dict(value) if isinstance(value, dict) else value for value in item[name]]
            result.append(item)
        return result

    # No save observers, GUI models, Recovery session or other live project state.
    return Project(
        project.file_path, project.project_id, project.name,
        dict(project.paths), dict(project.snapshots), rows(project.entries),
        target_language=project.target_language, removed_entries=rows(project.removed_entries),
        documents=[replace(doc, elements=tuple(doc.elements)) for doc in project.documents],
        source_revisions=[dict(revision) for revision in project.source_revisions],
        current_revision_id=project.current_revision_id,
    )


def source_state(project):
    """Small binding/save token; model signals separately guard working edits."""
    return (project.project_id, project.file_path, project.current_revision_id,
            project.target_language, dict(project.paths), dict(project.snapshots),
            project._saved_fingerprint)


class SourceUpdateTask(QThread):
    stage_changed = Signal(str)
    prepared = Signal(object, object)
    failed = Signal(object)

    def __init__(self, snapshot, parent=None):
        super().__init__(parent)
        self.snapshot = snapshot
        self.released = Event()

    def release(self):
        # May be called before analysis finishes, including on project/app close.
        self.released.set()

    def run(self):
        try:
            if self.released.is_set():
                return
            self.stage_changed.emit("analysis")
            with analyze_source_update(self.snapshot) as analysis:
                self.snapshot = None
                if not self.released.is_set():
                    self.stage_changed.emit("preview")
                    items = analysis.display_items({})
                    try:
                        analysis.resolved_occurrences({})
                        validation = True, ""
                    except ValueError as error:
                        validation = False, str(error)
                    self.prepared.emit(analysis, (items, validation))
                    # Only the GUI owns/uses analysis from this point. Keep the
                    # staging context alive until Preview/Apply relinquishes it.
                    # The GUI never waits for this thread; cleanup also runs here.
                    self.released.wait()
        except BaseException as error:
            logging.getLogger(__name__).exception("Source Update preparation/cleanup failed")
            self.failed.emit(error.with_traceback(None))
        finally:
            self.snapshot = None
