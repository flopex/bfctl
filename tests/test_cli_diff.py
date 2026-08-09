from __future__ import annotations

import argparse
from pathlib import Path

from bfctl.cli import cmd_diff
from conftest import HAPPY_DUMP_TEXT


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _args(file_a: Path, file_b: Path, *, max_show: int = 0) -> argparse.Namespace:
    return argparse.Namespace(file_a=str(file_a), file_b=str(file_b), max_show=max_show)


def test_diff_identical_files_is_ok(tmp_path, capsys):
    a = _write(tmp_path, "a.txt", HAPPY_DUMP_TEXT)
    b = _write(tmp_path, "b.txt", HAPPY_DUMP_TEXT)

    code = cmd_diff(_args(a, b))

    assert code == 0
    out = capsys.readouterr().out
    assert "Comparing" in out


def test_diff_reports_mismatch_and_nonzero_exit(tmp_path, capsys):
    a = _write(tmp_path, "a.txt", "set some_setting = 1\n")
    b = _write(tmp_path, "b.txt", "set some_setting = 2\n")

    code = cmd_diff(_args(a, b))

    assert code == 1
    out = capsys.readouterr().out
    assert "some_setting" in out
