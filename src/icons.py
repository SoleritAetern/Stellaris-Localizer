"""Small shared vector marks; no per-row widgets or pixmaps."""

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen


def paint_warning(painter, rect, color):
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(rect.center())
    pen = QPen(QColor(color), 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(QPointF(0, -6))
    path.lineTo(-6, 5)
    path.lineTo(6, 5)
    path.closeSubpath()
    painter.drawPath(path)
    painter.drawLine(QPointF(0, -2), QPointF(0, 1))
    painter.drawPoint(QPointF(0, 3))
    painter.restore()


def paint_check(painter, rect, color):
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(rect.center().x() - 9, rect.center().y() - 9)
    pen = QPen(QColor(color), 2.3)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(QPointF(3, 9))
    path.lineTo(7, 13)
    path.lineTo(15, 4)
    painter.drawPath(path)
    painter.restore()


def paint_comment(painter, rect, color, has_comment):
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(rect.center().x(), rect.center().y())
    pen = QPen(QColor(color), 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(QPointF(-5, -5))
    path.lineTo(5, -5)
    path.quadTo(7, -5, 7, -3)
    path.lineTo(7, 2)
    path.quadTo(7, 4, 5, 4)
    path.lineTo(-1, 4)
    path.lineTo(-4, 7)
    path.lineTo(-4, 4)
    path.lineTo(-5, 4)
    path.quadTo(-7, 4, -7, 2)
    path.lineTo(-7, -3)
    path.quadTo(-7, -5, -5, -5)
    painter.drawPath(path)
    if has_comment:
        painter.drawLine(QPointF(-3, -1.5), QPointF(3, -1.5))
        painter.drawLine(QPointF(-3, 1), QPointF(1, 1))
    painter.restore()


def paint_eye(painter, rect, color, opened):
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(rect.center().x(), rect.center().y())
    pen = QPen(QColor(color), 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(QPointF(-8, 0))
    path.quadTo(0, -10, 8, 0)
    path.quadTo(0, 10, -8, 0)
    painter.drawPath(path)
    if opened:
        painter.drawEllipse(QPointF(0, 0), 2, 2)
    else:
        painter.drawLine(QPointF(-7, -6), QPointF(7, 6))
    painter.restore()
