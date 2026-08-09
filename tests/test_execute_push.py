from __future__ import annotations

from pathlib import Path

import bfctl.ops as ops
from bfctl.ops import PushOptions, execute_push
from bfctl.ports import PortInfo
from bfctl.verify import CompareMismatch, CompareReport, SettingKey

from conftest import HAPPY_DUMP_TEXT, MISMATCHED_DUMP_TEXT, FakeSession


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "dump.txt"
    path.write_text(text)
    return path


def _fake_port_info(device: str = "COM_FAKE") -> PortInfo:
    return PortInfo(
        device=device,
        description="fake",
        hwid="",
        vid=None,
        pid=None,
        manufacturer=None,
        product=None,
        serial_number=None,
        likely_fc=True,
    )


def test_blocked_by_validation_without_force(tmp_path):
    path = _write(tmp_path, MISMATCHED_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(session, path, PushOptions(no_preview=True))

    assert outcome.blocked is True
    assert outcome.exit_code == 3
    assert "batch start" not in session.sent


def test_force_overrides_validation(tmp_path):
    path = _write(tmp_path, MISMATCHED_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(
        session, path, PushOptions(force=True, no_preview=True), confirm=lambda r, p: True
    )

    assert outcome.blocked is False
    assert outcome.exit_code == 0
    assert "batch start" in session.sent


def test_no_preview_skips_live_fetch(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(
        session,
        path,
        PushOptions(no_preview=True, backup=False),
        confirm=lambda r, p: True,
    )

    assert outcome.preview is None
    assert "dump all" not in session.sent
    assert "diff all" not in session.sent
    assert outcome.exit_code == 0


def test_backup_runs_before_apply_by_default(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(
        session, path, PushOptions(no_preview=True), confirm=lambda r, p: True
    )

    assert outcome.backup_path is not None
    assert outcome.backup_path.is_file()
    assert session.sent.index("dump all") < session.sent.index("batch start")
    # identify() ran once for validation; the backup reuses that identity
    # instead of calling `version`/`status` again.
    assert session.sent.count("version") == 1
    assert session.sent.count("status") == 1


def test_backup_disabled_via_option(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(
        session,
        path,
        PushOptions(no_preview=True, backup=False),
        confirm=lambda r, p: True,
    )

    assert outcome.backup_path is None
    assert "dump all" not in session.sent


def test_preview_reaches_confirm_callback(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()
    seen_preview = []

    def confirm(report, preview):
        seen_preview.append(preview)
        return True

    outcome = execute_push(session, path, PushOptions(), confirm=confirm)

    assert "dump all" in session.sent
    assert "diff all" in session.sent
    assert seen_preview and seen_preview[0] is outcome.preview
    assert outcome.preview is not None


def test_user_declines_confirm_aborts(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(
        session, path, PushOptions(no_preview=True), confirm=lambda r, p: False
    )

    assert outcome.aborted is True
    assert outcome.exit_code == 1
    assert "batch start" not in session.sent


def test_apply_errors_are_reported(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession(responses={"set some_setting = 1": "###ERROR: invalid value"})

    outcome = execute_push(
        session, path, PushOptions(no_preview=True), confirm=lambda r, p: True
    )

    assert outcome.push_result is not None
    assert outcome.push_result.apply_errors
    assert outcome.exit_code == 2


def test_preloaded_text_skips_redundant_read(tmp_path, monkeypatch):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()
    calls = []
    real_load_config = ops.load_config
    monkeypatch.setattr(
        ops,
        "load_config",
        lambda p: (calls.append(p), real_load_config(p))[1],
    )

    execute_push(
        session,
        path,
        PushOptions(no_preview=True),
        text=HAPPY_DUMP_TEXT,
        confirm=lambda r, p: True,
    )

    # push_config() still loads by path internally (unrelated pre-existing
    # behavior) — the point is execute_push itself didn't load a second time.
    assert calls.count(path) <= 1


def test_successful_push_no_verify(tmp_path):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()

    outcome = execute_push(
        session, path, PushOptions(no_preview=True), confirm=lambda r, p: True
    )

    assert outcome.exit_code == 0
    assert outcome.push_result is not None
    assert not outcome.push_result.apply_errors
    assert outcome.push_result.rebooted is True
    assert outcome.verify_report is None


def test_verify_chained_and_ok(tmp_path, monkeypatch):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()
    ok_report = CompareReport(expected_count=1, matched=1)

    def fake_reconnect_and_verify(*args, **kwargs):
        return _fake_port_info(), ok_report

    monkeypatch.setattr(ops, "reconnect_and_verify", fake_reconnect_and_verify)

    outcome = execute_push(
        session,
        path,
        PushOptions(no_preview=True, do_verify=True),
        confirm=lambda r, p: True,
    )

    assert session.closed is True
    assert outcome.verify_report is ok_report
    assert outcome.exit_code == 0


def test_verify_chained_and_fails(tmp_path, monkeypatch):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()
    mismatch = CompareMismatch(
        key=SettingKey(kind="set", name="some_setting"),
        expected="1",
        actual="0",
        raw_expected="set some_setting = 1",
    )
    failing_report = CompareReport(expected_count=1, matched=0, mismatches=[mismatch])

    def fake_reconnect_and_verify(*args, **kwargs):
        return _fake_port_info(), failing_report

    monkeypatch.setattr(ops, "reconnect_and_verify", fake_reconnect_and_verify)

    outcome = execute_push(
        session,
        path,
        PushOptions(no_preview=True, do_verify=True),
        confirm=lambda r, p: True,
    )

    assert outcome.exit_code == 4


def test_verify_uses_reconnect_progress_not_general_progress(tmp_path, monkeypatch):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()
    ok_report = CompareReport(expected_count=1, matched=1)
    general_lines = []
    reconnect_lines = []

    def fake_reconnect_and_verify(*args, progress=None, **kwargs):
        progress("waiting for FC USB…")
        return _fake_port_info(), ok_report

    monkeypatch.setattr(ops, "reconnect_and_verify", fake_reconnect_and_verify)

    execute_push(
        session,
        path,
        PushOptions(no_preview=True, do_verify=True),
        confirm=lambda r, p: True,
        progress=general_lines.append,
        reconnect_progress=reconnect_lines.append,
    )

    assert reconnect_lines == ["waiting for FC USB…"]
    assert "waiting for FC USB…" not in general_lines


def test_verify_without_reboot_reopens_directly_no_wait(tmp_path, monkeypatch):
    # --no-reboot keeps the link up: verify should reopen the port directly
    # (like the pre-refactor flow), not wait_for_fc-poll via reconnect_and_verify.
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession()
    verify_session = FakeSession(
        responses={"dump all": HAPPY_DUMP_TEXT, "diff all": HAPPY_DUMP_TEXT}
    )

    def fake_reconnect_and_verify(*args, **kwargs):
        raise AssertionError("should not wait_for_fc when the link never dropped")

    monkeypatch.setattr(ops, "reconnect_and_verify", fake_reconnect_and_verify)
    monkeypatch.setattr(ops, "BetaflightSession", lambda port, baud=115200: verify_session)

    outcome = execute_push(
        session,
        path,
        PushOptions(no_preview=True, do_verify=True, no_reboot=True),
        confirm=lambda r, p: True,
    )

    assert verify_session.sent  # reused the direct-reopen path
    assert outcome.verify_report is not None
    assert outcome.exit_code == 0


def test_apply_error_exit_code_wins_over_failed_verify(tmp_path, monkeypatch):
    path = _write(tmp_path, HAPPY_DUMP_TEXT)
    session = FakeSession(responses={"set some_setting = 1": "###ERROR: invalid value"})
    mismatch = CompareMismatch(
        key=SettingKey(kind="set", name="some_setting"),
        expected="1",
        actual="0",
        raw_expected="set some_setting = 1",
    )
    failing_report = CompareReport(expected_count=1, matched=0, mismatches=[mismatch])

    def fake_reconnect_and_verify(*args, **kwargs):
        return _fake_port_info(), failing_report

    monkeypatch.setattr(ops, "reconnect_and_verify", fake_reconnect_and_verify)

    outcome = execute_push(
        session,
        path,
        PushOptions(no_preview=True, do_verify=True),
        confirm=lambda r, p: True,
    )

    # apply errors (2) take precedence over a failed verify (4).
    assert outcome.exit_code == 2
