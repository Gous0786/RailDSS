"""Controller modifications and their infeasibility explanations on a real window (FR-OPT-16, issue #236)."""

from __future__ import annotations

import datetime as dt

import pytest

from raildss_optimiser import cpsat
from raildss_orchestrator import modify
from raildss_twin import displib, run

DAY = dt.date(2025, 8, 20)
LIMIT_S = 10.0


@pytest.fixture(scope="module")
def checks() -> dict[str, modify.ModificationCheck]:
    world = run.load_world()
    instance, _ = displib.build_instance(world, DAY, 8 * 3600, 8 * 3600 + 1200)
    free = cpsat.solve(instance.to_displib(), time_limit_s=LIMIT_S, workers=4)
    assert free.solution is not None
    wanted = {
        "Hold a train",
        "Leave before the window starts",
        "Hold, but leave earlier",
        "Each before the other",
        "Out of the section before the window starts",
        "Against a frozen decision",
    }
    out = {}
    for title, mods, frozen in modify.seeded(instance, "VZM", 600, free.solution):
        if title in wanted:
            out[title] = modify.check(
                instance, mods, frozen=frozen, time_limit_s=LIMIT_S, workers=4, title=title
            )
    return out


def test_a_feasible_change_is_said_to_be_feasible(checks: dict[str, modify.ModificationCheck]) -> None:
    c = checks["Hold a train"]
    assert c.feasible is True and c.conflict == [] and c.explanation.startswith("Feasible")


@pytest.mark.parametrize(
    ("title", "named"),
    [
        ("Leave before the window starts", ["leaves at VZM by"]),
        ("Out of the section before the window starts", ["leaves the section by"]),
        ("Hold, but leave earlier", ["hold ", "leaves at VZM by"]),
        ("Each before the other", ["before", "before"]),
        ("Against a frozen decision", ["hold ", "the frozen decision"]),
    ],
)
def test_an_infeasible_change_names_the_conflicting_set(
    checks: dict[str, modify.ModificationCheck], title: str, named: list[str]
) -> None:
    c = checks[title]
    assert c.feasible is False and len(c.conflict) == len(named)
    for text, part in zip(c.conflict, named, strict=True):
        assert part in text
    assert c.explanation.startswith("Infeasible") and all(t in c.explanation for t in c.conflict)
