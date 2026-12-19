"""One shared, input-transparent callout for ordinary application tooltips."""

from math import ceil
from weakref import ref

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize
from PySide6.QtGui import (QAbstractTextDocumentLayout, QColor, QCursor, QFont, QGuiApplication,
                          QPainter, QPainterPath, QPalette, QPen, QTextDocument, QTextOption, Qt)
from PySide6.QtWidgets import (QAbstractItemView, QAbstractScrollArea, QApplication, QHeaderView,
                              QMenu, QTabBar, QToolTip, QWidget)
from shiboken6 import isValid


class CalloutTooltip(QWidget):
    """Paint the shared shape; source rectangles are local to their widget."""

    _TAIL = 5
    _RADIUS = 5

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.NoDropShadowWindowHint | Qt.WindowType.WindowTransparentForInput
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        font = QFont("Segoe UI")
        font.setPixelSize(11)
        self.setFont(font)
        self._text = ""
        self._side = "right"
        self._preferred = "auto"
        self._target = QPointF()
        self._document = QTextDocument(self)
        self._document.setDocumentMargin(0)
        self._document.setDefaultFont(font)
        self._document.setDefaultStyleSheet("p { margin-top: 0; margin-bottom: 0; }")
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self._document.setDefaultTextOption(option)

    @staticmethod
    def preferred_placement(source):
        """The nearest explicit property wins, including an explicit auto."""
        while source is not None:
            value = source.property("tooltipPlacement")
            if value is not None:
                return value if value in ("auto", "bottom", "top", "left", "right") else "auto"
            source = source.parentWidget()
        return "auto"

    @classmethod
    def _placement(cls, anchor, bounds, body_size, avoid=None, preferred="auto"):
        """Try the preferred side first, then the existing automatic order."""
        center = QRectF(anchor).center()
        gap = 1
        candidates = []
        sides = ("right", "left", "bottom", "top")
        if preferred in sides:
            sides = (preferred, *(side for side in sides if side != preferred))
        for side in sides:
            horizontal = side in ("right", "left")
            size = body_size + (QSize(cls._TAIL, 0) if horizontal else QSize(0, cls._TAIL))
            if horizontal:
                x = anchor.right() + gap + 1 if side == "right" else anchor.left() - size.width() - gap
                y = round(center.y() - size.height() / 2)
                y = max(bounds.top(), min(y, bounds.bottom() - size.height() + 1))
            else:
                x = round(center.x() - size.width() / 2)
                x = max(bounds.left(), min(x, bounds.right() - size.width() + 1))
                y = anchor.bottom() + gap + 1 if side == "bottom" else anchor.top() - size.height() - gap
            rect = QRect(QPoint(x, y), size)
            if bounds.contains(rect) and (avoid is None or not rect.intersects(avoid)):
                return side, rect
            candidates.append((side, rect))
        # Very small work areas may leave no completely free side. Pick the
        # smallest correction instead of moving the tip to a distant corner.
        corrected = []
        for side, rect in candidates:
            point = QPoint(max(bounds.left(), min(rect.left(), bounds.right() - rect.width() + 1)),
                           max(bounds.top(), min(rect.top(), bounds.bottom() - rect.height() + 1)))
            adjusted = QRect(point, rect.size())
            corrected.append((bool(avoid is not None and adjusted.intersects(avoid)),
                              (point - rect.topLeft()).manhattanLength(), side, adjusted))
        _, _, side, rect = min(corrected, key=lambda candidate: candidate[:2])
        return side, rect

    def show_for(self, source, text, rect=None):
        local = source.rect() if rect is None else rect
        anchor = QRect(source.mapToGlobal(local.topLeft()), local.size())
        self._text = text
        screen = QGuiApplication.screenAt(anchor.center()) or source.screen()
        bounds = screen.availableGeometry()
        if Qt.mightBeRichText(text):
            self._document.setHtml(text)
        else:
            self._document.setPlainText(text)
        maximum = max(1, bounds.width() - 18 - self._TAIL)
        self._document.setTextWidth(min(560, maximum))
        if self._document.size().height() + 12 + self._TAIL > bounds.height():
            self._document.setTextWidth(maximum)
        width = min(maximum, max(1, ceil(self._document.idealWidth())))
        self._document.setTextWidth(width)
        body_size = QSize(width + 18, min(max(1, bounds.height() - self._TAIL),
                                         ceil(self._document.size().height()) + 12))
        avoid = QRect(QCursor.pos() - QPoint(2, 2), QSize(5, 5))
        self._preferred = self.preferred_placement(source)
        self._side, geometry = self._placement(anchor, bounds, body_size, avoid, self._preferred)
        if geometry.contains(QCursor.pos()):
            self.hide()  # No safe space for a passive tip under this cursor.
            return
        self._target = QRectF(anchor).center() - QPointF(geometry.topLeft())
        self.resize(geometry.size())
        self.move(geometry.topLeft())
        self.update()
        self.show()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#465362"), 1))
        painter.setBrush(QColor("#252B33"))
        body = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self._side == "right":
            body.adjust(self._TAIL, 0, 0, 0)
        elif self._side == "left":
            body.adjust(0, 0, -self._TAIL, 0)
        elif self._side == "bottom":
            body.adjust(0, self._TAIL, 0, 0)
        else:
            body.adjust(0, 0, 0, -self._TAIL)
        outline = QPainterPath()
        outline.addRoundedRect(body, self._RADIUS, self._RADIUS)
        tail = QPainterPath()
        half_base = 4
        inset = self._RADIUS + half_base
        if self._side in ("right", "left"):
            center = max(body.top() + inset, min(self._target.y(), body.bottom() - inset))
            tip_y = max(body.top(), min(self._target.y(), body.bottom()))
            edge = body.left() if self._side == "right" else body.right()
            direction = -1 if self._side == "right" else 1
            tail.moveTo(edge - direction * 0.5, center - half_base)
            tail.lineTo(edge + direction * self._TAIL, tip_y)
            tail.lineTo(edge - direction * 0.5, center + half_base)
        else:
            center = max(body.left() + inset, min(self._target.x(), body.right() - inset))
            tip_x = max(body.left(), min(self._target.x(), body.right()))
            edge = body.top() if self._side == "bottom" else body.bottom()
            direction = -1 if self._side == "bottom" else 1
            tail.moveTo(center - half_base, edge - direction * 0.5)
            tail.lineTo(tip_x, edge + direction * self._TAIL)
            tail.lineTo(center + half_base, edge - direction * 0.5)
        tail.closeSubpath()
        # One filled/stroked contour: the overlapping base leaves no seam.
        painter.drawPath(outline.united(tail))
        text_rect = body.adjusted(8.5, 5.5, -8.5, -5.5)
        painter.translate(text_rect.topLeft())
        context = QAbstractTextDocumentLayout.PaintContext()
        context.clip = QRectF(QPointF(), text_rect.size())
        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Text, QColor("#C5CDD6"))
        context.palette = palette
        painter.setClipRect(context.clip)
        self._document.documentLayout().draw(painter, context)
        painter.end()


class _TooltipController(QObject):
    """Redirect native help events and own just one lazily created surface."""

    def __init__(self, app):
        super().__init__(app)
        self.tip = None
        self._source = None
        self._rect = QRect()
        self._connections = []
        app.installEventFilter(self)
        app.aboutToQuit.connect(self.hide)

    def _connect(self, sender, name):
        getattr(sender, name).connect(self.hide)
        self._connections.append((ref(sender), name))

    def hide(self):
        self._source = None
        connections, self._connections = self._connections, []
        for reference, name in connections:
            sender = reference()
            if sender is not None and isValid(sender):
                getattr(sender, name).disconnect(self.hide)
        if self.tip is not None and isValid(self.tip):
            self.tip.hide()
        QToolTip.hideText()

    def show(self, source, text, rect=None):
        if (not isinstance(text, str) or not text or not isinstance(source, QWidget) or not isValid(source)
                or not source.isVisible() or not source.window().isActiveWindow()):
            self.hide()
            return False
        local = source.rect() if rect is None else rect.intersected(source.rect())
        if local.isEmpty() or not local.contains(source.mapFromGlobal(QCursor.pos())):
            self.hide()
            return False
        current = self._source() if self._source is not None else None
        if (current is source and self._rect == local and self.tip is not None and isValid(self.tip)
                and self.tip.isVisible() and self.tip._text == text
                and self.tip._preferred == CalloutTooltip.preferred_placement(source)):
            return True
        self.hide()
        self._source = ref(source)
        self._rect = QRect(local)
        self._connect(source, "destroyed")
        parent = source
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                self._connect(parent.verticalScrollBar(), "valueChanged")
                self._connect(parent.horizontalScrollBar(), "valueChanged")
                if isinstance(parent, QAbstractItemView) and parent.model() is not None:
                    for name in ("modelAboutToBeReset", "layoutAboutToBeChanged",
                                 "rowsAboutToBeRemoved", "rowsAboutToBeInserted"):
                        self._connect(parent.model(), name)
                break
            parent = parent.parentWidget()
        owner = source.window()
        if self.tip is None or not isValid(self.tip):
            self.tip = CalloutTooltip(owner)
        elif self.tip.parentWidget() is not owner:
            self.tip.setParent(owner, self.tip.windowFlags())
        self.tip.show_for(source, text, local)
        return True

    @staticmethod
    def _excluded(widget):
        parent = widget
        while parent is not None:
            if isinstance(parent, (QMenu, CalloutTooltip)):
                return True
            parent = parent.parentWidget()
        return False

    def eventFilter(self, watched, event):
        kind = event.type()
        source = self._source() if self._source is not None else None
        if self._source is not None and (source is None or not isValid(source)):
            self.hide()
        if source is not None and isValid(source):
            if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                        QEvent.Type.KeyPress, QEvent.Type.Wheel, QEvent.Type.ApplicationDeactivate):
                self.hide()
            elif isinstance(watched, QWidget):
                if kind == QEvent.Type.MouseMove and not self._rect.contains(
                        source.mapFromGlobal(event.globalPosition().toPoint())):
                    self.hide()
                elif kind in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.Close, QEvent.Type.Move,
                              QEvent.Type.Resize, QEvent.Type.WindowDeactivate, QEvent.Type.ToolTipChange,
                              QEvent.Type.EnabledChange) and (
                        watched is source or watched.isAncestorOf(source)):
                    self.hide()
        if kind != QEvent.Type.ToolTip or not isinstance(watched, QWidget) or self._excluded(watched):
            return False
        # Existing manual hover handlers must retain their own timing/regions.
        if watched.property("_calloutTooltipManual"):
            return False
        view = watched.parentWidget()
        if isinstance(view, QAbstractItemView) and watched is view.viewport():
            if isinstance(view, QHeaderView):
                horizontal = view.orientation() == Qt.Orientation.Horizontal
                section = view.logicalIndexAt(event.pos())
                if section < 0 or view.model() is None:
                    self.hide()
                    return True
                text = view.model().headerData(section, view.orientation(), Qt.ItemDataRole.ToolTipRole)
                position, size = view.sectionViewportPosition(section), view.sectionSize(section)
                rect = (QRect(position, 0, size, watched.height()) if horizontal
                        else QRect(0, position, watched.width(), size))
                self.show(watched, text, rect)
                return True
            index = view.indexAt(event.pos())
            delegate = view.itemDelegateForIndex(index) if index.isValid() else view.itemDelegate()
            if delegate is not None and getattr(type(delegate).helpEvent, "__code__", None) is not None:
                return False  # The delegate supplies its precise text/anchor.
            show_item_tooltip(view, index)
            return True
        if isinstance(watched, QTabBar):
            tab = watched.tabAt(event.pos())
            if tab >= 0:
                self.show(watched, watched.tabToolTip(tab), watched.tabRect(tab))
                return True
        text = watched.toolTip()
        if text:
            self.show(watched, text)
            return True
        return False


def install_tooltips(app):
    controller = getattr(app, "_callout_tooltips", None)
    if controller is None:
        controller = _TooltipController(app)
        app._callout_tooltips = controller
    return controller


def show_tooltip(source, text, rect=None):
    """Show an already-delayed help request; rect is in source coordinates."""
    app = QApplication.instance()
    return install_tooltips(app).show(source, text, rect) if app is not None else False


def hide_tooltip(source=None):
    app = QApplication.instance()
    controller = getattr(app, "_callout_tooltips", None)
    if controller is not None:
        current = controller._source() if controller._source is not None else None
        if source is None or current is source:
            controller.hide()
    elif app is not None:
        QToolTip.hideText()


def show_item_tooltip(view, index, rect=None):
    text = index.data(Qt.ItemDataRole.ToolTipRole) if index.isValid() else None
    if not isinstance(text, str) or not text:
        hide_tooltip(view.viewport())
        return False
    return show_tooltip(view.viewport(), text, view.visualRect(index) if rect is None else rect)
