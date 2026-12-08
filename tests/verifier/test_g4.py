"""Gate G4, the Z3 re-check of the hard safety rules (issue #235, REC-04): it catches every mutant of the
rules it encodes and agrees with G2 on every scenario of the mutation suite."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from raildss_params import Register
from raildss_verifier import smt
from raildss_verifier.engine import check
from tests.verifier.test_mutation import CATALOGUE, MUTANTS, NET, POSITIVE, REGISTER, base, scenario

ENCODED_MUTANTS = [
    (r.rule_id, n) for r in CATALOGUE.rules if r.rule_id in smt.G4_RULES for n in r.tests.negative
]


def test_g4_encodes_hard_safety_rules_of_the_catalogue() -> None:
    ids = {r.rule_id for r in CATALOGUE.rules}
    assert set(smt.G4_RULES) <= ids
    assert {"VER-BLK-01", "VER-BLK-04", "VER-XNG-02", "VER-CON-01", "VER-FRZ-01", "VER-SLW-01"} <= set(
        smt.G4_RULES
    )


@pytest.mark.parametrize(("rule_id", "name"), ENCODED_MUTANTS)
def test_g4_catches_every_mutant_of_a_rule_it_encodes(rule_id: str, name: str) -> None:
    assert rule_id in smt.g4(scenario(name), NET, REGISTER).violated()


@pytest.mark.parametrize("name", [*POSITIVE, *MUTANTS])
def test_g4_agrees_with_g2_on_every_scenario(name: str) -> None:
    plan = scenario(name)
    assert smt.compare(check(plan, NET, CATALOGUE, REGISTER), smt.g4(plan, NET, REGISTER)) == []


def test_the_base_plan_holds_and_the_core_names_the_trains() -> None:
    assert smt.g4(base(), NET, REGISTER).passed
    rule = next(
        r for r in smt.g4(scenario("blk01_two_in_section"), NET, REGISTER).rules if r.rule_id == "VER-BLK-01"
    )
    assert rule.violated and ["T1", "T3"] in rule.trains


def test_a_context_rule_is_not_applicable_without_its_context() -> None:
    p = base()
    p.frozen, p.single_line = [], []
    rules = {r.rule_id: r for r in smt.g4(p, NET, REGISTER).rules}
    assert not rules["VER-FRZ-01"].applicable and not rules["VER-FRZ-01"].violated
    assert not rules["VER-SLW-02"].applicable and rules["VER-BLK-01"].applicable


def _with_g4(on: bool) -> Register:
    params = dict(REGISTER.parameters)
    params["ver.g4.enabled"] = params["ver.g4.enabled"].model_copy(update={"value": on})
    return REGISTER.model_copy(update={"parameters": params})


def test_attach_puts_the_verdict_on_g2s_report_and_logs_disagreements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "g4.jsonl"
    monkeypatch.setenv(smt.LOG_ENV, str(log))
    plan = scenario("frz01_frozen_line_changed")
    report = check(plan, NET, CATALOGUE, REGISTER)
    result = smt.attach(plan, NET, report, _with_g4(True))
    assert result is not None and report.g4_violated == ["VER-FRZ-01"] and report.g4_disagreements == []
    line = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert line["plan_id"] == plan.plan_id and line["violated"] == ["VER-FRZ-01"] and line["wall_s"] >= 0
    report.results = [r for r in report.results if r.rule_id != "VER-FRZ-01"]  # G2 now says nothing of it
    assert smt.compare(report, result) == []  # a rule G2 did not run is not compared
    off = check(plan, NET, CATALOGUE, REGISTER)
    assert smt.attach(plan, NET, off, _with_g4(False)) is None and off.g4_violated is None


def test_a_disagreement_is_reported_as_a_verifier_defect() -> None:
    plan = scenario("blk02_inside_adequate_distance")
    report = check(plan, NET, CATALOGUE, REGISTER)
    for r in report.results:  # pretend G2 missed the violation
        if r.rule_id == "VER-BLK-02":
            r.status, r.violations = type(r.status).PASS, []
    found = smt.recheck(plan, NET, report, REGISTER).disagreements
    assert found and found[0].startswith("VER-BLK-02: G2 PASS, G4 violated")
