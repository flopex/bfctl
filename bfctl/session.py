"""Serial session that speaks Betaflight CLI text protocol.

Protocol notes:
  - Open USB VCP at 115200 (default MSP baud on USB is effectively unlimited;
    115200 is the conventional CLI baud and works for virtually all boards).
  - Send '#' to enter CLI mode.
  - Commands are newline-terminated; the FC replies then shows a '# ' prompt.
  - 'save' / 'exit' reboot the board (unless noreboot variants are used).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Iterable

import serial

DEFAULT_BAUD = 115200
# CLI ends multi-line replies with a prompt like "# " (sometimes bare "#").
_PROMPT_RE = re.compile(rb"(?:^|\r?\n)#\s?$")
_ENTER_MARKERS = (
    b"Entering CLI Mode",
    b"CLI mode",
    b"# ",
)


class CliError(RuntimeError):
    """Raised when the CLI session cannot complete a command."""


class ExpectedDisconnect(CliError):
    """FC dropped the serial link after save/reboot — usually success, not failure."""


def _is_serial_disconnect(exc: BaseException) -> bool:
    """True when the OS/serial stack reports the USB CDC device vanished."""
    if isinstance(exc, ExpectedDisconnect):
        return True
    msg = str(exc).lower()
    needles = (
        "device not configured",
        "device disconnected",
        "input/output error",
        "errno 6",
        "errno 5",
        "errno 19",  # ENODEV
        "no such file",
        "port is closed",
        "handle is invalid",
        "clearcommerror failed",
        "returned no data",
        "access is denied",
    )
    return any(n in msg for n in needles)


@dataclass
class CommandResult:
    command: str
    output: str
    raw: bytes
    # True when the FC is expected to have rebooted / dropped USB after this cmd.
    disconnected: bool = False

    @property
    def is_error(self) -> bool:
        """True when the FC's reply looks like a CLI error response."""
        if self.disconnected:
            return False
        lower = self.output.lower()
        if not lower.strip():
            return False
        return any(
            token in lower
            for token in ("###error", "error:", "invalid", "unknown command", "unknown setting")
        )

    @property
    def is_unknown(self) -> bool:
        """True when the FC doesn't recognize this command/subcommand at all."""
        lower = self.output.lower()
        return "unknown" in lower or "invalid" in lower


# CLI commands that reboot or tear down the USB link on the FC side.
_REBOOT_COMMANDS = frozenset(
    {
        "save",
        "defaults",
        "bl",
        "reboot",
        "exit",
        "msc",
    }
)


def is_reboot_command(cmd: str) -> bool:
    lower = cmd.strip().lower()
    head = lower.split(None, 1)[0] if lower else ""
    if head in _REBOOT_COMMANDS:
        # save noreboot / exit noreboot / defaults nosave keep the link.
        if "noreboot" in lower or lower.endswith(" nosave") or " nosave" in lower:
            return False
        return True
    return False


class BetaflightSession:
    """Low-level Betaflight CLI over a serial port."""

    def __init__(
        self,
        port: str,
        *,
        baud: int = DEFAULT_BAUD,
        timeout: float = 0.1,
    ) -> None:
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self._ser: serial.Serial | None = None
        self._in_cli = False
        # After save/exit the FC reboots; further I/O is expected to fail.
        self.expect_disconnect = False

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        if self._ser and self._ser.is_open:
            return
        try:
            self._ser = serial.Serial(
                port=self.port,
                baudrate=self.baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=self.timeout,
                write_timeout=2.0,
                # DTR/RTS can reboot some FCs; leave them as-is after open.
                dsrdtr=False,
                rtscts=False,
            )
        except serial.SerialException as exc:
            msg = str(exc)
            if "Resource busy" in msg or "Errno 16" in msg or "Access is denied" in msg:
                raise CliError(
                    f"Port {self.port} is busy — disconnect Betaflight Configurator "
                    f"(or any other app using the FC USB port) and try again.\n({exc})"
                ) from exc
            raise CliError(f"Could not open {self.port}: {exc}") from exc
        # Give USB CDC a moment after open.
        time.sleep(0.15)
        self._ser.reset_input_buffer()
        self._ser.reset_output_buffer()
        self.expect_disconnect = False

    def close(self) -> None:
        if self._ser is not None:
            try:
                # Don't poke the port after save/reboot — link is already dying.
                if (
                    self._in_cli
                    and not self.expect_disconnect
                    and self._ser.is_open
                ):
                    try:
                        self._write_line("exit noreboot")
                        time.sleep(0.2)
                    except Exception:
                        pass
            finally:
                try:
                    if self._ser.is_open:
                        self._ser.close()
                except Exception:
                    pass
                self._ser = None
                self._in_cli = False

    def __enter__(self) -> BetaflightSession:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- internals ---------------------------------------------------------

    @property
    def ser(self) -> serial.Serial:
        if self._ser is None or not self._ser.is_open:
            raise CliError(f"Serial port {self.port} is not open")
        return self._ser

    def _write_raw(self, data: bytes) -> None:
        self.ser.write(data)
        self.ser.flush()

    def _write_line(self, line: str) -> None:
        payload = line if line.endswith("\n") else line + "\n"
        self._write_raw(payload.encode("utf-8", errors="replace"))

    def _read_until_idle(
        self,
        *,
        idle_s: float = 0.25,
        overall_s: float = 30.0,
        stop_on_prompt: bool = True,
        require_prompt: bool = False,
    ) -> bytes:
        """Read serial data until CLI prompt and/or idle gap.

        Long commands (``dump all`` / ``diff all``) can pause mid-stream on the
        FC. If *require_prompt* is True, a quiet gap alone will **not** end the
        read — we wait for the ``# `` prompt (or overall timeout). That avoids
        truncating multi-kilobyte dumps and then treating half the config as
        "missing" in verify.
        """
        deadline = time.monotonic() + overall_s
        buf = bytearray()
        last_data = time.monotonic()

        while time.monotonic() < deadline:
            waiting = self.ser.in_waiting
            chunk = self.ser.read(waiting or 1)
            if chunk:
                buf.extend(chunk)
                last_data = time.monotonic()
                if stop_on_prompt and _PROMPT_RE.search(bytes(buf)):
                    # Drain any trailing bytes still in flight after the prompt.
                    time.sleep(0.08)
                    extra = self.ser.read(self.ser.in_waiting or 0)
                    if extra:
                        buf.extend(extra)
                    # Re-check: more data may have arrived without a final prompt.
                    if not self.ser.in_waiting:
                        break
            else:
                idle = buf and (time.monotonic() - last_data) >= idle_s
                if idle:
                    if require_prompt and not _PROMPT_RE.search(bytes(buf)):
                        # FC paused mid-dump — keep waiting for the real prompt.
                        time.sleep(0.02)
                        continue
                    break
                time.sleep(0.01)
        return bytes(buf)

    def _decode(self, data: bytes) -> str:
        return data.decode("utf-8", errors="replace")

    # -- CLI mode ----------------------------------------------------------

    def enter_cli(self, *, force: bool = False) -> str:
        """Enter CLI mode by sending '#'. Returns banner/output.

        Important: on many boards (incl. STM32G4 / BF 2025–2026 builds) CLI is
        entered by the bare ``#`` character. Sending ``#\\n`` can produce **no
        response at all**, so we try bare ``#`` first, then fall back.
        """
        if self._in_cli and not force:
            return ""

        self.ser.reset_input_buffer()
        # Nudge the FC: a newline can clear partial MSP framing without
        # consuming the CLI-enter hash on picky targets.
        self._write_raw(b"\r\n")
        time.sleep(0.05)
        leftover = self._read_until_idle(idle_s=0.15, overall_s=0.6, stop_on_prompt=True)
        # Already sitting in CLI from a previous session that didn't exit.
        if self._looks_like_cli(leftover):
            self._in_cli = True
            return self._decode(leftover)

        self.ser.reset_input_buffer()

        # 1) Bare '#' — required by STM32G473 / some newer VCP builds.
        self._write_raw(b"#")
        raw = self._read_until_idle(idle_s=0.35, overall_s=3.0, stop_on_prompt=True)
        text = self._decode(raw)

        if self._looks_like_cli(raw):
            self._in_cli = True
            return text

        # 2) Fall back to "#\n" (works on many older F4 boards / TUNERCF405).
        self._write_raw(b"#\n")
        raw2 = self._read_until_idle(idle_s=0.35, overall_s=3.0, stop_on_prompt=True)
        raw += raw2
        text = self._decode(raw)
        if self._looks_like_cli(raw):
            self._in_cli = True
            return text

        # 3) Probe with a harmless command in case we're already in CLI
        #    without a recognizable banner (prompt-only or noisy link).
        self._write_raw(b"\n")
        raw3 = self._read_until_idle(idle_s=0.25, overall_s=2.0, stop_on_prompt=True)
        raw += raw3
        if self._looks_like_cli(raw):
            self._in_cli = True
            return self._decode(raw)

        self._in_cli = False
        raise CliError(
            f"Could not enter CLI mode on {self.port}. "
            "Board opened but did not respond to '#'. "
            "Unplug/replug, close Configurator, or try --port explicitly.\n"
            f"Raw reply: {raw[:200]!r}"
        )

    @staticmethod
    def _looks_like_cli(raw: bytes) -> bool:
        if not raw:
            return False
        if any(m in raw for m in _ENTER_MARKERS):
            return True
        if _PROMPT_RE.search(raw):
            return True
        # Already-in-CLI echo of unknown '#' command still ends with prompt.
        text = raw.decode("utf-8", errors="replace")
        if "CLI Mode" in text or re.search(r"(?m)^#\s*$", text):
            return True
        return False

    def ensure_cli(self) -> None:
        if not self._in_cli:
            self.enter_cli()

    def command(
        self,
        cmd: str,
        *,
        timeout: float = 30.0,
        idle_s: float = 0.3,
    ) -> CommandResult:
        """Run one CLI command and return stripped output (prompt removed)."""
        self.ensure_cli()
        cmd = cmd.strip()
        if not cmd:
            raise CliError("Empty CLI command")

        reboots = is_reboot_command(cmd)
        try:
            self.ser.reset_input_buffer()
            self._write_line(cmd)
        except (serial.SerialException, OSError) as exc:
            if reboots or self.expect_disconnect or _is_serial_disconnect(exc):
                self._mark_disconnected()
                return CommandResult(
                    command=cmd,
                    output="(FC disconnected — expected after save/reboot)",
                    raw=b"",
                    disconnected=True,
                )
            raise CliError(f"Serial write failed: {exc}") from exc

        # Long-running dumps need more patience — and must not stop on a mid-stream pause.
        lower = cmd.lower()
        is_bulk = lower.startswith("dump") or lower.startswith("diff")
        if is_bulk:
            timeout = max(timeout, 180.0)
            idle_s = max(idle_s, 1.25)

        try:
            if reboots:
                # FC reboots itself on `save` / `exit` / `defaults` (not bfctl).
                # Collect a short banner if any, then treat link loss as success.
                raw = self._read_until_idle(
                    idle_s=0.4, overall_s=3.0, stop_on_prompt=False
                )
                self._mark_disconnected()
                out = self._clean_output(cmd, raw)
                if not out:
                    out = "Saving and rebooting FC…"
                return CommandResult(
                    command=cmd, output=out, raw=raw, disconnected=True
                )

            raw = self._read_until_idle(
                idle_s=idle_s,
                overall_s=timeout,
                stop_on_prompt=True,
                require_prompt=is_bulk,
            )
            text = self._clean_output(cmd, raw)
            if is_bulk and len(text) < 200:
                # Almost certainly truncated / failed — surface a clear error.
                raise CliError(
                    f"Bulk CLI command {cmd!r} returned only {len(text)} bytes "
                    f"(likely truncated). Try again; if it persists, check USB "
                    f"and that Configurator is disconnected."
                )
            return CommandResult(command=cmd, output=text, raw=raw)
        except (serial.SerialException, OSError) as exc:
            if reboots or self.expect_disconnect or _is_serial_disconnect(exc):
                self._mark_disconnected()
                return CommandResult(
                    command=cmd,
                    output="(FC disconnected — expected after save/reboot)",
                    raw=b"",
                    disconnected=True,
                )
            raise CliError(f"Serial read failed: {exc}") from exc

    def _mark_disconnected(self) -> None:
        self._in_cli = False
        self.expect_disconnect = True
        # Best-effort close of the dead handle so __exit__ is quiet.
        if self._ser is not None:
            try:
                if self._ser.is_open:
                    self._ser.close()
            except Exception:
                pass

    def _clean_output(self, cmd: str, raw: bytes) -> str:
        text = self._decode(raw)
        # Normalize newlines.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")

        # Drop echo of the command if present as first non-empty line.
        cleaned: list[str] = []
        saw_echo = False
        for line in lines:
            if not saw_echo and line.strip() == cmd:
                saw_echo = True
                continue
            cleaned.append(line)

        # Drop trailing prompt-only lines.
        while cleaned and cleaned[-1].strip() in {"", "#"}:
            cleaned.pop()
        if cleaned and cleaned[-1].strip() == "#":
            cleaned.pop()

        return "\n".join(cleaned).strip("\n")

    def commands(
        self,
        cmds: Iterable[str],
        *,
        delay_s: float = 0.02,
        stop_on_error: bool = False,
    ) -> list[CommandResult]:
        results: list[CommandResult] = []
        for cmd in cmds:
            cmd = cmd.strip()
            if not cmd or cmd.startswith("//") or cmd.startswith("# "):
                # Allow comment lines from dump files (leading '#' alone is CLI enter).
                if cmd in {"#", "# "}:
                    continue
                if cmd.startswith("#") and not cmd.startswith("# "):
                    # Lines like "# version: ..." are dump file comments — skip.
                    if any(c.isalpha() for c in cmd[1:8]):
                        continue
                if cmd.startswith("//") or not cmd:
                    continue
            result = self.command(cmd)
            results.append(result)
            if stop_on_error and result.is_error:
                break
            if delay_s:
                time.sleep(delay_s)
        return results


def filter_cli_script_lines(text: str) -> list[str]:
    """Extract executable CLI lines from a dump/diff file.

    Skips empty lines, pure comments, and the entering-CLI '#' marker.
    Keeps 'set', 'feature', 'aux', 'serial', 'profile', etc.
    """
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("//"):
            continue
        # Dump headers look like: # version, # dump master, # Betaflight ...
        if line.startswith("#"):
            # Bare '#' would re-enter CLI; skip header comments.
            continue
        if line.lower() in {"batch start", "batch end"}:
            lines.append(line)
            continue
        lines.append(line)
    return lines
