#!/usr/bin/env python3
"""Offline unit checks for bfctl (no flight controller required)."""

from __future__ import annotations


def main() -> None:
    from bfctl.cli import build_parser
    from bfctl.ops import parse_dump_metadata, parse_version_tuple
    from bfctl.session import is_reboot_command
    from bfctl.verify import (
        compare_configs,
        configured_scopes,
        parse_config_settings,
        preview_changes,
        settings_to_map,
    )

    build_parser()
    print("cli ok")

    assert is_reboot_command("save") and not is_reboot_command("save noreboot")
    assert parse_version_tuple("2026.6.0-alpha") == (2026, 6, 0)

    text = """
set gyro_lpf1_static_hz = 0
profile 0
set p_roll = 40
profile 1
set p_roll = 55
profile 0
rateprofile 0
set roll_rc_rate = 17
rateprofile 0
"""
    settings, _ = parse_config_settings(text)
    m = settings_to_map(settings)
    assert next(k for k in m if k.name == "p_roll" and k.profile == 1).rateprofile is None
    rk = next(k for k in m if k.name == "roll_rc_rate")
    assert rk.profile is None and rk.rateprofile == 0

    live_dump = text + "\nprofile 1\nset p_roll = 45\nprofile 0\n"
    live_diff = """
set gyro_lpf1_static_hz = 0
profile 0
set p_roll = 40
profile 0
rateprofile 0
set roll_rc_rate = 17
rateprofile 0
"""
    assert configured_scopes(live_diff).profiles == frozenset({0})
    prev = preview_changes(
        text.replace("set p_roll = 55", "set p_roll = 60"),
        live_dump,
        live_presence_text=live_diff,
    )
    assert any(m.key.profile == 1 for m in prev.new_scope_additions)
    assert not any(m.key.profile == 1 for m in prev.will_change)

    # Self-compare must be clean
    r = compare_configs(text, text)
    assert r.ok

    meta = parse_dump_metadata(
        "# board_name: X\n# usb_serial: 123\n# device_id: 123\n"
        "# version: Betaflight / X 4.5.1\n"
    )
    assert meta.usb_serial == "123" and meta.board_name == "X"

    print("check ok")


if __name__ == "__main__":
    main()
