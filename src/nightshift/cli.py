"""Command-line entry point for Night Shift."""

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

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


OutputFormat = Annotated[Literal["markdown", "json"], typer.Option("--format")]
MissingCost = Annotated[bool, typer.Option("--missing-cost", help="Omit task 12's simulated cost.")]
Scenario = Literal[
    "restart-after-review",
    "revoked",
    "expired-window",
    "rework",
    "scope-expansion",
    "budget-expansion",
]


def _show(config: str, output: OutputFormat, missing_cost: bool, *, create: bool) -> None:
    from nightshift.demo import morning
    from nightshift.reporting import markdown

    with _diagnostics():
        try:
            report_data = morning(Path(config), missing_cost=missing_cost, create=create)
        except (ValueError, RuntimeError):
            raise workspace.SetupError("Unable to verify the offline demo.") from None
        typer.echo(
            report_data.model_dump_json(indent=2) if output == "json" else markdown(report_data)
        )


@app.command()
def demo(
    config: ConfigPath,
    output: OutputFormat = "markdown",
    missing_cost: MissingCost = False,
    scenario: Annotated[Scenario | None, typer.Option("--scenario")] = None,
) -> None:
    """Run the offline sample once and display a simulated morning report."""
    if scenario is not None:
        from nightshift.recovery import describe, recover

        with _diagnostics():
            if missing_cost:
                raise workspace.SetupError("Use --missing-cost only with the basic sample.")
            try:
                trace = recover(Path(config), scenario)
            except (ValueError, RuntimeError):
                raise workspace.SetupError(
                    "Unable to verify the offline recovery scenario."
                ) from None
            typer.echo(trace.model_dump_json(indent=2) if output == "json" else describe(trace))
        return
    _show(config, output, missing_cost, create=True)


@app.command()
def report(
    config: ConfigPath, output: OutputFormat = "markdown", missing_cost: MissingCost = False
) -> None:
    """Read the recorded sample without running agents again."""
    _show(config, output, missing_cost, create=False)


@app.command()
def plan(
    output: OutputFormat = "markdown",
    github_stdin: Annotated[
        bool,
        typer.Option("--github-stdin", help="Read a trusted broker request from a protected pipe."),
    ] = False,
    example_pins: Annotated[
        bool,
        typer.Option(
            "--example-pins", help="Use explicit simulated owner choices for the built-in sample."
        ),
    ] = False,
    mode: Annotated[Literal["strict", "continuous"] | None, typer.Option("--mode")] = None,
    preset: Annotated[
        Literal["supervised", "autonomous", "autonomous-pr"] | None, typer.Option("--preset")
    ] = None,
) -> None:
    """Preview issue scope and queue order. No worker starts or tracker writes."""
    import sys

    from nightshift.planning import describe, example, live_preview

    with _diagnostics():
        if github_stdin:
            if example_pins or mode or preset or sys.stdin.isatty():
                raise workspace.SetupError("Use a protected pipe and no example options.")
            try:
                result = live_preview(sys.stdin.buffer.read(65537))
            except (ValueError, RuntimeError, OverflowError):
                raise workspace.SetupError("Unable to verify the read-only plan.") from None
        else:
            result = example(
                mode=mode or "strict", preset=preset or "supervised", example_pins=example_pins
            )
        typer.echo(result.model_dump_json(indent=2) if output == "json" else describe(result))
