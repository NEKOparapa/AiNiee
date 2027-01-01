from PyQt5.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout

from qfluentwidgets import CaptionLabel, ComboBox, MessageBoxBase, StrongBodyLabel

from Frontend.core.config import ConfigMixin


class APIBindingDialog(MessageBoxBase, ConfigMixin):
    FOLLOW_ACTIVE_OPTION = (None, "激活接口")
    ROLE_ITEMS = (
        ("extract", "提取接口", "分析流程使用的接口平台"),
        ("translate", "翻译接口", "翻译流程使用的接口平台"),
        ("polish", "润色接口", "润色流程使用的接口平台"),
        ("proofread", "校对接口", "自动校对流程使用的接口平台"),
    )

    def __init__(self, window, platform_options: list[tuple[str, str]], api_settings: dict, *, translation_only=()):
        super().__init__(window)

        self.platform_options = list(platform_options or [])
        self.translation_only = set(translation_only)
        self.api_settings = dict(api_settings or {})
        self.combo_boxes = {}

        self.widget.setMinimumSize(520, 420)
        self.yesButton.setText(self.tra("保存"))
        self.cancelButton.setText(self.tra("取消"))
        self.yesButton.setEnabled(bool(self.platform_options))

        self._build_ui()

    def _build_ui(self) -> None:
        self.viewLayout.setContentsMargins(24, 24, 24, 24)
        self.viewLayout.setSpacing(12)

        title = StrongBodyLabel(self.tra("功能接口绑定"))
        title.setStyleSheet("font-size: 18px;")
        self.viewLayout.addWidget(title)

        description = CaptionLabel(
            self.tra("分别为提取、翻译、润色和校对流程选择接口平台。")
        )
        description.setWordWrap(True)
        self.viewLayout.addWidget(description)

        for role_key, title_text, desc_text in self.ROLE_ITEMS:
            row = QFrame(self.widget)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(16, 12, 16, 12)
            layout.setSpacing(16)

            text_layout = QVBoxLayout()
            text_layout.setContentsMargins(0, 0, 0, 0)
            text_layout.setSpacing(2)

            title_label = StrongBodyLabel(self.tra(title_text), row)
            desc_label = CaptionLabel(self.tra(desc_text), row)
            desc_label.setWordWrap(True)

            text_layout.addWidget(title_label)
            text_layout.addWidget(desc_label)
            layout.addLayout(text_layout, 1)

            combo_box = ComboBox(row)
            combo_box.setMinimumWidth(200)
            combo_box.addItem(self.tra(self.FOLLOW_ACTIVE_OPTION[1]))
            for tag, option_name in self.platform_options:
                if role_key != "translate" and tag in self.translation_only:
                    continue
                combo_box.addItem(option_name, userData=tag)
                if self.api_settings.get(role_key) == tag:
                    combo_box.setCurrentIndex(combo_box.count() - 1)

            layout.addWidget(combo_box)
            self.combo_boxes[role_key] = combo_box
            self.viewLayout.addWidget(row)

    def get_bindings(self) -> dict:
        return {role: combo.currentData() for role, combo in self.combo_boxes.items()}
