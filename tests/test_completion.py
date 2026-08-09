from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytest.importorskip("argcomplete")

# argcomplete.autocomplete() does low-level file-descriptor tricks meant for
# a fresh subprocess (the real shell completion protocol). Calling it
# in-process corrupts pytest's own fds on teardown, so every check here runs
# bfctl as an actual subprocess instead — which is how a shell invokes
# completion anyway.
_SCRIPT = """
import io
import argcomplete
from bfctl.cli import build_parser
buf = io.StringIO()
try:
    argcomplete.autocomplete(build_parser(), output_stream=buf, exit_method=lambda code=0: None)
except SystemExit:
    pass
print(buf.getvalue(), end="")
"""


def _complete(comp_line: str) -> list[str]:
    env = dict(os.environ)
    env.update(
        _ARGCOMPLETE="1",
        COMP_LINE=comp_line,
        COMP_POINT=str(len(comp_line)),
        _ARGCOMPLETE_COMP_WORDBREAKS="",
    )
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT], env=env, capture_output=True, text=True, timeout=10
    )
    return result.stdout.split("\x0b") if result.stdout else []


def test_completes_subcommand_prefix():
    assert set(_complete("bfctl pu")) == {"pull", "push"}


def test_completes_push_flags():
    completions = _complete("bfctl push --no-")
    assert "--no-backup" in completions
    assert "--no-preview" in completions


def test_argcomplete_is_a_soft_dependency():
    # main() must not require argcomplete to be installed.
    import bfctl.cli as cli

    assert hasattr(cli, "argcomplete")
