# PYTHON_ARGCOMPLETE_OK
"""bfctl command-line interface."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    import argcomplete
except ImportError:
    argcomplete = None

from bfctl import __version__
from bfctl.ops import (
    PushOptions,
    execute_push,
    get_var,
    identify,
    list_features,
    parse_dump_metadata,
    pull_config,
    push_config,
    set_feature,
    set_var,
)
from bfctl.ports import (
    candidate_fc_ports,
    list_serial_ports,
    match_port,
    match_selected,
    port_info_for_device,
    prompt_select_port,
    resolve_port,
)
from bfctl.session import BetaflightSession, DEFAULT_BAUD
from bfctl.state import (
    SelectedDevice,
    clear_selected,
    list_devices,
    load_state,
    remove_device,
    save_device,
    set_selected,
)
from bfctl.store import find_backups, list_configs, load_config
from bfctl.verify import (
    compare_configs,
    fetch_live_dump,
    port_fingerprint,
    reconnect_and_verify,
    verify_against_file,
)


def _add_port_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--port",
        "-p",
        help=(
            "Serial device or name fragment "
            "(path, serial #, or product e.g. STM32G473 / TUNERCF405). "
            "Skips the multi-device prompt. "
            "Default: sticky `bfctl select`, else prompt if multiple FCs."
        ),
    )
    p.add_argument(
        "--baud",
        type=int,
        default=DEFAULT_BAUD,
        help=f"Baud rate (default: {DEFAULT_BAUD})",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bfctl",
        description="Terminal wrapper for Betaflight configs: ports, dump, restore, features.",
    )
    parser.add_argument("--version", action="version", version=f"bfctl {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # ports
    p_ports = sub.add_parser("ports", help="List serial ports (highlight likely FCs)")
    p_ports.add_argument(
        "--fc-only",
        action="store_true",
        help="Only show ports that look like flight controllers",
    )

    # select sticky device
    p_sel = sub.add_parser(
        "select",
        help="Choose sticky default FC for subsequent commands (persists in .bfctl/)",
    )
    p_sel.add_argument(
        "device",
        nargs="?",
        help="Port path, serial #, or name fragment (omit to pick interactively)",
    )
    p_sel.add_argument(
        "--clear",
        action="store_true",
        help="Clear sticky selection",
    )
    p_sel.add_argument(
        "--show",
        action="store_true",
        help="Show sticky selection and exit",
    )

    # named device registry (fleet management)
    p_devices = sub.add_parser(
        "devices", help="Manage named device nicknames (a fleet, not just one sticky default)"
    )
    devices_sub = p_devices.add_subparsers(dest="devices_cmd", required=True)

    devices_sub.add_parser("list", help="List registered nicknames and their plugged-in status")

    p_dev_add = devices_sub.add_parser(
        "add", help="Register the resolved device under a nickname"
    )
    p_dev_add.add_argument("nickname", help="Name to register, e.g. racer, freestyle5")
    _add_port_args(p_dev_add)

    p_dev_rm = devices_sub.add_parser("remove", help="Remove a registered nickname")
    p_dev_rm.add_argument("nickname")

    # status
    p_status = sub.add_parser("status", help="Show FC version/status and build options if available")
    _add_port_args(p_status)

    # pull
    p_pull = sub.add_parser("pull", help="Read config from FC and save under configs/")
    _add_port_args(p_pull)
    p_pull.add_argument(
        "--mode",
        choices=("diff", "dump"),
        default="diff",
        help="diff all (default, recommended) or dump all",
    )
    p_pull.add_argument(
        "--name",
        "-n",
        help="Output filename (default: <board_name>.txt, e.g. TUNERCF405.txt)",
    )
    p_pull.add_argument(
        "--timestamp",
        action="store_true",
        help="Append UTC timestamp: <board_name>-<mode>-<timestamp>.txt",
    )
    p_pull.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="Directory for saved configs (default: ./configs)",
    )
    p_pull.add_argument(
        "--stdout",
        action="store_true",
        help="Print config to stdout instead of saving",
    )
    p_pull.add_argument(
        "--all",
        action="store_true",
        help=(
            "Pull from every connected FC in one go (ignores --port/--name/--stdout; "
            "always timestamped so same-named boards can't collide)"
        ),
    )

    # push
    p_push = sub.add_parser("push", help="Write a local config file back to the FC")
    _add_port_args(p_push)
    p_push.add_argument("file", help="Path or name under configs/")
    p_push.add_argument(
        "--defaults",
        action="store_true",
        help="Run 'defaults nosave' before applying (destructive)",
    )
    p_push.add_argument(
        "--no-save",
        action="store_true",
        help="Apply without 'save' (settings lost on reboot)",
    )
    p_push.add_argument(
        "--no-reboot",
        action="store_true",
        help="Prefer 'save noreboot' so USB stays up (BF 2025.12+; falls back to save)",
    )
    p_push.add_argument(
        "--dry-run",
        action="store_true",
        help="Show commands that would be sent, do not connect",
    )
    p_push.add_argument(
        "--force",
        action="store_true",
        help="Push even if version/board validation reports errors",
    )
    p_push.add_argument(
        "--verify",
        action="store_true",
        help="After save/reboot, wait for FC and compare live dump to the pushed file",
    )
    p_push.add_argument(
        "--verify-timeout",
        type=float,
        default=90.0,
        help="Seconds to wait for FC USB after reboot (default: 90)",
    )
    p_push.add_argument(
        "--verify-mode",
        choices=("dump", "diff"),
        default="dump",
        help="Live read for verify: dump all (default, complete) or diff all",
    )
    p_push.add_argument(
        "--no-preview",
        action="store_true",
        help="Skip pre-push live dump diff (expected changes preview)",
    )
    p_push.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip auto-backup of the live config before applying (default: backs up)",
    )
    p_push.add_argument(
        "--max-show",
        type=int,
        default=0,
        help="Cap printed preview/verify lines (0 = show all, default)",
    )
    p_push.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip confirmation prompts",
    )

    # verify (standalone)
    p_verify = sub.add_parser(
        "verify",
        help="Wait for FC (optional), dump live config, compare to a local dump file",
    )
    _add_port_args(p_verify)
    p_verify.add_argument("file", help="Path or name under configs/ (expected config)")
    p_verify.add_argument(
        "--wait",
        action="store_true",
        help="Wait for FC USB to appear before connecting (post-reboot)",
    )
    p_verify.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="Wait timeout seconds when --wait is set (default: 90)",
    )
    p_verify.add_argument(
        "--mode",
        choices=("dump", "diff"),
        default="dump",
        help="Live read: dump all (default) or diff all",
    )
    p_verify.add_argument(
        "--strict",
        action="store_true",
        help="Compare every expected line strictly (no smart unconfigured-profile handling)",
    )
    p_verify.add_argument(
        "--max-show",
        type=int,
        default=0,
        help="Cap printed mismatches (0 = show all, default)",
    )

    # local diff (no FC needed)
    p_diff = sub.add_parser(
        "diff", help="Compare two local config files (no FC needed)"
    )
    p_diff.add_argument("file_a", help="Path or name under configs/ (expected)")
    p_diff.add_argument("file_b", help="Path or name under configs/ (baseline)")
    p_diff.add_argument(
        "--max-show",
        type=int,
        default=0,
        help="Cap printed mismatches (0 = show all, default)",
    )

    # history (chronological diff across timestamped backups)
    p_history = sub.add_parser(
        "history", help="Show chronological diffs across a board's saved backups"
    )
    p_history.add_argument("board", help="Board name as it appears in filenames, e.g. TUNERCF405")
    p_history.add_argument(
        "--mode",
        choices=("diff", "dump"),
        default="diff",
        help="Only compare backups of this kind (default: diff)",
    )
    p_history.add_argument(
        "--dir", type=Path, default=None, help="Directory to scan (default: ./configs)"
    )
    p_history.add_argument(
        "--max-show",
        type=int,
        default=0,
        help="Cap printed mismatches per transition (0 = show all, default)",
    )

    # features
    p_feat = sub.add_parser("features", help="List enabled/available features")
    _add_port_args(p_feat)

    p_feat_set = sub.add_parser("feature", help="Enable or disable a feature flag")
    _add_port_args(p_feat_set)
    p_feat_set.add_argument("action", choices=("enable", "disable", "on", "off"))
    p_feat_set.add_argument("name", help="Feature name, e.g. GPS, LED_STRIP, TELEMETRY")
    p_feat_set.add_argument(
        "--save",
        action="store_true",
        help="Save and reboot after changing",
    )

    # get / set
    p_get = sub.add_parser("get", help="Read a CLI variable (partial name ok)")
    _add_port_args(p_get)
    p_get.add_argument("name")

    p_set = sub.add_parser("set", help="Set a CLI variable (name=value)")
    _add_port_args(p_set)
    p_set.add_argument("assignment", help="e.g. p_roll=45")
    p_set.add_argument("--save", action="store_true", help="Save and reboot after set")

    # raw cmd
    p_cmd = sub.add_parser("cmd", help="Run a raw CLI command")
    _add_port_args(p_cmd)
    p_cmd.add_argument("command", nargs=argparse.REMAINDER, help="CLI command words")

    # interactive
    p_sh = sub.add_parser("shell", help="Interactive Betaflight CLI shell")
    _add_port_args(p_sh)

    # list local
    p_ls = sub.add_parser("list", help="List locally saved configs")
    p_ls.add_argument("--dir", type=Path, default=None)

    return parser


def _session_from_args(
    args: argparse.Namespace,
    *,
    prefer_hints: dict[str, str | None] | None = None,
) -> BetaflightSession:
    port = resolve_port(
        getattr(args, "port", None),
        interactive=True,
        prefer_hints=prefer_hints,
    )
    baud = getattr(args, "baud", DEFAULT_BAUD)
    info = port_info_for_device(port)
    label = ""
    if info:
        label = f" ({info.product or info.description}"
        if info.serial_number:
            label += f", sn={info.serial_number}"
        label += ")"
    print(f"Connecting to {port}{label} @ {baud}…", file=sys.stderr)
    return BetaflightSession(port, baud=baud)


def _device_from_port(port: str, *, board_name: str | None = None) -> SelectedDevice:
    info = port_info_for_device(port)
    return SelectedDevice(
        usb_serial=info.serial_number if info else None,
        usb_product=(info.product or info.description) if info else None,
        board_name=board_name,
        last_port=port,
        label=(info.short_name() if info else None) or board_name,
    )


def cmd_select(args: argparse.Namespace) -> int:
    if args.clear:
        clear_selected()
        print("Cleared sticky device selection.")
        return 0

    state = load_state()
    if args.show:
        if state.selected:
            print(f"Sticky device: {state.selected.display()}")
            cands = candidate_fc_ports()
            hit = match_selected(state.selected, cands)
            if hit:
                print(f"Currently plugged in as: {hit.device}")
            else:
                print("Not currently detected among plugged FCs.")
        else:
            print("No sticky device selected. Run: bfctl select")
        return 0

    cands = candidate_fc_ports()
    if not cands:
        print("No Betaflight flight controllers detected.", file=sys.stderr)
        return 1

    if args.device:
        matched = match_port(args.device, cands)
        if not matched:
            # Allow full path even if not in cands
            if args.device.startswith("/dev/") or args.device.upper().startswith("COM"):
                port = args.device
                info = port_info_for_device(port)
                if info is None:
                    print(f"Port not found: {port}", file=sys.stderr)
                    return 1
                matched = info
            else:
                print(f"No device matching {args.device!r}.", file=sys.stderr)
                print("Available:")
                for p in cands:
                    print(f"  {p.device}  {p.product or p.description}  sn={p.serial_number}")
                return 1
    elif len(cands) == 1:
        matched = cands[0]
    else:
        matched = prompt_select_port(cands, header="Select sticky default FC:")

    # Optionally enrich with board_name from a quick identify
    board_name = None
    try:
        with BetaflightSession(matched.device) as s:
            s.enter_cli()
            board_name = identify(s).board_name
    except Exception as exc:
        print(f"(Could not read board_name: {exc})", file=sys.stderr)

    selected = _device_from_port(matched.device, board_name=board_name)
    path = set_selected(selected)
    print(f"Selected: {selected.display()}")
    print(f"Saved sticky default → {path}")
    print("Subsequent bfctl commands will use this FC when it is plugged in.")
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    if args.devices_cmd == "list":
        return _cmd_devices_list(args)
    if args.devices_cmd == "add":
        return _cmd_devices_add(args)
    if args.devices_cmd == "remove":
        return _cmd_devices_remove(args)
    raise AssertionError(args.devices_cmd)  # argparse subparsers(required=True) guarantees one


def _cmd_devices_list(args: argparse.Namespace) -> int:
    devices = list_devices()
    if not devices:
        print("No registered devices. Run: bfctl devices add <nickname>")
        return 0
    cands = candidate_fc_ports()
    for nickname, dev in sorted(devices.items()):
        hit = match_selected(dev, cands)
        status = f"plugged in as {hit.device}" if hit else "not currently detected"
        print(f"{nickname:16}  {dev.display()}  [{status}]")
    return 0


def _cmd_devices_add(args: argparse.Namespace) -> int:
    try:
        target_port = resolve_port(args.port, interactive=True)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    board_name = None
    try:
        with BetaflightSession(target_port, baud=getattr(args, "baud", DEFAULT_BAUD)) as s:
            s.enter_cli()
            board_name = identify(s).board_name
    except Exception as exc:
        print(f"(Could not read board_name: {exc})", file=sys.stderr)

    device = _device_from_port(target_port, board_name=board_name)
    save_device(args.nickname, device)
    print(f"Registered {args.nickname!r}: {device.display()}")
    print(f"Use it anywhere with --port {args.nickname}")
    return 0


def _cmd_devices_remove(args: argparse.Namespace) -> int:
    if remove_device(args.nickname):
        print(f"Removed {args.nickname!r} from the device registry.")
        return 0
    print(f"No registered device named {args.nickname!r}.", file=sys.stderr)
    return 1


def cmd_ports(args: argparse.Namespace) -> int:
    ports = list_serial_ports()
    if args.fc_only:
        ports = [p for p in ports if p.likely_fc]
    if not ports:
        print("No serial ports found.")
        return 1
    sticky = load_state().selected
    sticky_port = match_selected(sticky, ports) if sticky else None
    for p in ports:
        mark = "*" if p.likely_fc else " "
        if sticky_port and p.device == sticky_port.device:
            mark = "S"
        vidpid = ""
        if p.vid is not None:
            vidpid = f"  {p.vid:04x}:{p.pid:04x}" if p.pid is not None else f"  vid={p.vid:04x}"
        print(f"{mark} {p.device:32}  {p.product or p.description}{vidpid}")
        if p.manufacturer:
            print(f"    manufacturer: {p.manufacturer}")
        if p.serial_number:
            print(f"    serial: {p.serial_number}")
    print("\n* = likely flight controller  S = sticky default (bfctl select)")
    if sticky and not sticky_port:
        print(f"Sticky set but not plugged in: {sticky.display()}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    with _session_from_args(args) as s:
        s.enter_cli()
        ident = identify(s)
    print(ident.version_line or "(no version line)")
    if ident.board_name or ident.manufacturer or ident.target:
        print(
            f"board_name={ident.board_name or '?'}  "
            f"manufacturer_id={ident.manufacturer or '?'}  "
            f"target={ident.target or '?'}"
        )
    print()
    print(ident.status_text)
    if ident.build_options:
        print()
        print("Build options:")
        for opt in ident.build_options:
            print(f"  {opt}")
    else:
        print()
        print(
            "(No compile-time build options exposed over CLI status. "
            "Runtime features: bfctl features. Full USE_*/radio flags: Configurator cloud build.)"
        )
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    if args.all:
        return _cmd_pull_all(args)
    with _session_from_args(args) as s:
        s.enter_cli()
        if args.stdout:
            mode = args.mode
            cmd = "diff all" if mode == "diff" else "dump all"
            result = s.command(cmd, timeout=90.0)
            print(result.output)
            return 0
        path = pull_config(
            s,
            mode=args.mode,
            name=args.name,
            stamped=args.timestamp,
            directory=args.dir,
            usb=port_info_for_device(s.port),
        )
    print(f"Saved {path}")
    return 0


def _cmd_pull_all(args: argparse.Namespace) -> int:
    if args.stdout:
        print("error: --all cannot be combined with --stdout", file=sys.stderr)
        return 1
    if args.name:
        print("error: --all cannot be combined with --name (per-device names would collide)", file=sys.stderr)
        return 1

    ports = candidate_fc_ports()
    if not ports:
        print("No Betaflight flight controllers detected.", file=sys.stderr)
        return 1

    baud = getattr(args, "baud", DEFAULT_BAUD)
    exit_code = 0
    for p in ports:
        print(f"--- {p.device}  {p.product or p.description}  sn={p.serial_number or '?'} ---")
        try:
            with BetaflightSession(p.device, baud=baud) as s:
                s.enter_cli()
                path = pull_config(s, mode=args.mode, stamped=True, directory=args.dir, usb=p)
            print(f"Saved {path}")
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            exit_code = 1
    return exit_code


def _run_verify(
    args: argparse.Namespace,
    *,
    preferred_port: str | None,
    serial_number: str | None,
    wait: bool,
    timeout_s: float,
    live_mode: str,
    max_show: int = 0,
) -> int:
    def progress(msg: str) -> None:
        print(msg, file=sys.stderr)

    smart = not getattr(args, "strict", False)
    if wait:
        port_info, report = reconnect_and_verify(
            args.file,
            preferred_port=preferred_port or getattr(args, "port", None),
            serial_number=serial_number,
            baud=getattr(args, "baud", DEFAULT_BAUD),
            timeout_s=timeout_s,
            live_mode=live_mode,
            progress=progress,
            smart_profiles=smart,
        )
        print(f"Reconnected on {port_info.device}")
    else:
        with _session_from_args(args) as s:
            s.enter_cli()
            report = verify_against_file(
                s, args.file, live_mode=live_mode, smart_profiles=smart
            )

    print(report.render(max_show=max_show))
    return 0 if report.ok else 4


def cmd_push(args: argparse.Namespace) -> int:
    text = load_config(args.file)
    dump_meta = parse_dump_metadata(text)
    hints = dump_meta.target_hints()

    if args.dry_run:
        print("Dump metadata / target tags:")
        print(f"  board_name={dump_meta.board_name or '?'}")
        print(f"  device_id={dump_meta.device_id or '?'}")
        print(f"  usb_serial={dump_meta.usb_serial or '?'}")
        print(f"  usb_product={dump_meta.usb_product or '?'}")
        print(f"  firmware={dump_meta.firmware or '?'} {dump_meta.firmware_version or ''}")
        print(f"  version_line={dump_meta.version_line or '?'}")
        result = push_config(
            None,
            args.file,
            defaults_first=args.defaults,
            save=not args.no_save,
            no_reboot=args.no_reboot,
            dry_run=True,
        )
        print(f"Would send {len(result.results)} command(s):")
        for r in result.results:
            print(f"  {r.command}")
        if not args.no_save and not args.no_reboot:
            print(
                "Note: final `save` makes the FC write EEPROM and reboot itself "
                "(USB drop is expected)."
            )
        if args.verify:
            print(
                "Would then wait for FC USB and compare live dump all to the pushed file."
            )
        return 0

    # Resolve target: --port > dump tags > sticky > prompt
    try:
        target_port = resolve_port(
            args.port,
            interactive=True,
            prefer_hints=hints if not args.port else None,
        )
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    # Tell user which board the file is tagged for vs what we connected.
    target_info = port_info_for_device(target_port)
    print("Target board:")
    print(
        f"  file tags: board={dump_meta.board_name or '?'}  "
        f"device_id={dump_meta.device_id or '?'}  "
        f"usb_serial={dump_meta.usb_serial or '?'}  "
        f"product={dump_meta.usb_product or '?'}"
    )
    print(
        f"  connect:   {target_port}  "
        f"{(target_info.product if target_info else '?')}  "
        f"sn={(target_info.serial_number if target_info else '?')}"
    )

    if not args.yes and not args.port:
        # Confirm targeting when file tags exist and might mismatch sticky/prompt choice
        if dump_meta.board_name or dump_meta.usb_serial or dump_meta.device_id:
            ans = input(
                f"Push this config onto the connected board above? [y/N] "
            ).strip().lower()
            if ans not in {"y", "yes"}:
                print("Aborted.")
                return 1

    pre_port = target_port
    pre_sn = target_info.serial_number if target_info else None

    # Stash port on args so _session_from_args uses the chosen device.
    args.port = target_port

    options = PushOptions(
        defaults_first=args.defaults,
        save=not args.no_save,
        no_reboot=args.no_reboot,
        force=args.force,
        no_preview=args.no_preview,
        max_show=getattr(args, "max_show", 0),
        do_verify=args.verify,
        verify_timeout_s=args.verify_timeout,
        verify_mode=args.verify_mode,
        backup=not args.no_backup,
    )

    def confirm(report, preview) -> bool:
        if args.yes:
            return True
        print(
            "\nProps off. `save` will write flash and the FC will reboot itself "
            "(USB disconnect is normal)."
        )
        if args.defaults:
            print("You also requested --defaults (factory reset before apply).")
        if args.verify:
            print("After reboot, bfctl will re-connect and verify the live dump.")
        if not report.ok and args.force:
            print("WARNING: --force overrides validation errors.")
        if preview and preview.total_apply_count == 0:
            print("Note: preview found no differences — push may be a no-op.")
        ans = input("Apply these changes and save? [y/N] ").strip().lower()
        return ans in {"y", "yes"}

    with _session_from_args(args) as s:
        # Re-derive serial number now that USB has had time to settle past
        # the confirm prompt (may have been unavailable when we first probed).
        info = port_info_for_device(s.port)
        if info and info.serial_number:
            pre_sn = info.serial_number

        outcome = execute_push(
            s,
            args.file,
            options,
            text=text,
            preferred_port=pre_port,
            serial_number=pre_sn,
            backup_usb=info,
            confirm=confirm,
            progress=print,
            reconnect_progress=lambda msg: print(msg, file=sys.stderr),
        )

    if outcome.blocked:
        print(
            "\nPush blocked by validation errors. "
            "Fix the dump / firmware match, or re-run with --force "
            "(can corrupt settings)."
        )
    elif outcome.aborted:
        print("Aborted.")

    return outcome.exit_code


def cmd_verify(args: argparse.Namespace) -> int:
    preferred, sn = port_fingerprint(args.port)
    return _run_verify(
        args,
        preferred_port=preferred,
        serial_number=sn,
        wait=args.wait,
        timeout_s=args.timeout,
        live_mode=args.mode,
        max_show=args.max_show,
    )


def cmd_features(args: argparse.Namespace) -> int:
    with _session_from_args(args) as s:
        s.enter_cli()
        print(list_features(s))
    return 0


def cmd_feature(args: argparse.Namespace) -> int:
    enable = args.action in {"enable", "on"}
    with _session_from_args(args) as s:
        s.enter_cli()
        print(set_feature(s, args.name, enable=enable, save=args.save))
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    with _session_from_args(args) as s:
        s.enter_cli()
        print(get_var(s, args.name))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    with _session_from_args(args) as s:
        s.enter_cli()
        print(set_var(s, args.assignment, save=args.save))
    return 0


def cmd_cmd(args: argparse.Namespace) -> int:
    words = args.command
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        print("Usage: bfctl cmd <cli command…>", file=sys.stderr)
        return 2
    command = " ".join(words)
    with _session_from_args(args) as s:
        s.enter_cli()
        print(s.command(command).output)
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    print("Betaflight CLI shell. Type 'quit' to leave bfctl (sends 'exit noreboot').")
    with _session_from_args(args) as s:
        banner = s.enter_cli()
        if banner:
            print(banner)
        while True:
            try:
                line = input("# ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line.lower() in {"quit", "q"}:
                break
            if line.lower() in {"exit", "exit noreboot", "save", "save noreboot"}:
                print(s.command(line).output)
                break
            try:
                print(s.command(line).output)
            except Exception as exc:
                print(f"error: {exc}", file=sys.stderr)
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    text_a = load_config(args.file_a)
    text_b = load_config(args.file_b)
    report = compare_configs(text_a, text_b, treat_new_scopes_as="strict")
    print(f"Comparing {args.file_a} (expected) against {args.file_b} (baseline)")
    print(report.render(max_show=args.max_show))
    return 0 if report.ok else 1


def cmd_history(args: argparse.Namespace) -> int:
    backups = find_backups(args.board, kind=args.mode, directory=args.dir)
    if len(backups) < 2:
        print(
            f"Need at least 2 saved {args.mode!r} backups for {args.board!r} to show history "
            f"(found {len(backups)}). Use `bfctl pull --mode {args.mode} --timestamp` "
            "(a `push` also auto-backs-up before applying, unless --no-backup)."
        )
        return 0

    print(
        f"History for {args.board} ({args.mode}): "
        f"{len(backups)} backups, {len(backups) - 1} transition(s)"
    )
    prev_text = load_config(backups[0])
    for path_a, path_b in zip(backups, backups[1:]):
        text_b = load_config(path_b)
        # compare_configs is a one-way "is `expected` present in `live`" check,
        # so it never sees keys that exist only in the newer file. Run it both
        # ways: forward catches changed/reverted-to-default values, backward's
        # "missing" list is exactly the settings newly added since path_a.
        forward = compare_configs(prev_text, text_b, treat_new_scopes_as="strict")
        additions = compare_configs(text_b, prev_text, treat_new_scopes_as="strict").missing

        print(f"\n=== {path_a.name} -> {path_b.name} ===")
        if forward.ok and not additions:
            print("(no changes)")
        else:
            if not forward.ok:
                print(forward.render(max_show=args.max_show))
            if additions:
                shown = additions[: args.max_show] if args.max_show > 0 else additions
                print(f"\nNewly added ({len(additions)}):")
                for m in shown:
                    print(f"  + {m.display_expected or m.raw_expected}")
                if args.max_show > 0 and len(additions) > args.max_show:
                    print(f"  … {len(additions) - args.max_show} more (use --max-show 0 for full list)")
        prev_text = text_b
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    files = list_configs(args.dir)
    if not files:
        print("No saved configs in configs/")
        return 0
    for f in files:
        size = f.stat().st_size
        print(f"{f.name:48}  {size:7} bytes  {f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    if argcomplete is not None:
        argcomplete.autocomplete(parser)
    args = parser.parse_args(argv)
    handlers = {
        "ports": cmd_ports,
        "select": cmd_select,
        "devices": cmd_devices,
        "status": cmd_status,
        "pull": cmd_pull,
        "push": cmd_push,
        "verify": cmd_verify,
        "diff": cmd_diff,
        "history": cmd_history,
        "features": cmd_features,
        "feature": cmd_feature,
        "get": cmd_get,
        "set": cmd_set,
        "cmd": cmd_cmd,
        "shell": cmd_shell,
        "list": cmd_list,
    }
    try:
        return handlers[args.cmd](args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
