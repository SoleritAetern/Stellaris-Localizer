"""Shared controller for the global text glossary and its mirror."""

from PySide6.QtCore import QCoreApplication, QObject

from .glossary_text import TextGlossaryPage, TextGlossaryMirror


class GlossaryController(QObject):
    def __init__(self, window, project):
        super().__init__(window)
        self.window, self.project = window, project
        self._page = self.context = None

    def page(self):
        if self._page is None:
            self._page = TextGlossaryPage(self.project.root,
                                         syntax_ranges=self.window.list_view.itemDelegate().syntax_ranges,
                                         find_controller=self.window.local_find)
            self.window.editor_stack.addWidget(self._page)
        return self._page

    def can_leave(self):
        return self._page is None or self._page.resolve_draft()

    def save(self):
        return self._page is None or self._page.save_entry()

    def prepare_close(self):
        return self._page is None or self._page.prepare_close()

    def cancel_close(self):
        if self._page is not None:
            self._page.cancel_close()

    def ensure_context(self):
        if self.context is None:
            self.context = TextGlossaryMirror(self.page(), self.window.secondary_widget)
            self.window.secondary_widget.layout().addWidget(self.context, 1)
            self.context.hide()
        return self.context

    def show_context(self):
        self.ensure_context().show()

    def open_context(self):
        w = self.window
        for i in range(w.secondary_tab_bar.count()):
            if (w.secondary_tab_bar.tabData(i) or {}).get("kind") == "glossary":
                w.secondary_tab_bar.setCurrentIndex(i)
                w.apply_secondary_tab(i)
                w.secondary_widget.show()
                w.workspace_splitter.setSizes([650, 250])
                return
        w.add_secondary_tab(QCoreApplication.translate("ui_state", "Глоссарий"), None, kind="glossary")
