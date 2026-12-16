"""Command line for the decision orchestrator.

python -m raildss_orchestrator run --date 2025-08-20 --from-h 8 --to-h 9      # one twin day window, headless
python -m raildss_orchestrator run --from-h 8 --to-h 10 --out run.json --kpis  # the log and the day's KPIs
python -m raildss_orchestrator replay --report docs/kpi/replay-2025-08-20.md   # M1 demo (issue #90)
python -m raildss_orchestrator run --from-h 8 --to-h 9 --close DUSI~PDU/UP@8.5-9.5 --notice-min 20
python -m raildss_orchestrator serve --day 2025-08-20 --from 08:00 --speed 60 --static web/dist  # live demo
python -m raildss_orchestrator live-check ws://127.0.0.1:8765/ws --accept     # a scripted live session

The run replays the twin day under a degradation profile, feeds it to the DSS chain tick by tick on a
simulated clock, re-plans per OD-25 (on triggers and at least every ``opt.replan_max_interval_min``),
verifies every option (G0-G3), releases at most three per decision plus the baseline, and, headless,
accepts the best option and issues its orders. Times are hours of the day.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from raildss_dss.conflict_kpi import gt_occurrence
from raildss_orchestrator.loop import Disruption, Orchestrator
from raildss_orchestrator.twin import TwinDss, TwinPlanner, day_kpis, later_attribution
from raildss_twin import run
from raildss_twin.sim import Closure

SECONDS_PER_HOUR = 3600
SECTION = "KTV-PSA"
SECONDS_PER_MIN = 60
NEWLINE = "\n"


def _window(text: str) -> tuple[str, float, float]:
    what, _, span = text.partition("@")
    a, _, b = span.partition("-")
    return what, float(a) * SECONDS_PER_HOUR, float(b) * SECONDS_PER_HOUR


def _common(r: argparse.ArgumentParser, *, replay: bool) -> None:
    r.add_argument("--date", default="2025-08-20")
    r.add_argument("--from-h", type=float, required=not replay, default=8.0)
    r.add_argument("--to-h", type=float, required=not replay, default=10.0)
    r.add_argument("--tick-s", type=float, default=60.0, help="simulated clock step")
    r.add_argument("--profile", default="D0", help="degradation profile of the observed feeds")
    r.add_argument(
        "--close", action="append", default=[], help="SEGMENT/LINE@FROM-TO (hours), announced early"
    )
    r.add_argument("--exit-closed", action="append", default=[], help="STATION@FROM-TO (hours)")
    r.add_argument(
        "--notice-min", type=float, default=30.0, help="how long before it starts a closure is known"
    )
    r.add_argument(
        "--degraded-predictor",
        action="store_true",
        help="BL-3: noisy DS-4 ETAs from the register's pred.degraded model (seeded by --noise-seed)",
    )
    r.add_argument("--noise-seed", type=int, default=0, help="seed of the BL-3 ETA noise")
    r.add_argument("--alternatives", type=int, default=1, help="extra CP-SAT solutions (other seeds)")
    r.add_argument(
        "--planner",
        choices=["greedy", "cpsat"],
        default="greedy",
        help="the plan that carries the rolling state; cpsat: CP-SAT with freeze and stability (issue #152)",
    )
    r.add_argument("--out", type=Path, default=None, help="write the run summary as JSON")
    if replay:
        r.add_argument(
            "--wall-clock",
            action="store_true",
            help="CP-SAT on its wall-clock budget; by default the replay uses the deterministic limit (#220)",
        )
        r.add_argument(
            "--attribution",
            action="store_true",
            help="per-cycle predicted vs realised gain in the report (#221; replays the day per cycle)",
        )
    r.add_argument("--audit-dir", type=Path, default=None, help="record the audit trail here (FR-AUD-01)")
    if replay:
        r.add_argument(
            "--cpsat", action="store_true", help="add warm-started CP-SAT options to the greedy ones"
        )
        r.add_argument("--report", type=Path, default=None, help="write the Markdown report here")
    else:
        r.add_argument("--no-cpsat", action="store_true", help="greedy options only")
        r.add_argument("--no-auto-accept", action="store_true", help="release only: nobody accepts")
        r.add_argument(
            "--kpis", action="store_true", help="the day's KPIs, DSS arm against BL-0 (two day runs)"
        )


def _alert_load(args: argparse.Namespace) -> int:
    from raildss_orchestrator import alert_load
    from raildss_twin import scenario

    world = run.load_world()
    library = {s.id: s for s in scenario.load_library_v1()}
    ids = args.ids or alert_load.NOMINAL
    rows = [(library[i], alert_load.run_day(world, library[i], tick_s=args.tick_s)) for i in ids]
    text = alert_load.render(rows, tick_s=args.tick_s)
    if args.json is not None:
        doc = {
            "tick_s": args.tick_s,
            "tuned_on": list(alert_load.NOMINAL),
            "scenarios": alert_load.summary(rows),
        }
        args.json.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8", newline="\n")
        print(f"wrote {args.json}")
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {args.report}")
    else:
        sys.stdout.write(text)
    return 0


def _dsc_report(args: argparse.Namespace) -> int:
    from raildss_orchestrator import dsc, evaluate

    now = evaluate.planner_commit()  # issue #220: evidence older than the planner in this tree
    stale = sorted(sc for sc, (c, _) in dsc.Evidence.load().planners.items() if c is not None and c != now)
    if now is not None and stale:
        print(
            f"note: evaluated with another planner than this tree's ({now}): {', '.join(stale)}",
            file=sys.stderr,
        )
    if args.m3:  # spec §12.5 (issue #245)
        from raildss_orchestrator import dsc_m3

        if args.write:
            dsc_m3.write()
            print(f"wrote {dsc_m3.REPORT}")
        else:
            sys.stdout.write(dsc_m3.render(dsc_m3.M3Evidence.load()))
        return 0
    if args.write:
        dsc.write()
        print(f"wrote {dsc.REPORT}")
    else:
        sys.stdout.write(dsc.render(dsc.Evidence.load()))
    return 0


def _eval_determinism(args: argparse.Namespace) -> int:
    """M3-SC-4 (issue #245): a re-run's per-seed exports against the committed ones, arm by arm."""
    from raildss_orchestrator import evaluate

    doc = evaluate.compare_seeds(args.rerun, args.reference)
    text = json.dumps(doc, indent=1) + NEWLINE
    if args.write:
        args.out.write_text(text, encoding="utf-8", newline=NEWLINE)
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(text)
    return 0 if doc["arms"] and all(a["equal"] for a in doc["arms"].values()) else 1


def _whatif(args: argparse.Namespace) -> int:
    from raildss_orchestrator import whatif
    from raildss_orchestrator.scenarios import ARMS, SPAN_S
    from raildss_twin import scenario

    world = run.load_world()
    sc = next(s for s in scenario.load_library_v1() if s.id == args.id)
    span_s = args.span_min * SECONDS_PER_MIN if args.span_min is not None else SPAN_S
    doc = whatif.build(world, sc, tuple(args.arm) if args.arm else tuple(ARMS), span_s)
    path = whatif.write(doc, args.out)
    print(
        f"what-if {sc.id}: {len(doc['trains'])} trains, {len(doc['disruptions'])} disruptions, "
        f"{len(doc['preview']['options'])} variants -> {path}"
    )
    return 0


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1) + NEWLINE, encoding="utf-8", newline=NEWLINE)


def _write_attribution(
    out: Path, scenario_id: str, seed: int, by_arm: dict[str, Any], command: str, first_seed: int
) -> None:
    """``<out>/<id>.json`` (seed -> arm -> attribution) and ``.md``, rebuilt after each seed over the seeds
    kept (issue #221); a run from seed 0 starts the scenario afresh."""
    from raildss_orchestrator.attribution import Attribution, markdown

    path = out / f"{scenario_id}.json"
    fresh = seed == first_seed == 0
    kept: dict[str, Any] = {} if fresh or not path.exists() else json.loads(path.read_text(encoding="utf-8"))
    kept[str(seed)] = {arm: a.as_dict() for arm, a in by_arm.items()}
    _write_json(path, kept)
    parts = [f"# {scenario_id}: gain attribution (issue #221)", "", f"Generated by `{command}`.", ""]
    for k in sorted(kept, key=int):
        for arm, d in kept[k].items():
            parts.append(markdown(Attribution.from_dict(d), f"{scenario_id} seed {k}, {arm}"))
    (out / f"{scenario_id}.md").write_text(NEWLINE.join(parts), encoding="utf-8", newline=NEWLINE)


def _evaluate(args: argparse.Namespace) -> int:
    """Issue #168: every arm of each scenario; a JSON export and a Markdown report per scenario, written as
    each scenario is done. ``--merge`` joins every scenario of ``--out-dir`` into one export (issue #170).
    Issue #220: each scenario runs on ``--seeds`` seeds (``eval.seeds``) from ``--first-seed``, with CP-SAT's
    deterministic limit unless ``--wall-clock``; each seed's export is kept under ``seeds/`` and the
    scenario's
    export and report are rebuilt over every seed kept after each one. A run from seed 0 replaces the seeds
    kept for the scenario; a later ``--first-seed`` adds to them."""
    from raildss_orchestrator import evaluate

    if not args.ids and args.merge is None and args.d2_report is None:
        sys.exit("give scenario ids, or --merge PATH or --d2-report PATH")
    world = run.load_world()
    arms = tuple(args.arm) if args.arm else evaluate.ARMS
    span_s = args.span_min * SECONDS_PER_MIN
    n = args.seeds if args.seeds is not None else int(world.register.value("eval.seeds"))
    seeds = range(args.first_seed, args.first_seed + n)
    deterministic = not args.wall_clock
    command = " ".join(
        ["python -m raildss_orchestrator evaluate", *args.ids]
        + [f"--arm {a}" for a in args.arm or []]
        + [f"--span-min {args.span_min:g}", f"--seeds {n}"]
        + ([f"--first-seed {args.first_seed}"] if args.first_seed else [])
        + (["--wall-clock"] if args.wall_clock else [])
        + (["--attribution"] if args.attribution else [])
        + [f"--out-dir {args.out_dir.as_posix()}"]
        + ([f"--merge {args.merge.as_posix()}"] if args.merge is not None else [])
        + ([f"--d2-report {args.d2_report.as_posix()}"] if args.d2_report is not None else [])
    )
    planner = evaluate.planner_commit()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    started: set[str] = set()
    gains: dict[tuple[str, int], dict[str, Any]] | None = {} if args.attribution else None
    for sc, k, rows in evaluate.run_scenarios(
        world, args.ids, arms=arms, span_s=span_s, seeds=seeds, deterministic=deterministic, attribution=gains
    ):
        if sc.id not in started and args.first_seed == 0:  # a run from seed 0 starts the scenario afresh
            for old in (args.out_dir / "seeds" / sc.id).glob("seed-*.json"):
                old.unlink()
        started.add(sc.id)
        one = evaluate.export(
            rows,
            world,
            scenario_set=sc.id,
            generated_by=command,
            span_s=span_s,
            seed=k,
            planner=planner,
            deterministic=deterministic,
        )
        _write_json(evaluate.seed_path(args.out_dir, sc.id, k), one)
        kept = evaluate.load_seeds(args.out_dir, sc.id)
        agg = evaluate.aggregate({s: d["rows"] for s, d in kept.items()})
        commits = sorted({str(d["run"].get("planner_commit")) for d in kept.values()})
        doc = evaluate.export(
            agg,
            world,
            scenario_set=sc.id,
            generated_by=command,
            span_s=span_s,
            seeds=list(kept),
            planner=", ".join(commits) if planner is not None or len(commits) > 1 else None,
            deterministic=all(d["run"].get("deterministic", False) for d in kept.values()),
        )
        _write_json(args.out_dir / f"{sc.id}.json", doc)
        (args.out_dir / f"{sc.id}.md").write_text(
            evaluate.markdown(sc, agg, command), encoding="utf-8", newline=NEWLINE
        )
        print(f"wrote {sc.id} seed {k}; {args.out_dir / sc.id}.json and .md over seeds {list(kept)}")
        if gains is not None:  # issue #221: the per-cycle attribution, kept apart from the exports
            _write_attribution(
                args.out_dir / "attribution", sc.id, k, gains[(sc.id, k)], command, args.first_seed
            )
    if args.d2_report is not None:  # the D2 breakdown of every scenario in --out-dir (issue #224)
        args.d2_report.write_text(
            evaluate.unaddressed_report(args.out_dir, command), encoding="utf-8", newline=NEWLINE
        )
        print(f"wrote {args.d2_report}")
    if args.merge is not None:  # every scenario evaluated so far, in one export (issue #170)
        merged = evaluate.merge(args.out_dir, world, generated_by=command)
        args.merge.write_text(json.dumps(merged, indent=1) + NEWLINE, encoding="utf-8", newline=NEWLINE)
        print(f"wrote {args.merge} ({len(merged['rows'])} rows)")
        return 0
    return 0


def _modify_check(args: argparse.Namespace) -> int:
    """FR-OPT-16 (issue #236): seeded controller modifications on a window of the day, each checked by the
    optimiser, the infeasible ones explained; the web app's modify sandbox reads the file."""
    from raildss_optimiser import cpsat
    from raildss_orchestrator import modify
    from raildss_twin import displib

    world = run.load_world()
    day = dt.date.fromisoformat(args.date)
    from_s = args.from_h * SECONDS_PER_HOUR
    to_s = from_s + args.span_min * SECONDS_PER_MIN
    reg = world.register
    limit = float(reg.value("opt.time_limit_s")["routine"])
    workers = int(reg.value("opt.workers"))
    instance, _ = displib.build_instance(world, day, from_s, to_s)
    free = cpsat.solve(instance.to_displib(), time_limit_s=limit, workers=workers)
    if free.solution is None:
        sys.exit(f"the window has no plan without changes ({free.status})")
    hold_s = int(float(reg.value("opt.freeze_window_min")) * SECONDS_PER_MIN)
    tolerance = int(float(reg.value("ver.frozen_tolerance_s")))
    checks = []
    for title, mods, frozen in modify.seeded(instance, args.station, hold_s, free.solution):
        c = modify.check(
            instance,
            mods,
            frozen=frozen,
            time_limit_s=limit,
            workers=workers,
            tolerance_s=tolerance,
            title=title,
        )
        print(f"{title}: {c.explanation} [{c.wall_s:.1f} s]")
        doc_c = c.model_dump(mode="json")
        doc_c["modifications"] = [m.model_dump(mode="json") | {"text": m.text()} for m in [*mods, *frozen]]
        checks.append(doc_c)
    command = (
        f"python -m raildss_orchestrator modify-check --date {args.date} --from-h {args.from_h:g} "
        f"--span-min {args.span_min:g} --station {args.station}"
    )
    out = {
        "day": args.date,
        "window": {"from_h": args.from_h, "to_h": to_s / SECONDS_PER_HOUR},
        "station": args.station,
        "generated_by": command,
        "checks": checks,
    }
    path = args.out / f"modify-{args.date}.json"
    _write_json(path, out)
    print(f"wrote {path}")
    return 0


def _benchmark(args: argparse.Namespace) -> int:
    """Issue #158: latency per scenario (batches), curves of the captured instances, and the report."""
    import tempfile

    from raildss_orchestrator import benchmark
    from raildss_twin import scenario

    doc = benchmark.load_data()
    where = args.instances_dir or Path(tempfile.gettempdir()) / "raildss-time-to-quality"
    if args.action in ("displib", "displib-report"):  # issue #238: the DISPLIB benchmark (BM-1)
        from raildss_orchestrator import displibbench
        from raildss_params import load

        reg = load()
        if args.action == "displib":
            limit = args.limit_s or float(reg.value("opt.time_limit_s")["routine"])
            workers = int(reg.value("opt.workers"))
            known = displibbench.instances()
            for name in displibbench.names_of(args.instances):
                path = displibbench.OUT_DIR / f"{name}.json"
                if path.exists():
                    continue
                result = displibbench.run_one(name, known[name], limit_s=limit, workers=workers)
                _write_json(path, result)
                print(
                    name,
                    result["status"],
                    result["objective"],
                    "best",
                    result["best_known"],
                    "G1",
                    result["g1"],
                )
        results = displibbench.load()
        displibbench.REPORT_MD.write_text(displibbench.render(results), encoding="utf-8", newline=NEWLINE)
        print(f"wrote {displibbench.REPORT_MD} ({len(results)} instances)")
    if args.action in ("milp", "milp-report"):  # issue #237: the MILP cross-check
        from raildss_orchestrator import milpcheck
        from raildss_params import load

        reg = load()
        if args.action == "milp":
            for name in args.instances or sorted(doc["curves"]):
                path = milpcheck.OUT_DIR / f"{name}.json"
                if path.exists():
                    continue
                item = json.loads((where / f"{name}.json").read_text(encoding="utf-8"))
                result = milpcheck.run_one(item, name, milpcheck.limits(reg))
                _write_json(path, result)
                print(
                    name,
                    {
                        k: (v["status"], v["objective"], v["bound"])
                        for k, v in result.items()
                        if isinstance(v, dict)
                    },
                )
        results = milpcheck.load()
        milpcheck.REPORT_MD.write_text(milpcheck.render(results, reg), encoding="utf-8", newline=NEWLINE)
        print(f"wrote {milpcheck.REPORT_MD} ({len(results)} instances)")
        return 0
    world = run.load_world()
    if args.action == "latency":
        ids = args.ids or [s.id for s in scenario.load_library_v1() if s.executable]
        span_s = args.span_min * SECONDS_PER_MIN
        benchmark.run_latency(
            world,
            ids,
            span_s=span_s,
            per_scenario=args.per_scenario,
            instances_dir=where,
            doc=doc,
            save=benchmark.DATA_JSON,
        )
    elif args.action == "curves":
        names = args.instances
        if names is None:
            names = [n for r in doc["latency"].values() for n in r["instances"] if n not in doc["curves"]]
        ttq = world.register.value("opt.time_to_quality")
        workers = int(world.register.value("opt.workers"))
        benchmark.run_curves(
            names, instances_dir=where, limit_s=float(ttq["curve_s"]), workers=workers, doc=doc
        )
    benchmark.save_data(doc)
    benchmark.REPORT_MD.write_text(benchmark.render(doc, world.register), encoding="utf-8", newline=NEWLINE)
    print(f"wrote {benchmark.DATA_JSON} and {benchmark.REPORT_MD}")
    return 0


def _multiday(args: argparse.Namespace) -> int:
    """Issue #169: one (day, arm) run of the multi-day replay, or the report and export of the runs."""
    from raildss_orchestrator import multiday

    if args.action == "run":
        world = run.load_world()
        result = multiday.run_one(
            world,
            args.day,
            args.arm,
            from_h=args.from_h,
            span_h=args.span_h,
            deterministic=not args.wall_clock,
            seed=args.seed,
        )
        path = multiday.write_result(args.out_dir, result)
        print(f"{args.day} {args.arm}: {result['plans']} plans, {result['wall_s']} s -> {path}")
        return 0
    results = multiday.load_results(args.out_dir)
    if not results:
        sys.exit(f"no runs in {args.out_dir}")
    command = f"python -m raildss_orchestrator multiday report --dir {args.out_dir.as_posix()}"
    args.report.write_text(multiday.markdown(results, command), encoding="utf-8", newline=NEWLINE)
    print(f"wrote {args.report}")
    if args.export is not None:
        doc = multiday.export(results, run.load_world(), generated_by=command)
        args.export.write_text(json.dumps(doc, indent=1) + NEWLINE, encoding="utf-8", newline=NEWLINE)
        print(f"wrote {args.export}")
    return 0


def _scenarios(args: argparse.Namespace) -> int:
    from raildss_orchestrator.scenarios import render, run_all

    arms = tuple(args.arm) if args.arm else ("BL-1", "DSS")
    span_s = args.span_min * SECONDS_PER_MIN if args.span_min is not None else None
    rows, loops = run_all(run.load_world(), args.ids, with_loops=not args.no_loop, arms=arms, span_s=span_s)
    command = " ".join(
        ["python -m raildss_orchestrator scenarios", *args.ids]
        + (["--no-loop"] if args.no_loop else [])
        + [f"--arm {a}" for a in args.arm or []]
        + ([f"--span-min {args.span_min:g}"] if args.span_min is not None else [])
        + ([f"--report {args.report.as_posix()}"] if args.report is not None else [])
    )
    text = render(rows, loops, command)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8", newline=NEWLINE)
        print(f"wrote {args.report}")
    else:
        sys.stdout.write(text)
    return 0


def _clock_s(text: str) -> float:
    """``HH:MM`` (or hours) to seconds of the day."""
    h, _, m = text.partition(":")
    return float(h) * SECONDS_PER_HOUR + float(m or 0) * SECONDS_PER_MIN


def _serve(args: argparse.Namespace) -> int:
    """The live demo (issue #300): the twin and the loop in process, over a WebSocket."""
    import asyncio

    from raildss_orchestrator.live import LiveSession
    from raildss_orchestrator.serve import LiveServer

    world = run.load_world()
    from_s = _clock_s(args.from_)
    to_s = _clock_s(args.to) if args.to else from_s + args.hours * SECONDS_PER_HOUR
    print(f"building the live session: {args.day} {args.from_} for {(to_s - from_s) / SECONDS_PER_HOUR:g} h")
    session = LiveSession(
        world,
        dt.date.fromisoformat(args.day),
        from_s=from_s,
        to_s=to_s,
        planner=args.planner,
        time_limit_s=args.time_limit_s,
        speed=args.speed,
        audit_dir=args.audit_dir,
    )
    server = LiveServer(session, host=args.host, port=args.port, static=args.static)
    try:
        asyncio.run(server.serve())
    except KeyboardInterrupt:
        server.stop()
    return 0


def _live_check(args: argparse.Namespace) -> int:
    """A scripted live session against a running server: hello, a tick, a card; with --accept, accept its
    first option and wait for the orders and the station masters' acknowledgement (issue #300)."""
    from raildss_orchestrator.serve import connect

    conn = connect(args.url, args.timeout_s)
    hello = conn.until(lambda m: m.get("type") == "hello", args.timeout_s)
    s = hello["session"]
    print(
        f"hello: {s['day']} now {s['now_s'] / SECONDS_PER_HOUR:.2f} h, {len(hello['doc']['trains'])} trains"
    )

    def open_option(m: dict[str, Any]) -> bool:
        return m.get("type") == "tick" and any(
            o["live"]["status"] == "PRESENTED" for c in m["cards"] for o in c["options"]
        )

    tick = conn.until(open_option, args.timeout_s)
    print(
        f"tick {tick['seq']} at {tick['now_s'] / SECONDS_PER_HOUR:.2f} h: {len(tick['alerts'])} alerts, "
        f"{len(tick['cards'])} cards, KPIs {json.dumps(tick['kpis'])}"
    )
    if args.accept:
        option = next(o for c in tick["cards"] for o in c["options"] if o["live"]["status"] == "PRESENTED")
        rec_id = option["live"]["rec_id"]
        conn.send({"action": "accept", "rec_id": rec_id})
        result = conn.until(
            lambda m: m.get("type") == "result" and m.get("action") == "accept", args.timeout_s
        )
        print(f"accept {rec_id}: {result['detail']}")
        if not result["ok"]:
            return 1
        conn.send({"action": "resume"})  # the clock may still wait for the other new decisions' cards

        def acked(m: dict[str, Any]) -> bool:
            return m.get("type") == "tick" and any(
                o["live"]["rec_id"] == rec_id
                and o["live"]["status"] in ("ACKNOWLEDGED", "EXECUTING", "COMPLETED")
                for c in m["cards"]
                for o in c["options"]
            )

        done = conn.until(acked, args.timeout_s)
        print(
            f"{rec_id} acknowledged by {done['now_s'] / SECONDS_PER_HOUR:.2f} h; "
            f"KPIs {json.dumps(done['kpis'])}"
        )
    conn.close()
    return 0


def _audit_replay(args: argparse.Namespace) -> int:
    from raildss_audit.chain import AuditLog
    from raildss_orchestrator.replay import replay_recommendation, replay_sample

    if (args.rec is None) == (args.sample is None):
        sys.exit("give one of --rec REC-0001 or --sample N")
    log = AuditLog(args.audit_dir, args.section)
    intact = log.verify()
    print(f"audit chain: {'intact' if intact.ok else 'TAMPERED'} ({intact.records} records)")
    if not intact.ok:
        return 1
    run_rec = log.query(kind="plan_run")[0]
    day = dt.date.fromisoformat(run_rec.payload["day"])
    if args.sample is not None:  # DSC-12: a seeded sample, every recommendation replayed from its record
        planner = TwinPlanner(run.load_world(), day, cpsat_enabled=False)
        sample = replay_sample(log, planner, args.sample, args.seed)
        for r in sample.results:
            print(f"{r.rec_id}: {'identical' if r.identical else 'DIFFERS ' + '; '.join(r.differences)}")
        print(
            f"replay determinism: {sample.identical} / {sample.sampled} sampled recommendations reproduce "
            f"exactly ({sample.available} in the chain, {sample.requested} requested, seed {sample.seed}); "
            f"DSC-12 {'met' if sample.meets_dsc12 else 'NOT met'}"
        )
        return 0 if sample.meets_dsc12 else 1
    result = replay_recommendation(log, args.rec, TwinPlanner(run.load_world(), day, cpsat_enabled=False))
    print(json.dumps(result.model_dump(), indent=1))
    return 0 if result.identical else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m raildss_orchestrator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    _common(
        sub.add_parser("run", help="the rolling loop on a real twin day, headless (issue #84)"), replay=False
    )
    _common(
        sub.add_parser("replay", help="closed-loop replay of a real day with KPIs vs BL-0 (issue #90)"),
        replay=True,
    )
    ar = sub.add_parser(
        "audit-replay", help="replay a recorded recommendation from its audit record (issue #85)"
    )
    ar.add_argument("--audit-dir", type=Path, required=True)
    ar.add_argument("--rec", default=None, help="recommendation id, e.g. REC-0001")
    ar.add_argument(
        "--sample", type=int, default=None, help="replay N recommendations drawn at random (DSC-12: 20)"
    )
    ar.add_argument("--seed", type=int, default=0, help="seed of the sample")
    ar.add_argument("--section", default="KTV-PSA")
    md = sub.add_parser(
        "multiday", help="BL-1 / BL-2 on real days over a 6 h window: run one, or report (#169)"
    )
    md.add_argument("action", choices=["run", "report"])
    md.add_argument("--day", help="run: the real day, e.g. 2025-08-12")
    md.add_argument("--arm", choices=["BL-1", "BL-2"], help="run: the arm")
    md.add_argument("--from-h", type=float, default=6.0, help="run: start of the loop window (h)")
    md.add_argument("--span-h", type=float, default=6.0, help="run: length of the loop window (h)")
    md.add_argument("--seed", type=int, default=0, help="run: the seed offset (issue #242; 0: as before)")
    md.add_argument("--wall-clock", action="store_true", help="run: CP-SAT on its wall-clock budget (#220)")
    md.add_argument("--out-dir", type=Path, default=Path("docs/kpi/multi-day"), help="the run files")
    md.add_argument(
        "--report", type=Path, default=Path("docs/kpi/multi-day-replay.md"), help="report: Markdown"
    )
    md.add_argument("--export", type=Path, default=None, help="report: evaluation export (web/public/data)")
    wf = sub.add_parser(
        "whatif", help="chart export of a disruption scenario with its what-if variants (#172)"
    )
    wf.add_argument("id", help="scenario id, e.g. SCN-05")
    wf.add_argument("--arm", action="append", choices=["BL-1", "DSS"], help="arm to export (default both)")
    wf.add_argument("--span-min", type=float, default=None, help="length of the loop window in minutes")
    wf.add_argument("--out", type=Path, default=Path("web/public/data"), help="directory of the web data")
    dr = sub.add_parser("dsc-report", help="the M2 demo success criteria from the committed evidence (#170)")
    dr.add_argument("--write", action="store_true", help="write docs/kpi/dsc-m2.md (default: print it)")
    dr.add_argument("--m3", action="store_true", help="the M3 success criteria, docs/kpi/dsc-m3.md (#245)")
    ed = sub.add_parser("eval-determinism", help="a re-run's per-seed exports against the committed (#245)")
    ed.add_argument("rerun", type=Path, help="--out-dir of the re-run (evaluate SCN --seeds 1)")
    ed.add_argument("--reference", type=Path, default=Path("docs/kpi/evaluation"), help="committed out-dir")
    ed.add_argument("--out", type=Path, default=Path("docs/kpi/evaluation-determinism.json"))
    ed.add_argument("--write", action="store_true", help="write --out (default: print it)")
    al = sub.add_parser("alert-load", help="alert load (H1, H2) of the DSS chain on the nominal days (#163)")
    al.add_argument("ids", nargs="*", help="scenario ids (default SCN-01 SCN-22)")
    al.add_argument("--tick-s", type=float, default=60.0, help="clock step over the day")
    al.add_argument("--report", type=Path, default=None, help="write the Markdown report here")
    al.add_argument("--json", type=Path, default=None, help="write the KPIs per scenario here (#170)")
    sc = sub.add_parser("scenarios", help="KPIs of the v0 scenarios under BL-0 and the loop (issue #57)")
    sc.add_argument("ids", nargs="*", help="scenario ids (default: every executable one of library v1)")
    sc.add_argument("--no-loop", action="store_true", help="BL-0 only")
    sc.add_argument("--arm", action="append", choices=["BL-1", "DSS"], help="loop arm (default: both)")
    sc.add_argument(
        "--span-min", type=float, default=None, help="loop window length, min (default 90; issue #156)"
    )
    sc.add_argument("--report", type=Path, default=None, help="write the Markdown report here")
    ev = sub.add_parser("evaluate", help="a scenario under BL-0, BL-1, BL-2, BL-3 and BL-5 (issue #168)")
    ev.add_argument("ids", nargs="*", help="scenario ids of library v1")
    ev.add_argument("--arm", action="append", choices=["BL-0", "BL-1", "BL-2", "BL-3", "BL-5"])
    ev.add_argument("--span-min", type=float, default=30.0, help="loop window length, min")
    ev.add_argument("--out-dir", type=Path, default=Path("docs/kpi/evaluation"), help="where to write")
    ev.add_argument("--seeds", type=int, default=None, help="seeds per scenario (default eval.seeds; #220)")
    ev.add_argument("--first-seed", type=int, default=0, help="first seed offset; > 0 adds to the seeds kept")
    ev.add_argument(
        "--wall-clock", action="store_true", help="CP-SAT on its wall-clock budget, not reproducible (#220)"
    )
    ev.add_argument(
        "--attribution",
        action="store_true",
        help="per-cycle predicted vs realised gain in OUT_DIR/attribution (#221; one day replay per cycle)",
    )
    ev.add_argument(
        "--merge", type=Path, default=None, help="write one export of every scenario in --out-dir here (#170)"
    )
    ev.add_argument(
        "--d2-report", type=Path, default=None, help="write the D2 breakdown of --out-dir here (#224)"
    )
    mc = sub.add_parser("modify-check", help="seeded modifications, checked and explained (FR-OPT-16, #236)")
    mc.add_argument("--date", default="2025-08-20")
    mc.add_argument("--from-h", type=float, default=8.0, help="start of the window (h)")
    mc.add_argument("--span-min", type=float, default=30.0, help="length of the window (min)")
    mc.add_argument("--station", default="VZM", help="the station the modifications are about")
    mc.add_argument("--out", type=Path, default=Path("web/public/data"), help="directory of the web data")
    bm = sub.add_parser("benchmark", help="latency on the full section and time-to-quality curves (#158)")
    bm.add_argument(
        "action", choices=["latency", "curves", "report", "milp", "milp-report", "displib", "displib-report"]
    )
    bm.add_argument(
        "--limit-s", type=float, default=None, help="displib: CP-SAT time limit (default routine)"
    )
    bm.add_argument(
        "ids", nargs="*", help="latency: scenario ids (default every executable one of library v1)"
    )
    bm.add_argument("--span-min", type=float, default=20.0, help="latency: loop window length, min")
    bm.add_argument("--per-scenario", type=int, default=2, help="latency: CP-SAT instances kept per scenario")
    bm.add_argument(
        "--instances", nargs="*", default=None, help="curves: instance names (default not yet run)"
    )
    bm.add_argument(
        "--instances-dir", type=Path, default=None, help="captured instances (default: the system temp dir)"
    )
    sv = sub.add_parser("serve", help="the live interactive demo: twin + loop over a WebSocket (#300)")
    sv.add_argument("--day", default="2025-08-20")
    sv.add_argument("--from", dest="from_", default="08:00", help="start of the session, HH:MM")
    sv.add_argument("--to", default=None, help="end of the session, HH:MM (default: --hours later)")
    sv.add_argument("--hours", type=float, default=4.0, help="length of the session when --to is not given")
    sv.add_argument("--speed", type=float, default=None, help="simulated s per wall s (default live.demo)")
    sv.add_argument("--planner", choices=["greedy", "cpsat"], default="greedy")
    sv.add_argument("--time-limit-s", type=float, default=None, help="CP-SAT budget per cycle (cpsat)")
    sv.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to serve beyond this machine")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--static", type=Path, default=None, help="serve the built web UI from here")
    sv.add_argument("--audit-dir", type=Path, default=None, help="record the audit trail here (FR-AUD-01)")
    lc = sub.add_parser("live-check", help="a scripted session against a running live server (#300)")
    lc.add_argument("url", nargs="?", default="ws://127.0.0.1:8765/ws")
    lc.add_argument("--accept", action="store_true", help="accept the first option and wait for the ack")
    lc.add_argument("--timeout-s", type=float, default=600.0)
    args = ap.parse_args(argv)
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "live-check":
        return _live_check(args)
    if args.cmd == "evaluate":
        return _evaluate(args)
    if args.cmd == "modify-check":
        return _modify_check(args)
    if args.cmd == "benchmark":
        return _benchmark(args)
    if args.cmd == "multiday":
        return _multiday(args)
    if args.cmd == "whatif":
        return _whatif(args)
    if args.cmd == "alert-load":
        return _alert_load(args)
    if args.cmd == "dsc-report":
        return _dsc_report(args)
    if args.cmd == "eval-determinism":
        return _eval_determinism(args)
    if args.cmd == "scenarios":
        return _scenarios(args)
    if args.cmd == "audit-replay":
        return _audit_replay(args)
    replay = args.cmd == "replay"
    if replay:  # the M1 demo: greedy recommendations, evaluation auto-accept, KPIs against BL-0
        args.no_cpsat, args.no_auto_accept, args.kpis = (
            not (args.cpsat or args.planner == "cpsat"),
            False,
            True,
        )

    world = run.load_world()
    day = dt.date.fromisoformat(args.date)
    from_s, to_s = args.from_h * SECONDS_PER_HOUR, args.to_h * SECONDS_PER_HOUR
    closures, disruptions = [], []
    for c in args.close:
        where, a, b = _window(c)
        seg, _, line = where.partition("/")
        closure = Closure(seg, None if line in ("", "*") else line, a, b)
        closures.append(closure)
        disruptions.append(Disruption(closure, a - args.notice_min * SECONDS_PER_MIN))
    exits: dict[str, list[tuple[float, float]]] = {}
    for e in args.exit_closed:
        op, a, b = _window(e)
        exits.setdefault(op, []).append((a, b))
    dss = TwinDss(
        world,
        day,
        profile=args.profile,
        until_s=to_s,
        closures=closures,
        exit_windows=exits,
        degraded_predictor=args.degraded_predictor,
        noise_seed=args.noise_seed,
    )
    planner = TwinPlanner(
        world,
        day,
        cpsat_enabled=not args.no_cpsat,
        planner=args.planner,
        alternatives=args.alternatives,
        deterministic=replay and not args.wall_clock,  # the demo is evidence (issue #220); run is the loop
    )
    recorder = None
    if args.audit_dir is not None:
        from raildss_audit.chain import AuditLog
        from raildss_orchestrator.auditing import AuditRecorder
        from raildss_twin.plans import day_start

        recorder = AuditRecorder(
            AuditLog(args.audit_dir, SECTION),
            world.register,
            day_start(day),
            day=day,
            solver=planner.solver_info(),
        )
    loop = Orchestrator(
        world.register,
        dss,
        planner,
        disruptions=tuple(disruptions),
        exit_windows=exits,
        auto_accept=not args.no_auto_accept,
        audit=recorder,
    )
    summary = loop.run(from_s, to_s, args.tick_s)
    for c in summary.cycles:
        best = c.released[0].actions if c.released else []
        print(
            f"cycle {c.cycle} at {c.now_s / SECONDS_PER_HOUR:.2f} h {','.join(c.triggers) or 'periodic'}: "
            f"{c.conflicts} conflicts, {len(c.candidates)} candidates "
            f"({', '.join(f'{x.name}:{x.g3}' for x in c.candidates)}), released {len(c.released)} "
            f"[{c.wall_s:.0f} s]" + (f"; first: {best[0]}" if best else "")
        )
    print(
        f"{summary.ticks} ticks, {len(summary.cycles)} plans "
        f"(longest gap {summary.max_replan_gap_s / SECONDS_PER_MIN:.0f} min), "
        f"{summary.released} recommendations released, {summary.accepted} accepted, {summary.orders} orders, "
        f"{summary.declined} declined, statuses {summary.statuses}"
    )
    doc = summary.model_dump(mode="json")
    if args.kpis:
        holds, lines = loop.commitments()
        gt: list[Any] = []
        sims: dict[str, Any] = {}
        doc["kpis"] = day_kpis(
            world,
            day,
            closures=closures,
            exit_windows=exits,
            holds=holds,
            lines=lines,
            events_out=gt,
            sims_out=sims,
        )
        # FV-05 (issue #161): why each train much later than BL-0 is so
        summary.later_reasons = later_attribution(
            doc["kpis"]["deltas"]["BL-0"]["later"],
            sims,
            day,
            world.register,
            cap_min=summary.later_cap_min,
            window_end_s=to_s,
            reasons=summary.later_reasons,
        )
        doc["later_reasons"] = summary.later_reasons
        if replay and args.attribution:  # issue #221: what each cycle's orders realise in the day's A5
            from raildss_orchestrator.attribution import A5, attribute

            att = attribute(world, day, loop, summary, closures=closures, exit_windows=exits)
            if att.a5_all != doc["kpis"]["arms"]["DSS"][A5]:
                att.notes.append(
                    f"the replay under every order gives A5 {att.a5_all:.1f}, the arm "
                    f"{doc['kpis']['arms']['DSS'][A5]:.1f}"
                )
            doc["attribution"] = att.as_dict()
        doc["alert_kpis"] = loop.alert_log.kpis(from_s, to_s).as_dict()  # H1, H2 (DSC-09)
        if loop.conflict_log is not None:  # D1 and D2 (DSC-05, DSC-04): the DS-5 log against the ground truth
            doc["conflict_kpis"] = loop.conflict_log.kpis(
                gt_occurrence(gt, dss.origin, world.register), to_s=to_s
            ).as_dict()
            print(json.dumps(doc["conflict_kpis"]))
        print(json.dumps(doc["kpis"]["deltas"], indent=1))
    if replay:
        from raildss_orchestrator.report import render

        solver = (
            "CP-SAT (primary) + greedy"
            if args.planner == "cpsat"
            else "greedy + CP-SAT"
            if args.cpsat
            else "greedy"
        )
        text = render(
            summary,
            doc["kpis"],
            args.date,
            solver=solver,
            conflicts=doc.get("conflict_kpis"),
            alerts=doc.get("alert_kpis"),
        )
        if "attribution" in doc:
            from raildss_orchestrator.attribution import Attribution, markdown

            text += (
                NEWLINE
                + "## Gain attribution (issue #221)"
                + NEWLINE * 2
                + markdown(Attribution.from_dict(doc["attribution"]), "Per cycle")
            )
        if args.report is not None:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(text, encoding="utf-8", newline=NEWLINE)
            print(f"wrote {args.report}")
        else:
            print(text)
    if args.out is not None:
        args.out.write_text(json.dumps(doc, indent=1) + NEWLINE, encoding="utf-8", newline=NEWLINE)
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
