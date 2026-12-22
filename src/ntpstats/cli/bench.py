# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Simulation, benchmark, trace-replay, and PTP chain subcommands."""

from __future__ import annotations

import json
import os
import sys

from ..analysis import compare, format_seconds


def cmd_simulate(args):
    from dataclasses import replace

    from ..filters import kalman_series
    from ..network import min_delay_filter
    from ..simulate import PRESETS, simulate_ntp

    if args.scenario:
        from ..bench import load_scenarios

        (_, sc), = load_scenarios([args.scenario])
        sc = replace(sc, seed=args.seed)
    else:
        sc = replace(PRESETS[args.preset], seed=args.seed)  # never mutate the shared presets
    if args.duration:
        sc = replace(sc, duration=args.duration)
    if args.poll:
        sc = replace(sc, poll=args.poll)
    meas, truth = simulate_ntp(sc, name=f"sim-{sc.name if args.scenario else args.preset}")
    if args.output:
        meas.to_csv(args.output)
        print(f"wrote {args.output} ({len(meas)} samples)")
    if args.benchmark:
        rows = {
            "raw measurements": meas,
            "Kalman": kalman_series(meas, delay_weighting=False),
            "Kalman + delay weighting": kalman_series(meas),
            "RTS smoother + delay weighting": kalman_series(meas, smooth=True),
            "min-delay filter (8)": min_delay_filter(meas),
        }
        if sc.protocol == "ptp":
            from ..estimators import ptp4l, sptp

            rows["ptp4l (moving median, PI)"] = ptp4l(meas)
            rows["SPTP-style client (PI)"] = sptp(meas)
        what = "Syncs" if sc.protocol == "ptp" else "exchanges"
        print(f"Scenario '{args.preset}': {len(meas)} {what}, {'Sync interval' if sc.protocol == 'ptp' else 'poll'} "
              f"{sc.poll:g} s, seed {args.seed}")
        warm = min(300.0, sc.duration / 4) if sc.protocol == "ptp" else 0.0
        if warm:
            print(f"   (the first {warm:g} s, while the servos lock, are not scored)")
        print(f"   {'estimator':32} {'rms':>10} {'bias':>10} {'p95 |err|':>10} {'max |err|':>10}")
        for name, s in rows.items():
            c = compare(s.between(s.t[0] + warm, s.t[-1]) if warm else s, truth)
            print(f"   {name:32} {format_seconds(c['rms']):>10} {format_seconds(c['bias']):>10} "
                  f"{format_seconds(c['p95_abs']):>10} {format_seconds(c['max_abs']):>10}")


def cmd_bench(args):
    from .. import estimators as E
    from ..bench import load_scenarios, run_bench, summarize, to_csv

    if args.list:
        print("estimators:")
        for name, e in sorted(E.available().items()):
            print(f"  {name:12} {'multi ' if e.multi else '      '}{e.description}")
        from ..simulate import PRESETS

        print("preset scenarios: " + ", ".join(PRESETS))
        return 0
    seeds = []
    for part in args.seeds.split(","):
        a, _, b = part.partition("-")
        seeds += list(range(int(a), int(b) + 1)) if b else [int(a)]
    scen = load_scenarios(args.scenarios or ["internet"])
    names = args.estimators.split(",") if args.estimators else None
    rows = run_bench(scen, names, seeds, duration=args.duration, warmup=args.warmup,
                     progress=(lambda r: print(f"  {r['scenario']:>16} seed {r['seed']:<3} {r['estimator']:12} "
                                              f"rms {format_seconds(r['rms'])}", file=sys.stderr)) if args.verbose else None)
    table = summarize(rows)
    if args.csv:
        with open(args.csv, "w", encoding="utf-8") as fh:
            fh.write(to_csv(rows))
        print(f"wrote {args.csv}", file=sys.stderr)
    if args.html:
        from ..report import bench_report

        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(bench_report(rows, table, params={"seeds": seeds, "scenarios": [n for n, _ in scen],
                                                       "duration": args.duration, "warmup": args.warmup}))
        print(f"wrote {args.html}", file=sys.stderr)
    if args.json:
        print(json.dumps(table, indent=2, default=float))
        return 0
    cur = None
    for r in table:
        if r["scenario"] != cur:
            cur = r["scenario"]
            print(f"\n== {cur}  ({r['runs']} seed(s))")
            print(f"   {'estimator':14} {'rms':>10} {'± seeds':>10} {'bias':>10} {'p95 |e|':>10} {'MTIE 1h':>10} {'time':>8}")
        print(f"   {r['estimator']:14} {format_seconds(r['rms']):>10} {format_seconds(r['rms_std']):>10} "
              f"{format_seconds(r['bias']):>10} {format_seconds(r['p95_abs']):>10} {format_seconds(r['mtie_1h']):>10} "
              f"{r['runtime_s'] * 1e3:>6.0f}ms")
    return 0


def cmd_trace(args):
    from ..trace import load_trace

    tr = load_trace(args.file, peer=args.peer, fmt=args.format, detrend=args.detrend, window=args.window,
                    asymmetry=args.asymmetry)
    if args.csv:
        with open(args.csv, "w", encoding="utf-8") as fh:
            fh.write(tr.to_csv())
        print(f"wrote {args.csv} (use it as [trace] file in a scenario, or: ntpstats bench trace:{args.csv})",
              file=sys.stderr)
    st = tr.stats()
    if args.json:
        print(json.dumps(st, indent=2, default=float))
        return 0
    dur = st["duration_s"]
    span = f"{dur / 3600:.1f} h" if dur >= 7200 else f"{dur / 60:.0f} min" if dur >= 120 else f"{dur:.0f} s"
    print(f"{st['name']}: {st['exchanges']} exchanges over {span}, "
          f"every {format_seconds(st['interval_s'])}, loss {st['loss']:.1%}")
    print(f"{'direction':>16} {'floor':>10} {'median':>10} {'p99':>10} {'PDV p99':>10}")
    for key, label in (("to_ref", "to reference"), ("from_ref", "from reference")):
        d = st.get(key)
        if d:
            print(f"{label:>16} {format_seconds(d['floor']):>10} {format_seconds(d['median']):>10} "
                  f"{format_seconds(d['p99']):>10} {format_seconds(d['pdv_p99']):>10}")
    if "pdv_correlation" in st:
        print(f"correlation of the two directions: {st['pdv_correlation']:+.2f}")
    print(f"detrend: {st.get('detrend')}; floors assumed equal + asymmetry {format_seconds(st.get('asymmetry', 0.0))}"
          f" (two-way timestamps cannot measure it)")
    if st.get("clipped"):
        print(f"warning: {st['clipped']} delays came out negative and were set to 0 (check --detrend/--window)")
    return 0


def cmd_chain(args):
    from dataclasses import replace

    from .. import ptpsim as P
    from ..simulate import PathModel

    if args.scenario:
        from ..bench import _load_file

        sc = P.chain_from_dict(_load_file(args.scenario), base_dir=os.path.dirname(os.path.abspath(args.scenario)))
    else:
        sc = P.ChainScenario()
    link = sc.link
    if args.asymmetry is not None:
        link = replace(link, asymmetry=args.asymmetry)
    if args.timestamp_noise is not None:
        link = replace(link, timestamp_noise=args.timestamp_noise)
    if args.pdv is not None:
        link = replace(link, pdv=PathModel(base=link.delay, queue_mean=args.pdv, load=0.5))
    if args.trace:
        from ..trace import TracePath, load_trace

        link = replace(link, trace=TracePath(load_trace(args.trace), mode="bootstrap"))
    kw = {k: v for k, v in (("hops", args.hops), ("servo", args.servo), ("duration", args.duration),
                            ("sync_rate", args.sync_rate), ("delay_rate", args.delay_rate),
                            ("asymmetry_spread", args.asymmetry_spread), ("warmup", args.warmup),
                            ("seed", args.seed), ("delay_mechanism", args.delay_mechanism)) if v is not None}
    if args.synce:
        kw["synce"] = True
    if args.tc_hops:
        total_hops = kw.get("hops", sc.hops)
        nt = ["bc"] * total_hops
        for tok in args.tc_hops.split(","):
            if tok.strip():
                idx_h = int(tok.strip()) - 1
                if not 0 <= idx_h < total_hops:
                    raise SystemExit(f"--tc-hops entry {tok!r} out of range 1..{total_hops}")
                nt[idx_h] = "tc"
        kw["node_types"] = tuple(nt)
    opts = dict(sc.servo_options)
    opts.update({k: v for k, v in (("kp", args.kp), ("ki", args.ki)) if v is not None})
    sc = replace(sc, link=link, servo_options=opts, **kw)
    res = P.simulate_chain(sc)
    limits = None
    if args.limits:
        from ..timeerror import load_limits

        limits = load_limits(args.limits)
    verdict = res.check(limits=limits, cls=None if limits else args.cls, budget=args.budget)
    if args.csv:
        with open(args.csv, "w", encoding="utf-8") as fh:
            fh.write("t," + ",".join(f"te_node{i}" for i in range(1, len(res.te))) + "\n")
            for k in range(0, res.t.size, max(1, int(round(sc.sync_rate)))):  # 1 row per second
                fh.write(f"{res.t[k]:.6f}," + ",".join(f"{x[k]:.6e}" for x in res.te[1:]) + "\n")
        print(f"wrote {args.csv} (time error of each node, local - grandmaster, s)", file=sys.stderr)
    if args.json:
        print(json.dumps({**res.as_dict(), "verdict": verdict}, indent=2, default=float))
        return 0 if verdict["passed"] else 3
    print(f"{sc.hops} boundary clocks, {sc.servo} servo, {sc.sync_rate:g} Sync/s, "
          f"{sc.delay_rate or sc.sync_rate:g} Delay_Req/s, "
          f"{sc.duration / 60:.0f} min (first {res.warmup:.0f} s excluded)")
    lt = P.lock_time(sc)
    if lt > res.warmup:
        print(f"note: these servo settings take about {lt:.0f} s to settle along a chain; run longer "
              f"(--duration {2 * lt:.0f}) or the numbers include locking")
    lim = verdict["limits"]
    bad = {(r["hop"], r["metric"]) for r in verdict["checks"] if not r["passed"]}
    print(f"{'node':>4} {'asym':>8} | {'max|TE|':>9} {'|cTE|':>9} {'dTE_L MTIE':>10} {'dTE_H pp':>9} | "
          f"{'hop adds max|TE|':>16} {'|cTE|':>9}  {'hop vs ' + (('class ' + args.cls) if not limits else 'limits')}")
    for n, h in zip(res.nodes, res.hops):
        flags = sorted(m for (hop, m) in bad if hop == h["hop"])
        mark = "ok" if not flags and lim else ("FAIL " + ",".join(flags) if flags else "-")
        print(f"{n['node']:>4} {format_seconds(h['asymmetry']):>8} | {format_seconds(n['max_te']):>9} "
              f"{format_seconds(n['cte']):>9} {format_seconds(n.get('dte_l_mtie', float('nan'))):>10} "
              f"{format_seconds(n['dte_h_pp']):>9} | {format_seconds(h['max_te']):>16} {format_seconds(h['cte']):>9}  {mark}")
    if "budget" in verdict:
        b = verdict["budget"]
        print(f"end of chain max|TE| {format_seconds(b['value'])} vs budget {format_seconds(b['limit'])}: "
              f"{'PASS' if b['passed'] else 'FAIL'} (margin {format_seconds(b['margin'])})")
    print("overall:", "PASS" if verdict["passed"] else "FAIL")
    return 0 if verdict["passed"] else 3
