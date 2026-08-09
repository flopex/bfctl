"""Wait for FC reconnect and compare pushed config vs live dump."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bfctl.ports import PortInfo, auto_detect_port, list_serial_ports
from bfctl.session import BetaflightSession, CliError
from bfctl.store import load_config


# ---------------------------------------------------------------------------
# Wait for USB / FC to come back after reboot
# ---------------------------------------------------------------------------


def wait_for_fc(
    *,
    preferred_port: str | None = None,
    serial_number: str | None = None,
    timeout_s: float = 90.0,
    settle_s: float = 2.0,
    poll_s: float = 0.4,
    require_absent_first: bool = False,
    absent_timeout_s: float = 15.0,
    progress: Callable[[str], None] | None = None,
) -> PortInfo:
    """Block until a Betaflight USB port is back and openable.

    After ``save`` the FC reboots: the old device node vanishes briefly, then
    USB re-enumerates (path may change; serial number usually stays stable).
    """
    def log(msg: str) -> None:
        if progress:
            progress(msg)

    if require_absent_first and preferred_port:
        log(f"Waiting for {preferred_port} to drop (reboot)…")
        deadline_abs = time.monotonic() + absent_timeout_s
        while time.monotonic() < deadline_abs:
            ports = {p.device for p in list_serial_ports()}
            if preferred_port not in ports:
                log("Port dropped.")
                break
            time.sleep(poll_s)

    log("Waiting for flight controller USB…")
    deadline = time.monotonic() + timeout_s
    last_note = 0.0
    while time.monotonic() < deadline:
        candidate = _pick_candidate(
            preferred_port=preferred_port,
            serial_number=serial_number,
        )
        if candidate is not None:
            # Brief settle so CDC finishes enumerating.
            time.sleep(settle_s)
            # Re-resolve after settle (path can hop once).
            candidate = _pick_candidate(
                preferred_port=preferred_port or candidate.device,
                serial_number=serial_number or candidate.serial_number,
            ) or candidate
            if _port_openable(candidate.device):
                log(f"FC available on {candidate.device}")
                return candidate
        now = time.monotonic()
        if now - last_note >= 5.0:
            remaining = max(0, int(deadline - now))
            log(f"  still waiting… ({remaining}s left)")
            last_note = now
        time.sleep(poll_s)

    raise TimeoutError(
        f"Flight controller did not reappear within {timeout_s:.0f}s. "
        "Unplug/replug USB or pass --port explicitly."
    )


def _pick_candidate(
    *,
    preferred_port: str | None,
    serial_number: str | None,
) -> PortInfo | None:
    ports = list_serial_ports()
    if serial_number:
        sn = serial_number.strip().lower()
        for p in ports:
            if p.serial_number and p.serial_number.strip().lower() == sn:
                return p
    if preferred_port:
        for p in ports:
            if p.device == preferred_port:
                return p
    # Strong Betaflight product match
    for p in ports:
        blob = f"{p.manufacturer} {p.product} {p.description}".lower()
        if "betaflight" in blob:
            return p
    return auto_detect_port()


def _port_openable(device: str) -> bool:
    try:
        import serial

        ser = serial.Serial(device, baudrate=115200, timeout=0.2, write_timeout=1.0)
        ser.close()
        return True
    except Exception:
        return False


def port_fingerprint(port: str | None = None) -> tuple[str | None, str | None]:
    """Return (device, serial_number) for the current FC, if any."""
    if port:
        for p in list_serial_ports():
            if p.device == port:
                return p.device, p.serial_number
        return port, None
    found = auto_detect_port()
    if not found:
        return None, None
    return found.device, found.serial_number


# ---------------------------------------------------------------------------
# Parse / compare config statements
# ---------------------------------------------------------------------------

# Context scopes for Betaflight CLI dumps. A dump walks:
#   master sets → profile 0..N sets → rateprofile 0..N sets → battery_profile …
# ``set`` lines only apply to the *current* scope; we must not attach the
# previous PID profile index to rateprofile settings (and vice versa).
_SCOPE_MASTER = "master"
_SCOPE_PROFILE = "profile"
_SCOPE_RATE = "rateprofile"
_SCOPE_BATTERY = "battery_profile"

_SKIP_HEADS = frozenset(
    {
        "save",
        "exit",
        "batch",
        "defaults",
        "help",
        "version",
        "status",
        "tasks",
        "diff",
        "dump",
        "get",
        "bl",
        "reboot",
        "msc",
        # context switches handled separately:
        "profile",
        "rateprofile",
        "battery_profile",
    }
)


@dataclass(frozen=True)
class SettingKey:
    kind: str
    name: str
    # Exactly one of these is set for profile-scoped settings; all None = master.
    profile: int | None = None
    rateprofile: int | None = None
    battery_profile: int | None = None

    def scope_label(self) -> str:
        if self.kind == "select":
            return f"active {self.name}"
        if self.profile is not None:
            return f"profile {self.profile}"
        if self.rateprofile is not None:
            return f"rateprofile {self.rateprofile}"
        if self.battery_profile is not None:
            return f"battery_profile {self.battery_profile}"
        return "master"

    def label(self) -> str:
        scope = self.scope_label()
        if scope == "master":
            return f"{self.kind} {self.name}"
        return f"[{scope}] {self.kind} {self.name}"


@dataclass
class Setting:
    key: SettingKey
    value: str
    raw: str

    def display(self) -> str:
        """Human line including profile/rate context for diffs."""
        if self.key.kind == "set":
            scope = self.key.scope_label()
            if scope != "master":
                return f"{scope}: {self.raw}"
        if self.key.kind == "select":
            return f"(active) {self.raw}"
        return self.raw


@dataclass
class CompareMismatch:
    key: SettingKey
    expected: str
    actual: str | None  # None = missing from live
    raw_expected: str
    display_expected: str = ""
    display_actual: str | None = None

    def __post_init__(self) -> None:
        if not self.display_expected:
            scope = self.key.scope_label()
            if scope != "master" and self.key.kind == "set":
                self.display_expected = f"{scope}: {self.raw_expected}"
            else:
                self.display_expected = self.raw_expected


@dataclass
class CompareReport:
    expected_count: int
    matched: int
    mismatches: list[CompareMismatch] = field(default_factory=list)
    # Expected sets for (rate)profiles that live never customized (diff-empty).
    new_scope_additions: list[CompareMismatch] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    live_mode: str = "dump"
    live_text: str = ""
    expected_text: str = ""
    # Counts by scope for summaries
    by_scope: dict[str, dict[str, int]] = field(default_factory=dict)
    live_configured: ConfiguredScopes | None = None

    @property
    def ok(self) -> bool:
        # New-scope additions are intentional on push preview; only real
        # mismatches fail verify/strict compare.
        return not self.mismatches

    @property
    def missing(self) -> list[CompareMismatch]:
        return [m for m in self.mismatches if m.actual is None]

    @property
    def different(self) -> list[CompareMismatch]:
        return [m for m in self.mismatches if m.actual is not None]

    def render(self, *, max_show: int = 0) -> str:
        """Human summary: all mismatches by default; max_show > 0 caps each section."""
        additions = self.new_scope_additions or []
        lines = [
            f"Verify: {self.matched}/{self.expected_count} expected settings match "
            f"(live={self.live_mode}; "
            f"{len(self.mismatches)} differ, {len(additions)} on unconfigured scopes)"
        ]
        if self.live_configured is not None:
            cfg = self.live_configured
            lines.append(
                f"  Live customized scopes: "
                f"profiles={sorted(cfg.profiles) or '—'}  "
                f"rateprofiles={sorted(cfg.rateprofiles) or '—'}  "
                f"battery={sorted(cfg.battery_profiles) or '—'}"
            )
        lines.extend(_scope_summary_lines(self.by_scope))

        if self.ok and not additions:
            lines.append("Verify OK — live config matches the expected file.")
            return "\n".join(lines)
        if self.ok and additions:
            lines.append(
                "Verify OK for customized scopes. "
                "File also defines settings on (rate)profiles not customized on the FC:"
            )
            lines.extend(_mismatch_lines(additions, max_show=max_show, style="new"))
            return "\n".join(lines)

        missing = self.missing
        different = self.different
        if missing:
            lines.append(f"\nMissing on FC ({len(missing)}) — not present or failed to apply:")
            lines.extend(_mismatch_lines(missing, max_show=max_show, style="change"))
        if different:
            lines.append(f"\nValue mismatch ({len(different)}):")
            lines.extend(_mismatch_lines(different, max_show=max_show, style="change"))
        if additions:
            lines.append(
                f"\nUnconfigured on FC ({len(additions)}) — file has these "
                f"(rate)profile settings but live has no non-defaults there yet:"
            )
            lines.extend(_mismatch_lines(additions, max_show=max_show, style="new"))
        return "\n".join(lines)


def _scope_summary_lines(by_scope: dict) -> list[str]:
    if not by_scope:
        return []

    def order(name: str) -> tuple:
        if name == "master":
            return (0, name)
        if name.startswith("profile "):
            return (1, name)
        if name.startswith("rateprofile "):
            return (2, name)
        if name.startswith("battery_profile "):
            return (3, name)
        return (4, name)

    lines = ["  By scope:"]
    for scope in sorted(by_scope.keys(), key=order):
        s = by_scope[scope]
        matched = s.get("matched", 0)
        changed = s.get("changed", 0)
        missing = s.get("missing", 0)
        new = s.get("new", 0)
        total = s.get("total", matched + changed + missing + new)
        bits = [f"{matched}/{total} match"]
        if changed:
            bits.append(f"{changed} differ")
        if missing:
            bits.append(f"{missing} missing")
        if new:
            bits.append(f"{new} new")
        lines.append(f"    {scope}: {', '.join(bits)}")
    return lines


def _mismatch_lines(
    items: list,
    *,
    max_show: int = 0,
    style: str = "change",
) -> list[str]:
    """style: 'change' (~/+) or 'new' (new profile additions)."""
    limit = max_show if max_show > 0 else None
    current_scope = None
    shown = 0
    lines: list[str] = []
    for m in items:
        if limit is not None and shown >= limit:
            break
        scope = m.key.scope_label()
        if scope != current_scope:
            current_scope = scope
            if style == "new":
                lines.append(f"\n  --- new {scope} (not customized on FC) ---")
            else:
                lines.append(f"\n  --- {scope} ---")
        label = m.display_expected or m.raw_expected
        if style == "new" or m.actual is None:
            lines.append(f"  + {label}")
            lines.append(f"      → {m.expected}")
        else:
            lines.append(f"  ~ {label}")
            lines.append(f"      live:     {m.actual}")
            lines.append(f"      will be:  {m.expected}")
        shown += 1
    if limit is not None and len(items) > limit:
        lines.append(f"  … {len(items) - limit} more (use --max-show 0 for full list)")
    return lines


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip())


def _norm_value(v: str) -> str:
    v = _norm_ws(v)
    # Strip surrounding quotes if any
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def _values_equal(expected: str, actual: str) -> bool:
    e = _norm_value(expected)
    a = _norm_value(actual)
    if e == a:
        return True
    if e.lower() == a.lower():
        return True
    # Numeric soft-compare: 45 vs 45.0
    try:
        if float(e) == float(a):
            return True
    except ValueError:
        pass
    # Comma arrays with spacing differences
    if "," in e or "," in a:
        e_parts = [p.strip() for p in e.split(",")]
        a_parts = [p.strip() for p in a.split(",")]
        if e_parts == a_parts:
            return True
        try:
            if [float(x) for x in e_parts] == [float(x) for x in a_parts]:
                return True
        except ValueError:
            pass
    return False


def _key_for_set(name: str, scope: str, profile: int | None, rate: int | None, batt: int | None) -> SettingKey:
    """Build a SettingKey for a ``set`` with only the active scope filled in."""
    name = name.lower()
    if scope == _SCOPE_PROFILE:
        return SettingKey("set", name, profile=profile)
    if scope == _SCOPE_RATE:
        return SettingKey("set", name, rateprofile=rate)
    if scope == _SCOPE_BATTERY:
        return SettingKey("set", name, battery_profile=batt)
    return SettingKey("set", name)


def parse_config_settings(text: str) -> tuple[list[Setting], list[str]]:
    """Parse CLI dump/diff text into comparable settings.

    Profile / rateprofile / battery_profile blocks are **exclusive scopes**:
    after ``profile 1``, subsequent ``set`` lines are keyed as PID profile 1
    only; after ``rateprofile 2``, rate ``set`` lines are keyed as rateprofile 2
    only (not still under the previous PID profile). That matches how Betaflight
    applies the dump and avoids false diffs against the currently selected
    profile.
    """
    settings: list[Setting] = []
    skipped: list[str] = []
    scope = _SCOPE_MASTER
    profile: int | None = None
    rateprofile: int | None = None
    battery_profile: int | None = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("//") or line.startswith("#"):
            continue
        lower = line.lower()

        # --- Context switches (exclusive scopes) -------------------------
        m = re.match(r"profile\s+(\d+)\s*$", lower)
        if m:
            profile = int(m.group(1))
            scope = _SCOPE_PROFILE
            # Record active selection (last write = restored active profile).
            settings.append(
                Setting(
                    key=SettingKey("select", "profile"),
                    value=str(profile),
                    raw=line,
                )
            )
            continue
        m = re.match(r"rateprofile\s+(\d+)\s*$", lower)
        if m:
            rateprofile = int(m.group(1))
            scope = _SCOPE_RATE
            settings.append(
                Setting(
                    key=SettingKey("select", "rateprofile"),
                    value=str(rateprofile),
                    raw=line,
                )
            )
            continue
        m = re.match(r"battery_profile\s+(\d+)\s*$", lower)
        if m:
            battery_profile = int(m.group(1))
            scope = _SCOPE_BATTERY
            settings.append(
                Setting(
                    key=SettingKey("select", "battery_profile"),
                    value=str(battery_profile),
                    raw=line,
                )
            )
            continue

        # set name = value — scoped to current block only
        m = re.match(r"set\s+(\S+)\s*=\s*(.+)$", line, re.I)
        if m:
            name = m.group(1).strip()
            value = m.group(2).strip()
            key = _key_for_set(name, scope, profile, rateprofile, battery_profile)
            settings.append(Setting(key=key, value=value, raw=line))
            continue

        # feature NAME / feature -NAME  (always master)
        m = re.match(r"feature\s+(-?)(\S+)\s*$", line, re.I)
        if m:
            disabled = m.group(1) == "-"
            name = m.group(2).upper()
            settings.append(
                Setting(
                    key=SettingKey("feature", name),
                    value="off" if disabled else "on",
                    raw=line,
                )
            )
            continue

        # board_name / manufacturer_id bare assignments (no "set")
        m = re.match(r"(board_name|manufacturer_id|mcu_id|craft_name)\s+(.+)$", line, re.I)
        if m:
            settings.append(
                Setting(
                    key=SettingKey("meta", m.group(1).lower()),
                    value=m.group(2).strip(),
                    raw=line,
                )
            )
            continue

        head = lower.split(None, 1)[0]
        if head in _SKIP_HEADS:
            skipped.append(line)
            continue

        # Indexed multi-arg rows: aux, serial, vtx, etc. (master scope)
        parts = line.split()
        if len(parts) >= 2 and re.match(r"^\d+$", parts[1]):
            kind = parts[0].lower()
            idx = parts[1]
            settings.append(
                Setting(
                    key=SettingKey("row", f"{kind}:{idx}"),
                    value=_norm_ws(" ".join(parts[2:])),
                    raw=line,
                )
            )
            continue

        # Multi-word master lines without numeric index (vtxtable, beacon, …)
        settings.append(
            Setting(
                key=SettingKey("line", _norm_ws(lower)),
                value=_norm_ws(line),
                raw=line,
            )
        )

    return settings, skipped


def settings_to_map(settings: list[Setting]) -> dict[SettingKey, Setting]:
    """Last write wins for duplicate keys (matches CLI apply order)."""
    out: dict[SettingKey, Setting] = {}
    for s in settings:
        out[s.key] = s
    return out


def _scope_bucket(key: SettingKey) -> str:
    return key.scope_label()


@dataclass(frozen=True)
class ConfiguredScopes:
    """Which profile / rate / battery slots have real ``set`` content on a dump."""

    profiles: frozenset[int] = frozenset()
    rateprofiles: frozenset[int] = frozenset()
    battery_profiles: frozenset[int] = frozenset()

    def has_set_scope(self, key: SettingKey) -> bool | None:
        """True if live has this scoped slot, False if empty, None if master/unscoped."""
        if key.kind != "set":
            return None
        if key.profile is not None:
            return key.profile in self.profiles
        if key.rateprofile is not None:
            return key.rateprofile in self.rateprofiles
        if key.battery_profile is not None:
            return key.battery_profile in self.battery_profiles
        return None  # master


def configured_scopes(text: str) -> ConfiguredScopes:
    """Detect which (rate)profiles are actually customized in *text*.

    Prefer passing a live ``diff all`` here: empty profiles (never tuned) do not
    appear, so we can treat expected settings for those slots as **new** rather
    than noisy diffs against factory defaults from ``dump all``.
    """
    settings, _ = parse_config_settings(text)
    profiles: set[int] = set()
    rates: set[int] = set()
    batts: set[int] = set()
    for s in settings:
        if s.key.kind != "set":
            continue
        if s.key.profile is not None:
            profiles.add(s.key.profile)
        if s.key.rateprofile is not None:
            rates.add(s.key.rateprofile)
        if s.key.battery_profile is not None:
            batts.add(s.key.battery_profile)
    return ConfiguredScopes(
        profiles=frozenset(profiles),
        rateprofiles=frozenset(rates),
        battery_profiles=frozenset(batts),
    )


@dataclass
class ChangePreview:
    """What a push would change relative to current live config."""

    will_change: list[CompareMismatch]
    new_scope_additions: list[CompareMismatch]
    already_ok: int
    expected_count: int
    live_mode: str = "dump"
    by_scope: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def change_count(self) -> int:
        """Settings that differ on already-configured scopes (not new profiles)."""
        return len(self.will_change)

    @property
    def addition_count(self) -> int:
        return len(self.new_scope_additions)

    @property
    def total_apply_count(self) -> int:
        return self.change_count + self.addition_count

    def render(self, *, max_show: int = 0) -> str:
        """Full change list by default; max_show > 0 caps output."""
        lines = [
            f"\nExpected changes on push: "
            f"{self.change_count} differ on existing scopes, "
            f"{self.addition_count} new on unconfigured (rate)profiles "
            f"({self.already_ok}/{self.expected_count} already match)"
        ]
        lines.extend(_scope_summary_lines(self.by_scope))

        if self.total_apply_count == 0:
            lines.append("  (no effective changes — live config already matches this file)")
            return "\n".join(lines)

        if self.will_change:
            lines.append("\n  Changes vs currently customized live settings:")
            lines.extend(_mismatch_lines(self.will_change, max_show=max_show, style="change"))

        if self.new_scope_additions:
            lines.append(
                "\n  New (rate)profiles — not customized on FC yet "
                "(not compared line-by-line against factory defaults):"
            )
            lines.extend(
                _mismatch_lines(self.new_scope_additions, max_show=max_show, style="new")
            )
        return "\n".join(lines)


def preview_changes(
    expected_text: str,
    live_text: str,
    *,
    live_presence_text: str | None = None,
) -> ChangePreview:
    """Diff expected dump vs live for push preview.

    *live_text* should be a full ``dump all`` (accurate values).
    *live_presence_text* should be ``diff all`` when available so unconfigured
    profiles (no non-default sets on the FC) are treated as **new** slots to
    fill in, not line-by-line diffs against factory defaults.
    """
    report = compare_configs(
        expected_text,
        live_text,
        live_presence_text=live_presence_text,
        treat_new_scopes_as="additions",
    )
    return ChangePreview(
        will_change=list(report.mismatches),
        new_scope_additions=list(report.new_scope_additions),
        already_ok=report.matched,
        expected_count=report.expected_count,
        live_mode=report.live_mode,
        by_scope=report.by_scope,
    )


def compare_configs(
    expected_text: str,
    live_text: str,
    *,
    live_presence_text: str | None = None,
    treat_new_scopes_as: str = "strict",
) -> CompareReport:
    """Check that every setting from *expected* is present with the same value in *live*.

    Live is typically a full ``dump all`` so defaults are visible too. Expected
    is usually a ``diff all`` / push file (only non-defaults) — we verify
    expected ⊆ live, not full equality of the two files.

    Profile-scoped ``set`` keys include the profile index; rateprofile and
    battery_profile sets are keyed independently so PID profile 0 is never
    compared against rate values from the active rateprofile, etc.

    When *live_presence_text* is a ``diff all`` (or any dump that only lists
    customized scopes) and *treat_new_scopes_as* is ``\"additions\"``, expected
    ``set`` lines for a profile/rateprofile that has **no** live customized
    settings are reported in ``new_scope_additions`` instead of as
    missing/changed diffs. Use ``\"strict\"`` for post-push verify so those
    must actually land on the FC.
    """
    if treat_new_scopes_as not in {"strict", "additions"}:
        raise ValueError("treat_new_scopes_as must be 'strict' or 'additions'")

    expected_list, skipped = parse_config_settings(expected_text)
    live_list, _ = parse_config_settings(live_text)
    expected = settings_to_map(expected_list)
    live = settings_to_map(live_list)

    presence_src = live_presence_text if live_presence_text is not None else live_text
    live_scopes = configured_scopes(presence_src)

    mismatches: list[CompareMismatch] = []
    new_scope_additions: list[CompareMismatch] = []
    matched = 0
    by_scope: dict[str, dict[str, int]] = {}

    def _touch(scope: str, field: str) -> None:
        by_scope.setdefault(
            scope, {"matched": 0, "changed": 0, "missing": 0, "new": 0, "total": 0}
        )
        by_scope[scope][field] = by_scope[scope].get(field, 0) + 1
        by_scope[scope]["total"] = by_scope[scope].get("total", 0) + 1

    for key, exp in expected.items():
        scope = _scope_bucket(key)

        # New (rate)profile slot: expected has sets, live never customized it.
        if (
            treat_new_scopes_as == "additions"
            and key.kind == "set"
            and live_scopes.has_set_scope(key) is False
        ):
            new_scope_additions.append(
                CompareMismatch(
                    key=key,
                    expected=exp.value,
                    actual=None,
                    raw_expected=exp.raw,
                    display_expected=exp.display(),
                )
            )
            _touch(scope, "new")
            continue

        got = live.get(key)
        if got is None:
            # Feature off: absence in dump means disabled for many BF versions.
            if key.kind == "feature" and exp.value == "off":
                matched += 1
                _touch(scope, "matched")
                continue
            # Active selection of a profile index that only exists as "new" in
            # the dump — ignore under additions mode (restore still applies).
            if (
                treat_new_scopes_as == "additions"
                and key.kind == "select"
                and key.name in {"profile", "rateprofile", "battery_profile"}
            ):
                # Still compare if we can; select is global last-write.
                pass
            mismatches.append(
                CompareMismatch(
                    key=key,
                    expected=exp.value,
                    actual=None,
                    raw_expected=exp.raw,
                    display_expected=exp.display(),
                )
            )
            _touch(scope, "missing")
            continue
        if _values_equal(exp.value, got.value):
            matched += 1
            _touch(scope, "matched")
        else:
            # Value differs on a live-configured scope — real change.
            # Also: dump-all defaults on an "unconfigured" profile already handled above.
            mismatches.append(
                CompareMismatch(
                    key=key,
                    expected=exp.value,
                    actual=got.value,
                    raw_expected=exp.raw,
                    display_expected=exp.display(),
                    display_actual=got.display(),
                )
            )
            _touch(scope, "changed")

    def _mismatch_sort(m: CompareMismatch) -> tuple:
        k = m.key
        return (
            0
            if k.profile is None and k.rateprofile is None and k.battery_profile is None
            else 1
            if k.profile is not None
            else 2
            if k.rateprofile is not None
            else 3
            if k.battery_profile is not None
            else 4,
            k.profile if k.profile is not None else -1,
            k.rateprofile if k.rateprofile is not None else -1,
            k.battery_profile if k.battery_profile is not None else -1,
            k.kind,
            k.name,
        )

    mismatches.sort(key=_mismatch_sort)
    new_scope_additions.sort(key=_mismatch_sort)

    return CompareReport(
        expected_count=len(expected),
        matched=matched,
        mismatches=mismatches,
        new_scope_additions=new_scope_additions,
        skipped=skipped,
        live_text=live_text,
        expected_text=expected_text,
        by_scope=by_scope,
        live_configured=live_scopes,
    )


def fetch_live_dump(session: BetaflightSession, *, mode: str = "dump") -> str:
    """Read config from FC. ``dump`` = full dump all; ``diff`` = diff all."""
    mode = mode.lower()
    cmd = "dump all" if mode == "dump" else "diff all"
    result = session.command(cmd, timeout=120.0)
    return result.output


def fetch_live_dump_and_diff(session: BetaflightSession) -> tuple[str, str]:
    """Full dump (values) + diff (which profiles are customized)."""
    dump = fetch_live_dump(session, mode="dump")
    diff = fetch_live_dump(session, mode="diff")
    return dump, diff


def verify_against_file(
    session: BetaflightSession,
    path: Path | str,
    *,
    live_mode: str = "dump",
    smart_profiles: bool = True,
) -> CompareReport:
    """Compare a local dump file to the live FC.

    Uses a full ``dump all`` for values. When *smart_profiles* is True (default),
    also reads ``diff all`` to detect which (rate)profiles are actually
    customized on the FC: expected settings for slots that have **no** live
    non-defaults are reported as new-scope additions, not as noisy
    missing/changed diffs against factory defaults.

    Pass *smart_profiles=False* for a strict every-line check (e.g. after a
    push you expect to have fully applied).
    """
    expected = load_config(path)
    if smart_profiles and live_mode == "dump":
        live, presence = fetch_live_dump_and_diff(session)
        report = compare_configs(
            expected,
            live,
            live_presence_text=presence,
            treat_new_scopes_as="additions",
        )
        report.live_mode = "dump+diff"
    else:
        live = fetch_live_dump(session, mode=live_mode)
        report = compare_configs(
            expected,
            live,
            treat_new_scopes_as="strict" if not smart_profiles else "additions",
            live_presence_text=live if live_mode == "diff" else None,
        )
        report.live_mode = live_mode
    return report


def reconnect_and_verify(
    path: Path | str,
    *,
    preferred_port: str | None = None,
    serial_number: str | None = None,
    baud: int = 115200,
    timeout_s: float = 90.0,
    live_mode: str = "dump",
    progress: Callable[[str], None] | None = None,
    smart_profiles: bool = True,
) -> tuple[PortInfo, CompareReport]:
    """Wait for FC, open a fresh session, dump, compare to local file."""
    port_info = wait_for_fc(
        preferred_port=preferred_port,
        serial_number=serial_number,
        timeout_s=timeout_s,
        require_absent_first=False,
        progress=progress,
    )
    # Small extra settle after openable check for CLI readiness.
    time.sleep(0.5)
    with BetaflightSession(port_info.device, baud=baud) as session:
        try:
            session.enter_cli()
        except CliError:
            # One retry after USB settles further.
            time.sleep(1.5)
            session.open()
            session.enter_cli(force=True)
        report = verify_against_file(
            session, path, live_mode=live_mode, smart_profiles=smart_profiles
        )
    return port_info, report
