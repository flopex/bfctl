"""Local config dump storage under ./configs (or a custom dir)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parent.parent / "configs"


def _slug(value: str, *, keep_case: bool = True) -> str:
    """Sanitize for filenames; keep board-name case by default (TUNERCF405)."""
    value = value.strip()
    if not keep_case:
        value = value.lower()
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value)
    value = re.sub(r"-{2,}", "-", value).strip("-._")
    return value or "drone"


def config_dir(base: Path | None = None) -> Path:
    path = Path(base) if base else DEFAULT_CONFIG_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def make_filename(
    *,
    name: str | None = None,
    board: str | None = None,
    kind: str = "diff",
    stamped: bool = False,
) -> str:
    """Build a dump filename.

    - Explicit ``name`` → that stem (``.txt`` added if missing).
    - Default → ``{BOARD}.txt`` e.g. ``TUNERCF405.txt``.
    - ``stamped=True`` → ``{BOARD}-{kind}-{timestamp}.txt``.
    """
    if name:
        stem = _slug(name)
        if not stem.lower().endswith(".txt"):
            stem = f"{stem}.txt"
        return stem
    board_part = _slug(board) if board else "fc"
    if stamped:
        return f"{board_part}-{kind}-{timestamp()}.txt"
    return f"{board_part}.txt"


def save_config(
    content: str,
    *,
    name: str | None = None,
    board: str | None = None,
    kind: str = "diff",
    stamped: bool = False,
    directory: Path | None = None,
    header_extra: dict[str, str] | None = None,
) -> Path:
    directory = config_dir(directory)
    filename = make_filename(name=name, board=board, kind=kind, stamped=stamped)
    path = directory / filename

    header_lines = [
        f"# bfctl saved {timestamp()}",
        f"# kind: {kind}",
    ]
    if board:
        header_lines.append(f"# board: {board}")
    if header_extra:
        for k, v in header_extra.items():
            header_lines.append(f"# {k}: {v}")
    header_lines.append("#")
    header_lines.append("")

    body = content if content.endswith("\n") else content + "\n"
    path.write_text("\n".join(header_lines) + body, encoding="utf-8")
    return path


def load_config(path: Path | str) -> str:
    p = Path(path)
    if not p.is_file():
        # Allow bare names relative to configs/
        alt = config_dir() / path
        if alt.is_file():
            p = alt
        else:
            raise FileNotFoundError(f"Config not found: {path}")
    return p.read_text(encoding="utf-8")


def list_configs(directory: Path | None = None) -> list[Path]:
    directory = config_dir(directory)
    files = sorted(directory.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files


_TIMESTAMPED_NAME_RE = re.compile(r"^(?P<board>.+)-(?P<kind>dump|diff)-(?P<ts>\d{8}T\d{6}Z)\.txt$")


def find_backups(
    board: str, *, kind: str = "diff", directory: Path | None = None
) -> list[Path]:
    """Timestamped backups for *board* (from ``bfctl pull --timestamp`` or an
    auto-backup before push), oldest first. Untimestamped ``{board}.txt``
    files are excluded — they get overwritten each pull and don't form a
    lineage.
    """
    directory = config_dir(directory)
    board_slug = _slug(board)
    matches: list[tuple[str, Path]] = []
    for path in directory.glob(f"{board_slug}-{kind}-*.txt"):
        m = _TIMESTAMPED_NAME_RE.match(path.name)
        if m and m.group("board") == board_slug and m.group("kind") == kind:
            matches.append((m.group("ts"), path))
    matches.sort(key=lambda item: item[0])
    return [path for _, path in matches]
