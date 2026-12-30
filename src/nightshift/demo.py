"""Only fixed offline runs may be saved or rendered. No arbitrary event imports."""

from hashlib import sha256
from pathlib import Path

from nightshift import workspace
from nightshift.replay import replay
from nightshift.reporting import Report, summarize
from nightshift.scheduler import Batch, Job, Scheduler

# These canonical UTF-8 fingerprints cover exactly the two public sample-v1
# event logs. This is a fixed fixture allowlist, not a signature for live data.
_FINGERPRINTS = {
    "sample-v1": "6f8886931532495caff394fcffb8797d0051864102742e6e2ad22786c54d0188",
    "sample-v1-missing-cost": "9f81da10731f08993d7ceaec0eed4152e942289e6b0af0a5219e558ebf5c6729",
}


def _verify(run_id: str, data: bytes) -> None:
    if sha256(data).hexdigest() != _FINGERPRINTS[run_id]:
        raise workspace.SetupError("Unexpected demo events. Use a fresh sample workspace.")


def morning(config: Path, *, missing_cost: bool, create: bool) -> Report:
    workspace.check_versions()
    team = workspace.load_team(config)
    root = config.parent
    workspace.check_policy(root)
    workspace.check_workspace(root, team)
    run_id = "sample-v1-missing-cost" if missing_cost else "sample-v1"
    path = workspace._local(root / ".nightshift" / f"{run_id}.json")
    if not path.parent.is_dir():
        raise workspace.SetupError("Restore the local .nightshift directory.")
    if path.exists():
        if not path.is_file() or path.stat().st_nlink != 1:
            raise workspace.SetupError("Use a regular local event file.")
        with path.open("rb") as stream:
            data = stream.read(65536)
        _verify(run_id, data)
        batch = Batch.model_validate_json(data)
    elif create:
        jobs = tuple(
            Job(schema_version=1, recording=record)
            for record in replay(mode=team.mode, missing_cost=missing_cost)
        )
        batch = Scheduler(team).run(jobs)
        data = batch.model_dump_json().encode("utf-8")
        _verify(run_id, data)
        with workspace._local(path).open("xb") as stream:
            stream.write(data)
    else:
        raise workspace.SetupError("Run demo first with the same options.")
    return summarize(batch, run_id)
