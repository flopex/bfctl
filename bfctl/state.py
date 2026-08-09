"""Persistent bfctl state (sticky device selection, project-local)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Project root = parent of the bfctl package
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = _PROJECT_ROOT / ".bfctl"
STATE_FILE = STATE_DIR / "state.json"


@dataclass
class SelectedDevice:
    """Sticky default device for subsequent bfctl commands."""

    # Prefer matching by USB serial (stable across reboots / path renumbering).
    usb_serial: str | None = None
    usb_product: str | None = None
    board_name: str | None = None
    manufacturer: str | None = None
    # Last known path (hint only; may change after reboot).
    last_port: str | None = None
    # Human label shown in prompts.
    label: str | None = None

    def display(self) -> str:
        bits = []
        if self.label:
            bits.append(self.label)
        if self.board_name and self.board_name not in bits:
            bits.append(self.board_name)
        if self.usb_product and self.usb_product not in " ".join(bits):
            bits.append(self.usb_product)
        if self.usb_serial:
            bits.append(f"sn={self.usb_serial}")
        if self.last_port:
            bits.append(self.last_port)
        return "  ".join(bits) if bits else "(none)"


@dataclass
class AppState:
    selected: SelectedDevice | None = None
    # Named fleet registry: nickname -> device, independent of the single
    # sticky `selected` slot. `bfctl devices add/list/remove` manage this.
    devices: dict[str, SelectedDevice] = field(default_factory=dict)


def _device_from_dict(data: dict) -> SelectedDevice:
    return SelectedDevice(
        usb_serial=data.get("usb_serial"),
        usb_product=data.get("usb_product"),
        board_name=data.get("board_name"),
        manufacturer=data.get("manufacturer"),
        last_port=data.get("last_port"),
        label=data.get("label"),
    )


def load_state() -> AppState:
    if not STATE_FILE.is_file():
        return AppState()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppState()

    sel = data.get("selected")
    selected = _device_from_dict(sel) if isinstance(sel, dict) else None

    devices: dict[str, SelectedDevice] = {}
    raw_devices = data.get("devices")
    if isinstance(raw_devices, dict):
        for nickname, dev in raw_devices.items():
            if isinstance(dev, dict):
                devices[nickname] = _device_from_dict(dev)

    return AppState(selected=selected, devices=devices)


def save_state(state: AppState) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "selected": asdict(state.selected) if state.selected else None,
        "devices": {name: asdict(dev) for name, dev in state.devices.items()},
    }
    STATE_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return STATE_FILE


def clear_selected() -> None:
    state = load_state()
    state.selected = None
    save_state(state)


def set_selected(device: SelectedDevice) -> Path:
    state = load_state()
    state.selected = device
    return save_state(state)


def save_device(nickname: str, device: SelectedDevice) -> Path:
    state = load_state()
    state.devices[nickname] = device
    return save_state(state)


def get_device(nickname: str) -> SelectedDevice | None:
    return load_state().devices.get(nickname)


def list_devices() -> dict[str, SelectedDevice]:
    return load_state().devices


def remove_device(nickname: str) -> bool:
    state = load_state()
    if nickname not in state.devices:
        return False
    del state.devices[nickname]
    save_state(state)
    return True
