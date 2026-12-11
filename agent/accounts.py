from __future__ import annotations

import math
import os
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from tempfile import NamedTemporaryFile


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ACCOUNT_SLOT = 1
MAX_ACCOUNT_SLOTS = 5
MAX_REBIND_RETRIES = 5
REBIND_RETRY_DELAY = 3
ROTATION_PLAN_PREFIX = "QQ_ROTATION_PLAN "


class AccountRunExit(IntEnum):
    FINISHED = 0
    NEEDS_LOGIN = 20
    UNSAFE_TO_SWITCH = 21
    PARTIAL = 22
    NEEDS_SECURITY_VERIFICATION = 23
    FAILED = 24
    DESKTOP_UNAVAILABLE = 25


class RotationSchedule:
    """Track the next unattended run for each account using the runner's wake times."""

    def __init__(self, account_count: int, *, only_slot: int | None = None) -> None:
        if type(account_count) is not int or not 1 <= account_count <= MAX_ACCOUNT_SLOTS:
            raise ValueError(f"账号数量必须是 1–{MAX_ACCOUNT_SLOTS} 的整数")
        if only_slot is not None and (type(only_slot) is not int or not 1 <= only_slot <= account_count):
            raise ValueError("当前账号未启用")
        slots = range(1, account_count + 1) if only_slot is None else (only_slot,)
        self._due = {slot: 0.0 for slot in slots}
        self._retries: dict[int, int] = {}

    def next_account(self) -> tuple[int, float] | None:
        # min preserves insertion order for ties, including the initial pass.
        return min(self._due.items(), key=lambda entry: entry[1], default=None)

    def next_other_due(self, slot: int) -> float | None:
        return min((due for other, due in self._due.items() if other != slot), default=None)

    def record_result(
        self, slot: int, result: AccountRunExit, now: float, next_run_at: float | None = None
    ) -> bool:
        """Reschedule a safely closed account. Return False if it now needs intervention."""
        if result == AccountRunExit.UNSAFE_TO_SWITCH:
            self._due.clear()
            return False
        if result == AccountRunExit.DESKTOP_UNAVAILABLE:
            # The runner did not begin its visit. Keep both the deadline and retry budget.
            return slot in self._due
        # Reinsert at the back so another account with the same deadline runs first.
        if self._due.pop(slot, None) is None:
            return False
        if result in (AccountRunExit.NEEDS_LOGIN, AccountRunExit.NEEDS_SECURITY_VERIFICATION):
            return False

        if result in (AccountRunExit.FINISHED, AccountRunExit.PARTIAL) and (
            next_run_at is not None and math.isfinite(next_run_at) and next_run_at > 0
        ):
            self._retries.pop(slot, None)
            self._due[slot] = max(now, next_run_at)
            return True

        retries = self._retries.get(slot, 0)
        if retries >= MAX_REBIND_RETRIES:
            return False
        self._retries[slot] = retries + 1
        self._due[slot] = now + REBIND_RETRY_DELAY
        return True


@dataclass(frozen=True)
class AccountPaths:
    slot: int = DEFAULT_ACCOUNT_SLOT
    project_root: Path = PROJECT_ROOT

    def __post_init__(self) -> None:
        if type(self.slot) is not int or not DEFAULT_ACCOUNT_SLOT <= self.slot <= MAX_ACCOUNT_SLOTS:
            raise ValueError(f"账号编号必须是 {DEFAULT_ACCOUNT_SLOT}–{MAX_ACCOUNT_SLOTS} 的整数")

    @property
    def _state_dir(self) -> Path:
        config_dir = self.project_root / "config"
        if self.slot == DEFAULT_ACCOUNT_SLOT:
            return config_dir
        return config_dir / "accounts" / str(self.slot)

    @property
    def user_config(self) -> Path:
        if self.slot == DEFAULT_ACCOUNT_SLOT:
            return self.project_root / "user_config.yaml"
        return self._state_dir / "user_config.yaml"

    @property
    def bench_state(self) -> Path:
        return self._state_dir / "bench_state.json"

    @property
    def stash_alert(self) -> Path:
        return self._state_dir / "stash_alert.json"

    @property
    def profit_plan(self) -> Path:
        return self._state_dir / "profit_plan.json"

    @property
    def profit_exclude(self) -> Path:
        return self._state_dir / "profit_exclude.json"

    @property
    def webview_user_data_dir(self) -> Path:
        profile_name = "start-qq" if self.slot == DEFAULT_ACCOUNT_SLOT else f"start-qq-{self.slot}"
        return self.project_root / "cloud-shell" / "cache" / profile_name / "WebView2"

    @property
    def window_title(self) -> str:
        title = "DeltaForce CloudShell"
        if self.slot == DEFAULT_ACCOUNT_SLOT:
            return title
        return f"{title} [Account {self.slot}]"

    @property
    def captures_dir(self) -> Path:
        captures = self.project_root / "captures"
        if self.slot == DEFAULT_ACCOUNT_SLOT:
            return captures
        return captures / "accounts" / str(self.slot)

    def ensure_user_config(self) -> Path:
        """Initialize a new slot from the existing configuration without replacing concurrent edits."""
        config = self.user_config
        if self.slot == DEFAULT_ACCOUNT_SLOT or config.exists():
            return config

        template = (self.project_root / "user_config.yaml").read_bytes()
        config.parent.mkdir(parents=True, exist_ok=True)
        file = NamedTemporaryFile(dir=config.parent, suffix=".tmp", delete=False)
        temp_path = Path(file.name)
        try:
            with file:
                file.write(template)
            if os.name == "nt":
                temp_path.rename(config)
            else:
                # Windows rename fails if the destination exists. On POSIX, use a link for that guarantee.
                os.link(temp_path, config)
        except FileExistsError:
            pass
        finally:
            temp_path.unlink(missing_ok=True)
        return config
