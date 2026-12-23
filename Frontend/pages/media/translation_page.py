"""One media entry point with separate image, audio and video workspaces."""
from pathlib import Path

from PyQt5.QtCore import QTimer, pyqtSignal
from PyQt5.QtWidgets import QFileDialog, QFrame, QStackedWidget, QVBoxLayout
from qfluentwidgets import MessageBox

from Frontend.components.toast import ToastMixin
from Frontend.core.config import ConfigMixin
from Frontend.pages.media.start_page import MEDIA_TITLES, MediaStartPage
from Frontend.pages.media.workspace_page import (
    AudioTranslationPage, ImageTranslationPage, MediaWorker, VideoTranslationPage,
)
from Frontend.services.media_client import MediaClient
from Frontend.services.media_inputs import MEDIA_EXTENSIONS, group_media_inputs


class MediaTranslationPage(QFrame, ConfigMixin, ToastMixin):
    documentRequested = pyqtSignal(str)

    def __init__(self, parent=None, backend=None):
        super().__init__(parent)
        self.setObjectName("media_translation_page")
        backend = backend or self.config_backend()
        self.client = MediaClient(backend)
        self._scanner = None
        self._history_worker = None
        self._history_revision = 0
        self._disposed = False
        self._groups = {}
        self._opened_groups = {}
        self._pending_group = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget(self)
        layout.addWidget(self.stack)
        self.start_page = MediaStartPage(self.stack)
        self.stack.addWidget(self.start_page)
        self.pages = {}
        for page_type in (ImageTranslationPage, AudioTranslationPage, VideoTranslationPage):
            page = page_type(parent=self.stack, backend=backend)
            self.pages[page.kind] = page
            self.stack.addWidget(page)
            page.workspaceOpened.connect(lambda current=page: self._show_workspace(current))
            page.backRequested.connect(self._back)
            page.busyChanged.connect(self._busy_changed)
            page.workspaceDeleted.connect(self._deleted)

        start = self.start_page
        start.drop_card.pathsDropped.connect(self.import_paths)
        start.pick_files.clicked.connect(self._choose_files)
        start.pick_folder.clicked.connect(self._choose_folder)
        start.group_card.groupRequested.connect(self._open_group)
        start.group_card.resetRequested.connect(self._reset_groups)
        start.openRequested.connect(self._open_recent)
        start.deleteRequested.connect(self._delete_recent)

    @property
    def busy(self):
        return self._scanner is not None or any(page.busy for page in self.pages.values())

    def _busy_changed(self, busy):
        if not busy:
            self._pending_group = None
        self.start_page.setEnabled(not self.busy)

    def _choose_files(self):
        def pattern(extensions):
            return " ".join("*" + ext for ext in extensions)

        formats = pattern(ext for values in MEDIA_EXTENSIONS.values() for ext in values)
        filters = [f"{self.tra('媒体文件')} ({formats})"]
        filters.extend(f"{self.tra(MEDIA_TITLES[kind])} ({pattern(values)})"
                       for kind, values in MEDIA_EXTENSIONS.items())
        paths, _ = QFileDialog.getOpenFileNames(self, self.tra("选择文件"), "", ";;".join(filters))
        self.import_paths(paths)

    def _choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, self.tra("选择文件夹"))
        if path:
            self.import_paths([path])

    def import_paths(self, paths):
        if not paths or self.busy or self.stack.currentWidget() is not self.start_page:
            return
        self._reset_groups()
        self.start_page.setEnabled(False)
        self.start_page.drop_card.set_scanning(True)
        worker = MediaWorker(lambda _: group_media_inputs(paths), self)
        self._scanner = worker

        def finished():
            self._scanner = None
            self.start_page.drop_card.set_scanning(False)
            self.start_page.setEnabled(not self.busy)
            worker.deleteLater()

        worker.completed.connect(lambda result: self._scanned(paths, *result))
        worker.failed.connect(lambda message: self.error_toast(self.tra("读取文件失败"), message))
        worker.finished.connect(finished)
        worker.start()

    def _scanned(self, paths, groups, skipped):
        if not groups:
            if len(paths) == 1 and Path(paths[0]).suffix.lower() in {
                ".txt", ".epub", ".pdf", ".docx", ".pptx", ".md", ".xlsx", ".csv",
                ".srt", ".ass", ".vtt", ".lrc", ".rpy", ".trans", ".json", ".po",
            } and Path(paths[0]).is_file():
                dialog = MessageBox(self.tra("文本翻译"), self.tra("是否在文本翻译中打开此文件？"), self.window())
                dialog.yesButton.setText(self.tra("转到文本翻译"))
                dialog.cancelButton.setText(self.tra("取消"))
                if dialog.exec():
                    self.documentRequested.emit(str(paths[0]))
            else:
                self.warning_toast(self.tra("未找到媒体文件"), self.tra("请选择支持的图片、音频或视频。"))
            return
        if len(groups) == 1:
            kind, group = next(iter(groups.items()))
            if skipped:
                self.info_toast(self.tra("媒体翻译"), self.tra("已跳过 {} 个不支持或无法访问的文件").format(skipped))
            self._import_group(kind, group)
            return
        self._groups = groups
        self.start_page.group_card.set_groups(groups, skipped)
        self.start_page.input_stack.setCurrentWidget(self.start_page.group_card)

    def _reset_groups(self):
        self._groups.clear()
        self._opened_groups.clear()
        self._pending_group = None
        self.start_page.input_stack.setCurrentWidget(self.start_page.drop_card)

    def _open_group(self, kind):
        if self.busy or kind not in self._groups:
            return
        if kind in self._opened_groups:
            self.pages[kind].load_workspace(self._opened_groups[kind])
        else:
            self._pending_group = kind
            self._import_group(kind, self._groups[kind])

    def _import_group(self, kind, group):
        if len(group.paths) > 100:
            self._pending_group = None
            self.warning_toast(self.tra("输入路径过多"), self.tra("一次最多选择 100 个路径，请选择文件夹或分批导入。"))
            return
        self.pages[kind].import_paths(group.paths)

    def _show_workspace(self, page):
        if page.kind == self._pending_group:
            self._opened_groups[page.kind] = page.workspace["workspace_id"]
        self.stack.setCurrentWidget(page)

    def _back(self):
        self._history_revision += 1
        self.stack.setCurrentWidget(self.start_page)
        self._load_history()

    def _open_recent(self, kind, identifier):
        if not self.busy:
            self.pages[kind].load_workspace(identifier)

    def _delete_recent(self, kind, identifier, title):
        if not self.busy:
            self.pages[kind].delete_workspace(identifier, title)

    def _deleted(self, identifier):
        self._history_revision += 1
        self.start_page.remove_history(identifier)
        self._opened_groups = {kind: key for kind, key in self._opened_groups.items() if key != identifier}

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self._load_history)

    def _load_history(self):
        if (self._disposed or not self.isVisible() or self.stack.currentWidget() is not self.start_page
                or self._history_worker is not None or self.busy):
            return
        revision = self._history_revision
        worker = MediaWorker(lambda _: (self.client.history(), self.client.backend.load_config()), self)
        self._history_worker = worker

        def current():
            return (not self._disposed and revision == self._history_revision and
                    self.stack.currentWidget() is self.start_page)

        def completed(result):
            if not current():
                return
            history, config = result
            rows = history if isinstance(history, list) else history.get("workspaces", history.get("items", []))
            self.start_page.set_history(rows)
            for page in self.pages.values():
                page.set_default_languages(config)

        def failed(message):
            if current():
                self.error_toast(self.tra("读取项目失败"), message)

        def finished():
            self._history_worker = None
            worker.deleteLater()
            if revision != self._history_revision:
                QTimer.singleShot(0, self._load_history)

        worker.completed.connect(completed)
        worker.failed.connect(failed)
        worker.finished.connect(finished)
        worker.start()

    def prepare_to_leave(self):
        current = self.stack.currentWidget()
        return current is self.start_page or current.prepare_to_leave()

    def prepare_to_close(self):
        if self._scanner or self._history_worker:
            self.warning_toast(self.tra("正在处理媒体项目"), self.tra("请等待项目加载完成后再退出。"))
            return False
        return all(page.prepare_to_close() for page in self.pages.values())

    def cleanup(self):
        self._disposed = True
        for page in self.pages.values():
            page.cleanup()
