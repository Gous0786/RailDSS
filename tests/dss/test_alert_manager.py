"""The alert manager (DS-14, issue #209): grouping, dedup, suppression, rate limit, P1 on hand-made logs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from raildss_dss.alert_manager import AlertManager, ManagedAlertLog, ManagerSettings
from raildss_orchestrator.report import alert_rows
from raildss_params import load

MIN = 60.0
HOUR = 3600.0
FEW = 4  # the register's rate limit (alert.manager.rate_limit.alerts)


@dataclass
class C:
    name: str
    trains: tuple[str, ...] = ("T1", "T2")
    resource: str = "ALM~KUK"
    priority: str = "P2"

    @property
    def key(self) -> tuple[Any, ...]:
        return (1, self.trains, self.name)


def _log(ticks: list[tuple[float, list[C]]], covered: dict[float, set[str]] | None = None) -> ManagedAlertLog:
    log = ManagedAlertLog(load())
    for now_s, conflicts in ticks:
        log.record(now_s, conflicts, (), (covered or {}).get(now_s, ()))
    return log


def test_the_thresholds_come_from_the_register() -> None:
    reg = load()
    s = ManagerSettings.from_register(reg)
    m = reg.value("alert.manager")
    assert s.dedup_s == m["dedup_min"] * MIN and s.group_window_s == m["group_window_min"] * MIN
    assert (s.rate_alerts, s.rate_window_s) == (
        m["rate_limit"]["alerts"],
        m["rate_limit"]["window_min"] * MIN,
    )
    assert s.digest_s == m["digest_min"] * MIN and s.cover_suppresses is m["suppress_covered"]
    assert s.rate_alerts == FEW


def test_conflicts_sharing_a_train_or_a_resource_are_one_group_and_the_rest_are_new_groups() -> None:
    log = _log(
        [
            (0.0, [C("a", ("T1", "T2"), "R1")]),
            (MIN, [C("a", ("T1", "T2"), "R1"), C("b", ("T2", "T3"), "R2")]),  # shares T2: joins
            (
                2 * MIN,
                [C("a", ("T1", "T2"), "R1"), C("b", ("T2", "T3"), "R2"), C("c", ("T8", "T9"), "R1")],
            ),  # R1
            (
                3 * MIN,
                [C("d", ("T8", "T9"), "R7")],
            ),  # T8, T9 are in no open group's trains, but the key is new... joins by T8
            (4 * MIN, [C("e", ("T5", "T6"), "R9")]),  # nothing shared: a group of its own
        ]
    )
    k = log.kpis(0.0, HOUR)
    assert (k.alerts, k.raw_alerts) == (2, 5)  # {a, b, c, d} and {e}
    assert k.handled is not None and k.handled["folded"] == 3
    assert [g.members for g in log.manager.groups] == [4, 1]


def test_a_group_is_open_for_its_window_from_when_it_opened_and_a_busy_section_cannot_chain_it() -> None:
    window = ManagerSettings.from_register(load()).group_window_s
    step = window / 3
    ticks = [
        (i * step, [C(f"c{i}", (f"T{i}", f"T{i + 1}"), f"R{i}")]) for i in range(8)
    ]  # each shares a train
    log = _log(ticks)
    sizes = [g.members for g in log.manager.groups]
    assert sum(sizes) == 8 and len(sizes) >= 2 and max(sizes) <= 4  # never one group for the whole run


def test_a_repeat_across_replans_is_not_a_new_alert_but_one_long_after_is() -> None:
    a = C("a", ("T1", "T2"), "R1")
    window = ManagerSettings.from_register(load()).dedup_s
    blip = _log([(0.0, [a]), (MIN, []), (2 * MIN, [a])])  # the detector lost it and found it again
    assert blip.kpis(0.0, HOUR).raw_alerts == 2 and blip.kpis(0.0, HOUR).alerts == 1
    assert blip.manager.counts["deduplicated"] == 1
    later = _log([(0.0, [a]), (MIN, []), (window + 2 * MIN, [a])])
    assert later.kpis(0.0, 10 * HOUR).raw_alerts == 2 and later.manager.counts["deduplicated"] == 0


def test_a_conflict_covered_by_a_released_recommendation_is_suppressed_but_a_p1_never_is() -> None:
    log = _log(
        [
            (0.0, [C("a", ("T1", "T2"), "R1")]),
            (MIN, [C("a", ("T1", "T2"), "R1"), C("b", ("T9", "T1"), "R5"), C("p", ("T1", "T7"), "R6", "P1")]),
        ],
        covered={0.0: set(), MIN: {"T1"}},
    )
    k = log.kpis(0.0, HOUR)
    assert k.handled is not None and k.handled["suppressed"] == 1  # b: T1 is under a recommendation
    assert k.by_priority == {"P1": 1, "P2": 1}  # a (before the recommendation) and the P1


def test_a_p1_is_a_notification_of_its_own_whatever_the_rules_say() -> None:
    p1s = [
        C(f"p{i}", ("T1", "T2"), "R1", "P1") for i in range(FEW + 3)
    ]  # same trains, same place, in one minute
    log = _log([(0.0, p1s)], covered={0.0: {"T1"}})
    k = log.kpis(0.0, HOUR)
    assert k.alerts == k.raw_alerts == FEW + 3 and k.by_priority == {"P1": FEW + 3}
    assert k.handled == {"deduplicated": 0, "suppressed": 0, "folded": 0, "rate_limited": 0}


def test_a_higher_priority_conflict_in_a_group_is_shown_once_as_an_escalation() -> None:
    log = _log(
        [
            (0.0, [C("a", ("T1", "T2"), "R1", "P3")]),
            (MIN, [C("a", ("T1", "T2"), "R1", "P3"), C("b", ("T2", "T3"), "R2", "P2")]),
            (2 * MIN, [C("b", ("T2", "T3"), "R2", "P2"), C("c", ("T3", "T4"), "R3", "P2")]),
        ]
    )
    assert [n.kind for n in log.manager.notifications] == ["group", "escalation"]
    assert log.manager.groups[0].priority == "P2" and log.manager.groups[0].members == 3


def test_a_flood_is_rate_limited_into_one_digest_and_never_a_flood_event() -> None:
    n = 3 * FEW
    log = _log([(i * 10.0, [C(f"c{i}", (f"A{i}", f"B{i}"), f"R{i}")]) for i in range(n)])  # distinct clusters
    k = log.kpis(0.0, HOUR)
    assert k.raw_alerts == n
    shown = [x for x in log.manager.notifications if x.kind != "digest"]
    assert len(shown) == FEW and k.handled is not None and k.handled["rate_limited"] == n - FEW
    log.record(15 * MIN, [], (), ())  # digest_min after the first burst: the rest are counted in one digest
    digests = [x for x in log.manager.notifications if x.kind == "digest"]
    assert len(digests) == 1 and digests[0].members == n - FEW and digests[0].priority == "P3"
    assert log.kpis(0.0, HOUR).flood_events == 0


def test_data_quality_alerts_are_grouped_by_source_and_kept_visible_by_priority() -> None:
    log = ManagedAlertLog(load())
    stale = {"kind": "DATA_STALE", "priority": "P2", "source": "RTIS", "detail": "x"}
    log.record(0.0, [], [stale])
    log.record(MIN, [], [stale, {**stale, "source": "COA"}, {**stale, "priority": "P4"}])
    k = log.kpis(0.0, HOUR)
    assert (k.raw_alerts, k.alerts, k.from_data_quality) == (
        3,
        2,
        2,
    )  # RTIS twice is one group, P4 not counted


def test_the_manager_can_be_driven_without_a_log_and_the_report_shows_raw_and_managed() -> None:
    mgr = AlertManager(load())
    out = mgr.observe(0.0, [C("a")], {C("a").key})
    assert [(n.kind, n.members) for n in out] == [("group", 1)]
    log = _log([(0.0, [C("a")]), (MIN, [C("a"), C("b", ("T2", "T3"), "R2")])])
    rows = "\n".join(alert_rows(log.kpis(0.0, HOUR).as_dict()))
    assert "Alerts shown" in rows and "Raw alerts of the detector | 2" in rows and "1 grouped" in rows
    raw_only = {"alerts": 1, "from_conflicts": 1, "from_data_quality": 0, "hours": 1, "controllers": 1}
    raw_only |= {"H1_alerts_per_controller_hour": 1.0, "budget_per_hour": 6, "H2_flood_events": 0}
    raw_only |= {"max_in_flood_window": 1}
    assert "Raw alerts" not in "\n".join(alert_rows(raw_only))
