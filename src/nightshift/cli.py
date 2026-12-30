"""Command-line entry point for Night Shift."""

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import typer

from nightshift import workspace

app = typer.Typer(
    name="nightshift", no_args_is_help=True, add_completion=False, pretty_exceptions_enable=False
)


@app.callback(invoke_without_command=True)
def main(
    show_version: Annotated[
        bool, typer.Option("--version", is_eager=True, help="Show the installed version and exit.")
    ] = False,
) -> None:
    """Inspect an offline team with Night Shift."""
    if show_version:
        typer.echo(f"nightshift {version('night-shift')}")
        raise typer.Exit()


@contextmanager
def _diagnostics() -> Iterator[None]:
    try:
        yield
    except workspace.SetupError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from None
    except OSError:
        typer.echo("Error: Check local file permissions and free space.", err=True)
        raise typer.Exit(1) from None


@app.command()
def init(
    template: Annotated[str | None, typer.Option(help="Use sample for scripted setup.")] = None,
    output: Annotated[str | None, typer.Option(help="New folder in the current directory.")] = None,
    writer: Annotated[bool, typer.Option("--writer", help="Include the draft writer.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview without writing.")] = False,
) -> None:
    """Create an offline sample team. Omit --template for the interactive wizard."""
    with _diagnostics():
        interactive = template is None
        if interactive:
            if output is None:
                output = typer.prompt("Output folder", default="sample-team")
            writer = writer or typer.confirm("Include a draft writer?", default=False)
        elif template != "sample":
            raise workspace.SetupError("Use --template sample for offline setup.")
        name = "sample-team" if output is None else output
        target = workspace.destination(name)
        team, files = workspace.plan(writer)
        typer.echo("Offline sample | owner acceptance | outbound network disabled")
        for agent in team.agents:
            typer.echo(f"  {agent.id} -> {agent.output}    {', '.join(agent.capabilities)}")
        typer.echo(f"New files in ./{target}/")
        for path in files:
            typer.echo(f"  {path}")
        if dry_run:
            typer.echo("Preview only. No files written.")
            return
        if interactive and not typer.confirm("Create this team?", default=False):
            typer.echo("Cancelled. No files written.")
            return
        workspace.create(name, files)
        typer.echo(f"Created. Try nightshift validate --config ./{target}/team.toml")


ConfigPath = Annotated[str, typer.Option("--config", help="Path to the team's TOML file.")]


@app.command()
def validate(config: ConfigPath) -> None:
    """Validate team profiles and the adjacent offline policy."""
    with _diagnostics():
        path = Path(config)
        team = workspace.load_team(path)
        workspace.check_policy(path.parent)
        typer.echo(f"Valid team v{team.schema_version}. {len(team.agents)} roles. Policy OK.")


@app.command()
def doctor(
    config: ConfigPath,
    offline: Annotated[bool, typer.Option("--offline", help="Required for local checks.")] = False,
) -> None:
    """Check versions, team policy, workspace and temporary storage offline."""
    with _diagnostics():
        if not offline:
            raise workspace.SetupError("Specify --offline. Online checks are unavailable.")
        typer.echo(f"OK versions    {workspace.check_versions()}")
        path = Path(config)
        team = workspace.load_team(path)
        workspace.check_policy(path.parent)
        typer.echo("OK policy      offline, owner acceptance")
        workspace.check_workspace(path.parent, team)
        typer.echo("OK workspace   role and skill files present")
        workspace.check_storage(path.parent)
        typer.echo("OK storage     local write and read verified")
