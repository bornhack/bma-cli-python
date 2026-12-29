"""The BMA CLI wrapper."""

import json
import logging
import uuid
from datetime import UTC, datetime
from importlib.metadata import version as get_version
from pathlib import Path
from typing import Annotated

import typer
from bma_client_lib import BmaClient, ImageTagger
from bma_client_lib.datastructures import JobNotSupportedError, job_types

from bma_cli.images import Viewer, resolve_viewer
from bma_cli.tagging import (
    ReviewConfig,
    autotag_file,
    load_tagger,
    parse_tags,
    review_images,
    review_tags,
    suggest_tags,
)

APP_NAME = "bma-cli"
app = typer.Typer()
app_dir = typer.get_app_dir(APP_NAME)
config_path = Path(app_dir) / "bma_cli_config.json"

logger = logging.getLogger("bma_cli")

# configure loglevel
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s.%(funcName)s():%(lineno)i:  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S %z",
)
logging.getLogger("bma_cli").setLevel(logging.DEBUG)
logging.getLogger("bma_client").setLevel(logging.DEBUG)


@app.command()
def version() -> None:
    """Return the version of bma-cli and bma-client."""
    typer.echo(f"bma-cli version {get_version('bma-cli')}")
    typer.echo(f"bma-client-lib version {get_version('bma-client-lib')}")


@app.command()
def fileinfo(file_uuid: uuid.UUID) -> None:
    """Get info for a file."""
    client, config = init()
    info = client.get_file_info(file_uuid=file_uuid)
    typer.echo(json.dumps(info))


@app.command()
def jobs(jobfilter: str = "?limit=0&finished=false") -> None:
    """Get info on unfinished jobs."""
    client, config = init()
    jobs = client.get_jobs(job_filter=jobfilter)
    typer.echo(json.dumps(jobs))
    typer.echo(f"Total {len(jobs)} jobs returned by filter {filter}.", err=True)


@app.command()
def download(file_uuid: uuid.UUID) -> None:
    """Download a file."""
    client, config = init()
    fileinfo = client.download(file_uuid=file_uuid)
    path = Path(config["path"], fileinfo["filename"])
    typer.echo(f"File downloaded to {path}")


@app.command()
def grind() -> None:
    """Get jobs from the server and handle them."""
    client, config = init()
    # keep track of failing jobs to prevent getting them assigned again
    failed_jobs: set[str] = set()
    # run in a loop to make sure jobs created as a result of other jobs being completed are all processed
    while True:
        # first get any unfinished jobs already assigned to this client
        job_filter = f"?limit=0&finished=false&client_uuid={client.uuid}"
        if failed_jobs:
            job_filter += f"&skip_jobs={','.join(failed_jobs)}"
        jobs = client.get_jobs(job_filter=job_filter)
        if not jobs:
            # no unfinished jobs assigned to this client, ask for new assignment,
            # but skip jobs which previously failed
            job_filter = f"?skip_jobs={','.join(failed_jobs)}" if failed_jobs else ""
            jobs = client.get_job_assignment(job_filter=job_filter)

        if not jobs:
            typer.echo("Nothing left to do.")
            break

        # loop over jobs and handle each
        typer.echo(f"Processing {len(jobs)} jobs for file {jobs[0]['basefile_uuid']} ...")
        for dictjob in jobs:
            job = job_types[dictjob["job_type"]](**dictjob)
            typer.echo(f"Handling {job.job_type} {job.job_uuid} ...")
            try:
                client.handle_job(job=job)
            except JobNotSupportedError:
                logger.exception(f"Job {job.job_uuid} not supported")
                failed_jobs.add(str(job.job_uuid))
                client.unassign_job(job=job)
                continue
    typer.echo("Done grinding for now!")


@app.command()
def upload(
    files: list[str],
    autotag: bool = typer.Option(  # noqa: FBT001
        False,  # noqa: FBT003
        "--autotag",
        help="Use the automatic image tagger to suggest tags for images.",
    ),
    auto_accept: bool = typer.Option(  # noqa: FBT001
        False,  # noqa: FBT003
        "--auto-accept",
        help="Accept suggested tags without prompting (only with --autotag).",
    ),
    model: str | None = typer.Option(None, "--model", help="GGUF model path or hf: reference for the tagger."),
    mmproj: str | None = typer.Option(None, "--mmproj", help="Multimodal projector path or hf: reference."),
) -> None:
    """Loop over files and upload each."""
    client, config = init()
    tagger: ImageTagger | None = None
    tagger_loaded = False
    file_uuids = []
    for f in files:
        pf = Path(f)
        if pf.is_dir():
            continue
        tags: list[str] = []
        if autotag and client.get_filetype(pf) == "image":
            if not tagger_loaded:
                tagger = load_tagger(model=model, mmproj=mmproj)
                tagger_loaded = True
            if tagger is not None:
                typer.echo(f"Autotagging {f}...")
                suggested = suggest_tags(tagger, pf, f)
                if suggested is not None:
                    tags = review_tags(suggested, auto_accept=auto_accept)
        typer.echo(f"Uploading file {f}...")
        result = client.upload_file(
            path=pf,
            file_license=config["license"],
            attribution=config["attribution"],
            tags=tags or None,
        )
        metadata = result["bma_response"]
        typer.echo(f"File {metadata['uuid']} uploaded OK!")
        file_uuids.append(metadata["uuid"])
    typer.echo(f"Finished uploading {len(file_uuids)} files, creating album...")
    now = datetime.isoformat(datetime.now(tz=UTC))
    album = client.create_album(file_uuids=file_uuids, title=f"Created-{now}", description=f"Created-{now}")
    url = f"{client.base_url}/albums/{album['uuid']}/"
    if config.get("handle_jobs"):
        grind()
    typer.echo(f"Created album {album['uuid']} with the uploaded file(s) see it at {url}")
    typer.echo("Done!")


@app.command()
def tag(  # noqa: PLR0913, PLR0917
    file_uuids: list[uuid.UUID],
    tags_option: str | None = typer.Option(None, "--tags", help="Comma-separated tags to apply manually."),
    autotag: bool = typer.Option(  # noqa: FBT001
        False,  # noqa: FBT003
        "--autotag",
        help="Use the automatic image tagger to suggest tags for images.",
    ),
    auto_accept: bool = typer.Option(  # noqa: FBT001
        False,  # noqa: FBT003
        "--auto-accept",
        help="Accept suggested tags without prompting (only with --autotag).",
    ),
    model: str | None = typer.Option(None, "--model", help="GGUF model path or hf: reference for the tagger."),
    mmproj: str | None = typer.Option(None, "--mmproj", help="Multimodal projector path or hf: reference."),
) -> None:
    """Tag existing file(s) manually with --tags or with --autotag (requires curator permissions)."""
    client, _config = init()
    if (tags_option is not None) == autotag:
        typer.echo("Provide either --tags or --autotag (not both).", err=True)
        raise typer.Exit(1)
    if auto_accept and not autotag:
        typer.echo("--auto-accept only applies together with --autotag.", err=True)
        raise typer.Exit(1)

    if tags_option is not None:
        tags = parse_tags(tags_option)
        if not tags:
            typer.echo("No tags given.", err=True)
            raise typer.Exit(1)
        for file_uuid in file_uuids:
            client.tag_file(file_uuid=file_uuid, tags=tags)
            typer.echo(f"Tagged {file_uuid} with: {', '.join(tags)}")
        return

    tagger = load_tagger(model=model, mmproj=mmproj)
    if tagger is None:
        raise typer.Exit(1)
    for file_uuid in file_uuids:
        autotag_file(client, tagger, file_uuid, auto_accept=auto_accept)


@app.command()
def exif(path: Path) -> None:
    """Get and return exif for a local file."""
    client, config = init()
    typer.echo(json.dumps(client.get_exif(fname=path)))


@app.command()
def settings() -> None:
    """Get and return settings from the BMA server."""
    client, config = init()
    typer.echo(json.dumps(client.get_server_settings()))


@app.command()
def tag_review(  # noqa: PLR0913, PLR0917
    viewer: Annotated[
        Viewer,
        typer.Option("--viewer", help="Image viewer: auto, inline or xdg-open."),
    ] = Viewer.AUTO,
    dry_run: bool = typer.Option(  # noqa: FBT001
        False,  # noqa: FBT003
        "--dry-run",
        help="Show suggested tags without applying them.",
    ),
    offset: int = typer.Option(0, "--offset", min=0, help="Skip this many images."),
    limit: int | None = typer.Option(None, "--limit", min=1, help="Maximum number of images to review."),
    include_tagged: bool = typer.Option(  # noqa: FBT001
        False,  # noqa: FBT003
        "--include-tagged",
        help="Include already-tagged images (default: untagged images only).",
    ),
    model: str | None = typer.Option(None, "--model", help="GGUF model path or hf: reference for the tagger."),
    mmproj: str | None = typer.Option(None, "--mmproj", help="Multimodal projector path or hf: reference."),
) -> None:
    """Interactively review and tag existing images with the automatic tagger."""
    client, _config = init()
    tagger = load_tagger(model=model, mmproj=mmproj)
    if tagger is None:
        raise typer.Exit(1)
    config = ReviewConfig(
        viewer=resolve_viewer(viewer),
        dry_run=dry_run,
        offset=offset,
        limit=limit,
        include_tagged=include_tagged,
        app_name=APP_NAME,
    )
    review_images(client, tagger, config)


def load_config() -> dict[str, str]:
    """Load config file."""
    # bail out on missing config
    if not config_path.is_file():
        typer.echo(f"Config file {config_path} not found")
        raise typer.Exit(1)

    # read config file
    with config_path.open() as f:
        config = f.read()

    # parse json and return config dict
    return json.loads(config)


def get_client(config: dict[str, str]) -> BmaClient:
    """Initialise client."""
    return BmaClient(
        oauth_client_id=config["oauth_client_id"],
        refresh_token=config["refresh_token"],
        path=Path(config["path"]),
        base_url=config["bma_url"],
        client_uuid=config["client_uuid"],
    )


def init() -> tuple[BmaClient, dict[str, str]]:
    """Load config file and get client."""
    config = load_config()
    logger.debug(f"loaded config: {config}")
    client = get_client(config=config)

    # save refresh token to config
    config["refresh_token"] = client.refresh_token
    logger.debug(f"Wrote updated refresh_token to config: {config}")
    with config_path.open("w") as f:
        f.write(json.dumps(config))
    return client, config


if __name__ == "__main__":
    app()
