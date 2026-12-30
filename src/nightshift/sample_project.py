"""Original sample-v1 project. Each pair is a before/after regression example."""

type Priorities = tuple[tuple[str, int], ...]
type Summary = dict[str, int | float | None]

SORT_INPUT: Priorities = (("z", 2), ("b", 1), ("a", 1))
SUMMARY_INPUT: tuple[int, ...] = ()


def original_order(items: Priorities) -> list[str]:
    return [name for name, _ in sorted(items, key=lambda row: (row[1], row[0]))]


def priority_order(items: Priorities) -> list[str]:
    """Candidate A preserves input order among jobs of equal priority."""
    return [name for name, _ in sorted(items, key=lambda row: row[1])]


def original_summary(values: tuple[int, ...]) -> Summary:
    return {"count": len(values), "total": sum(values), "mean": sum(values) / len(values)}


def summary(values: tuple[int, ...]) -> Summary:
    """Candidate C leaves the mean undefined for an empty collection."""
    return original_summary(values) if values else {"count": 0, "total": 0, "mean": None}


def regression_passes(patch_ref: str, check: str) -> bool:
    """Only the fixed local examples run. A recorded reply cannot provide code."""
    match patch_ref, check:
        case "patch-A", "stable-ties":
            return priority_order(SORT_INPUT) == ["b", "a", "z"]
        case "patch-B", "all-tied":
            return priority_order(SORT_INPUT) == ["b", "a", "z"] and priority_order(
                (("z", 1), ("a", 1))
            ) == ["z", "a"]
        case "patch-C", "empty-summary":
            return summary(SUMMARY_INPUT) == {"count": 0, "total": 0, "mean": None}
        case _:
            return False
