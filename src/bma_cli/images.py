"""Helpers for selecting and displaying BMA images."""

from __future__ import annotations

import os
import shutil
import sys
from enum import StrEnum
from typing import TYPE_CHECKING

import typer
from PIL import Image

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

MIN_IMAGE_WIDTH = 576


class Viewer(StrEnum):
    """Supported image viewers for interactive review."""

    AUTO = "auto"
    INLINE = "inline"
    XDG_OPEN = "xdg-open"


def parse_size(size: str) -> tuple[int, int] | None:
    """Parse a 'WIDTH*HEIGHT' size key into (width, height)."""
    width_str, sep, height_str = size.partition("*")
    if not sep:
        return None
    try:
        return int(width_str), int(height_str)
    except ValueError:
        return None


def pick_small_image_url(fileinfo: Mapping[str, object], min_width: int = MIN_IMAGE_WIDTH) -> str | None:
    """Pick a reasonably small image download URL from BMA file metadata."""
    links = fileinfo.get("links")
    downloads = links.get("downloads") if isinstance(links, dict) else None
    if not isinstance(downloads, dict):
        return None

    candidates = [
        (dims[0], dims[1], url)
        for aspect_ratio, versions in downloads.items()
        if aspect_ratio != "original" and isinstance(versions, dict)
        for size, url in versions.items()
        if isinstance(size, str) and isinstance(url, str) and (dims := parse_size(size)) is not None
    ]
    if not candidates:
        original = downloads.get("original")
        return original if isinstance(original, str) else None

    big_enough = [candidate for candidate in candidates if candidate[0] >= min_width]
    chosen = min(big_enough) if big_enough else max(candidates)
    return chosen[2]


def supports_inline_terminal() -> bool:
    """Return True if stdout is a TTY that likely supports 24-bit ANSI colours."""
    if not sys.stdout.isatty():
        return False
    if os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}:
        return True
    term = os.environ.get("TERM", "").lower()
    return any(token in term for token in ("kitty", "ghostty", "wezterm"))


def resolve_viewer(viewer: Viewer) -> Viewer:
    """Resolve AUTO to INLINE when the terminal supports 24-bit colour, else XDG_OPEN."""
    if viewer != Viewer.AUTO:
        return viewer
    return Viewer.INLINE if supports_inline_terminal() else Viewer.XDG_OPEN


def open_externally(image_path: Path) -> bool:
    """Open an image with the system's external viewer."""
    try:
        return typer.launch(str(image_path)) == 0
    except OSError:
        return False


def render_inline_image(image_path: Path) -> None:
    """Render an image inline using 24-bit ANSI half-block characters."""
    size = shutil.get_terminal_size(fallback=(80, 24))
    max_cols = max(20, size.columns - 1)
    max_rows = max(10, (size.lines - 10) * 2)
    with Image.open(image_path) as source:
        image = source.convert("RGB")
        image.thumbnail((max_cols, max_rows), Image.Resampling.LANCZOS)
        cols, rows = image.size
        pixels = image.load()
        if pixels is None:
            return
        for y in range(0, rows, 2):
            line = "".join(
                f"\x1b[38;2;{top[0]};{top[1]};{top[2]}m\x1b[48;2;{bot[0]};{bot[1]};{bot[2]}m▀"
                for x in range(cols)
                for top in (pixels[x, y],)
                for bot in (pixels[x, y + 1] if y + 1 < rows else top,)
            )
            typer.echo(f"{line}\x1b[0m")


def display_image(image_path: Path, viewer: Viewer) -> None:
    """Show the image using the selected viewer, falling back to inline if external fails."""
    if viewer == Viewer.INLINE:
        render_inline_image(image_path)
    elif not open_externally(image_path):
        typer.echo("Could not open external image viewer; falling back to inline.", err=True)
        render_inline_image(image_path)
