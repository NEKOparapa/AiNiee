"""Shared, compact import and recent-project surface for media workspaces."""

import copy

from PyQt5.QtCore import QDateTime, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtSvg import QSvgWidget
from PyQt5.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QListWidgetItem, QSizePolicy,
    QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    CaptionLabel, CardWidget, FluentIcon, IconWidget, ListItemDelegate, ListWidget, PrimaryPushButton,
    PushButton, SimpleCardWidget, StrongBodyLabel, SubtitleLabel, TransparentToolButton,
    Flyout, TransparentPushButton, qconfig, themeColor,
)

from Frontend.core.config import ConfigMixin
from Frontend.core.resources import frontend_resource_path
from Frontend.services.media_inputs import MEDIA_EXTENSIONS


MEDIA_TITLES = {"image": "图片翻译", "audio": "音频翻译", "video": "视频翻译"}
MEDIA_ICONS = {
    "image": FluentIcon.PHOTO.colored(QColor("#008568"), QColor("#45d1ae")),
    "audio": FluentIcon.MUSIC.colored(QColor("#ba630a"), QColor("#ffb262")),
    "video": FluentIcon.VIDEO.colored(QColor("#7951d4"), QColor("#bda6ff")),
}


class MediaDropCard(SimpleCardWidget, ConfigMixin):
    pathsDropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setBorderRadius(14)
        self.setAcceptDrops(True)
        self.setMinimumHeight(262)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._dragging = False
        self._title = self.tra("将文件或文件夹拖到这里")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(9)
        layout.addStretch(1)
        artwork = QSvgWidget(str(frontend_resource_path("icons", "media_import.svg")), self)
        artwork.setFixedSize(210, 84)
        artwork.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(artwork, 0, Qt.AlignHCenter)
        self.title_label = SubtitleLabel(self._title, self)
        self.title_label.setAlignment(Qt.AlignCenter)
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        caption = CaptionLabel(self.tra("自动识别图片、音频和视频，进入对应翻译界面"), self)
        caption.setWordWrap(True)
        caption.setAlignment(Qt.AlignCenter)
        caption.setTextColor("#707070", "#a6a6a6")
        layout.addWidget(caption)
        layout.addSpacing(6)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch(1)
        self.pick_files = PrimaryPushButton(FluentIcon.ADD, self.tra("选择文件"), self)
        self.pick_folder = PushButton(FluentIcon.FOLDER, self.tra("选择文件夹"), self)
        for button in (self.pick_files, self.pick_folder):
            button.setMinimumSize(120, 36)
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        qconfig.themeColorChanged.connect(self.update)

    def _accepts_drop(self, event):
        # Do not stat paths in dragMoveEvent. Network folders can block the UI.
        urls = event.mimeData().urls()
        return self.isEnabled() and bool(urls) and all(url.isLocalFile() for url in urls)

    def _set_dragging(self, dragging):
        self._dragging = dragging
        self.title_label.setText(self.tra("松开以导入") if dragging else self._title)
        self.update()

    def set_scanning(self, scanning):
        self.title_label.setText(self.tra("正在识别媒体文件…") if scanning else self._title)

    def dragEnterEvent(self, event):
        if self._accepts_drop(event):
            self._set_dragging(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self._accepts_drop(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._set_dragging(False)
        event.accept()

    def dropEvent(self, event):
        self._set_dragging(False)
        if self._accepts_drop(event):
            event.acceptProposedAction()
            self.pathsDropped.emit([url.toLocalFile() for url in event.mimeData().urls()])
        else:
            event.ignore()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(self.backgroundColor)
        color = themeColor()
        color.setAlpha(255 if self._dragging else 128)
        pen = QPen(color, 1.5)
        if not self._dragging:
            pen.setDashPattern([5, 4])
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5),
                                self.borderRadius, self.borderRadius)


class _ProjectTitle(StrongBodyLabel):
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self._full_text = text
        self.setText(text)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def set_full_text(self, text):
        self._full_text = text
        self.setText(self.fontMetrics().elidedText(text, Qt.ElideRight, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, self.width()))


class _HistoryItemDelegate(ListItemDelegate):
    def paint(self, painter, option, index):
        # The row card owns its native hover effect; omit the list's highlight.
        pass


class _HistoryRow(CardWidget, ConfigMixin):
    deleteRequested = pyqtSignal(str, str)

    def __init__(self, workspace_id, title, details, icon, parent=None):
        super().__init__(parent)
        self.setBorderRadius(4)
        self.setMouseTracking(True)
        self.setToolTip(title + ("\n" + details if details else ""))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(14)
        marker = IconWidget(icon, self)
        marker.setFixedSize(22, 22)
        marker.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(marker)
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(3)
        title_label = _ProjectTitle(title, self)
        title_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        text.addWidget(title_label)
        caption = CaptionLabel(details, self)
        caption.setTextColor("#707070", "#a6a6a6")
        caption.setAttribute(Qt.WA_TransparentForMouseEvents)
        text.addWidget(caption)
        layout.addLayout(text, 1)
        self.delete_button = TransparentToolButton(FluentIcon.DELETE, self)
        self.delete_button.setFixedSize(32, 32)
        self.delete_button.setIconSize(QSize(16, 16))
        self.delete_button.setToolTip(self.tra("删除项目"))
        self.delete_button.setAccessibleName(self.tra("删除项目：") + title)
        # Button events must never reach the list, including a double click.
        self.delete_button.setAttribute(Qt.WA_NoMousePropagation)
        self.delete_button.clicked.connect(lambda checked=False: self.deleteRequested.emit(workspace_id, title))
        layout.addWidget(self.delete_button)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        event.ignore()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        event.ignore()

    def mouseDoubleClickEvent(self, event):
        event.ignore()

    def mouseMoveEvent(self, event):
        # The row belongs to the list viewport. Ignored non-button events keep
        # the native item selection and double-click behavior intact.
        event.ignore()


class MediaGroupCard(SimpleCardWidget, ConfigMixin):
    groupRequested = pyqtSignal(str)
    resetRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setBorderRadius(14)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 14, 20, 14)
        layout.setSpacing(8)
        top = QHBoxLayout()
        top.addWidget(SubtitleLabel(self.tra("选择要导入的媒体类型"), self))
        top.addStretch()
        reset = TransparentPushButton(FluentIcon.RETURN, self.tra("重新选择"), self)
        reset.clicked.connect(self.resetRequested.emit)
        top.addWidget(reset)
        layout.addLayout(top)
        hint = CaptionLabel(self.tra("返回此页后，可继续打开其他分组。"), self)
        hint.setTextColor("#666666", "#b2b2b2")
        layout.addWidget(hint)
        self.buttons = {}
        self.counts = {}
        self.examples = {}
        for kind in MEDIA_EXTENSIONS:
            button = PushButton(self)
            button.setAccessibleName(self.tra(MEDIA_TITLES[kind]))
            button.setMinimumHeight(44)
            row = QHBoxLayout(button)
            row.setContentsMargins(14, 6, 14, 6)
            row.setSpacing(12)
            icon = IconWidget(MEDIA_ICONS[kind], button)
            icon.setFixedSize(20, 20)
            row.addWidget(icon)
            row.addWidget(StrongBodyLabel(self.tra(MEDIA_TITLES[kind]), button))
            self.counts[kind] = CaptionLabel(button)
            row.addWidget(self.counts[kind])
            self.examples[kind] = _ProjectTitle("", button)
            self.examples[kind].setTextColor("#666666", "#b2b2b2")
            row.addWidget(self.examples[kind], 1)
            arrow = IconWidget(FluentIcon.CHEVRON_RIGHT, button)
            arrow.setFixedSize(14, 14)
            row.addWidget(arrow)
            for index in range(row.count()):
                row.itemAt(index).widget().setAttribute(Qt.WA_TransparentForMouseEvents)
            button.clicked.connect(lambda checked=False, key=kind: self.groupRequested.emit(key))
            self.buttons[kind] = button
            layout.addWidget(button)
        self.omitted = CaptionLabel(self)
        layout.addWidget(self.omitted)

    def set_groups(self, groups, skipped):
        for kind, button in self.buttons.items():
            group = groups.get(kind)
            button.setVisible(group is not None)
            if group:
                self.counts[kind].setText(self.tra("{} 个文件").format(group.count))
                examples = "  ·  ".join(group.examples)
                self.examples[kind].set_full_text(examples)
                button.setToolTip(examples)
        self.omitted.setText(self.tra("已跳过 {} 个不支持或无法访问的文件").format(skipped))
        self.omitted.setVisible(bool(skipped))


class MediaStartPage(QWidget, ConfigMixin):
    deleteRequested = pyqtSignal(str, str, str)
    openRequested = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._history_rows = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)
        header = QHBoxLayout()
        header.addWidget(SubtitleLabel(self.tra("媒体翻译"), self))
        header.addStretch()
        self.formats_button = TransparentPushButton(FluentIcon.INFO, self.tra("支持的格式"), self)
        self.formats_button.clicked.connect(self._show_formats)
        header.addWidget(self.formats_button)
        layout.addLayout(header)
        self.input_stack = QStackedWidget(self)
        self.drop_card = MediaDropCard(self.input_stack)
        self.group_card = MediaGroupCard(self.input_stack)
        self.input_stack.addWidget(self.drop_card)
        self.input_stack.addWidget(self.group_card)
        self.pick_files = self.drop_card.pick_files
        self.pick_folder = self.drop_card.pick_folder
        layout.addWidget(self.input_stack, 2)

        self.history_card = SimpleCardWidget(self)
        self.history_card.setBorderRadius(16)
        history = QVBoxLayout(self.history_card)
        history.setContentsMargins(12, 18, 12, 12)
        history.setSpacing(12)
        header = QHBoxLayout()
        header.setContentsMargins(8, 0, 8, 0)
        header.setSpacing(10)
        marker = IconWidget(FluentIcon.HISTORY, self.history_card)
        marker.setFixedSize(18, 18)
        header.addWidget(marker)
        header.addWidget(StrongBodyLabel(self.tra("最近项目"), self.history_card))
        header.addStretch(1)
        self.history_count = CaptionLabel("0", self.history_card)
        self.history_count.setTextColor("#707070", "#a6a6a6")
        header.addWidget(self.history_count)
        history.addLayout(header)

        self.history_stack = QStackedWidget(self.history_card)
        self.history_list = ListWidget(self.history_stack)
        self.history_list.setItemDelegate(_HistoryItemDelegate(self.history_list))
        self.history_list.setMinimumHeight(0)
        self.history_list.setSpacing(3)
        self.history_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.history_list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.history_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.history_list.setStyleSheet("QListWidget { border: none; background: transparent; outline: none; }")
        self.history_list.itemDoubleClicked.connect(
            lambda item: self.openRequested.emit(item.data(Qt.UserRole + 1), item.data(Qt.UserRole)))
        self.history_stack.addWidget(self.history_list)

        self.empty_hint = QWidget(self.history_stack)
        empty = QVBoxLayout(self.empty_hint)
        empty.setContentsMargins(16, 24, 16, 24)
        empty.setSpacing(12)
        empty.addStretch(1)
        empty_icon = IconWidget(FluentIcon.FOLDER, self.empty_hint)
        empty_icon.setFixedSize(28, 28)
        empty.addWidget(empty_icon, 0, Qt.AlignHCenter)
        empty_label = CaptionLabel(self.tra("暂无最近项目"), self.empty_hint)
        empty_label.setTextColor("#838383", "#929292")
        empty_label.setAlignment(Qt.AlignCenter)
        empty.addWidget(empty_label)
        empty.addStretch(1)
        self.history_stack.addWidget(self.empty_hint)
        history.addWidget(self.history_stack, 1)
        layout.addWidget(self.history_card, 2)
        self.set_history([])

    def _show_formats(self):
        lines = []
        for kind, extensions in MEDIA_EXTENSIONS.items():
            formats = " · ".join(ext[1:].upper() for ext in extensions)
            lines.append(self.tra(MEDIA_TITLES[kind]) + "\n" + formats)
        lines.append(self.tra("已有字幕请从「文本翻译」导入。"))
        Flyout.create(title=self.tra("支持的格式"), content="\n\n".join(lines), isClosable=True,
                      target=self.formats_button, parent=self.window())

    def set_history(self, rows):
        """Populate recent projects; item UserRole remains the workspace ID."""
        if rows == self._history_rows:
            return
        current = self.history_list.currentItem()
        selected_id = current.data(Qt.UserRole) if current else None
        self.history_list.clear()
        for row in rows:
            if not isinstance(row, dict) or not row.get("workspace_id") or row.get("kind") not in MEDIA_ICONS:
                continue
            kind = row["kind"]
            title = str(row.get("project_name") or row.get("name") or self.tra("未命名项目"))
            details = [self.tra(MEDIA_TITLES[kind])]
            count = row.get("file_count")
            if type(count) is int and count >= 0:
                details.append(self.tra("{} 个文件").format(count))
            updated = QDateTime.fromString(str(row.get("updated_at", "")), Qt.ISODateWithMs)
            if updated.isValid():
                details.append(updated.toLocalTime().toString("MM-dd HH:mm"))
            subtitle = " · ".join(details)
            workspace_id = str(row["workspace_id"])
            item = QListWidgetItem()
            item.setData(Qt.UserRole, workspace_id)
            item.setData(Qt.UserRole + 1, kind)
            item.setData(Qt.AccessibleTextRole, title)
            item.setToolTip(title + ("\n" + subtitle if subtitle else ""))
            item.setSizeHint(QSize(0, 68))
            self.history_list.addItem(item)
            widget = _HistoryRow(workspace_id, title, subtitle, MEDIA_ICONS[kind], self.history_list)
            widget.deleteRequested.connect(
                lambda identifier, name, key=kind: self.deleteRequested.emit(key, identifier, name))
            self.history_list.setItemWidget(item, widget)
            if workspace_id == selected_id:
                self.history_list.setCurrentItem(item)
        self._sync_history_state()
        self._history_rows = copy.deepcopy(rows)

    def remove_history(self, workspace_id):
        """Remove a confirmed deletion locally, without reloading remote history."""
        for index in range(self.history_list.count()):
            item = self.history_list.item(index)
            if item.data(Qt.UserRole) == workspace_id:
                self.history_list.removeItemWidget(item)
                self.history_list.takeItem(index)
                self._history_rows = [row for row in (self._history_rows or [])
                                      if not isinstance(row, dict) or str(row.get("workspace_id")) != workspace_id]
                self._sync_history_state()
                return True
        return False

    def _sync_history_state(self):
        count = self.history_list.count()
        self.history_count.setText(str(count))
        self.history_stack.setCurrentWidget(self.history_list if count else self.empty_hint)
