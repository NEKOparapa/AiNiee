from threading import Thread
from urllib.parse import urlsplit

from PyQt5.QtCore import pyqtSignal, QSignalBlocker, Qt
from PyQt5.QtWidgets import QFormLayout, QHBoxLayout, QLineEdit, QWidget
from qfluentwidgets import (
    BodyLabel, CaptionLabel, CheckBox, ComboBox, DoubleSpinBox, FluentIcon,
    LineEdit, MessageBox, MessageBoxBase, PushButton, SpinBox, SwitchButton, ToolButton,
)

from Frontend.components.cards.group_card import GroupCard
from Frontend.core.config import ConfigMixin

tra = ConfigMixin.tra


def base_url(address):
    url = address.strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/chat"):
        if url.endswith(suffix):
            url = url[:-len(suffix)].rstrip("/")
            break
    return url if url.endswith(tuple(f"/v{i}" for i in range(1, 7))) else url + "/v1"


class NodeEditor(MessageBoxBase):
    def __init__(self, parent, data, others, model):
        super().__init__(parent)
        self.others = others
        self.data = data.copy()
        self.widget.setMinimumWidth(510)
        form = QFormLayout()
        form.setSpacing(12)
        self.viewLayout.addLayout(form)
        self.fields = {}
        for key, title, hint in (("name", "节点名称", "本机"), ("url", "接口地址", "http://127.0.0.1:8080"),
                                 ("model", "模型名称", f"继承接口：{model}"), ("api_key", "API Key", "无密钥时留空")):
            edit = LineEdit()
            edit.setPlaceholderText(hint)
            edit.setText(data.get(key, ""))
            if key == "api_key":
                edit.setEchoMode(QLineEdit.Password)
            form.addRow(BodyLabel(tra(title)), edit)
            self.fields[key] = edit
        for key, title, start, end in (("limit", "并发（0 自动）", 0, 1024), ("weight", "权重", 1, 100),
                                       ("temperature", "温度", 0, 2), ("top_p", "Top P", 0, 1)):
            optional = key in ("temperature", "top_p")
            spin = DoubleSpinBox() if optional else SpinBox()
            spin.setRange(-.05 if optional else start, end)
            if optional:
                spin.setSingleStep(.05)
                spin.setSpecialValueText("继承接口")
            spin.setValue(data[key] if data.get(key) is not None else spin.minimum())
            form.addRow(BodyLabel(tra(title)), spin)
            self.fields[key] = spin
        self.error = CaptionLabel("")
        self.viewLayout.addWidget(self.error)
        self.yesButton.setText(tra("保存"))
        self.cancelButton.setText(tra("取消"))

    def validate(self):
        for key, field in self.fields.items():
            if isinstance(field, LineEdit):
                self.data[key] = field.text().strip()
            elif field.value() < 0:
                self.data.pop(key, None)
            else:
                self.data[key] = field.value()
        url = base_url(self.data["url"])
        try:
            p = urlsplit(url)
            if (not self.data["name"] or not p.hostname or p.scheme not in ("http", "https")
                    or p.username is not None or p.query or p.fragment or p.port == 0
                    or any(c.isspace() for c in url)):
                raise ValueError
        except ValueError:
            self.error.setText("请填写名称及有效的 HTTP 或 HTTPS 地址")
            return False
        if any(not 33 <= ord(c) <= 126 for c in self.data["api_key"]):
            self.error.setText("API Key 不能包含空格或非 ASCII 字符")
            return False
        if url in self.others:
            self.error.setText("该地址已添加")
            return False
        return True


class NodeSettings(GroupCard):
    modes = ("auto", "round", "weighted")

    def __init__(self, page, platform):
        super().__init__("多节点模式", "仅使用已勾选的节点。更改在下次开始或继续翻译时生效。接口总并发和节点并发设为 0 时自动分配。")
        self.page = page
        self.nodes = [dict(row, name=row.get("name", "").strip() or f"节点 {i}")
                      for i, row in enumerate(platform.get("nodes", []), 1)]
        self.switch = SwitchButton()
        self.switch.setOnText("已开启")
        self.switch.setOffText("已关闭")
        self.switch.setChecked(bool(platform.get("multi_node")))
        self.mode = ComboBox()
        self.mode.addItems([tra("自动负载均衡"), tra("顺序轮询"), tra("加权轮询")])
        mode = platform.get("node_mode")
        self.mode.setCurrentIndex(self.modes.index(mode) if mode in self.modes else 0)
        self.saved = self.switch.isChecked(), self.mode.currentIndex()
        add = PushButton(FluentIcon.ADD, tra("添加节点"))
        test = PushButton(tra("测试全部启用节点"))
        bar = QHBoxLayout()
        bar.setSpacing(12)
        bar.addWidget(self.switch)
        bar.addWidget(self.mode)
        bar.addStretch()
        bar.addWidget(add)
        bar.addWidget(test)
        self.vbox.addSpacing(4)
        self.vbox.addLayout(bar)
        self.vbox.addSpacing(6)
        self.rows = []
        self.render()
        self.switch.checkedChanged.connect(self.save)
        self.mode.currentIndexChanged.connect(self.save)
        add.clicked.connect(lambda: self.edit(None))
        test.clicked.connect(self.test_all)

    def save(self, *_):
        enabled = self.switch.isChecked()
        if enabled and not any(n.get("enabled", True) for n in self.nodes):
            with QSignalBlocker(self.switch):
                self.switch.setChecked(False)
            self.page.warning_toast("", "请先添加并启用至少一个节点")
            return False
        try:
            def update(config):
                config["platforms"][self.page.key].update(
                    multi_node=enabled, node_mode=self.modes[self.mode.currentIndex()], nodes=self.nodes)
            self.page.update_config(update)
            self.saved = enabled, self.mode.currentIndex()
            return True
        except Exception:
            with QSignalBlocker(self.switch), QSignalBlocker(self.mode):
                self.switch.setChecked(self.saved[0])
                self.mode.setCurrentIndex(self.saved[1])
            self.page.error_toast("", "节点设置未保存，请检查后端连接并重新打开设置")
            return False

    def edit(self, index):
        platform = self.page.load_config()["platforms"][self.page.key]
        data = self.nodes[index] if index is not None else {
            "name": f"节点 {len(self.nodes)+1}" if self.nodes else "本机",
            "url": "" if self.nodes else platform.get("api_url", ""), "enabled": True}
        others = {base_url(n["url"]) for i, n in enumerate(self.nodes) if i != index}
        dialog = NodeEditor(self.page, data, others, platform.get("model", ""))
        if dialog.exec():
            self.change(index, dialog.data)

    def remove(self, index):
        if MessageBox("删除节点", self.nodes[index]["name"], self.page).exec():
            self.change(index, None)

    def change(self, index, data):
        before = self.nodes.copy()
        if index is None:
            self.nodes.append(data)
        elif data is None:
            self.nodes.pop(index)
        else:
            self.nodes[index] = data
        enabled = self.switch.isChecked()
        if not self.save():
            self.nodes = before
            with QSignalBlocker(self.switch):
                self.switch.setChecked(enabled)
        self.render()

    def render(self):
        for row in self.rows:
            self.vbox.removeWidget(row)
            row.deleteLater()
        self.rows = [NodeRow(self, i, n) for i, n in enumerate(self.nodes)]
        for row in self.rows:
            self.addWidget(row)

    def test_all(self):
        for row in self.rows:
            if row.node.get("enabled", True):
                row.test()


class NodeRow(QWidget):
    tested = pyqtSignal(str)

    def __init__(self, panel, index, node):
        super().__init__()
        self.panel, self.node, self.index = panel, node, index
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 10, 0, 0)
        line.setSpacing(10)
        enabled = CheckBox()
        enabled.setFixedWidth(24)
        enabled.setChecked(node.get("enabled", True))
        enabled.clicked.connect(lambda checked: panel.change(index, dict(node, enabled=checked)))
        line.addWidget(enabled)
        for value, width in ((node["name"], 105), (node["url"], 200), (node.get("model") or "继承模型", 110)):
            label = BodyLabel()
            label.setFixedWidth(width)
            label.setTextFormat(Qt.PlainText)
            label.setText(label.fontMetrics().elidedText(value, Qt.ElideRight, width))
            label.setToolTip(value)
            line.addWidget(label)
        line.addWidget(CaptionLabel(f"并发 {node.get('limit') or '自动'}   权重 {node.get('weight', 1)}"), 1)
        self.button = PushButton(tra("测试"))
        self.button.setFixedWidth(100)
        line.addWidget(self.button)
        self.button.clicked.connect(self.test)
        self.tested.connect(self.finish)
        for icon, tip, fn in ((FluentIcon.EDIT, "编辑节点", panel.edit), (FluentIcon.DELETE, "删除节点", panel.remove)):
            button = ToolButton(icon)
            button.setToolTip(tip)
            button.clicked.connect(lambda _, action=fn: action(index))
            line.addWidget(button)

    def test(self):
        if not self.button.isEnabled():
            return
        backend = self.panel.page.config_backend()
        path = f"/api/local-nodes/{self.panel.page.key}/{self.index}/test"
        self.button.setDisabled(True)
        self.button.setText("测试中")

        def run():
            try:
                result = backend.request("POST", path, timeout=20)["result"]
            except Exception:
                result = "测试失败"
            try:
                self.tested.emit(result)
            except RuntimeError:
                pass  # The editor was closed during the request.

        Thread(target=run, daemon=True).start()

    def finish(self, text):
        self.button.setText(text)
        self.button.setEnabled(True)
