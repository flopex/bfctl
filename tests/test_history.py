from __future__ import annotations

import argparse

import bfctl.cli as cli
from bfctl.store import find_backups


def _seed_backup(tmp_path, board, kind, ts, content):
    path = tmp_path / f"{board}-{kind}-{ts}.txt"
    path.write_text(content)
    return path


def test_find_backups_sorts_oldest_first(tmp_path):
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260101T000000Z", "a")
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260103T000000Z", "c")
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260102T000000Z", "b")

    backups = find_backups("TUNERCF405", kind="diff", directory=tmp_path)

    assert [p.read_text() for p in backups] == ["a", "b", "c"]


def test_find_backups_filters_by_kind(tmp_path):
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260101T000000Z", "a")
    _seed_backup(tmp_path, "TUNERCF405", "dump", "20260102T000000Z", "b")

    assert len(find_backups("TUNERCF405", kind="diff", directory=tmp_path)) == 1
    assert len(find_backups("TUNERCF405", kind="dump", directory=tmp_path)) == 1


def test_find_backups_excludes_untimestamped_and_other_boards(tmp_path):
    (tmp_path / "TUNERCF405.txt").write_text("untimestamped")
    _seed_backup(tmp_path, "OTHERBOARD", "diff", "20260101T000000Z", "not mine")
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260101T000000Z", "mine")

    backups = find_backups("TUNERCF405", kind="diff", directory=tmp_path)

    assert len(backups) == 1
    assert backups[0].read_text() == "mine"


def test_find_backups_slugs_board_name_for_matching(tmp_path):
    # save_config's own slugging turns spaces/odd chars into '-'; find_backups
    # must slug its query the same way to still find them.
    _seed_backup(tmp_path, "MY-DRONE", "diff", "20260101T000000Z", "x")

    backups = find_backups("MY DRONE!", kind="diff", directory=tmp_path)

    assert len(backups) == 1


def test_cmd_history_reports_insufficient_backups(tmp_path, capsys):
    args = argparse.Namespace(board="TUNERCF405", mode="diff", dir=tmp_path, max_show=0)

    code = cli.cmd_history(args)

    assert code == 0
    assert "Need at least 2" in capsys.readouterr().out


def test_cmd_history_shows_transitions_between_backups(tmp_path, capsys):
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260101T000000Z", "set some_setting = 1\n")
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260102T000000Z", "set some_setting = 2\n")
    args = argparse.Namespace(board="TUNERCF405", mode="diff", dir=tmp_path, max_show=0)

    code = cli.cmd_history(args)

    assert code == 0
    out = capsys.readouterr().out
    assert "1 transition(s)" in out
    assert "some_setting" in out


def test_cmd_history_reports_no_changes_between_identical_backups(tmp_path, capsys):
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260101T000000Z", "set some_setting = 1\n")
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260102T000000Z", "set some_setting = 1\n")
    args = argparse.Namespace(board="TUNERCF405", mode="diff", dir=tmp_path, max_show=0)

    code = cli.cmd_history(args)

    assert code == 0
    assert "(no changes)" in capsys.readouterr().out


def test_cmd_history_detects_a_newly_added_setting(tmp_path, capsys):
    # compare_configs() is a one-way "expected subset of live" check, so a
    # setting that's new in the *later* file is invisible to a single forward
    # pass — history must catch it via the backward pass too.
    _seed_backup(tmp_path, "TUNERCF405", "diff", "20260101T000000Z", "set some_setting = 1\n")
    _seed_backup(
        tmp_path,
        "TUNERCF405",
        "diff",
        "20260102T000000Z",
        "set some_setting = 1\nset new_setting = 42\n",
    )
    args = argparse.Namespace(board="TUNERCF405", mode="diff", dir=tmp_path, max_show=0)

    code = cli.cmd_history(args)

    assert code == 0
    out = capsys.readouterr().out
    assert "(no changes)" not in out
    assert "Newly added" in out
    assert "new_setting" in out
