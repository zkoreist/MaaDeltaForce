"""First-time WeGame binding using the same launcher profiles as rotation."""
from __future__ import annotations

import ctypes
from pathlib import Path

from PySide6.QtCore import QPoint, QRegularExpression, QTimer
from PySide6.QtGui import QCursor, QRegularExpressionValidator
from PySide6.QtWidgets import QHBoxLayout, QToolTip
from qfluentwidgets import BodyLabel, CaptionLabel, LineEdit, MessageBoxBase, PushButton, SubtitleLabel

from agent.native_launcher import MAX_STEPS, LauncherStep, _wegame_webhelper, capture_launcher_step, save_native_profile


class WeGameBindingDialog(MessageBoxBase):
    def __init__(self, slot, launcher: Path, parent):
        super().__init__(parent.window())
        self.slot = slot
        self.launcher = launcher
        self.steps: list[LauncherStep] = []
        self.login_start: int | None = None
        self.manual_requested = False
        self.recording = False
        self.f8_down = False
        self.timer = QTimer(self, interval=40)
        self.timer.timeout.connect(self._poll)

        self.viewLayout.addWidget(SubtitleLabel(f"用 WeGame 绑定账号 {slot}", self.widget))
        self.viewLayout.addWidget(BodyLabel("角色 CN-UID", self.widget))
        self.uid = LineEdit(self.widget)
        self.uid.setPlaceholderText("游戏画面左上角 CN-UID 的数字，填到下划线前")
        self.uid.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{5,24}"), self.uid))
        self.viewLayout.addWidget(self.uid)
        self.instruction = BodyLabel(self.widget)
        self.instruction.setWordWrap(True)
        self.viewLayout.addWidget(self.instruction)
        self.feedback = CaptionLabel(self.widget)
        self.feedback.setWordWrap(True)
        self.viewLayout.addWidget(self.feedback)
        row = QHBoxLayout()
        self.undo = PushButton("撤销上一步", self.widget)
        self.undo.clicked.connect(self._undo)
        row.addWidget(self.undo)
        self.manual = PushButton("其他启动器或手动设置", self.widget)
        self.manual.clicked.connect(self._manual)
        row.addWidget(self.manual)
        row.addStretch()
        self.viewLayout.addLayout(row)
        self.cancelButton.setText("取消")
        self.uid.textChanged.connect(self._refresh)
        self._refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.widget.setFixedWidth(min(470, max(1, self.width() - 32)))

    def _manual(self):
        self.manual_requested = True
        self.reject()

    def _login_count(self):
        return len(self.steps) - self.login_start if self.login_start is not None else 0

    def _refresh(self):
        count = self._login_count()
        if not self.recording:
            hint = "先打开 WeGame 游戏库。如果看到 QQ 登录页，先手动登录一次。填好 CN-UID 后点「开始绑定」，随后每次指向按钮，按 F8 记录，再手动点击。"
            label, enabled = "开始绑定", self.uid.hasAcceptableInput()
        elif self.login_start is None:
            hint = "在 WeGame 游戏库打开切换账号的菜单。每次点击前先指向按钮按 F8。看到 QQ 登录页后，回到这里点「已到 QQ 登录页」。"
            label, enabled = "已到 QQ 登录页", bool(self.steps)
        else:
            hints = (
                "在 QQ 登录页指向账号框的下拉箭头，按 F8，再点开账号列表。",
                f"指向要绑定给账号 {self.slot} 的 QQ 号码文字，按 F8，再点选这个 QQ。",
                "指向「快捷安全登录」，按 F8，再点击登录。",
                "回到 WeGame 游戏库，指向左侧的《三角洲行动》，按 F8，再点选游戏。如果客户端已自动启动，先退出游戏再记录。",
                "指向《三角洲行动》的「启动游戏」，按 F8，再点击启动。",
                "登录和启动步骤已记录。保存后退出手动启动的游戏，回到总览点「测试启动」验证这个账号。",
            )
            hint = hints[count]
            label, enabled = ("保存绑定", True) if count == 5 else ("等待 F8 记录", False)
        self.instruction.setText(hint)
        self.yesButton.setText(label)
        self.yesButton.setEnabled(enabled)
        self.uid.setEnabled(not self.recording)
        self.undo.setVisible(self.recording)
        self.undo.setEnabled(bool(self.steps))
        self.manual.setVisible(not self.recording)

    def _undo(self):
        if self.login_start is not None and self._login_count() == 0:
            self.login_start = None
        elif self.steps:
            self.steps.pop()
        self.feedback.setText("")
        self._refresh()

    def _poll(self):
        down = bool(ctypes.windll.user32.GetAsyncKeyState(0x77) & 0x8000)
        pressed = down and not self.f8_down
        self.f8_down = down
        if pressed and self._login_count() != 5:
            self._capture()
            hint = self.feedback.text() + "\n" + self.instruction.text()
            QToolTip.showText(QCursor.pos() + QPoint(0, 48), hint, self, msecShowTime=4500)

    def _capture(self):
        count = self._login_count()
        if not self.recording or count == 5:
            return
        if self.login_start is None and len(self.steps) >= MAX_STEPS - 5:
            self.feedback.setText("游戏库的操作已录满。请撤销多余步骤，或进入 QQ 登录页后继续。")
            return
        try:
            step = capture_launcher_step(self.launcher, account_row=count == 1,
                                         login_entry=self.login_start is not None and count == 0)
            # The shared recorder also supports other Tencent launchers. A WeGame
            # guide only accepts windows from the selected WeGame installation.
            in_library = _wegame_webhelper(step.exe) and step.exe.parent.parent == self.launcher.parent
            if step.exe != self.launcher and not in_library:
                raise ValueError("请把鼠标移到 WeGame 的按钮或账号行上，再按 F8。")
            if self.login_start is None and step.window_class == "TWINCONTROL" and step.exe == self.launcher:
                raise ValueError("当前是 QQ 登录页。请先从已登录的游戏库记录切换账号的步骤，再点「已到 QQ 登录页」。")
            if self.login_start is not None:
                window = (step.exe, step.window_class)
                library_windows = {(s.exe, s.window_class) for s in self.steps[:self.login_start]}
                if count < 3 and (window in library_windows or (count == 0 and step.exe != self.launcher)):
                    raise ValueError("当前仍是游戏库。请先完成切换账号，看到 QQ 登录页后再记录。")
                opener = self.steps[self.login_start] if count else None
                same_login_window = opener is not None and window == (opener.exe, opener.window_class)
                if count == 2 and not same_login_window:
                    raise ValueError("请返回刚才选 QQ 的登录窗口，指向「快捷安全登录」。")
                if count >= 3 and same_login_window:
                    raise ValueError("WeGame 仍在登录页。请等游戏库出现后再记录。")
                if count >= 3 and not in_library and window not in library_windows:
                    raise ValueError("请回到 WeGame 游戏库，再记录《三角洲行动》的按钮。")
                if count == 4:
                    tile = self.steps[-1]
                    if (window == (tile.exe, tile.window_class) and step.point == tile.point
                            and step.image.tobytes() == tile.image.tobytes()):
                        raise ValueError("这仍是刚记录的游戏条目。请先点选它，再指向「启动游戏」按 F8。")
        except (ValueError, RuntimeError, OSError) as exc:
            self.feedback.setText(str(exc))
            return
        self.steps.append(step)
        self.feedback.setText(f"已记录 {len(self.steps)} 步。")
        self._refresh()

    def accept(self):
        if not self.yesButton.isEnabled():
            return
        if not self.recording:
            self.recording = True
            self.f8_down = bool(ctypes.windll.user32.GetAsyncKeyState(0x77) & 0x8000)
            self.timer.start()
        elif self.login_start is None:
            self.login_start = len(self.steps)
        else:
            try:
                save_native_profile(self.slot, self.uid.text(), self.launcher, self.steps)
            except (ValueError, OSError) as exc:
                self.feedback.setText(f"绑定未保存。{exc}")
                return
            super().accept()
            return
        self._refresh()

    def done(self, result):
        self.timer.stop()
        super().done(result)
