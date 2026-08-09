from __future__ import annotations

import argparse

import bfctl.cli as cli
from bfctl.ports import PortInfo
from bfctl.state import get_device, save_device

from conftest import FakeSession


def _port(device: str, product: str, serial: str) -> PortInfo:
    return PortInfo(
        device=device,
        description="",
        hwid="",
        vid=None,
        pid=None,
        manufacturer=None,
        product=product,
        serial_number=serial,
        likely_fc=True,
    )


def test_devices_list_when_empty(capsys):
    code = cli.cmd_devices(argparse.Namespace(devices_cmd="list"))
    assert code == 0
    assert "No registered devices" in capsys.readouterr().out


def test_devices_add_registers_and_reads_board_name(monkeypatch, capsys):
    port = _port("/dev/fakeA", "TUNERCF405", "AAA")
    monkeypatch.setattr(cli, "resolve_port", lambda p, interactive=True: port.device)
    monkeypatch.setattr(cli, "port_info_for_device", lambda device: port)
    monkeypatch.setattr(cli, "BetaflightSession", lambda device, baud=115200: FakeSession(port=device))

    code = cli.cmd_devices(
        argparse.Namespace(devices_cmd="add", nickname="racer", port=None, baud=115200)
    )

    assert code == 0
    dev = get_device("racer")
    assert dev is not None
    assert dev.usb_serial == "AAA"
    assert dev.board_name == "TUNERCF405"  # from FakeSession's default identify() response
    assert "racer" in capsys.readouterr().out


def test_devices_add_tolerates_identify_failure(monkeypatch, capsys):
    port = _port("/dev/fakeA", "TUNERCF405", "AAA")
    monkeypatch.setattr(cli, "resolve_port", lambda p, interactive=True: port.device)
    monkeypatch.setattr(cli, "port_info_for_device", lambda device: port)

    class BoomSession(FakeSession):
        def enter_cli(self, *, force: bool = False) -> str:
            raise RuntimeError("no FC there")

    monkeypatch.setattr(cli, "BetaflightSession", lambda device, baud=115200: BoomSession(port=device))

    code = cli.cmd_devices(
        argparse.Namespace(devices_cmd="add", nickname="racer", port=None, baud=115200)
    )

    assert code == 0  # still registers, just without a board_name
    dev = get_device("racer")
    assert dev is not None
    assert dev.board_name is None


def test_devices_add_reports_resolution_failure(monkeypatch, capsys):
    def boom(port, interactive=True):
        raise RuntimeError("no FC found")

    monkeypatch.setattr(cli, "resolve_port", boom)

    code = cli.cmd_devices(
        argparse.Namespace(devices_cmd="add", nickname="racer", port=None, baud=115200)
    )

    assert code == 1
    assert get_device("racer") is None


def test_devices_list_shows_plugged_in_status(monkeypatch, capsys):
    from bfctl.state import SelectedDevice

    save_device("racer", SelectedDevice(usb_serial="AAA"))
    port = _port("/dev/fakeA", "TUNERCF405", "AAA")
    monkeypatch.setattr(cli, "candidate_fc_ports", lambda: [port])

    code = cli.cmd_devices(argparse.Namespace(devices_cmd="list"))

    assert code == 0
    out = capsys.readouterr().out
    assert "racer" in out
    assert "plugged in as /dev/fakeA" in out


def test_devices_remove(capsys):
    from bfctl.state import SelectedDevice

    save_device("racer", SelectedDevice(usb_serial="AAA"))

    code = cli.cmd_devices(argparse.Namespace(devices_cmd="remove", nickname="racer"))

    assert code == 0
    assert get_device("racer") is None


def test_devices_remove_unregistered(capsys):
    code = cli.cmd_devices(argparse.Namespace(devices_cmd="remove", nickname="nope"))
    assert code == 1
