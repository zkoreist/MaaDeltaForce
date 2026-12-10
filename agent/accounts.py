from __future__ import annotations

import os
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from tempfile import NamedTemporaryFile


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ACCOUNT_SLOT = 1
MAX_ACCOUNT_SLOTS = 5


class AccountRunExit(IntEnum):
    FINISHED = 0
    NEEDS_LOGIN = 20
    UNSAFE_TO_SWITCH = 21
    PARTIAL = 22
    NEEDS_SECURITY_VERIFICATION = 23
    FAILED = 24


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
