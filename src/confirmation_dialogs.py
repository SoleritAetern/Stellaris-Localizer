"""Shared presentation for confirmations; callers retain all decision logic."""

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QDialogButtonBox, QLabel, QMessageBox, QWidget

from . import theme
from .icons import paint_warning


def exec_confirmation(box, *, unsaved_changes=False):
    # Use the themed widget implementation rather than a native platform box.
    box.setOption(QMessageBox.Option.DontUseNativeDialog, True)
    box.setObjectName("confirmationDialog")
    box.setTextFormat(Qt.TextFormat.PlainText)
    if box.icon() == QMessageBox.Icon.Question:
        box.setIcon(QMessageBox.Icon.NoIcon)
    if unsaved_changes:
        box.setProperty("unsavedChanges", True)
        ratio = box.devicePixelRatioF()
        icon = QPixmap(round(20 * ratio), round(20 * ratio))
        icon.setDevicePixelRatio(ratio)
        icon.fill(Qt.GlobalColor.transparent)
        painter = QPainter(icon)
        painter.scale(1.35, 1.35)
        paint_warning(painter, QRectF(0, 0, 20 / 1.35, 20 / 1.35), theme.color("status.warning_icon"))
        painter.end()
        box.setIconPixmap(icon)
    # Keep QMessageBox's content/screen-aware sizing, including long paths.
    layout = box.layout()
    layout.setContentsMargins(18, 16, 18, 14)
    layout.setHorizontalSpacing(12)
    layout.setVerticalSpacing(10)
    buttons = box.findChild(QDialogButtonBox)
    if buttons is not None:
        buttons.setCenterButtons(False)
        buttons.layout().setSpacing(8)
    if unsaved_changes and buttons is not None:
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setVerticalSpacing(8)
        for name in ("qt_msgbox_label", "qt_msgbox_informativelabel"):
            label = box.findChild(QLabel, name)
            if label is not None:
                label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        icon_label = box.findChild(QLabel, "qt_msgboxex_icon")
        if icon_label is not None:
            layout.setAlignment(icon_label, Qt.AlignmentFlag.AlignTop)
        cancel, discard, save = (box.button(kind) for kind in (
            QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Discard, QMessageBox.StandardButton.Save))
        for button, name in ((cancel, "confirmationCancel"), (discard, "confirmationDiscard"),
                             (save, "confirmationSave")):
            button.setObjectName(name)
        for widget in (box, *box.findChildren(QWidget)):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        row = buttons.layout()
        row.setContentsMargins(0, 12, 0, 0)
        # Preserve standard-button registration while changing visual order.
        while row.count():
            row.takeAt(0)
        row.addStretch()
        for button in (cancel, discard, save):
            row.addWidget(button)
        QWidget.setTabOrder(cancel, discard)
        QWidget.setTabOrder(discard, save)
        theme.align_form_controls((), buttons=(cancel, discard, save))
    return box.exec()
