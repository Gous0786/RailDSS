"""A plan's orders grouped by train for the card (issue #226)."""

from __future__ import annotations

from raildss_hitl.executor import PlanAction
from raildss_twin.chart import group_orders

ACTIONS = [
    PlanAction(kind="hold_until", run_id="T2", station="VZM", until_s=8 * 3600 + 5 * 60),
    PlanAction(kind="receive_on_line", run_id="T1", station="KUK", line_no=2),
    PlanAction(kind="hold_until", run_id="T1", station="VZM", until_s=8 * 3600 + 30 * 60),
    PlanAction(kind="short_terminate", run_id="T3", station="ALM"),
    PlanAction(kind="cancel", run_id="T4", station="KTV"),
]


def test_orders_are_grouped_by_train_with_the_targeted_trains_first() -> None:
    groups = group_orders([a.phrase() for a in ACTIONS], ["T1"])
    assert [g["train"] for g in groups] == ["T1", "T2", "T3", "T4"]  # T1 targeted, then first-seen order
    assert [g["targeted"] for g in groups] == [True, False, False, False]
    t1 = groups[0]["orders"]
    assert [o["kind"] for o in t1] == ["receive_on_line", "hold_until"]  # a train's orders keep their order
    assert t1[0]["line"] == "2" and t1[0]["station"] == "KUK"
    assert t1[1]["until"] == "08:30" and t1[1]["station"] == "VZM"
    assert sum(len(g["orders"]) for g in groups) == len(ACTIONS)  # nothing lost: the count stays


def test_without_a_target_the_groups_follow_the_first_order_of_each_train() -> None:
    groups = group_orders([a.phrase() for a in ACTIONS])
    assert [g["train"] for g in groups] == ["T2", "T1", "T3", "T4"]
    assert not any(g["targeted"] for g in groups)


def test_the_demo_hold_and_an_unknown_phrase_are_kept() -> None:
    groups = group_orders(["SM/KTV: hold T9 for 10 min before admitting it", "something new"], ["T9"])
    assert groups[0]["orders"][0] | {} == {
        "text": "SM/KTV: hold T9 for 10 min before admitting it",
        "kind": "hold",
        "station": "KTV",
        "minutes": "10",
    }
    assert groups[1] == {
        "train": "something new",
        "targeted": False,
        "orders": [{"text": "something new", "kind": "other"}],
    }
    assert group_orders([]) == []


def test_a_run_id_with_a_space_is_one_train() -> None:
    """The twin's freight run ids are 'LMGBVZP 18082025113752': one train, not a word of the phrase."""
    run = "LMGBVZP 18082025113752"
    phrases = [f"SM/VZM: hold {run} for 10 min before admitting it", f"SM/KUK: hold {run} until 09:15"]
    groups = group_orders(phrases, [run])
    assert [(g["train"], g["targeted"], len(g["orders"])) for g in groups] == [(run, True, 2)]
    assert [o["kind"] for o in groups[0]["orders"]] == ["hold", "hold_until"]
