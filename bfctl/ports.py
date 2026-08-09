"""Serial port discovery for Betaflight flight controllers."""

from __future__ import annotations

import sys
from dataclasses import dataclass

from serial.tools import list_ports
from serial.tools.list_ports_common import ListPortInfo

from bfctl.state import SelectedDevice, load_state

# Common USB VID values seen on FCs / USB-serial chips used with Betaflight.
_FC_VIDS = {
    0x0483,  # STMicroelectronics (many STM32 DFU / VCP)
    0x2E3C,  # AT32 / Artery
    0x1A86,  # QinHeng CH340
    0x0403,  # FTDI
    0x10C4,  # Silicon Labs CP210x
    0x067B,  # Prolific
    0x16C0,  # Van Ooijen / various
    0x1209,  # pid.codes / various
    0x303A,  # Espressif (rare)
    0x2341,  # Arduino
    0x26AC,  # Betaflight-branded devices sometimes appear under custom VIDs
    0x0483,
}

_FC_KEYWORDS = (
    "betaflight",
    "cleanflight",
    "inav",
    "stm",
    "flight",
    "usb modem",
    "cdc",
    "serial",
    "ch340",
    "cp210",
    "ftdi",
    "uart",
)


@dataclass(frozen=True)
class PortInfo:
    device: str
    description: str
    hwid: str
    vid: int | None
    pid: int | None
    manufacturer: str | None
    product: str | None
    serial_number: str | None
    likely_fc: bool

    def label(self) -> str:
        name = self.product or self.description or "unknown"
        mfr = self.manufacturer or ""
        bits = [self.device, name]
        if mfr and mfr.lower() not in name.lower():
            bits.insert(1, mfr)
        if self.serial_number:
            bits.append(f"sn={self.serial_number}")
        if self.likely_fc:
            bits.append("[fc?]")
        return "  ".join(bits)

    def short_name(self) -> str:
        """Compact name for prompts / select."""
        prod = (self.product or self.description or "FC").replace("Betaflight", "").strip(" -")
        return prod or self.device


def _matches(query: str, *fields: str | None) -> bool:
    """True when *query* is a substring of the given fields, case-insensitive."""
    blob = " ".join(f or "" for f in fields).lower()
    return query in blob


def _looks_like_fc(port: ListPortInfo) -> bool:
    if port.vid is not None and port.vid in _FC_VIDS:
        return True
    blob = " ".join(
        filter(
            None,
            [
                port.description,
                port.manufacturer,
                port.product,
                port.hwid,
            ],
        )
    ).lower()
    if "bluetooth" in blob or "debug-console" in blob:
        return False
    return any(k in blob for k in _FC_KEYWORDS)


def _from_list_port(port: ListPortInfo) -> PortInfo:
    return PortInfo(
        device=port.device,
        description=port.description or "",
        hwid=port.hwid or "",
        vid=port.vid,
        pid=port.pid,
        manufacturer=port.manufacturer,
        product=port.product,
        serial_number=port.serial_number,
        likely_fc=_looks_like_fc(port),
    )


def list_serial_ports(*, prefer_fc: bool = False) -> list[PortInfo]:
    """Return serial ports, optionally sorting likely FCs first."""
    ports = [_from_list_port(p) for p in list_ports.comports()]
    # Prefer cu.* over tty.* on macOS (caller usually opens cu.)
    ports.sort(key=lambda p: (0 if p.likely_fc else 1, p.device))
    if prefer_fc:
        ports = [p for p in ports if p.likely_fc] or ports
    return ports


def betaflight_ports() -> list[PortInfo]:
    """Ports that look like Betaflight USB devices (strong match)."""
    out: list[PortInfo] = []
    for p in list_serial_ports():
        blob = f"{p.manufacturer} {p.product} {p.description}".lower()
        if "betaflight" in blob:
            out.append(p)
    return out


def candidate_fc_ports() -> list[PortInfo]:
    """Betaflight ports if any, else likely FC ports."""
    bf = betaflight_ports()
    if bf:
        return bf
    return [p for p in list_serial_ports() if p.likely_fc]


def auto_detect_port() -> PortInfo | None:
    """Pick the most likely Betaflight USB port when unambiguous."""
    cands = candidate_fc_ports()
    if len(cands) == 1:
        return cands[0]
    return None


def match_port(query: str, ports: list[PortInfo] | None = None) -> PortInfo | None:
    """Match a port by device path, serial number, or product substring.

    Examples: ``/dev/cu.usbmodem…``, ``STM32G473``, ``TUNERCF405``, ``356739603235``.
    """
    q = query.strip().lower()
    if not q:
        return None
    ports = ports if ports is not None else list_serial_ports()
    # Exact device path
    for p in ports:
        if p.device.lower() == q:
            return p
    # Serial number
    for p in ports:
        if p.serial_number and p.serial_number.lower() == q:
            return p
    # Substring on product / description / manufacturer
    hits = [p for p in ports if _matches(q, p.product, p.description, p.manufacturer, p.device)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        fc_hits = [p for p in hits if p.likely_fc]
        if len(fc_hits) == 1:
            return fc_hits[0]
    return hits[0] if len(hits) == 1 else None


def match_selected(
    selected: SelectedDevice,
    ports: list[PortInfo] | None = None,
) -> PortInfo | None:
    """Find a currently plugged port matching sticky selection."""
    ports = ports if ports is not None else candidate_fc_ports()
    if not ports:
        ports = list_serial_ports()

    if selected.usb_serial:
        sn = selected.usb_serial.strip().lower()
        for p in ports:
            if p.serial_number and p.serial_number.strip().lower() == sn:
                return p

    if selected.usb_product:
        prod = selected.usb_product.strip().lower()
        hits = [p for p in ports if _matches(prod, p.product, p.description)]
        if len(hits) == 1:
            return hits[0]

    if selected.board_name:
        # board_name often appears in product (TUNERCF405) or as fragment
        bn = selected.board_name.strip().lower()
        label = selected.label.lower() if selected.label else None
        hits = [
            p
            for p in ports
            if _matches(bn, p.product, p.description)
            or (label and _matches(label, p.product, p.description))
        ]
        if len(hits) == 1:
            return hits[0]

    if selected.last_port:
        for p in ports:
            if p.device == selected.last_port:
                return p

    if selected.label:
        return match_port(selected.label, ports)

    return None


def match_dump_target(
    *,
    usb_serial: str | None = None,
    usb_product: str | None = None,
    board_name: str | None = None,
    ports: list[PortInfo] | None = None,
) -> list[PortInfo]:
    """Return connected ports that match dump-file device tags (best → weakest)."""
    ports = ports if ports is not None else candidate_fc_ports()
    if not ports:
        return []

    if usb_serial:
        sn = usb_serial.strip().lower()
        hits = [p for p in ports if p.serial_number and p.serial_number.strip().lower() == sn]
        if hits:
            return hits

    if usb_product:
        prod = usb_product.strip().lower()
        hits = [p for p in ports if _matches(prod, p.product, p.description)]
        if hits:
            return hits

    if board_name:
        bn = board_name.strip().lower()
        hits = [p for p in ports if _matches(bn, p.product, p.description, p.device)]
        if hits:
            return hits

    return []


def prompt_select_port(
    ports: list[PortInfo],
    *,
    header: str = "Multiple flight controllers detected — choose one:",
    default_index: int | None = None,
) -> PortInfo:
    """Interactive numbered picker. Raises if non-interactive stdin."""
    if not ports:
        raise RuntimeError("No ports to select")
    if len(ports) == 1:
        return ports[0]
    if not sys.stdin.isatty():
        lines = "\n".join(
            f"  [{i + 1}] {p.device}  {p.product or p.description}  sn={p.serial_number or '?'}"
            for i, p in enumerate(ports)
        )
        raise RuntimeError(
            f"{header}\n{lines}\n"
            "Non-interactive shell: pass --port PATH|NAME or run `bfctl select`."
        )

    print(header, file=sys.stderr)
    for i, p in enumerate(ports):
        mark = " *" if default_index is not None and i == default_index else ""
        print(
            f"  [{i + 1}] {p.product or p.description or 'FC'}"
            f"  {p.device}  sn={p.serial_number or '?'}{mark}",
            file=sys.stderr,
        )
    hint = ""
    if default_index is not None:
        hint = f" [default {default_index + 1}]"
    while True:
        try:
            raw = input(f"Select device 1-{len(ports)}{hint}: ").strip()
        except EOFError as exc:
            raise RuntimeError("No selection (EOF)") from exc
        if not raw and default_index is not None:
            return ports[default_index]
        if raw.isdigit():
            n = int(raw)
            if 1 <= n <= len(ports):
                return ports[n - 1]
        # Also allow typing a fragment
        matched = match_port(raw, ports)
        if matched and matched in ports:
            return matched
        print("Invalid choice.", file=sys.stderr)


def resolve_port(
    port: str | None,
    *,
    interactive: bool = True,
    prefer_hints: dict[str, str | None] | None = None,
) -> str:
    """Resolve an explicit path/name, sticky selection, prompt, or auto-detect.

    Priority:
      1. Explicit ``--port`` — a path, a registered device nickname
         (``bfctl devices add``), or a name fragment — never prompts
      2. Dump/file target hints (usb_serial / board_name) when provided
      3. Sticky selection from ``bfctl select`` if that device is plugged in
      4. Single connected FC
      5. Interactive prompt when multiple FCs (if TTY)
      6. Error with list
    """
    cands = candidate_fc_ports()
    state = load_state()

    if port:
        # Allow friendly names: --port STM32G473
        if port.startswith("/dev/") or port.upper().startswith("COM"):
            return port
        registered = state.devices.get(port)
        if registered is not None:
            hit = match_selected(registered, cands or None)
            if hit:
                return hit.device
            raise RuntimeError(
                f"Registered device {port!r} ({registered.display()}) "
                "is not currently plugged in."
            )
        matched = match_port(port, cands or None)
        if matched:
            return matched.device
        # Fall through as literal path (user may have a nonstandard node)
        return port

    # Dump-file hints (push targeting)
    if prefer_hints:
        hits = match_dump_target(
            usb_serial=prefer_hints.get("usb_serial"),
            usb_product=prefer_hints.get("usb_product"),
            board_name=prefer_hints.get("board_name"),
            ports=cands,
        )
        if len(hits) == 1:
            return hits[0].device
        if len(hits) > 1 and interactive:
            return prompt_select_port(
                hits,
                header="Multiple devices match this config file — choose target:",
            ).device

    # Sticky selection
    if state.selected:
        sticky = match_selected(state.selected, cands)
        if sticky:
            return sticky.device

    if len(cands) == 1:
        return cands[0].device

    if len(cands) > 1:
        if interactive:
            default_idx = None
            if state.selected:
                sticky = match_selected(state.selected, cands)
                if sticky and sticky in cands:
                    default_idx = cands.index(sticky)
            chosen = prompt_select_port(cands, default_index=default_idx)
            return chosen.device
        lines = "\n".join(
            f"  {p.device}  {p.product or p.description}  sn={p.serial_number or '?'}"
            for p in cands
        )
        raise RuntimeError(
            "Multiple Betaflight flight controllers connected — pick one:\n"
            f"{lines}\n"
            "Use e.g.  bfctl status --port STM32G473\n"
            "       or  bfctl select   (sticky default)\n"
            "       or  bfctl status --port /dev/cu.usbmodem…"
        )

    found = auto_detect_port()
    if found is None:
        raise RuntimeError(
            "No flight controller serial port found. "
            "Plug in the FC over USB or pass --port /dev/cu.…"
        )
    return found.device


def port_info_for_device(device: str) -> PortInfo | None:
    for p in list_serial_ports():
        if p.device == device:
            return p
    return None
