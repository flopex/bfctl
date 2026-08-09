from __future__ import annotations

from bfctl.session import CommandResult, is_reboot_command


def _result(output: str, *, disconnected: bool = False) -> CommandResult:
    return CommandResult(command="get board_name", output=output, raw=b"", disconnected=disconnected)


def test_is_error_false_for_normal_output():
    assert _result("board_name = TUNERCF405").is_error is False


def test_is_error_true_for_unknown_setting():
    # This is the exact drift the architecture review caught: the old
    # ops._is_cli_error() token list lacked "unknown setting" even though
    # ops._looks_like_apply_error() had it — a future firmware error string
    # added to one would silently miss the other. One property, one list.
    assert _result("unknown setting: foo").is_error is True


def test_is_error_false_when_disconnected():
    # A disconnect placeholder should never be misread as a CLI error,
    # regardless of its text.
    assert _result("(FC disconnected — expected after save/reboot)", disconnected=True).is_error is False


def test_is_error_false_for_empty_output():
    assert _result("").is_error is False


def test_is_unknown_true_for_unsupported_command():
    assert _result("unknown command, index: 0").is_unknown is True


def test_is_unknown_false_for_normal_output():
    assert _result("board_name = TUNERCF405").is_unknown is False


def test_is_reboot_command_matches_save_variants():
    assert is_reboot_command("save") is True
    assert is_reboot_command("save noreboot") is False
    assert is_reboot_command("defaults nosave") is False
    assert is_reboot_command("get board_name") is False
