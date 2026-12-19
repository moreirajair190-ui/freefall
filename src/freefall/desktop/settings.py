"""The extension's switches, set by the user in Claude Desktop's settings
for the extension and passed to the server as environment variables. Claude
has no tool to change them."""

from __future__ import annotations

import os
from dataclasses import dataclass

ALLOW_ACTIONS_ENV = "FREEFALL_DESKTOP_ALLOW_ACTIONS"
ALLOW_DRIVE_ENV = "FREEFALL_DESKTOP_ALLOW_DRIVE"
CONFIRMATIONS_ENV = "FREEFALL_DESKTOP_CONFIRMATIONS"
SHOW_BAR_ENV = "FREEFALL_DESKTOP_SHOW_BAR"

MODES = ("dry-run", "background", "drive")
# How the user sees the modes (the extension's settings speak Portuguese).
MODE_NAMES = {"dry-run": "Teste", "background": "Segundo plano", "drive": "Mouse real"}


def _flag(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on", "sim"):
        return True
    if v in ("0", "false", "no", "off", "nao", "não"):
        return False
    return default


@dataclass(frozen=True)
class Settings:
    allow_actions: bool = False  # "Permitir ações reais": Background mode
    allow_drive: bool = False  # "Permitir mouse e teclado reais": Drive mode
    confirmations: bool = True  # ask before sending, deleting, paying...
    show_bar: bool = True  # the floating bar with Parar (Linux)

    @classmethod
    def from_env(cls, env=None) -> Settings:
        env = os.environ if env is None else env
        return cls(
            allow_actions=_flag(env.get(ALLOW_ACTIONS_ENV), False),
            allow_drive=_flag(env.get(ALLOW_DRIVE_ENV), False),
            # Unreadable means on: only an explicit "false" turns them off.
            confirmations=_flag(env.get(CONFIRMATIONS_ENV), True),
            show_bar=_flag(env.get(SHOW_BAR_ENV), True),
        )

    def allowed_modes(self) -> list[str]:
        out = ["dry-run"]
        if self.allow_actions:
            out.append("background")
        if self.allow_drive:
            out.append("drive")
        return out

    def refusal(self, mode: str) -> str | None:
        """None when `mode` is allowed, else what the user must do."""
        if mode not in MODES:
            return f"unknown mode {mode!r}: use dry-run, background or drive"
        if mode == "background" and not self.allow_actions:
            return (
                "Segundo plano (background) is off. Ask the user to turn on "
                '"Permitir ações reais" in the extension\'s settings in Claude Desktop.'
            )
        if mode == "drive" and not self.allow_drive:
            return (
                "Mouse real (drive) is off. Ask the user to turn on "
                '"Permitir mouse e teclado reais" in the extension\'s settings in Claude Desktop.'
            )
        return None
