import socket
from datetime import timedelta

import pytest

from nightshift import sample_project as sample
from nightshift.replay import START, STOP, replay, require_authorization

OFFLINE = "offline-demo"


def test_reproducible_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: object, **kwargs: object) -> None:
        raise AssertionError("outbound call during replay")

    for name in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, deny)

    for stale in (False, True):
        for unknown in (False, True):
            first = replay(mode=OFFLINE, stale_cache=stale, missing_cost=unknown)
            second = replay(mode=OFFLINE, stale_cache=stale, missing_cost=unknown)
            assert [r.task.task_id for r in first] == ["11", "12", "13"]
            for a, b in zip(first, second, strict=True):
                assert a.model_dump_json() == b.model_dump_json()
                assert a.source == "simulated"
                require_authorization(a.task, a.approval, mode=OFFLINE)
                if a.task.task_id != "12":
                    assert [r.agent_id for r in a.replies] == [
                        "coordinator",
                        "developer",
                        "reviewer",
                        "qa",
                    ]


def test_regression_examples() -> None:
    assert sample.original_order(sample.SORT_INPUT) == ["a", "b", "z"]
    assert sample.regression_passes("patch-A", "stable-ties")
    assert sample.priority_order((("z", 1), ("a", 1))) == ["z", "a"]
    with pytest.raises(ZeroDivisionError):
        sample.original_summary(sample.SUMMARY_INPUT)
    assert sample.regression_passes("patch-C", "empty-summary")
    assert sample.summary((1, 2)) == {"count": 2, "total": 3, "mean": 1.5}
    assert not sample.regression_passes("patch-A", "empty-summary")


def test_registry_snapshots() -> None:
    blocked = replay(mode=OFFLINE)[1]
    assert not blocked.replies and blocked.lookup
    assert blocked.lookup.cache == blocked.lookup.registry == ("local",)
    assert not blocked.lookup.imported
    recovered = replay(mode=OFFLINE, stale_cache=True)[1]
    assert not recovered.replies and recovered.lookup
    assert recovered.lookup.cache == ("local",)
    assert recovered.lookup.requested in recovered.lookup.registry
    assert recovered.lookup.imported == recovered.lookup.rows
    assert [r.model_dump() for r in recovered.lookup.imported] == [{"id": 7}]


def test_simulated_identity_has_no_live_authority() -> None:
    with pytest.raises(ValueError):
        replay(mode="live", stale_cache=True)
    with pytest.raises(ValueError):
        replay(mode=OFFLINE, revision="sample-v2")
    with pytest.raises(ValueError):
        replay(mode=OFFLINE, stale_cache=True, revoked=True)
    sort, profile, _ = replay(mode=OFFLINE)
    with pytest.raises(ValueError):
        require_authorization(profile.task, profile.approval, mode="live")
    with pytest.raises(ValueError):
        require_authorization(profile.task, sort.approval, mode=OFFLINE)
    with pytest.raises(ValueError):
        require_authorization(
            profile.task.model_copy(update={"criteria": ("other",)}),
            profile.approval,
            mode=OFFLINE,
        )


def test_known_and_unknown_costs() -> None:
    records = replay(mode=OFFLINE)
    assert STOP - START == timedelta(hours=9)
    assert START.hour == 22 and STOP.hour == 7
    assert [r.effort.duration for r in records] == [timedelta(minutes=m) for m in (20, 1, 12)]
    assert [r.effort.usd_cents for r in records] == [30, 5, 20]
    assert [r.effort.usd_cents for r in replay(mode=OFFLINE, missing_cost=True)] == [30, None, 20]
