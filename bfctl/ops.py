"""High-level Betaflight operations built on the CLI session."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bfctl.session import (
    BetaflightSession,
    CliError,
    CommandResult,
    ExpectedDisconnect,
    filter_cli_script_lines,
    is_reboot_command,
)
from bfctl.store import load_config, save_config
from bfctl.verify import (
    ChangePreview,
    CompareReport,
    fetch_live_dump_and_diff,
    preview_changes,
    reconnect_and_verify,
    verify_against_file,
)

if TYPE_CHECKING:
    from bfctl.ports import PortInfo

# Common feature names (not exhaustive; `feature` without args lists live ones).
KNOWN_FEATURES = (
    "RX_PPM",
    "INFLIGHT_ACC_CAL",
    "RX_SERIAL",
    "MOTOR_STOP",
    "SERVO_TILT",
    "SOFTSERIAL",
    "GPS",
    "SONAR",
    "TELEMETRY",
    "3D",
    "RX_PARALLEL_PWM",
    "RX_MSP",
    "RSSI_ADC",
    "LED_STRIP",
    "DISPLAY",
    "OSD",
    "CHANNEL_FORWARDING",
    "TRANSPONDER",
    "AIRMODE",
    "RX_SPI",
    "ESC_SENSOR",
    "ANTI_GRAVITY",
    "DYNAMIC_FILTER",
)

# Tokens that appear in CLI error / help text — never treat as build options.
_BUILD_OPTION_NOISE = frozenset(
    {
        "ERROR",
        "UNKNOWN",
        "COMMAND",
        "TRY",
        "HELP",
        "INVALID",
        "CLI",
        "MODE",
        "ENTERING",
        "TYPE",
        "EXIT",
        "SAVE",
        "CPU",
        "MCU",
        "MSP",
        "API",
        "GYRO",
        "ACC",
        "BARO",
        "MAG",
        "OSD",
        "USB",
        "VCP",
        "SPI",
        "I2C",
    }
)

_OPTION_TOKEN_RE = re.compile(
    r"\b(?:USE_[A-Z0-9_]+|SERIALRX_[A-Z0-9_]+|TELEMETRY_[A-Z0-9_]+|"
    r"OSD_(?:SD|HD)|CLOUD_BUILD|DSHOT|GPS|VTX|LED_STRIP(?:_64)?|"
    r"SOFTSERIAL|ACRO_TRAINER|WING|RACE_PRO|SERVOS|PINIO|MAG)\b"
)


@dataclass
class BoardIdentity:
    version_line: str
    status_text: str
    board_name: str | None = None
    manufacturer: str | None = None
    firmware: str | None = None
    target: str | None = None
    firmware_version: str | None = None
    build_options: list[str] | None = None

    @property
    def display_name(self) -> str:
        """Best human/filename label for this FC (e.g. TUNERCF405)."""
        return self.board_name or self.target or "fc"


@dataclass
class DumpMetadata:
    """Identity hints parsed from a local dump/diff file."""

    version_line: str | None = None
    firmware: str | None = None
    firmware_version: str | None = None
    board_name: str | None = None
    manufacturer: str | None = None
    target: str | None = None
    kind: str | None = None
    # Device identity tags written by bfctl pull (for multi-FC targeting).
    usb_serial: str | None = None
    usb_product: str | None = None
    device_id: str | None = None  # stable tag: prefers usb_serial

    def target_hints(self) -> dict[str, str | None]:
        return {
            "usb_serial": self.usb_serial or self.device_id,
            "usb_product": self.usb_product,
            "board_name": self.board_name,
        }


@dataclass
class ValidationIssue:
    level: str  # "error" | "warning" | "info"
    code: str
    message: str


@dataclass
class ValidationReport:
    dump: DumpMetadata
    live: BoardIdentity | None
    issues: list[ValidationIssue]

    @property
    def ok(self) -> bool:
        return not any(i.level == "error" for i in self.issues)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "warning"]

    def render(self) -> str:
        return "\n".join(f"  [{issue.level.upper()}] {issue.message}" for issue in self.issues)


@dataclass
class PushResult:
    results: list[CommandResult]
    validation: ValidationReport | None = None
    rebooted: bool = False
    apply_errors: list[CommandResult] | None = None


def _parse_version(text: str) -> dict[str, str | None]:
    """Best-effort parse of `version` / banner output."""
    info: dict[str, str | None] = {
        "firmware": None,
        "target": None,
        "board_name": None,
        "manufacturer": None,
        "version_line": None,
        "firmware_version": None,
    }
    for line in text.splitlines():
        s = line.strip().lstrip("#").strip()
        if not s:
            continue
        # e.g. Betaflight / STM32F405 (C405) 4.5.1 ...
        # or    Betaflight / TUNERCF405 4.5.0 ...
        # or    Betaflight / TUNERCF405 2025.12.0 ...
        m = re.search(
            r"(Betaflight|INAV|Cleanflight)\s*/\s*(\S+)(?:\s+\(([^)]+)\))?"
            r"(?:\s+(\d{4}\.\d{1,2}(?:\.\d+)?(?:-[\w.]+)?|\d+\.\d+(?:\.\d+)?(?:-[\w.]+)?))?",
            s,
            re.I,
        )
        if m:
            info["firmware"] = m.group(1)
            info["target"] = m.group(2)
            info["firmware_version"] = m.group(4)
            # Parenthetical short code is often MCU family (C405), not board name.
            # Prefer the token after '/' when it does not look like STM32*/AT32*.
            after_slash = m.group(2)
            if not re.match(r"(?i)(STM32|AT32|APM32|GD32)", after_slash):
                info["board_name"] = after_slash
            info["version_line"] = s
            # Optional "CONFIG: BOARDNAME" suffix seen on some builds.
            cfg = re.search(r"\bCONFIG:\s*(\S+)", s, re.I)
            if cfg:
                info["board_name"] = cfg.group(1)
            # Some banners put the version later; try a freestanding match.
            if not info["firmware_version"]:
                vm = re.search(
                    r"\b(\d{4}\.\d{1,2}(?:\.\d+)?(?:-[\w.]+)?|\d+\.\d+\.\d+(?:-[\w.]+)?)\b",
                    s,
                )
                if vm:
                    info["firmware_version"] = vm.group(1)
            break
    return info


def parse_version_tuple(version: str | None) -> tuple[int, ...] | None:
    """Parse '4.5.1', '2025.12', or '2026.6.0-alpha' into a comparable int tuple."""
    if not version:
        return None
    # Strip prerelease suffix for numeric compare.
    base = version.strip().split("-", 1)[0]
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", base)
    if not m:
        return None
    parts = [int(p) for p in m.groups() if p is not None]
    return tuple(parts) if parts else None


def parse_dump_metadata(text: str) -> DumpMetadata:
    """Extract identity from a bfctl or stock Betaflight dump/diff file."""
    meta = DumpMetadata()
    # bfctl headers first: "# board_name: X" / "# version: ..."
    for line in text.splitlines()[:80]:
        s = line.strip()
        if not s.startswith("#"):
            # Still scan a bit of body for board_name lines.
            if re.match(r"board_name\s+\S+", s, re.I):
                meta.board_name = s.split(None, 1)[1]
            elif re.match(r"manufacturer_id\s+\S+", s, re.I):
                meta.manufacturer = s.split(None, 1)[1]
            continue
        body = s.lstrip("#").strip()
        if body.lower().startswith("kind:"):
            meta.kind = body.split(":", 1)[1].strip()
        elif body.lower().startswith("board_name:"):
            meta.board_name = body.split(":", 1)[1].strip() or meta.board_name
        elif body.lower().startswith("board:"):
            # May be "board: manufacturer_id: X, board_name: Y"
            b, m = _parse_board_fields(body)
            if b:
                meta.board_name = b
            if m:
                meta.manufacturer = m
            elif "," not in body:
                # Simple "board: NAME"
                meta.board_name = body.split(":", 1)[1].strip() or meta.board_name
        elif body.lower().startswith("manufacturer:"):
            meta.manufacturer = body.split(":", 1)[1].strip() or meta.manufacturer
        elif body.lower().startswith("usb_serial:"):
            meta.usb_serial = body.split(":", 1)[1].strip() or meta.usb_serial
        elif body.lower().startswith("usb_product:"):
            meta.usb_product = body.split(":", 1)[1].strip() or meta.usb_product
        elif body.lower().startswith("device_id:"):
            meta.device_id = body.split(":", 1)[1].strip() or meta.device_id
        elif body.lower().startswith("target:"):
            meta.target = body.split(":", 1)[1].strip() or meta.target
        elif body.lower().startswith("version:"):
            # May be a full version line stored by bfctl pull.
            ver_body = body.split(":", 1)[1].strip()
            parsed = _parse_version(ver_body)
            if parsed.get("version_line") or parsed.get("firmware_version"):
                meta.version_line = parsed.get("version_line") or ver_body
                meta.firmware = parsed.get("firmware") or meta.firmware
                meta.firmware_version = parsed.get("firmware_version") or meta.firmware_version
                meta.target = parsed.get("target") or meta.target
                meta.board_name = parsed.get("board_name") or meta.board_name
            elif ver_body:
                meta.version_line = meta.version_line or ver_body
                # Bare "4.5.1"
                if re.match(r"^\d+", ver_body):
                    meta.firmware_version = ver_body.split()[0]

    # Stock dump comments: "# Betaflight / BOARD 4.5.1 ..."
    parsed = _parse_version(text)
    if parsed.get("firmware"):
        meta.firmware = meta.firmware or parsed.get("firmware")
        meta.firmware_version = meta.firmware_version or parsed.get("firmware_version")
        meta.target = meta.target or parsed.get("target")
        meta.board_name = meta.board_name or parsed.get("board_name")
        meta.version_line = meta.version_line or parsed.get("version_line")

    board, mfr = _parse_board_fields(text)
    meta.board_name = meta.board_name or board
    meta.manufacturer = meta.manufacturer or mfr
    if not meta.device_id:
        meta.device_id = meta.usb_serial or meta.board_name
    return meta


def validate_push(
    dump_text: str,
    live: BoardIdentity,
) -> ValidationReport:
    """Check dump vs live FC before applying.

    This is metadata-level safety (firmware family/version, board name), not a
    full CLI schema validator. Betaflight still accepts/rejects individual
    ``set`` lines at apply time; unknown settings can be skipped with errors.
    Cross-version dumps remain unsafe even when names match.
    """
    dump = parse_dump_metadata(dump_text)
    issues: list[ValidationIssue] = []

    if not dump.firmware_version and not dump.version_line:
        issues.append(
            ValidationIssue(
                "warning",
                "missing_version",
                "Dump has no firmware version metadata. Prefer files from "
                "`bfctl pull` (or a stock dump that includes a # Betaflight / … line).",
            )
        )

    if dump.firmware and live.firmware:
        if dump.firmware.lower() != live.firmware.lower():
            issues.append(
                ValidationIssue(
                    "error",
                    "firmware_family",
                    f"Firmware family mismatch: dump={dump.firmware} live={live.firmware}",
                )
            )
    elif not dump.firmware:
        issues.append(
            ValidationIssue(
                "warning",
                "missing_family",
                "Could not detect firmware family (Betaflight/INAV/…) in dump header.",
            )
        )

    dump_ver = parse_version_tuple(dump.firmware_version)
    live_ver = parse_version_tuple(live.firmware_version)
    if dump_ver and live_ver:
        # Compare major.minor (and year.month for calendar versions).
        if dump_ver[0] != live_ver[0]:
            issues.append(
                ValidationIssue(
                    "error",
                    "version_major",
                    f"Firmware major version mismatch: dump={dump.firmware_version} "
                    f"live={live.firmware_version}. Never push across major versions.",
                )
            )
        elif len(dump_ver) > 1 and len(live_ver) > 1 and dump_ver[1] != live_ver[1]:
            issues.append(
                ValidationIssue(
                    "error",
                    "version_minor",
                    f"Firmware minor version mismatch: dump={dump.firmware_version} "
                    f"live={live.firmware_version}. CLI keys/ranges often change; "
                    "use --force only if you accept risk.",
                )
            )
        elif dump_ver != live_ver:
            issues.append(
                ValidationIssue(
                    "warning",
                    "version_patch",
                    f"Firmware patch differs: dump={dump.firmware_version} "
                    f"live={live.firmware_version}. Usually OK within the same minor.",
                )
            )
        else:
            issues.append(
                ValidationIssue(
                    "info",
                    "version_match",
                    f"Firmware version matches ({live.firmware_version}).",
                )
            )
    elif dump.firmware_version and not live.firmware_version:
        issues.append(
            ValidationIssue(
                "warning",
                "live_version_unknown",
                f"Dump version is {dump.firmware_version} but live version could not be parsed.",
            )
        )

    if dump.board_name and live.board_name:
        if dump.board_name.upper() != live.board_name.upper():
            issues.append(
                ValidationIssue(
                    "error",
                    "board_name",
                    f"Board name mismatch: dump={dump.board_name} live={live.board_name}. "
                    "This dump is probably from a different FC.",
                )
            )
        else:
            issues.append(
                ValidationIssue(
                    "info",
                    "board_match",
                    f"Board name matches ({live.board_name}).",
                )
            )
    elif not dump.board_name:
        issues.append(
            ValidationIssue(
                "warning",
                "missing_board",
                "Dump has no board_name; cannot verify this is the same FC.",
            )
        )

    if dump.manufacturer and live.manufacturer:
        if dump.manufacturer.upper() != live.manufacturer.upper():
            issues.append(
                ValidationIssue(
                    "warning",
                    "manufacturer",
                    f"Manufacturer id differs: dump={dump.manufacturer} "
                    f"live={live.manufacturer}.",
                )
            )

    issues.append(
        ValidationIssue(
            "info",
            "schema_limit",
            "Validation is identity-level only (version/board). Individual CLI "
            "settings are not schema-checked; the FC will report errors for "
            "unknown/invalid lines during apply.",
        )
    )

    return ValidationReport(dump=dump, live=live, issues=issues)


def _parse_get_value(result: CommandResult) -> str | None:
    """Parse `get board_name` style output → current value."""
    if result.is_error:
        return None
    # Typical: "board_name = TUNERCF405" plus optional allowed-values lines.
    for line in result.output.splitlines():
        m = re.match(r"^[A-Za-z0-9_]+\s*=\s*(\S+)", line.strip())
        if m:
            val = m.group(1).strip()
            if re.match(r"^[A-Za-z0-9_-]+$", val):
                return val
    return None


def _parse_board_fields(text: str) -> tuple[str | None, str | None]:
    """Extract board name / manufacturer id from status or dump-like text."""
    board: str | None = None
    mfr: str | None = None
    for line in text.splitlines():
        s = line.strip().lstrip("#").strip()
        # BF version line style:
        #   board: manufacturer_id: BEFH, board_name: BETAFPVG473_V2
        m = re.search(r"\bboard_name\s*[:=]\s*(\S+)", s, re.I)
        if m:
            board = m.group(1).rstrip(",")
        m = re.search(r"\bmanufacturer_id\s*[:=]\s*(\S+)", s, re.I)
        if m:
            mfr = m.group(1).rstrip(",")
        # "Board name: TUNERCF405" (avoid matching bare "board: manufacturer_id…")
        m = re.search(r"\bboard\s*name\s*[:=]\s*(\S+)", s, re.I)
        if m:
            board = m.group(1).rstrip(",")
        # CLI dump style: "board_name TUNERCF405"
        m = re.match(r"board_name\s+(\S+)\s*$", s, re.I)
        if m:
            board = m.group(1)
        m = re.match(r"manufacturer_id\s+(\S+)\s*$", s, re.I)
        if m:
            mfr = m.group(1)
    return board, mfr


def _parse_build_options(result: CommandResult) -> list[str]:
    """Extract real build-option tokens; ignore CLI errors and noise words."""
    if not result.output or result.is_error:
        return []

    text = result.output
    options: list[str] = []
    # Explicit "Build options: A, B, C" lines only.
    for line in text.splitlines():
        if re.search(r"build\s*options?\s*:", line, re.I):
            _, _, rest = line.partition(":")
            for p in re.split(r"[\s,;]+", rest.strip()):
                p = p.strip()
                if p and p not in _BUILD_OPTION_NOISE and re.match(r"^[A-Z][A-Z0-9_]+$", p):
                    options.append(p)

    # Known option-shaped tokens anywhere in non-error output.
    for tok in _OPTION_TOKEN_RE.findall(text):
        if tok not in _BUILD_OPTION_NOISE:
            options.append(tok)

    seen: set[str] = set()
    out: list[str] = []
    for o in options:
        if o not in seen:
            seen.add(o)
            out.append(o)
    return out


def identify(session: BetaflightSession) -> BoardIdentity:
    session.ensure_cli()
    ver = session.command("version")
    status = session.command("status")
    combined = ver.output + "\n" + status.output
    parsed = _parse_version(combined)

    board = parsed.get("board_name")
    mfr = parsed.get("manufacturer")
    # version often has: "# board: manufacturer_id: X, board_name: Y"
    # status may also expose names — scan both.
    meta_board, meta_mfr = _parse_board_fields(combined)
    if meta_board:
        board = meta_board
    if meta_mfr:
        mfr = meta_mfr

    # Authoritative when present: CLI variable set by config / manufacturer.
    try:
        bn = session.command("get board_name", timeout=5.0)
        got = _parse_get_value(bn)
        if got:
            board = got
    except Exception:
        pass
    try:
        mid = session.command("get manufacturer_id", timeout=5.0)
        got = _parse_get_value(mid)
        if got:
            mfr = got
    except Exception:
        pass

    # Only parse options from status (never scrape unknown-command errors).
    options = _parse_build_options(status)

    version_line = parsed.get("version_line")
    if not version_line and ver.output:
        version_line = ver.output.splitlines()[0]

    return BoardIdentity(
        version_line=version_line or "",
        status_text=status.output,
        board_name=board if isinstance(board, str) else None,
        manufacturer=mfr if isinstance(mfr, str) else None,
        firmware=parsed.get("firmware") if isinstance(parsed.get("firmware"), str) else None,
        target=parsed.get("target") if isinstance(parsed.get("target"), str) else None,
        firmware_version=(
            parsed.get("firmware_version")
            if isinstance(parsed.get("firmware_version"), str)
            else None
        ),
        build_options=options or None,
    )


def pull_config(
    session: BetaflightSession,
    *,
    mode: str = "diff",
    name: str | None = None,
    stamped: bool = False,
    directory: Path | None = None,
    usb: "PortInfo | None" = None,
    identity: BoardIdentity | None = None,
) -> Path:
    """Read config from FC and save locally.

    mode:
      - 'diff' -> `diff all`  (preferred backup)
      - 'dump' -> `dump all`

    Default filename is ``{BOARD}.txt`` (e.g. ``TUNERCF405.txt``) from the
    FC board name (``get board_name`` / status). Pass ``name`` to override, or
    ``stamped=True`` for ``{BOARD}-{mode}-{timestamp}.txt``.

    Pass *usb* (the USB descriptor for ``session``'s port) to tag the saved
    file for multi-drone targeting on a later push — device discovery is the
    caller's job, not this module's. Pass *identity* if the caller already
    called ``identify(session)``, to skip a redundant round-trip to the FC.
    """
    mode = mode.lower().strip()
    if mode not in {"diff", "dump"}:
        raise ValueError("mode must be 'diff' or 'dump'")

    if identity is None:
        identity = identify(session)
    cmd = "diff all" if mode == "diff" else "dump all"
    result = session.command(cmd, timeout=90.0)

    board = identity.display_name
    usb_serial = usb.serial_number if usb else None
    usb_product = (usb.product or usb.description) if usb else None
    device_id = usb_serial or identity.board_name or board

    path = save_config(
        result.output,
        name=name,
        board=board,
        kind=mode,
        stamped=stamped and name is None,
        directory=directory,
        header_extra={
            "port": session.port,
            "version": identity.version_line or "",
            "firmware_version": identity.firmware_version or "",
            "board_name": identity.board_name or "",
            "target": identity.target or "",
            "manufacturer": identity.manufacturer or "",
            "usb_serial": usb_serial or "",
            "usb_product": usb_product or "",
            "device_id": device_id or "",
        },
    )
    return path


def _script_lines(text: str) -> list[str]:
    lines = filter_cli_script_lines(text)
    return [
        ln
        for ln in lines
        if ln.lower()
        not in {
            "save",
            "save noreboot",
            "exit",
            "exit noreboot",
            "defaults",
            "defaults nosave",
            "batch start",
            "batch end",
        }
    ]


def push_config(
    session: BetaflightSession | None,
    path: Path | str,
    *,
    defaults_first: bool = False,
    save: bool = True,
    no_reboot: bool = False,
    dry_run: bool = False,
    validation: ValidationReport | None = None,
) -> PushResult:
    """Write a local dump/diff file back to the FC via CLI.

    Uses ``batch start`` / ``batch end`` when available for faster paste.

    On a normal push, the final ``save`` command is sent by bfctl; **the flight
    controller itself reboots** after writing EEPROM (that is Betaflight's
    behavior, not a separate bfctl reboot step). USB disconnect right after
    save is expected and treated as success.

    Prefer ``save noreboot`` via ``no_reboot=True`` when the firmware supports
    it (BF 2025.12+); otherwise falls back to ``save``.
    """
    text = load_config(path)
    lines = _script_lines(text)

    save_cmd = "save noreboot" if (save and no_reboot) else ("save" if save else None)

    planned: list[str] = []
    if defaults_first:
        planned.append("defaults nosave")
    planned.append("batch start")
    planned.extend(lines)
    planned.append("batch end")
    if save_cmd:
        planned.append(save_cmd)

    if dry_run:
        return PushResult(
            results=[
                CommandResult(command=ln, output="(dry-run)", raw=b"") for ln in planned
            ],
            validation=validation,
            rebooted=bool(save_cmd and save_cmd == "save"),
        )

    if session is None:
        raise ValueError("session is required unless dry_run=True")

    session.ensure_cli()
    results: list[CommandResult] = []
    rebooted = False

    if defaults_first:
        results.append(session.command("defaults nosave", timeout=10.0))
        # defaults nosave keeps CLI alive on modern BF; re-enter if needed.
        if not session.expect_disconnect:
            session.enter_cli(force=True)

    # Prefer batch mode.
    use_batch = True
    batch_start = session.command("batch start", timeout=5.0)
    results.append(batch_start)
    if batch_start.is_unknown:
        use_batch = False

    for ln in lines:
        if session.expect_disconnect:
            break
        results.append(session.command(ln, timeout=15.0, idle_s=0.15))

    if use_batch and not session.expect_disconnect:
        results.append(session.command("batch end", timeout=10.0))

    if save_cmd and not session.expect_disconnect:
        result = session.command(save_cmd, timeout=10.0)
        results.append(result)
        # If noreboot was rejected, fall back to classic save (reboots).
        if (
            no_reboot
            and save_cmd == "save noreboot"
            and result.is_unknown
            and not session.expect_disconnect
        ):
            result = session.command("save", timeout=10.0)
            results.append(result)
        rebooted = result.disconnected or is_reboot_command(result.command)

    apply_errors = [r for r in results if r.is_error]
    return PushResult(
        results=results,
        validation=validation,
        rebooted=rebooted,
        apply_errors=apply_errors,
    )


@dataclass
class PushOptions:
    defaults_first: bool = False
    save: bool = True
    no_reboot: bool = False
    force: bool = False
    no_preview: bool = False
    max_show: int = 0
    do_verify: bool = False
    verify_timeout_s: float = 90.0
    verify_mode: str = "dump"
    backup: bool = True
    backup_dir: Path | None = None


@dataclass
class PushOutcome:
    validation: ValidationReport | None = None
    blocked: bool = False
    aborted: bool = False
    disconnected_early: bool = False
    preview: ChangePreview | None = None
    backup_path: Path | None = None
    push_result: PushResult | None = None
    verify_report: CompareReport | None = None
    verify_device: str | None = None
    exit_code: int = 0


def execute_push(
    session: BetaflightSession,
    path: Path | str,
    options: PushOptions,
    *,
    text: str | None = None,
    preferred_port: str | None = None,
    serial_number: str | None = None,
    backup_usb: "PortInfo | None" = None,
    confirm: Callable[[ValidationReport, ChangePreview | None], bool] = lambda r, p: True,
    progress: Callable[[str], None] = lambda msg: None,
    reconnect_progress: Callable[[str], None] | None = None,
) -> PushOutcome:
    """Own the connect-through-verify push workflow.

    *session* must already be open on the target port; device targeting
    (resolving which port/board to talk to) is the caller's job. Pass
    *text* if the caller already loaded the file, to avoid reading it twice.

    Unless ``options.backup`` is False, this pulls and saves the FC's
    current live config (a full ``dump all``) before applying anything —
    the same file `bfctl pull --mode dump --timestamp` would produce — so a
    bad push is always one `bfctl push <backup>` away from undone. Pass
    *backup_usb* (the USB descriptor for ``session``'s port) to tag it the
    same way a manual pull would.

    When ``options.do_verify`` is set: if the push rebooted the FC (or the
    session disconnected before a result was known), this waits for the FC
    to re-enumerate on USB via ``reconnect_and_verify`` — noisy "waiting for
    FC…" polling goes to *reconnect_progress* (defaults to *progress*) so
    callers can route it away from primary output. Otherwise (e.g.
    ``--no-reboot``, link never dropped) it just reopens the same port
    directly, without waiting for USB re-enumeration.
    """
    if text is None:
        text = load_config(path)
    if reconnect_progress is None:
        reconnect_progress = progress
    report: ValidationReport | None = None
    preview: ChangePreview | None = None
    push_result: PushResult | None = None
    backup_path: Path | None = None
    disconnected_early = False

    try:
        live = identify(session)
        report = validate_push(text, live)
        progress(
            "Compatibility check:\n"
            f"  live:  board={live.board_name or '?'}  "
            f"{live.firmware or '?'} {live.firmware_version or ''}  "
            f"({live.version_line or 'no version line'})\n"
            f"  dump:  board={report.dump.board_name or '?'}  "
            f"{report.dump.firmware or '?'} {report.dump.firmware_version or ''}  "
            f"({report.dump.version_line or 'no version line'})"
        )
        progress(report.render())

        if not report.ok and not options.force:
            return PushOutcome(validation=report, blocked=True, exit_code=3)

        if not options.no_preview:
            progress("Reading live config for change preview (dump + diff)…")
            live_dump, live_diff = fetch_live_dump_and_diff(session)
            preview = preview_changes(text, live_dump, live_presence_text=live_diff)
            progress(preview.render(max_show=options.max_show))

        if not confirm(report, preview):
            return PushOutcome(
                validation=report, preview=preview, aborted=True, exit_code=1
            )

        if options.backup:
            progress("\nBacking up current live config before applying…")
            backup_path = pull_config(
                session,
                mode="dump",
                stamped=True,
                usb=backup_usb,
                identity=live,
                directory=options.backup_dir,
            )
            progress(f"Backup saved: {backup_path}")

        push_result = push_config(
            session,
            path,
            defaults_first=options.defaults_first,
            save=options.save,
            no_reboot=options.no_reboot,
            validation=report,
        )
    except ExpectedDisconnect:
        disconnected_early = True
        progress("FC disconnected after save (expected reboot).")
    except CliError as exc:
        if options.save and "disconnect" in str(exc).lower():
            disconnected_early = True
            progress(f"FC disconnected after save (expected reboot): {exc}")
        else:
            raise

    if push_result is None:
        outcome = PushOutcome(
            validation=report,
            preview=preview,
            backup_path=backup_path,
            disconnected_early=disconnected_early,
            exit_code=0,
        )
    else:
        lines = [f"\nSent {len(push_result.results)} command(s)."]
        apply_errors = push_result.apply_errors or []
        if apply_errors:
            lines.append(f"{len(apply_errors)} apply error response(s) from the FC:")
            for r in apply_errors[:20]:
                lines.append(f"  > {r.command}")
                lines.append(f"    {r.output.replace(chr(10), ' ')[:200]}")
        if not options.save:
            lines.append("Applied without save (not written to flash).")
        elif push_result.rebooted:
            lines.append(
                "Saved. FC rebooted itself after `save` — USB drop is normal, "
                "not a bfctl failure."
            )
        else:
            lines.append("Saved without reboot (`save noreboot`).")
        progress("\n".join(lines))

        outcome = PushOutcome(
            validation=report,
            preview=preview,
            backup_path=backup_path,
            push_result=push_result,
            exit_code=2 if apply_errors else 0,
        )

    if options.do_verify:
        if push_result is not None and not options.save:
            progress(
                "\nNote: verifying without save checks RAM only "
                "(settings not written to flash)."
            )
        progress("\n--- verify ---")
        wait_for_reconnect = push_result is None or bool(push_result.rebooted)
        target_port = preferred_port or session.port
        session.close()

        if wait_for_reconnect:
            port_info, verify_report = reconnect_and_verify(
                path,
                preferred_port=target_port,
                serial_number=serial_number,
                baud=session.baud,
                timeout_s=options.verify_timeout_s,
                live_mode=options.verify_mode,
                progress=reconnect_progress,
                smart_profiles=True,
            )
            verify_device = port_info.device
        else:
            fresh = BetaflightSession(target_port, baud=session.baud)
            with fresh as fs:
                fs.enter_cli()
                verify_report = verify_against_file(
                    fs, path, live_mode=options.verify_mode, smart_profiles=True
                )
            verify_device = fresh.port

        progress(f"Reconnected on {verify_device}")
        progress(verify_report.render(max_show=options.max_show))
        outcome.verify_report = verify_report
        outcome.verify_device = verify_device
        if not verify_report.ok:
            outcome.exit_code = 4 if outcome.exit_code == 0 else outcome.exit_code

    return outcome


def list_features(session: BetaflightSession) -> str:
    return session.command("feature").output


def set_feature(session: BetaflightSession, name: str, *, enable: bool, save: bool = False) -> str:
    name = name.strip().upper().lstrip("+-")
    cmd = f"feature {name}" if enable else f"feature -{name}"
    out = session.command(cmd).output
    if save:
        session.command("save")
    return out


def get_var(session: BetaflightSession, name: str) -> str:
    return session.command(f"get {name}").output


def set_var(session: BetaflightSession, assignment: str, *, save: bool = False) -> str:
    """assignment like 'p_roll=45' or already 'set p_roll = 45'."""
    assignment = assignment.strip()
    if assignment.lower().startswith("set "):
        cmd = assignment
    else:
        if "=" not in assignment:
            raise ValueError("Expected name=value")
        name, _, value = assignment.partition("=")
        cmd = f"set {name.strip()} = {value.strip()}"
    out = session.command(cmd).output
    if save:
        session.command("save")
    return out
