from __future__ import annotations

import bfctl.ports as ports
from bfctl.ports import PortInfo, match_dump_target, match_port, match_selected, resolve_port
from bfctl.state import AppState, SelectedDevice


def _port(
    device: str,
    *,
    product: str | None = None,
    description: str = "",
    manufacturer: str | None = None,
    serial_number: str | None = None,
    likely_fc: bool = True,
) -> PortInfo:
    return PortInfo(
        device=device,
        description=description,
        hwid="",
        vid=None,
        pid=None,
        manufacturer=manufacturer,
        product=product,
        serial_number=serial_number,
        likely_fc=likely_fc,
    )


TUNER = _port("/dev/cu.usbmodem1", product="TUNERCF405", serial_number="356739603235")
BETAFPV = _port(
    "/dev/cu.usbmodem2", product="Betaflight STM32G473", manufacturer="BEFH", serial_number="AAA111"
)
NON_FC = _port("/dev/cu.Bluetooth-Incoming-Port", product=None, description="n/a", likely_fc=False)


# --- match_port ---------------------------------------------------------


def test_match_port_exact_device():
    assert match_port("/dev/cu.usbmodem1", [TUNER, BETAFPV]) is TUNER


def test_match_port_exact_serial():
    assert match_port("AAA111", [TUNER, BETAFPV]) is BETAFPV


def test_match_port_single_substring_hit():
    assert match_port("tunercf405", [TUNER, BETAFPV]) is TUNER


def test_match_port_ambiguous_returns_none():
    dup = _port("/dev/cu.usbmodem3", product="TUNERCF405", serial_number="999")
    assert match_port("tunercf405", [TUNER, dup]) is None


def test_match_port_prefers_likely_fc_on_ambiguous_hit():
    non_fc_dup = _port("/dev/cu.usbmodem4", product="TUNERCF405 hub", likely_fc=False)
    assert match_port("tunercf405", [TUNER, non_fc_dup]) is TUNER


def test_match_port_no_hit_returns_none():
    assert match_port("nonexistent", [TUNER, BETAFPV]) is None


def test_match_port_empty_query_returns_none():
    assert match_port("", [TUNER]) is None


# --- match_selected ------------------------------------------------------


def test_match_selected_by_serial():
    sel = SelectedDevice(usb_serial="356739603235")
    assert match_selected(sel, [TUNER, BETAFPV]) is TUNER


def test_match_selected_by_product():
    sel = SelectedDevice(usb_product="TUNERCF405")
    assert match_selected(sel, [TUNER, BETAFPV]) is TUNER


def test_match_selected_by_board_name():
    sel = SelectedDevice(board_name="STM32G473")
    assert match_selected(sel, [TUNER, BETAFPV]) is BETAFPV


def test_match_selected_by_last_port_fallback():
    sel = SelectedDevice(last_port="/dev/cu.usbmodem2")
    assert match_selected(sel, [TUNER, BETAFPV]) is BETAFPV


def test_match_selected_no_match_returns_none():
    sel = SelectedDevice(usb_serial="doesnotexist")
    assert match_selected(sel, [TUNER, BETAFPV]) is None


# --- match_dump_target ----------------------------------------------------


def test_match_dump_target_by_serial():
    hits = match_dump_target(usb_serial="356739603235", ports=[TUNER, BETAFPV])
    assert hits == [TUNER]


def test_match_dump_target_by_product():
    hits = match_dump_target(usb_product="TUNERCF405", ports=[TUNER, BETAFPV])
    assert hits == [TUNER]


def test_match_dump_target_by_board_name_includes_device_field():
    # board_name matching scans device path too (unlike usb_product matching).
    tagged = _port("/dev/cu.TUNERCF405-tagged", product=None, description="")
    hits = match_dump_target(board_name="TUNERCF405", ports=[tagged])
    assert hits == [tagged]


def test_match_dump_target_no_tags_returns_empty():
    assert match_dump_target(ports=[TUNER, BETAFPV]) == []


def test_match_dump_target_no_hits_returns_empty():
    assert match_dump_target(usb_serial="nope", ports=[TUNER, BETAFPV]) == []


# --- resolve_port ----------------------------------------------------------


def test_resolve_port_explicit_path_bypasses_matching(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [])
    assert resolve_port("/dev/cu.custom", interactive=True) == "/dev/cu.custom"


def test_resolve_port_explicit_name_matches_candidate(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER, BETAFPV])
    assert resolve_port("tunercf405", interactive=True) == TUNER.device


def test_resolve_port_prefers_dump_hints(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER, BETAFPV])
    monkeypatch.setattr(ports, "load_state", lambda: AppState())
    got = resolve_port(
        None, interactive=True, prefer_hints={"usb_serial": "356739603235", "usb_product": None, "board_name": None}
    )
    assert got == TUNER.device


def test_resolve_port_falls_back_to_sticky_selection(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER, BETAFPV])
    monkeypatch.setattr(ports, "load_state", lambda: AppState(selected=SelectedDevice(usb_serial="AAA111")))
    assert resolve_port(None, interactive=True) == BETAFPV.device


def test_resolve_port_single_candidate_auto_picked(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER])
    monkeypatch.setattr(ports, "load_state", lambda: AppState())
    assert resolve_port(None, interactive=True) == TUNER.device


def test_resolve_port_no_candidates_raises(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [])
    monkeypatch.setattr(ports, "load_state", lambda: AppState())
    monkeypatch.setattr(ports, "auto_detect_port", lambda: None)
    try:
        resolve_port(None, interactive=True)
        assert False, "expected RuntimeError"
    except RuntimeError:
        pass


def test_resolve_port_multiple_candidates_noninteractive_raises(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER, BETAFPV])
    monkeypatch.setattr(ports, "load_state", lambda: AppState())
    try:
        resolve_port(None, interactive=False)
        assert False, "expected RuntimeError"
    except RuntimeError:
        pass


# --- resolve_port: named device registry -----------------------------------


def test_resolve_port_registered_nickname_resolves_among_candidates(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER, BETAFPV])
    registered = {"racer": SelectedDevice(usb_serial=TUNER.serial_number)}
    monkeypatch.setattr(ports, "load_state", lambda: AppState(devices=registered))

    assert resolve_port("racer", interactive=True) == TUNER.device


def test_resolve_port_registered_nickname_not_plugged_in_raises(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER])
    registered = {"racer": SelectedDevice(usb_serial="not-currently-connected")}
    monkeypatch.setattr(ports, "load_state", lambda: AppState(devices=registered))

    try:
        resolve_port("racer", interactive=True)
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        assert "racer" in str(exc)


def test_resolve_port_unregistered_name_falls_back_to_fuzzy_match(monkeypatch):
    monkeypatch.setattr(ports, "candidate_fc_ports", lambda: [TUNER, BETAFPV])
    monkeypatch.setattr(ports, "load_state", lambda: AppState())

    # "tunercf405" isn't a registered nickname, but still matches via match_port.
    assert resolve_port("tunercf405", interactive=True) == TUNER.device
