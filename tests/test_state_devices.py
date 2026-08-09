from __future__ import annotations

from bfctl.state import (
    SelectedDevice,
    get_device,
    list_devices,
    load_state,
    remove_device,
    save_device,
)


def test_save_and_get_device_round_trips():
    dev = SelectedDevice(usb_serial="AAA111", board_name="TUNERCF405", label="racer")

    save_device("racer", dev)

    got = get_device("racer")
    assert got == dev


def test_get_unregistered_device_returns_none():
    assert get_device("nope") is None


def test_list_devices_reflects_saves():
    save_device("racer", SelectedDevice(usb_serial="AAA"))
    save_device("freestyle5", SelectedDevice(usb_serial="BBB"))

    devices = list_devices()

    assert set(devices) == {"racer", "freestyle5"}


def test_remove_device_returns_true_and_deletes():
    save_device("racer", SelectedDevice(usb_serial="AAA"))

    assert remove_device("racer") is True
    assert get_device("racer") is None


def test_remove_unregistered_device_returns_false():
    assert remove_device("nope") is False


def test_devices_and_sticky_selection_persist_independently():
    from bfctl.state import set_selected

    save_device("racer", SelectedDevice(usb_serial="AAA"))
    set_selected(SelectedDevice(usb_serial="BBB", label="sticky-pick"))

    state = load_state()
    assert state.selected.usb_serial == "BBB"
    assert state.devices["racer"].usb_serial == "AAA"


def test_state_survives_a_fresh_load(tmp_path):
    # save_device persists to disk, not just in-memory — a brand new
    # load_state() call must see it.
    save_device("racer", SelectedDevice(usb_serial="AAA", board_name="TUNERCF405"))

    reloaded = load_state()

    assert reloaded.devices["racer"].board_name == "TUNERCF405"
