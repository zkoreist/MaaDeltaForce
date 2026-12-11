from __future__ import annotations

import ctypes
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QRegularExpression, QSize, Qt, QTimer
from PySide6.QtGui import QIcon, QImage, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QFileDialog, QGridLayout, QHBoxLayout, QListWidgetItem, QSizePolicy, QStackedLayout, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    Action, BodyLabel, CaptionLabel, CheckBox, FluentIcon, LineEdit, ListWidget, MessageBoxBase, PushButton,
    RoundMenu, ScrollArea, SimpleCardWidget, StrongBodyLabel, SubtitleLabel, TransparentToolButton, qconfig,
)

from agent.native_launcher import (
    MAX_STEPS, LauncherStep, capture_launcher_step, load_native_profile, native_profile_dir, save_native_profile,
)
from agent.wegame_entry import discover_game_launchers, resolve_wegame_launcher
from gui.theme import surface_palette


def edit_native_profile(slot: int, parent: QWidget) -> int:
    if not (native_profile_dir(slot) / "profile.json").exists():
        try:
            wegame = resolve_wegame_launcher()
        except (ValueError, OSError):
            pass
        else:
            from gui.wegame_binding import WeGameBindingDialog

            guide = WeGameBindingDialog(slot, wegame, parent)
            result = guide.exec()
            if not guide.manual_requested:
                return result
    return NativeProfileDialog(slot, parent).exec()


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


class NativeProfileDialog(MessageBoxBase):
    """Edit one local launcher profile. All captures stay in memory until Save."""

    def __init__(self, slot: int, parent: QWidget) -> None:
        super().__init__(parent.window())
        self.slot = slot
        self.steps: list[LauncherStep] = []
        self._direct_path_error = ""
        self._game_launchers = discover_game_launchers()
        self.setWindowTitle(f"绑定本地账号 {slot}")
        self.viewLayout.setContentsMargins(24, 20, 24, 14)
        self.viewLayout.addWidget(SubtitleLabel(self.windowTitle(), self.widget))
        self.yesButton.setText("保存")
        self.cancelButton.setText("取消")

        scroll = ScrollArea(self.widget)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        body = QWidget()
        body.setObjectName("nativeProfileBody")
        body.setStyleSheet("#nativeProfileBody { background: transparent; }")
        scroll.setWidget(body)
        self.viewLayout.addWidget(scroll, 1)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 2, 8, 2)
        layout.setSpacing(8)

        form = QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setColumnStretch(1, 1)
        self.launcher_path = LineEdit(body)
        self.launcher_path.setPlaceholderText("官方启动器 .exe 或游戏快捷方式 .lnk")
        self.browse = PushButton(FluentIcon.FOLDER, "浏览", body)
        self.browse.clicked.connect(self._choose_launcher)
        self._entry_menu = self._launcher_menu() if self._game_launchers else None
        launcher_label = BodyLabel("启动入口", body)
        launcher_label.setBuddy(self.launcher_path)
        form.addWidget(launcher_label, 0, 0)
        form.addWidget(self.launcher_path, 0, 1)
        form.addWidget(self.browse, 0, 2)
        self.uid = LineEdit(body)
        self.uid.setPlaceholderText("游戏画面中 CN-UID 的数字部分")
        self.uid.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{5,24}"), self.uid))
        uid_label = BodyLabel("角色 CN-UID", body)
        uid_label.setBuddy(self.uid)
        form.addWidget(uid_label, 1, 0)
        form.addWidget(self.uid, 1, 1, 1, 2)
        layout.addLayout(form)
        self.wegame_direct = CheckBox("通过 WeGame 直启《三角洲行动》", body)
        self.wegame_direct.setToolTip("轮换时先切换到本槽位的 QQ，再调用游戏启动入口。")
        layout.addWidget(self.wegame_direct)
        layout.addSpacing(4)

        heading = QHBoxLayout()
        heading.addWidget(StrongBodyLabel("启动步骤", body))
        self.step_count = CaptionLabel(body)
        heading.addWidget(self.step_count)
        heading.addStretch()
        self.record_button = PushButton(FluentIcon.PLAY, "开始记录", body)
        self.record_button.setCheckable(True)
        self.record_button.toggled.connect(self._toggle_recording)
        heading.addWidget(self.record_button)
        layout.addLayout(heading)
        self.instructions = CaptionLabel(body)
        self.instructions.setWordWrap(True)
        layout.addWidget(self.instructions)
        self.next_account_row = CheckBox("下一步是账号列表项", body)
        self.next_account_row.setToolTip("提前勾选后按 F8，或在启动器内直接按 Shift+F8。录制成功后自动取消勾选。")
        layout.addWidget(self.next_account_row)

        card = SimpleCardWidget(body)
        card.setMinimumHeight(126)
        self.step_view = QStackedLayout(card)
        self.step_view.setContentsMargins(4, 4, 4, 4)
        self.empty_hint = CaptionLabel("尚未记录启动步骤", card)
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.step_view.addWidget(self.empty_hint)
        self.step_list = ListWidget(card)
        self.step_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.step_list.setAccessibleName("已录制的启动步骤")
        self.step_list.setIconSize(QSize(96, 36))
        self.step_view.addWidget(self.step_list)
        layout.addWidget(card, 1)

        row = QHBoxLayout()
        self.login_entry_button = PushButton(FluentIcon.FLAG, "设为登录页起点", body)
        self.login_entry_button.clicked.connect(self._toggle_login_entry)
        row.addWidget(self.login_entry_button)
        self.direct_button = PushButton(FluentIcon.PLAY, "标为直启点", body)
        self.direct_button.clicked.connect(self._toggle_direct_after)
        row.addWidget(self.direct_button)
        row.addStretch()
        self.undo_button = TransparentToolButton(FluentIcon.RETURN, body)
        self.undo_button.setToolTip("撤销末步")
        self.undo_button.setAccessibleName("撤销末步")
        self.undo_button.clicked.connect(self._undo)
        self.clear_button = TransparentToolButton(FluentIcon.DELETE, body)
        self.clear_button.setToolTip("清空步骤")
        self.clear_button.setAccessibleName("清空步骤")
        self.clear_button.clicked.connect(self._clear)
        row.addWidget(self.undo_button)
        row.addWidget(self.clear_button)
        layout.addLayout(row)
        self.login_hint = CaptionLabel(
            "如果 WeGame 直接打开登录页，选中该页的第一步并设为起点。该步或后续步骤须包含目标账号行。", body,
        )
        self.login_hint.setWordWrap(True)
        layout.addWidget(self.login_hint)
        self.message = CaptionLabel(self.widget)
        self.message.setWordWrap(True)
        self.message.hide()
        self.viewLayout.addWidget(self.message)
        self._refresh_theme()
        qconfig.themeChangedFinished.connect(self._refresh_theme)
        self._key_poll = QTimer(self)
        self._key_poll.setInterval(30)
        self._key_poll.timeout.connect(self._poll_f8)
        self._f8_down = False
        self.launcher_path.textChanged.connect(self._check_launcher)
        self.wegame_direct.toggled.connect(self._sync_launch_mode)
        self.uid.textChanged.connect(self._sync_buttons)
        self.step_list.currentRowChanged.connect(self._sync_buttons)

        try:
            profile = load_native_profile(slot)
        except FileNotFoundError:
            standalone = next((path for path in self._game_launchers
                               if path.name.lower() == "delta_force_launcher.exe"), None)
            self.launcher_path.setText(str(standalone) if standalone else _installed_wegame())
        except (ValueError, OSError) as exc:
            self._set_message(f"原配置无法读取。重新校准后可保存。{exc}")
        else:
            self.launcher_path.setText(str(profile.launcher))
            self.uid.setText(profile.uid)
            for step in profile.steps:
                self._append_step(step)
            self.wegame_direct.setChecked(profile.wegame_direct)
        self._sync_launch_mode()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.widget.setFixedSize(min(620, max(1, self.width() - 32)), min(576, max(1, self.height() - 32)))

    def _refresh_theme(self) -> None:
        pal = surface_palette()
        for label in (self.step_count, self.instructions, self.empty_hint, self.login_hint):
            label.setStyleSheet(f"color: {pal['muted']};")

    def _set_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _choose_launcher(self) -> None:
        if self._entry_menu and not self.wegame_direct.isChecked():
            self._entry_menu.exec(self.browse.mapToGlobal(self.browse.rect().bottomLeft()))
            return
        self._browse_launcher_file()

    def _launcher_menu(self) -> RoundMenu:
        menu = RoundMenu(parent=self.browse)
        for path in self._game_launchers:
            label = "三角洲独立启动器" if path.name.lower() == "delta_force_launcher.exe" else "三角洲 WeGame 游戏启动器"
            action = Action(FluentIcon.PLAY, f"{label}（{path.drive}）", menu)
            action.setToolTip(str(path))
            action.triggered.connect(lambda _checked=False, path=path: self.launcher_path.setText(str(path)))
            menu.addAction(action)
        menu.addSeparator()
        action = Action(FluentIcon.FOLDER, "浏览其他启动器或快捷方式…", menu)
        action.triggered.connect(self._browse_launcher_file)
        menu.addAction(action)
        return menu

    def _browse_launcher_file(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "选择官方启动器或快捷方式", self.launcher_path.text(),
            "启动入口 (*.exe *.lnk)", options=QFileDialog.Option.DontResolveSymlinks,
        )
        if filename:
            self.launcher_path.setText(filename)

    def _sync_launch_mode(self) -> None:
        direct = self.wegame_direct.isChecked()
        self.browse.setText("选择入口" if self._game_launchers and not direct else "浏览")
        self.direct_button.setVisible(direct)
        if direct:
            self.launcher_path.setPlaceholderText("WeGame.exe 或指向它的快捷方式 .lnk")
            self.instructions.setText(
                "用 F8 记录按钮，用 Shift+F8 记录目标 QQ 行。录完后选中「快捷安全登录」步骤，点「标为直启点」。"
                "建议一并录下游戏库左侧的《三角洲行动》和「启动游戏」，直启超时会自动执行这两步。"
            )
        else:
            self.launcher_path.setPlaceholderText("官方启动器 .exe 或游戏快捷方式 .lnk")
            self.instructions.setText(
                "从启动器的切号入口开始。鼠标指向按钮按 F8，指向目标 QQ 的账号行按 Shift+F8。"
                "记录后手动点击，直到游戏启动。轮换时会自动回放全部步骤。避开密码、验证码和二维码。"
            )
        self._check_launcher()

    def _check_launcher(self) -> None:
        self._direct_path_error = ""
        if self.wegame_direct.isChecked():
            try:
                resolve_wegame_launcher(Path(self.launcher_path.text().strip()))
            except (ValueError, OSError) as exc:
                self._direct_path_error = str(exc)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        recording = self.record_button.isChecked()
        self.step_count.setText(f"{len(self.steps)} / {MAX_STEPS}")
        self.step_view.setCurrentWidget(self.step_list if self.steps else self.empty_hint)
        direct = self.wegame_direct.isChecked()
        direct_at = next((i for i, step in enumerate(self.steps) if step.direct_after), len(self.steps) - 1)
        login_steps = self.steps[:direct_at + 1] if direct else self.steps
        has_login_account = any(step.account_row for step in login_steps)
        fallback_has_account = any(step.account_row or step.login_entry for step in self.steps[direct_at + 1:])
        for index, step in enumerate(self.steps):
            label = self._step_text(index + 1, step)
            if direct and index == direct_at and not step.account_row:
                label += "　〔直启点〕" if step.direct_after else "　〔末步直启〕"
            elif direct and index > direct_at:
                label += "　〔后备〕"
            self.step_list.item(index).setText(label)
        hint = "如果 WeGame 直接打开登录页，选中该页的第一步并设为起点。该步或后续步骤须包含目标账号行。"
        if direct and self._direct_path_error:
            hint = self._direct_path_error
        elif direct and not has_login_account:
            hint = "打开账号列表，指向本槽位的 QQ，按 Shift+F8 记录账号行。"
        elif direct and self.steps[direct_at].account_row:
            hint = "选中目标 QQ 后，指向「快捷安全登录」按 F8，记录最后的登录按钮。"
        elif direct and fallback_has_account:
            hint = "直启点之后只可录制进入游戏的按钮。请把登录页起点和目标 QQ 行放在直启点之前。"
        elif direct and direct_at == len(self.steps) - 1:
            hint = "当前在最后一步后直启。需要自动后备时，继续录制游戏库步骤，再把快捷登录按钮标为直启点。"
        self.login_hint.setText(hint)
        self.login_hint.setVisible(direct or bool(self.steps))
        self.record_button.setEnabled(recording or (len(self.steps) < MAX_STEPS and not self._direct_path_error))
        self.wegame_direct.setEnabled(not recording)
        self.browse.setEnabled(not recording)
        self.undo_button.setEnabled(bool(self.steps) and not recording)
        self.clear_button.setEnabled(bool(self.steps) and not recording)
        row = self.step_list.currentRow()
        selected = 0 <= row < len(self.steps)
        marked = selected and self.steps[row].login_entry
        self.login_entry_button.setEnabled(
            not recording and selected and (marked or any(step.account_row for step in login_steps[row:]))
        )
        self.login_entry_button.setText("取消登录页起点" if marked else "设为登录页起点")
        direct_marked = selected and self.steps[row].direct_after
        can_mark = selected and not self.steps[row].account_row and any(step.account_row for step in self.steps[:row])
        self.direct_button.setEnabled(direct and not recording and (direct_marked or can_mark))
        self.direct_button.setText("取消直启点" if direct_marked else "标为直启点")
        entry = next((i for i, step in enumerate(self.steps) if step.login_entry), None)
        valid_entry = entry is None or any(step.account_row for step in login_steps[entry:])
        valid_direct = not direct or (
            not self._direct_path_error and has_login_account and not self.steps[direct_at].account_row and not fallback_has_account
        )
        self.yesButton.setEnabled(
            bool(self.steps and self.launcher_path.text().strip()) and self.uid.hasAcceptableInput()
            and valid_entry and valid_direct and not recording
        )
        entry_warning = "请在登录页起点之后录制目标账号行，或取消该起点。"
        if not valid_entry:
            self._set_message(entry_warning)
        elif self.message.text() == entry_warning:
            self._set_message("")

    def _toggle_recording(self, enabled: bool) -> None:
        if enabled:
            launcher = Path(self.launcher_path.text().strip())
            if launcher.suffix.lower() not in (".lnk", ".exe") or not launcher.is_file():
                self.record_button.setChecked(False)
                self._set_message("请先选择本机已安装的启动器或快捷方式。")
                return
            self._f8_down = bool(ctypes.windll.user32.GetAsyncKeyState(0x77) & 0x8000)
            self._key_poll.start()
            self._set_message("记录中。切到启动器，按 F8 记录按钮，按 Shift+F8 记录账号行。")
        else:
            self._key_poll.stop()
            self._set_message(f"已记录 {len(self.steps)} 个步骤。")
        self.record_button.setIcon(FluentIcon.PAUSE if enabled else FluentIcon.PLAY)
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
            self._set_message(f"记录已暂停。{exc}")
            self.raise_()
            self.activateWindow()
            return
        self.next_account_row.setChecked(False)
        self._append_step(step)
        if len(self.steps) >= MAX_STEPS:
            self.record_button.setChecked(False)
        else:
            self._set_message(f"已记录第 {len(self.steps)} 步。请手动点击该控件，再记录下一步。")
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
        self._sync_buttons()

    def _undo(self) -> None:
        self._set_message("")
        self.steps.pop()
        self.step_list.takeItem(self.step_list.count() - 1)
        self._sync_buttons()

    def _toggle_direct_after(self) -> None:
        row = self.step_list.currentRow()
        if not self.direct_button.isEnabled() or row < 0:
            return
        selected = -1 if self.steps[row].direct_after else row
        self.steps = [replace(step, direct_after=(index == selected)) for index, step in enumerate(self.steps)]
        self._sync_buttons()

    def _clear(self) -> None:
        self._set_message("")
        self.steps.clear()
        self.step_list.clear()
        self._sync_buttons()

    def accept(self) -> None:
        if self.record_button.isChecked():
            return
        try:
            direct = self.wegame_direct.isChecked()
            steps = self.steps if direct else [replace(step, direct_after=False) for step in self.steps]
            save_native_profile(self.slot, self.uid.text().strip(), self.launcher_path.text().strip(),
                                steps, wegame_direct=direct)
        except (ValueError, OSError) as exc:
            self._set_message(f"无法保存配置。{exc}")
            return
        super().accept()

    def done(self, result: int) -> None:
        self._key_poll.stop()
        super().done(result)
