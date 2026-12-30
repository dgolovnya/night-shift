"""Generate and inspect a self-contained offline team without executing its files."""

import json
import re
import sys
import tomllib
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal

from pydantic import ValidationError, model_validator

from nightshift.contracts import Contract, Team, sample_config

_PROCEDURES = {
    "acceptance-check": "List one observable outcome per criterion. Flag ambiguous inputs.",
    "dependency-check": "Compare prerequisites to the approved fixture list. Flag missing IDs.",
    "minimal-patch": "Describe the smallest change against the base. Avoid unrelated files.",
    "unit-checks": "Map each change to a simulated check. Label simulated results explicitly.",
    "diff-review": "Read the frozen diff. Record unexpected paths and uncovered cases.",
    "safety-review": "Check the declared scope. Block undeclared writes or credential access.",
    "regression-check": "Compare the original and proposed outputs for the same failing input.",
    "acceptance-mapping": "Match every criterion to a result on this exact candidate.",
    "draft-summary": "Summarize supplied evidence as a draft. Omit private data. Never publish.",
}

_POLICY = """schema_version = 1
default_effect = "deny"
human_acceptance = "owner"
outbound_network = false
"""

_SMOKE_TEST = '''"""Run with python -m unittest discover -s tests from this workspace."""

import json
import unittest
from pathlib import Path

from nightshift.contracts import Team


class SampleTeamTest(unittest.TestCase):
    def test_role_files(self):
        root = Path(__file__).resolve().parents[1]
        team = Team.from_toml((root / "team.toml").read_text(encoding="utf-8"))
        for agent in team.agents:
            schema = root / "agents" / agent.id / "output.schema.json"
            self.assertEqual(json.loads(schema.read_text(encoding="utf-8")), agent.output_schema())
            for skill in agent.skills:
                self.assertTrue((root / "skills" / skill.id / "SKILL.md").is_file())
'''


class SetupError(Exception):
    """Only fixed, non-sensitive diagnostics may cross the CLI boundary."""


class Policy(Contract):
    default_effect: Literal["deny"]
    human_acceptance: Literal["owner"]
    outbound_network: bool

    @model_validator(mode="after")
    def offline(self) -> "Policy":
        if self.outbound_network:
            raise ValueError("the sample must stay offline")
        return self


def plan(writer: bool) -> tuple[Team, dict[str, str]]:
    source = sample_config(writer=writer)
    team = Team.from_toml(source)
    files = {
        "team.toml": source,
        "policy.toml": _POLICY,
        ".gitignore": ".nightshift/*\n!.nightshift/.gitignore\n.env*\n__pycache__/\n",
        ".nightshift/.gitignore": "*\n!.gitignore\n",
        "fixtures/issues.json": "[]\n",
        "fixtures/replies.json": "[]\n",
        "tests/test_team.py": _SMOKE_TEST,
    }
    for agent in team.agents:
        folder = f"agents/{agent.id}"
        skills = ", ".join(f"{s.id} v{s.schema_version}" for s in agent.skills)
        files[f"{folder}/RULES.md"] = (
            f"# {agent.id}\n\n{agent.instructions}\n\nStop when {agent.stop_if}\n\n"
            f"Skills: {skills}\n\nOutput: {agent.output}\n"
        )
        files[f"{folder}/output.schema.json"] = json.dumps(agent.output_schema(), indent=2) + "\n"
        for skill in agent.skills:
            files[f"skills/{skill.id}/SKILL.md"] = (
                f"# {skill.id} v{skill.schema_version}\n\n{_PROCEDURES[skill.id]}\n"
            )
    return team, files


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def destination(output: str) -> Path:
    # A single portable name leaves no user-controlled ancestor to traverse.
    name = output[2:] if output.startswith(("./", ".\\")) else output
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", name)
        or name.endswith(".")
        or PureWindowsPath(name).is_reserved()
    ):
        raise SetupError("Use one local folder name, for example ./sample-team.")
    target = Path(name)
    if _linked(target) or target.exists():
        raise SetupError("Destination already exists. Choose a new folder name.")
    return target


def create(output: str, files: dict[str, str]) -> None:
    target = destination(output)
    with TemporaryDirectory(dir=Path.cwd(), prefix=".nightshift-") as directory:
        stage = Path(directory)
        for relative, content in files.items():
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        # Check again after staging. An existing file or link must never be replaced.
        destination(output)
        stage.rename(target)


def _local(path: Path) -> Path:
    if ".." in path.parts or path.anchor.startswith(("\\\\", "//")):
        raise SetupError("Use a local path without parent traversal.")
    full = path.absolute()
    for part in (*reversed(full.parents), full):
        if _linked(part):
            raise SetupError("Use a local workspace without symbolic links or junctions.")
    return full


def load_team(config: Path) -> Team:
    path = _local(config)
    if not path.is_file():
        raise SetupError("Config missing. Point --config at a local team.toml file.")
    try:
        return Team.from_toml(path.read_text(encoding="utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError, RecursionError):
        raise SetupError("Invalid team TOML. Check UTF-8, section names and quoting.") from None
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_context=False)[0]
        # Input keys may contain secrets. Report only known field names and list indices.
        known = {
            "schema_version",
            "mode",
            "human_acceptance",
            "agents",
            "id",
            "enabled",
            "on",
            "skills",
            "capabilities",
            "instructions",
            "stop_if",
            "output",
        }
        field = ".".join(str(k) for k in error["loc"] if isinstance(k, int) or k in known)
        reason = error["msg"] if error["type"] == "value_error" else error["type"]
        raise SetupError(
            f"Invalid team at {field or 'root'} ({reason}). Check sample v1."
        ) from None


def check_policy(root: Path) -> None:
    path = _local(root / "policy.toml")
    try:
        if path.is_file():
            Policy.from_toml(path.read_text(encoding="utf-8"))
            return
    except (ValueError, RecursionError):
        pass
    raise SetupError("Policy missing or invalid. Restore the offline v1 policy.toml.")


def check_versions() -> str:
    if sys.version_info[:2] != (3, 12):
        raise SetupError("Use Python 3.12 for this release.")
    try:
        runtime = dict(dep.split("==") for dep in requires("night-shift") or [] if "==" in dep)
        for package in ("typer", "pydantic", "langgraph"):
            if version(package) != runtime.get(package):
                raise SetupError("Runtime mismatch. Reinstall the locked dependencies.")
        return f"Python {sys.version.split()[0]}, nightshift {version('night-shift')}"
    except PackageNotFoundError:
        raise SetupError("Missing version metadata. Reinstall the wheel.") from None


def check_workspace(root: Path, team: Team) -> None:
    for agent in team.agents:
        required = [
            f"agents/{agent.id}/RULES.md",
            f"agents/{agent.id}/output.schema.json",
            *(f"skills/{s.id}/SKILL.md" for s in agent.skills),
        ]
        if not all(_local(root / entry).is_file() for entry in required):
            raise SetupError("Workspace incomplete. Restore the agent and skill files.")


def check_storage(root: Path) -> None:
    state = _local(root / ".nightshift")
    if not state.is_dir():
        raise SetupError("Storage missing. Restore the local .nightshift directory.")
    try:
        with NamedTemporaryFile(dir=state) as probe:
            probe.write(b"offline")
            probe.seek(0)
            if probe.read() != b"offline":
                raise SetupError("Storage check failed. Verify local disk access.")
    except OSError:
        raise SetupError("Storage unavailable. Check .nightshift permissions.") from None
