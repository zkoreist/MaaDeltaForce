from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon,
    LineEdit,
    Pivot,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    StrongBodyLabel,
    SubtitleLabel,
    TableWidget,
    TitleLabel,
)

from agent.craft_service import DEPARTMENTS, DEPARTMENT_LABELS
from gui.state import AppState
from gui.theme import DEPT_COLORS, surface_palette


class ProfitPage(ScrollArea):
    """moligod.com 实时每小时利润排行与排除列表管理页面。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("profitPage")
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(self)
        container.setStyleSheet("background: transparent;")
        self.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(22, 16, 22, 18)
        layout.setSpacing(12)

        # Title & Actions
        top = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.addWidget(TitleLabel("实时收益排行", container))
        self.sub_lbl = CaptionLabel("", container)
        title_col.addWidget(self.sub_lbl)
        top.addLayout(title_col, 1)

        self.combo_level = ComboBox(container)
        self.combo_level.addItems(["全部等级 (all)", "Lv.1", "Lv.2", "Lv.3"])
        self.combo_level.setFixedWidth(135)
        self.btn_refresh = PrimaryPushButton(FluentIcon.SYNC, "刷新实时行情", container)
        self.btn_sync_cfg = PushButton(FluentIcon.SAVE, "同步 Top1 到队列", container)
        top.addWidget(self.combo_level)
        top.addWidget(self.btn_refresh)
        top.addWidget(self.btn_sync_cfg)
        layout.addLayout(top)

        # Department Pivot + Table Card
        table_card = CardWidget(container)
        tc_layout = QVBoxLayout(table_card)
        tc_layout.setContentsMargins(18, 14, 18, 18)
        tc_layout.setSpacing(12)

        pivot_row = QHBoxLayout()
        self.pivot = Pivot(table_card)
        for dep in DEPARTMENTS:
            self.pivot.addItem(
                routeKey=dep,
                text=DEPARTMENT_LABELS[dep],
                onClick=lambda _checked=False, d=dep: self._select_dep(d),
            )
        self.current_dep = "work"
        self.pivot.setCurrentItem("work")
        pivot_row.addWidget(self.pivot)
        pivot_row.addStretch(1)

        self.btn_exclude_selected = PushButton(FluentIcon.REMOVE, "排除选中物品", table_card)
        pivot_row.addWidget(self.btn_exclude_selected)
        tc_layout.addLayout(pivot_row)

        self.table = TableWidget(table_card)
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ["排名", "物品名称", "每小时利润", "单轮净利", "材料成本", "制作耗时", "需求等级"]
        )
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(TableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(TableWidget.SelectionMode.SingleSelection)
        self.table.setBorderVisible(True)
        self.table.setBorderRadius(8)
        self.table.setMinimumHeight(260)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in range(2, 7):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        tc_layout.addWidget(self.table, 1)
        layout.addWidget(table_card, 3)

        # Persisted Excludes Card
        exc_card = CardWidget(container)
        exc_layout = QVBoxLayout(exc_card)
        exc_layout.setContentsMargins(16, 12, 16, 14)
        exc_layout.setSpacing(8)

        exc_top = QHBoxLayout()
        exc_top.addWidget(StrongBodyLabel("排除清单（自动跳过门槛/未解锁/手动排除物品）", exc_card))
        exc_top.addStretch(1)
        self.input_exc_name = LineEdit(exc_card)
        self.input_exc_name.setPlaceholderText("输入要排除的物品名称...")
        self.input_exc_name.setFixedWidth(220)
        self.btn_add_exc = PushButton(FluentIcon.ADD, "添加排除", exc_card)
        self.btn_remove_exc = PushButton(FluentIcon.DELETE, "恢复选中", exc_card)
        exc_top.addWidget(self.input_exc_name)
        exc_top.addWidget(self.btn_add_exc)
        exc_top.addWidget(self.btn_remove_exc)
        exc_layout.addLayout(exc_top)

        self.exc_table = TableWidget(exc_card)
        self.exc_table.setColumnCount(4)
        self.exc_table.setHorizontalHeaderLabels(["物品名称", "部门", "排除原因", "记录时间"])
        self.exc_table.verticalHeader().hide()
        self.exc_table.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
        self.exc_table.setSelectionBehavior(TableWidget.SelectionBehavior.SelectRows)
        self.exc_table.setSelectionMode(TableWidget.SelectionMode.SingleSelection)
        self.exc_table.setBorderVisible(True)
        self.exc_table.setBorderRadius(8)
        self.exc_table.setMinimumHeight(115)

        ehdr = self.exc_table.horizontalHeader()
        ehdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        ehdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ehdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        ehdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        exc_layout.addWidget(self.exc_table, 1)
        layout.addWidget(exc_card, 1)

        self._connect_signals()
        self.refresh_theme()
        self._render_plan(self.state.profit_plan)
        self._render_excludes(self.state.excludes)

    def _connect_signals(self) -> None:
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        self.btn_sync_cfg.clicked.connect(self.state.sync_top1_to_queue)
        self.btn_exclude_selected.clicked.connect(self._on_exclude_selected)
        self.btn_add_exc.clicked.connect(self._on_add_manual_exclude)
        self.btn_remove_exc.clicked.connect(self._on_remove_selected_exclude)

        self.state.profit_plan_updated.connect(self._render_plan)
        self.state.excludes_updated.connect(self._render_excludes)
        self.state.task_state_changed.connect(lambda running, _: self.btn_sync_cfg.setEnabled(not running))

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.sub_lbl.setStyleSheet(f"color: {pal['muted']};")

    def _current_level_value(self) -> str:
        mapping = {0: "all", 1: "1", 2: "2", 3: "3"}
        return mapping.get(self.combo_level.currentIndex(), "all")

    def _on_refresh_clicked(self) -> None:
        lvl = self._current_level_value()
        self.state.save_gui_settings({"profit_level": lvl})
        self.state.refresh_profit_plan(level=lvl, top_n=15)

    def _select_dep(self, dep: str) -> None:
        self.current_dep = dep
        self._render_plan(self.state.profit_plan)

    def _render_plan(self, plan: dict) -> None:
        ts = (plan or {}).get("generated_at_text", "--")
        self.sub_lbl.setText(f"账号 {self.state.account_slot} · moligod.com · 快照时间 {ts}")

        deps = (plan or {}).get("departments") or {}
        rows = deps.get(self.current_dep) or []
        self.table.setRowCount(len(rows))
        for r, item in enumerate(rows):
            pph = round(float(item.get("profit_per_hour", 0)))
            profit = round(float(item.get("estimated_profit") or 0))
            cost = round(float(item.get("estimated_material_cost") or 0))
            vals = [
                f"#{r + 1}",
                str(item.get("game_name", "")),
                f"+{pph:,}/h",
                f"+{profit:,}",
                f"{cost:,}",
                str(item.get("period", "--")),
                f"Lv.{item.get('required_level', '--')}",
            ]
            for c, val in enumerate(vals):
                cell = QTableWidgetItem(val)
                if c != 1:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(r, c, cell)

    def _render_excludes(self, excludes: dict) -> None:
        items = list((excludes or {}).items())
        self.exc_table.setRowCount(len(items))
        for r, (name, info) in enumerate(items):
            dep = str(info.get("dep") or "")
            dep_text = DEPARTMENT_LABELS.get(dep, dep or "通用")
            vals = [
                name,
                dep_text,
                str(info.get("reason") or ""),
                str(info.get("recorded_at") or ""),
            ]
            for c, val in enumerate(vals):
                cell = QTableWidgetItem(val)
                if c in (1, 3):
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.exc_table.setItem(r, c, cell)

    def _on_exclude_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            self.state.toast_requested.emit("warning", "未选择物品", "请先在表格中选中一行物品")
            return
        name_item = self.table.item(row, 1)
        if not name_item:
            return
        self.state.add_exclude_item(name_item.text(), dep=self.current_dep, reason="GUI 手动排除")
        self.state.refresh_profit_plan(level=self._current_level_value(), top_n=15)

    def _on_add_manual_exclude(self) -> None:
        name = self.input_exc_name.text().strip()
        if not name:
            return
        self.state.add_exclude_item(name, dep=self.current_dep, reason="GUI 手动排除")
        self.input_exc_name.clear()

    def _on_remove_selected_exclude(self) -> None:
        row = self.exc_table.currentRow()
        if row < 0:
            return
        name_item = self.exc_table.item(row, 0)
        if name_item:
            self.state.remove_exclude_item(name_item.text())
