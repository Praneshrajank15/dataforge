"""CLI for reviewing an exchange packet against independently pinned evidence."""

from __future__ import annotations

import json
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer


class ReviewFormat(str, Enum):
    json = "json"
    html = "html"


def review_release_command(
    packet: Annotated[Path, typer.Argument(help="Path to the release packet JSON.")],
    authority_lock: Annotated[
        Path, typer.Option("--authority-lock", help="Independently trusted authority lock JSON.")
    ],
    output_format: Annotated[
        ReviewFormat, typer.Option("--format", help="Decision output format.")
    ] = ReviewFormat.json,
) -> None:
    """Review local release artifacts and print the decision with its evidence."""
    from dataforge.release.country_codes_review import EXIT_CODES, review_release

    report = review_release(packet, authority_lock)
    if output_format is ReviewFormat.html:
        from dataforge.release.review_html import render_review

        typer.echo(render_review(report))
    else:
        typer.echo(json.dumps(report, indent=2, sort_keys=True))
    raise typer.Exit(code=EXIT_CODES[report["action"]])
