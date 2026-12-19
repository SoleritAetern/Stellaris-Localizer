"""Read-only source-change overview; uses the virtual view's numeric geometry."""

from bisect import bisect_left, insort

from PySide6.QtCore import QObject, QRect, Qt, QTimer
from PySide6.QtGui import QPainter, QPalette
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from . import theme
from .height_index import layout_identity
from .source_change_markers import NEW, CHANGED, COLOR_ROLES, source_marker_kind


class ChangeOverviewRuler(QWidget):
    WIDTH = 6
    NEW = NEW
    CHANGED = CHANGED  # Higher priority when multiple entries occupy the same pixel.

    def __init__(self, view, supported, enabled):
        super().__init__(view)
        self.view = view
        self.supported = supported
        self.enabled = enabled
        self.source = None
        self._connections = []
        self._active = True
        self._batch = 0
        self._colors = {}
        self._markers = {}
        self._new_rows = self._changed_rows = []
        self._marks = ()
        self._states_dirty = self._mapping_dirty = self._geometry_dirty = True
        self._extent = None
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setBackgroundRole(QPalette.ColorRole.Base)
        self.setAutoFillBackground(True)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._refresh)
        view.destroyed.connect(self.dispose)
        self.bind_model()

    @staticmethod
    def marker_kind(row):
        kind = source_marker_kind(row)
        return kind if kind in (NEW, CHANGED) else 0

    def _alive(self):
        return self._active and isValid(self) and isValid(self.view)

    def dispose(self, *args):
        self._active = False
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections.clear()

    def _connect(self, signal, slot):
        self._connections.append(signal.connect(slot))

    def bind_model(self):
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections.clear()
        display = self.view.model()
        source = display
        while source is not None and hasattr(source, "sourceModel"):
            source = source.sourceModel()
        self.source = source
        self._batch = 0
        self._colors.clear()
        self._states_dirty = True
        if source is not None:
            self._connect(source.dataChanged, self._rows_changed)
            for signal in (source.modelReset, source.rowsInserted, source.rowsRemoved, source.rowsMoved, source.layoutChanged):
                self._connect(signal, self._source_structure_changed)
            if hasattr(source, "translationBatchAboutToChange"):
                self._connect(source.translationBatchAboutToChange, self._begin_batch)
                self._connect(source.translationBatchChanged, self._end_batch)
        entry_filter = getattr(display, "entry_filter", display)
        if entry_filter is not None and hasattr(entry_filter, "modeChanged"):
            self._connect(entry_filter.modeChanged, self._mode_changed)
        self.invalidate_mapping()
        self._mode_changed()

    def _eligible(self):
        return (self.supported and self.enabled and self.source is not None
                and getattr(self.view.model(), "mode", None) == "ALL")

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self._mode_changed()

    def _mode_changed(self, *args):
        if not self._alive():
            return
        self.setVisible(self._eligible())
        self._schedule()

    def _begin_batch(self):
        self._batch += 1

    def _end_batch(self):
        self._batch -= 1
        self._schedule()

    def _source_structure_changed(self, *args):
        self._states_dirty = True
        self.invalidate_mapping()

    def _rows_changed(self, first, last, roles=None):
        if not self._alive():
            return
        if not self._states_dirty:
            changed = False
            for number in range(first.row(), last.row() + 1):
                row = self.source.rows[number]
                identity = layout_identity(row)
                color = self.marker_kind(row)
                previous = self._colors.get(identity, 0)
                if previous != color:
                    changed = True
                    if color:
                        self._colors[identity] = color
                    else:
                        self._colors.pop(identity, None)
                    if not self._mapping_dirty:
                        position = self.view._heights.positions.get(identity)
                        if position is not None:
                            self._update_marker(position, previous, color)
            if not changed:
                return
        # A confirmation changes colors, not proxy order. Keep the existing
        # mapping and only reproject the affected marker set into ruler pixels.
        self.invalidate_geometry()

    def _update_marker(self, position, previous, color):
        if previous:
            rows = self._new_rows if previous == self.NEW else self._changed_rows
            offset = bisect_left(rows, position)
            if offset < len(rows) and rows[offset] == position:
                rows.pop(offset)
        if color:
            self._markers[position] = color
            insort(self._new_rows if color == self.NEW else self._changed_rows, position)
        else:
            self._markers.pop(position, None)

    def invalidate_mapping(self):
        self._mapping_dirty = True
        self.invalidate_geometry()

    def invalidate_geometry(self):
        self._geometry_dirty = True
        self._schedule()

    def _schedule(self):
        if (self._alive() and not self._batch and self._eligible() and self.view.isVisible()
                and (self._states_dirty or self._mapping_dirty or self._geometry_dirty)):
            self._timer.start(0)  # One update after a batch of Qt/model/height changes.

    def reposition(self):
        viewport = self.view.viewport().geometry()
        rect = QRect(viewport.right() + 1, viewport.top(), self.WIDTH, viewport.height())
        extent = (id(self.view._heights), self.view._heights.total,
                  getattr(self.view, "_bottom_content_inset", 0), rect.height())
        if rect != self.geometry() or extent != self._extent:
            self._extent = extent
            self.setGeometry(rect)
            self.invalidate_geometry()
        self.raise_()
        self._schedule()

    def _refresh(self):
        if not self._alive() or self._batch or not self._eligible() or not self.view.isVisible():
            return
        if self._states_dirty:
            self._colors = {layout_identity(row): color for row in self.source.rows
                            if (color := self.marker_kind(row))}
            self._states_dirty = False
            self._mapping_dirty = True
        heights = self.view._heights
        if self._mapping_dirty:
            self._markers = {heights.positions[identity]: color for identity, color in self._colors.items()
                             if identity in heights.positions}
            self._new_rows = sorted(row for row, color in self._markers.items() if color == self.NEW)
            self._changed_rows = sorted(row for row, color in self._markers.items() if color == self.CHANGED)
            self._mapping_dirty = False
            self._geometry_dirty = True
        if not self._geometry_dirty:
            return
        self._geometry_dirty = False
        total = max(1, heights.total + (getattr(self.view, "_bottom_content_inset", 0) if heights else 0))
        span = max(0, self.height() - 2)
        bins = bytearray(max(1, (self.height() + 1) // 2))

        def add(position, color):
            bucket = (position * span // total) // 2
            bins[bucket] = max(bins[bucket], color)

        if len(self._markers) <= self.height() * 2 or not span:
            for row, color in self._markers.items():
                add(heights.prefix(row), color)
        else:
            # Dense projects are bounded by ruler pixels, not entry count.
            # Invert the same integer projection and query sorted marker rows.
            first = 0
            for bucket in range(len(bins)):
                end_y = (2 * (bucket + 1) * total + span - 1) // span
                end = heights.row_at(end_y - 1) + 1
                for rows, color in ((self._changed_rows, self.CHANGED), (self._new_rows, self.NEW)):
                    position = bisect_left(rows, first)
                    if position < len(rows) and rows[position] < end:
                        bins[bucket] = color
                        break
                first = end
        self._marks = tuple((bucket * 2, color) for bucket, color in enumerate(bins) if color)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        colors = {kind: theme.color(COLOR_ROLES[kind]) for kind in (self.NEW, self.CHANGED)}
        for y, color in self._marks:
            painter.fillRect(1, y, self.WIDTH - 2, min(2, self.height() - y), colors[color])
        painter.end()
