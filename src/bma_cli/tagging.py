"""Automatic tagging and interactive review helpers for bma-cli."""

from __future__ import annotations

import os
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from bma_client_lib import BmaClient, ImageTagger

from bma_cli.images import MIN_IMAGE_WIDTH, Viewer, display_image, open_externally, pick_small_image_url

if TYPE_CHECKING:
    from collections.abc import Mapping

REVIEW_PAGE_SIZE = 100
REVIEW_MIN_WIDTH = 1024


@dataclass(frozen=True)
class ReviewConfig:
    """Options controlling an interactive review session."""

    viewer: Viewer
    dry_run: bool = False
    offset: int = 0
    limit: int | None = None
    include_tagged: bool = False
    app_name: str = "bma-cli"


def parse_tags(raw: str) -> list[str]:
    """Parse a comma-separated tag string into a deduplicated lowercase list."""
    return list(dict.fromkeys(tag.strip().lower() for tag in raw.split(",") if tag.strip()))


def load_tagger(*, model: str | None = None, mmproj: str | None = None) -> ImageTagger | None:
    """Load the automatic image tagger, returning None if unavailable."""
    kwargs = {key: value for key, value in (("model_path", model), ("mmproj_path", mmproj)) if value is not None}
    try:
        return ImageTagger(**kwargs)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"Warning: automatic tagger unavailable: {exc}", err=True)
        return None


def suggest_tags(tagger: ImageTagger, image_path: Path, label: str) -> list[str] | None:
    """Run the tagger on a local image, returning None on error."""
    try:
        return tagger.suggest_tags(image_path)
    except (OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"Warning: automatic tagging failed for {label}: {exc}", err=True)
        return None


def existing_tags(fileinfo: Mapping[str, object]) -> tuple[list[str], set[str]]:
    """Return display names and lowercased names/slugs of tags already on a file."""
    raw_tags = fileinfo.get("tags")
    if not isinstance(raw_tags, list):
        return [], set()
    tag_dicts = [tag for tag in raw_tags if isinstance(tag, dict)]
    names = [tag["name"] for tag in tag_dicts if isinstance(tag.get("name"), str)]
    keys = {
        value.lower() for tag in tag_dicts for field in ("name", "slug") if isinstance(value := tag.get(field), str)
    }
    return names, keys


def prompt_choice(message: str, choices: set[str], *, default: str) -> str:
    """Prompt until the user enters one of the allowed choices."""
    while True:
        value = typer.prompt(message, default=default).strip().lower()
        if value in choices:
            return value
        typer.echo(f"Please enter one of: {', '.join(sorted(choices))}")


def prompt_edit_tags(initial: list[str]) -> list[str]:
    """Prompt for comma-separated tags with the input pre-populated for inline editing."""
    prefill = ", ".join(initial)
    if sys.stdin.isatty():
        try:
            import readline  # noqa: PLC0415
        except ImportError:
            pass
        else:
            readline.set_startup_hook(lambda: readline.insert_text(prefill))
            try:
                raw = input("Tags (comma-separated): ")
            except (EOFError, KeyboardInterrupt) as exc:
                raise typer.Abort from exc
            finally:
                readline.set_startup_hook()
            return parse_tags(raw)
    raw = typer.prompt("Tags (comma-separated)", default=prefill)
    return parse_tags(raw)


def review_tags(suggested: list[str], *, auto_accept: bool) -> list[str]:
    """Show suggested tags and let the user accept, edit or skip them."""
    if not suggested:
        typer.echo("No tags suggested.")
        return []
    typer.echo(f"Suggested tags: {', '.join(suggested)}")
    if auto_accept:
        return suggested
    action = prompt_choice("Action ([a]ccept/[e]dit/[s]kip)", {"a", "e", "s"}, default="a")
    if action == "s":
        return []
    if action == "a":
        return suggested
    return prompt_edit_tags(suggested)


def download_image(
    client: BmaClient,
    fileinfo: Mapping[str, object],
    dest_dir: Path,
    *,
    min_width: int = MIN_IMAGE_WIDTH,
) -> Path | None:
    """Download a scaled version of an image file into dest_dir."""
    file_uuid = str(fileinfo.get("uuid", ""))
    url = pick_small_image_url(fileinfo, min_width=min_width)
    if url is None:
        typer.echo(f"Skipping {file_uuid}: no usable image URL.", err=True)
        return None
    local_path = dest_dir / f"{file_uuid}{Path(url).suffix or '.img'}"
    client.download(url=client.base_url + url, path=local_path)
    return local_path


def autotag_file(client: BmaClient, tagger: ImageTagger, file_uuid: uuid.UUID, *, auto_accept: bool) -> None:
    """Suggest and apply tags for a single existing image file."""
    fileinfo = client.get_file_info(file_uuid=file_uuid)
    if fileinfo.get("filetype") != "image":
        typer.echo(f"Skipping {file_uuid}: not an image.")
        return
    typer.echo(f"Autotagging {file_uuid}...")
    with tempfile.TemporaryDirectory() as tmpdir:
        local_path = download_image(client, fileinfo, Path(tmpdir))
        if local_path is None:
            return
        suggested = suggest_tags(tagger, local_path, str(file_uuid))
    if suggested is None:
        return
    _, existing_keys = existing_tags(fileinfo)
    new_tags = [tag for tag in suggested if tag.lower() not in existing_keys]
    tags = review_tags(new_tags, auto_accept=auto_accept)
    if not tags:
        typer.echo(f"No tags applied to {file_uuid}.")
        return
    client.tag_file(file_uuid=file_uuid, tags=tags)
    typer.echo(f"Tagged {file_uuid} with: {', '.join(tags)}")


def xdg_cache_home() -> Path:
    """Return XDG_CACHE_HOME or the spec fallback ~/.cache."""
    cache_home = os.environ.get("XDG_CACHE_HOME")
    return Path(cache_home).expanduser() if cache_home else Path.home() / ".cache"


def fetch_image_page(
    client: BmaClient,
    *,
    offset: int,
    limit: int = REVIEW_PAGE_SIZE,
    untagged: bool | None = None,
) -> list[dict[str, object]]:
    """Fetch a page of image metadata from the API."""
    params = {"filetypes": "image", "limit": limit, "offset": offset}
    if untagged is not None:
        params["untagged"] = str(untagged).lower()
    response = client.client.get(client.base_url + "/api/v1/json/files/", params=params)
    response.raise_for_status()
    images = response.json().get("bma_response")
    return images if isinstance(images, list) else []


def review_image(
    client: BmaClient,
    fileinfo: dict[str, object],
    image_path: Path,
    suggested: list[str],
    config: ReviewConfig,
) -> str:
    """Show one image and prompt for accept/edit/skip/back/open/quit."""
    file_uuid = str(fileinfo.get("uuid", ""))
    existing_names, existing_keys = existing_tags(fileinfo)
    new_tags = [tag for tag in suggested if tag.lower() not in existing_keys]
    typer.echo("")
    typer.echo(f"Image {file_uuid}: {fileinfo.get('title', '')}")
    typer.echo(f"Existing tags: {', '.join(existing_names) if existing_names else '(none)'}")
    typer.echo(f"Suggested new tags: {', '.join(new_tags) if new_tags else '(none)'}")
    display_image(image_path, config.viewer)
    while True:
        action = prompt_choice(
            "Action ([a]ccept/[e]dit/[s]kip/[b]ack/[o]pen/[q]uit)",
            {"a", "e", "s", "b", "o", "q"},
            default="a",
        )
        if action == "o":
            if not open_externally(image_path):
                typer.echo("Could not open an external image viewer; try --viewer inline.", err=True)
            continue
        if action in {"b", "q", "s"}:
            return action
        tags = prompt_edit_tags(new_tags or suggested) if action == "e" else new_tags
        if not tags:
            typer.echo("No new tags to apply.")
            return "s"
        if config.dry_run:
            typer.echo(f"DRY RUN: would tag {file_uuid} with: {', '.join(tags)}")
        else:
            fileinfo["tags"] = client.tag_file(file_uuid=uuid.UUID(file_uuid), tags=tags)
            typer.echo(f"Tagged {file_uuid} with: {', '.join(tags)}")
        return "a"


def review_images(client: BmaClient, tagger: ImageTagger, config: ReviewConfig) -> None:
    """Review images from the API page by page, supporting back navigation."""
    images: list[dict[str, object]] = []
    cache: dict[str, tuple[Path, list[str]]] = {}
    index = 0
    cache_root = xdg_cache_home() / config.app_name
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="review-", dir=cache_root) as tmpdir:
        while config.limit is None or index < config.limit:
            if index >= len(images):
                page = fetch_image_page(
                    client,
                    offset=config.offset + len(images),
                    untagged=None if config.include_tagged else True,
                )
                if not page:
                    typer.echo("No more images." if config.include_tagged else "No more untagged images.")
                    return
                images.extend(page)
            fileinfo = images[index]
            file_uuid = str(fileinfo.get("uuid", ""))
            if file_uuid not in cache:
                local_path = download_image(client, fileinfo, Path(tmpdir), min_width=REVIEW_MIN_WIDTH)
                if local_path is None:
                    index += 1
                    continue
                suggested = suggest_tags(tagger, local_path, file_uuid)
                if suggested is None:
                    index += 1
                    continue
                cache[file_uuid] = (local_path, suggested)
            local_path, suggested = cache[file_uuid]
            action = review_image(client, fileinfo, local_path, suggested, config)
            if action == "q":
                return
            if action == "b":
                if index == 0:
                    typer.echo("Already at the first image.")
                else:
                    index -= 1
                continue
            index += 1
    typer.echo("Done.")
