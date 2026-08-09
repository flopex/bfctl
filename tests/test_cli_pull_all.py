from __future__ import annotations

import argparse

import bfctl.cli as cli
from bfctl.ports import PortInfo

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


def _args(tmp_path, **overrides) -> argparse.Namespace:
    base = dict(
        port=None,
        baud=115200,
        mode="diff",
        name=None,
        timestamp=False,
        dir=tmp_path,
        stdout=False,
        all=True,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def test_pull_all_pulls_every_connected_fc(tmp_path, monkeypatch, capsys):
    port_a = _port("/dev/fakeA", "TUNERCF405", "AAA")
    port_b = _port("/dev/fakeB", "BETAFPV", "BBB")
    monkeypatch.setattr(cli, "candidate_fc_ports", lambda: [port_a, port_b])

    sessions = {
        "/dev/fakeA": FakeSession(port="/dev/fakeA"),
        "/dev/fakeB": FakeSession(
            port="/dev/fakeB", responses={"get board_name": "board_name = BETAFPV"}
        ),
    }
    monkeypatch.setattr(cli, "BetaflightSession", lambda device, baud=115200: sessions[device])

    code = cli.cmd_pull(_args(tmp_path))

    assert code == 0
    saved = list(tmp_path.iterdir())
    assert len(saved) == 2
    out = capsys.readouterr().out
    assert "/dev/fakeA" in out and "/dev/fakeB" in out


def test_pull_all_continues_past_a_failing_device(tmp_path, monkeypatch, capsys):
    port_a = _port("/dev/fakeA", "TUNERCF405", "AAA")
    port_b = _port("/dev/fakeB", "BETAFPV", "BBB")
    monkeypatch.setattr(cli, "candidate_fc_ports", lambda: [port_a, port_b])

    class BoomSession(FakeSession):
        def enter_cli(self, *, force: bool = False) -> str:
            raise RuntimeError("boom")

    sessions = {
        "/dev/fakeA": BoomSession(port="/dev/fakeA"),
        "/dev/fakeB": FakeSession(port="/dev/fakeB"),
    }
    monkeypatch.setattr(cli, "BetaflightSession", lambda device, baud=115200: sessions[device])

    code = cli.cmd_pull(_args(tmp_path))

    assert code == 1  # one device failed overall...
    saved = list(tmp_path.iterdir())
    assert len(saved) == 1  # ...but the other one still got pulled
    result = capsys.readouterr()
    assert "boom" in result.err


def test_pull_all_rejects_stdout(tmp_path):
    assert cli.cmd_pull(_args(tmp_path, stdout=True)) == 1


def test_pull_all_rejects_name(tmp_path):
    assert cli.cmd_pull(_args(tmp_path, name="custom")) == 1


def test_pull_all_no_devices(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "candidate_fc_ports", lambda: [])
    assert cli.cmd_pull(_args(tmp_path)) == 1
