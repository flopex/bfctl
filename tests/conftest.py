from __future__ import annotations

import pytest

import bfctl.state as state
import bfctl.store as store
from bfctl.session import CommandResult


@pytest.fixture(autouse=True)
def _isolated_config_dir(tmp_path, monkeypatch):
    """Never let a test's pull_config()/save_config() write into the real configs/ dir."""
    monkeypatch.setattr(store, "DEFAULT_CONFIG_DIR", tmp_path / "configs")


@pytest.fixture(autouse=True)
def _isolated_state_file(tmp_path, monkeypatch):
    """Never let a test's save_state()/set_selected()/etc. touch the real .bfctl/state.json."""
    monkeypatch.setattr(state, "STATE_DIR", tmp_path / ".bfctl")
    monkeypatch.setattr(state, "STATE_FILE", tmp_path / ".bfctl" / "state.json")

# A live-side identity that matches the "happy path" dump text below:
# board_name TUNERCF405 / Betaflight 4.5.1.
_LIVE_RESPONSES = {
    "version": (
        "# Betaflight / TUNERCF405 (T405) 4.5.1 Jan  1 2025 / 00:00:00 "
        "(abcdef) MSP API: 1.45"
    ),
    "status": "MCU F405 Clock=168MHz",
    "get board_name": "board_name = TUNERCF405",
    "get manufacturer_id": "manufacturer_id = ABCD",
}


class FakeSession:
    """Duck-types the subset of BetaflightSession that ops.py calls.

    No serial port involved — responses are canned per-command so
    execute_push's branch logic can be tested without hardware.
    """

    def __init__(self, *, responses=None, port="COM_FAKE", baud=115200):
        self.port = port
        self.baud = baud
        self.expect_disconnect = False
        self._responses = dict(_LIVE_RESPONSES)
        if responses:
            self._responses.update(responses)
        self.sent: list[str] = []
        self.closed = False

    def ensure_cli(self) -> None:
        pass

    def enter_cli(self, *, force: bool = False) -> str:
        return ""

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def command(self, cmd: str, *, timeout: float = 30.0, idle_s: float = 0.3) -> CommandResult:
        self.sent.append(cmd)
        output = self._responses.get(cmd.strip(), "")
        return CommandResult(command=cmd, output=output, raw=b"", disconnected=False)


# Dump text whose board_name matches the FakeSession's live identity, so
# validate_push() reports no errors (only the usual missing-firmware-version
# style warnings) — the baseline for tests that expect the push to proceed.
HAPPY_DUMP_TEXT = "board_name TUNERCF405\nset some_setting = 1\n"

# board_name mismatch vs FakeSession's live identity -> a validation error,
# so validate_push().ok is False.
MISMATCHED_DUMP_TEXT = "board_name WRONGBOARD\nset some_setting = 1\n"
