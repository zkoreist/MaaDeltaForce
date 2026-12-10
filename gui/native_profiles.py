from __future__ import annotations

import ctypes
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QRegularExpression, QSize, QTimer
from PySide6.QtGui import QIcon, QImage, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget,
)

from agent.native_launcher import MAX_STEPS, LauncherStep, capture_launcher_step, load_native_profile, save_native_profile


def _installed_wegame() -> str:
    import winreg

    key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\WeGame"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, key_path, access=winreg.KEY_READ | view) as key:
                    icon, _ = winreg.QueryValueEx(key, "DisplayIcon")
                path, sep, index = str(icon).rpartition(",")
                exe = Path((path if sep and index.strip().lstrip("-").isdigit() else str(icon)).strip('" '))
                if exe.name.lower() == "wegame.exe" and exe.is_file():
                    return str(exe)
            except OSError:
                continue
    return ""


class NativeProfileDialog(QDialog):
    """Edit one local launcher profile. All captures stay in memory until Save."""

    def __init__(self, slot: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.slot = slot
        self.steps: list[LauncherStep] = []
        self.setWindowTitle(f"账号 {slot} · 本地客户端校准")
        self.resize(590, 500)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        launcher_row = QHBoxLayout()
        self.launcher_path = QLineEdit()
        self.launcher_path.setPlaceholderText("官方启动器 .exe 或游戏快捷方式 .lnk")
        self.browse = QPushButton("选择…")
        self.browse.clicked.connect(self._choose_launcher)
        launcher_row.addWidget(self.launcher_path, 1)
        launcher_row.addWidget(self.browse)
        form.addRow("启动入口", launcher_row)
        self.uid = QLineEdit()
        self.uid.setPlaceholderText("游戏画面中 CN-UID 的数字部分")
        self.uid.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{5,24}"), self.uid))
        form.addRow("角色 CN-UID", self.uid)
        layout.addLayout(form)

        instructions = QLabel(
            "手动打开启动器，从游戏库的切号入口开始记录。"
            "将鼠标放在按钮文字上按 F8，或放在能区分该 QQ 的账号行文字上按 Shift+F8。"
            "每录一步再手动点击，直到进入游戏。避开密码、验证码和二维码。"
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        self.step_list = QListWidget()
        self.step_list.setIconSize(QSize(104, 52))
        layout.addWidget(self.step_list, 1)
        login_hint = QLabel(
            "如果启动器有时直接显示登录页，录完后选中登录页上的第一个操作，设为登录页起点。"
            "从该步继续操作时仍须经过目标 QQ 的账号行。"
        )
        login_hint.setWordWrap(True)
        layout.addWidget(login_hint)
        self.next_account_row = QCheckBox("下一步是账号列表项（顺序可能变化）")
        self.next_account_row.setToolTip("提前勾选后按 F8，或在启动器内直接按 Shift+F8。录制成功后自动取消勾选。")
        layout.addWidget(self.next_account_row)
        row = QHBoxLayout()
        self.record_button = QPushButton("开始记录")
        self.record_button.setCheckable(True)
        self.record_button.toggled.connect(self._toggle_recording)
        self.undo_button = QPushButton("撤销末步")
        self.undo_button.clicked.connect(self._undo)
        self.clear_button = QPushButton("清空步骤")
        self.clear_button.clicked.connect(self._clear)
        self.login_entry_button = QPushButton("设为登录页起点")
        self.login_entry_button.clicked.connect(self._toggle_login_entry)
        for button in (self.record_button, self.login_entry_button, self.undo_button, self.clear_button):
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._key_poll = QTimer(self)
        self._key_poll.setInterval(30)
        self._key_poll.timeout.connect(self._poll_f8)
        self._f8_down = False
        self.launcher_path.textChanged.connect(self._sync_buttons)
        self.uid.textChanged.connect(self._sync_buttons)
        self.step_list.currentRowChanged.connect(self._sync_buttons)

        try:
            profile = load_native_profile(slot)
        except FileNotFoundError:
            self.launcher_path.setText(_installed_wegame())
        except (ValueError, OSError) as exc:
            self.message.setText(f"原配置无法读取。重新校准后可保存。{exc}")
        else:
            self.launcher_path.setText(str(profile.launcher))
            self.uid.setText(profile.uid)
            for step in profile.steps:
                self._append_step(step)
        self._sync_buttons()

    def _choose_launcher(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "选择官方启动器或快捷方式", self.launcher_path.text(),
            "启动入口 (*.exe *.lnk)", options=QFileDialog.Option.DontResolveSymlinks,
        )
        if filename:
            self.launcher_path.setText(filename)

    def _sync_buttons(self) -> None:
        recording = self.record_button.isChecked()
        self.record_button.setEnabled(recording or len(self.steps) < MAX_STEPS)
        self.browse.setEnabled(not recording)
        self.undo_button.setEnabled(bool(self.steps) and not recording)
        self.clear_button.setEnabled(bool(self.steps) and not recording)
        row = self.step_list.currentRow()
        selected = 0 <= row < len(self.steps)
        marked = selected and self.steps[row].login_entry
        self.login_entry_button.setEnabled(
            not recording and selected and (marked or any(step.account_row for step in self.steps[row:]))
        )
        self.login_entry_button.setText("取消登录页起点" if marked else "设为登录页起点")
        entry = next((i for i, step in enumerate(self.steps) if step.login_entry), None)
        valid_entry = entry is None or any(step.account_row for step in self.steps[entry:])
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(
            bool(self.steps and self.launcher_path.text().strip()) and self.uid.hasAcceptableInput()
            and valid_entry and not recording
        )
        if not valid_entry:
            self.message.setText("请在登录页起点之后录制目标账号行，或取消该起点。")

    def _toggle_recording(self, enabled: bool) -> None:
        if enabled:
            launcher = Path(self.launcher_path.text().strip())
            if launcher.suffix.lower() not in (".lnk", ".exe") or not launcher.is_file():
                self.record_button.setChecked(False)
                self.message.setText("请先选择本机已安装的启动器或快捷方式。")
                return
            self._f8_down = bool(ctypes.windll.user32.GetAsyncKeyState(0x77) & 0x8000)
            self._key_poll.start()
            self.message.setText("记录中。切到启动器，按 F8 记录按钮，按 Shift+F8 记录账号行。")
        else:
            self._key_poll.stop()
            self.message.setText(f"已记录 {len(self.steps)} 个步骤。")
        self.record_button.setText("结束记录" if enabled else "开始记录")
        self.launcher_path.setEnabled(not enabled)
        self._sync_buttons()

    def _poll_f8(self) -> None:
        down = bool(ctypes.windll.user32.GetAsyncKeyState(0x77) & 0x8000)
        pressed = down and not self._f8_down
        self._f8_down = down
        if not pressed:
            return
        shift_down = bool(ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000)  # VK_SHIFT
        try:
            step = capture_launcher_step(
                self.launcher_path.text().strip(), account_row=shift_down or self.next_account_row.isChecked(),
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self.record_button.setChecked(False)
            self.message.setText(f"记录已暂停。{exc}")
            self.raise_()
            self.activateWindow()
            return
        self.next_account_row.setChecked(False)
        self._append_step(step)
        if len(self.steps) >= MAX_STEPS:
            self.record_button.setChecked(False)
        else:
            self.message.setText(f"已记录第 {len(self.steps)} 步。请手动点击该控件，再记录下一步。")
        self._sync_buttons()

    def _append_step(self, step: LauncherStep) -> None:
        self.steps.append(step)
        image = step.image.convert("RGB")
        pixels = image.tobytes()
        preview = QImage(pixels, image.width, image.height, image.width * 3, QImage.Format.Format_RGB888)
        item = QListWidgetItem(QIcon(QPixmap.fromImage(preview)), self._step_text(len(self.steps), step))
        self.step_list.addItem(item)
        self.step_list.scrollToItem(item)

    @staticmethod
    def _step_text(number: int, step: LauncherStep) -> str:
        x, y = step.point
        kind = "账号列表项" if step.account_row else "按钮"
        start = "〔登录页起点〕" if step.login_entry else ""
        return f"第 {number} 步　{start}{kind}　{step.exe.name}　({x}, {y})"

    def _toggle_login_entry(self) -> None:
        row = self.step_list.currentRow()
        if row < 0 or row >= len(self.steps):
            return
        selected = -1 if self.steps[row].login_entry else row
        for index, step in enumerate(self.steps):
            marked = index == selected
            if marked != step.login_entry:
                self.steps[index] = replace(step, login_entry=marked)
                self.step_list.item(index).setText(self._step_text(index + 1, self.steps[index]))
        self._sync_buttons()

    def _undo(self) -> None:
        self.steps.pop()
        self.step_list.takeItem(self.step_list.count() - 1)
        self._sync_buttons()

    def _clear(self) -> None:
        self.steps.clear()
        self.step_list.clear()
        self._sync_buttons()

    def accept(self) -> None:
        if self.record_button.isChecked():
            return
        try:
            save_native_profile(self.slot, self.uid.text().strip(), self.launcher_path.text().strip(), self.steps)
        except (ValueError, OSError) as exc:
            self.message.setText(f"无法保存配置。{exc}")
            return
        super().accept()

    def done(self, result: int) -> None:
        self._key_poll.stop()
        super().done(result)
