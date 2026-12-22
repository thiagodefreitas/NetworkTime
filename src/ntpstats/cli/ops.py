# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Operational, compliance, validation, bounds, events, and fleet subcommands."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import List

import numpy as np

from .. import __version__
from ..analysis import format_seconds
from ..parsers import ParseError, load, load_one
from ..series import TimeSeries
from .common import _duration, _load_args, _parse_time, _utc


def cmd_audit(args):
    from ..audit import AuditConfig, audit, public, to_html
    from ..timeerror import _value

    def val(v):
        return None if v is None else _value(v)

    cfg = AuditConfig(limit=_value(args.limit), window=_duration(args.window),
                      reference_uncertainty=val(args.reference_uncertainty) or 0.0,
                      asymmetry=val(args.asymmetry), upstream=val(args.upstream),
                      max_gap=args.max_gap, min_coverage=args.min_coverage)
    results = []
    for s in _load_args(args):
        ev = None
        if args.events:
            from ..events import detect

            ev = detect(s)
        results.append(audit(s, cfg, ev))
    if args.html:
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(to_html(results, args.files))
        print(f"wrote {args.html}", file=sys.stderr)
    if args.json:
        from ..audit import manifest

        print(json.dumps({"version": __version__, "inputs": manifest(args.files),
                          "audit": [public(r) for r in results]}, indent=2, default=float))
    else:
        for r in results:
            sm = r["summary"]
            print(f"== {r['name']}  [{'PASS' if sm['passed'] else 'FAIL'}]  limit {format_seconds(r['limit'])}")
            print(f"  bound max {format_seconds(sm['max_bound'])}, p99 {format_seconds(sm['p99_bound'])}, "
                  f"median {format_seconds(sm['median_bound'])}")
            print(f"  coverage {sm['coverage']:.2%} (unmonitored {sm['unmonitored_s'] / 3600:.2f} h); within limit "
                  f"{sm['within_limit_fraction_of_period']:.2%} of the period")
            print(f"  windows: {sm['windows']} ({sm['failing_windows']} failing, {sm['insufficient_windows']} "
                  f"insufficient coverage)")
            for k, v in r["rules"].items():
                print(f"  {k:9} {v}")
            for n in r["notes"]:
                print(f"  note: {n}")
    return 0 if all(r["summary"]["passed"] for r in results) else 3


def cmd_events(args):
    from ..events import detect, summary

    out = []
    for s in _load_args(args):
        ev = detect(s, step_k=args.step_k, freq_thresh=args.freq_threshold,
                    min_freq_change=args.min_freq_change_ppm * 1e-6, floor_block=args.floor_block)
        out.append({"name": s.name, "events": [e.as_dict() for e in ev], "summary": summary(ev)})
        if args.json:
            continue
        print(f"== {s.name}  ({len(ev)} events)")
        for e in ev:
            if e.unit == "s/s":
                mag = f"{e.magnitude * 1e6:+.3f} ppm"
            else:
                mag = f"{'+' if e.magnitude >= 0 else '-'}{format_seconds(abs(e.magnitude))}"
            end = f" .. {_utc(e.end)}" if e.end else ""
            extra = ""
            if "path_changed" in e.detail:
                extra = "  [path changed]" if e.detail["path_changed"] else "  [path unchanged]"
            if e.kind == "delay_floor_change":
                extra = f"  offset shift {format_seconds(float(e.detail['offset_shift']))} ({e.detail['interpretation']})"
            print(f"  {_utc(e.time)}{end}  {e.kind:19} {mag:>12}  score {e.score:6.1f}{extra}")
    if args.json:
        print(json.dumps(out, indent=2, default=float))


def cmd_prom(args):
    from ..sources import SourceError, prometheus_query_range

    end = args.end if args.end is not None else time.time()
    start = args.start if args.start is not None else end - _duration(args.since)
    try:
        doc = prometheus_query_range(args.url, args.query, start, end, args.step, timeout=args.timeout)
    except SourceError as exc:
        raise SystemExit(str(exc)) from None
    n = sum(len(r.get("values", [])) for r in doc["data"]["result"])
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    print(f"{len(doc['data']['result'])} series, {n} samples -> {args.output} "
          f"(analyse with any command, e.g. ntpstats stability {args.output} --all-peers)", file=sys.stderr)


def cmd_bounds(args):
    from ..bounds import compute_bound, validate

    if getattr(args, "model", None):
        src = load_one(args.bounds, fmt=args.format, peer=args.peer)
        b = compute_bound(src, model=args.model, max_drift=args.max_drift)
    else:
        try:
            b = load_one(args.bounds, fmt="bounds")
        except ParseError as exc:
            raise SystemExit(f"{args.bounds}: {exc}") from None
    ref = load_one(args.reference, fmt=args.ref_format, peer=args.ref_peer)
    if args.negate_reference:
        ref = TimeSeries(t=ref.t, offset=-ref.offset, name=ref.name, extra=ref.extra, meta=ref.meta)
    r = validate(b, ref, max_gap=args.max_gap, reference_uncertainty=args.ref_uncertainty)
    rc = 3 if (r["compared"] and r["violation_rate"] > args.max_violation_rate) else 0
    if args.json:
        print(json.dumps(r, indent=2, default=float))
        return rc
    print(f"== {b.name} against {ref.name}")
    if not r["compared"]:
        print("  no overlap between the bounds and the reference")
        return 0
    print(f"  compared {r['compared']}: inside {r['inside']}, violated {r['violations']}, "
          f"indeterminate {r['indeterminate']} (reference not good enough to tell)")
    print(f"  violation rate {r['violation_rate']:.3%}; worst excess {format_seconds(r['worst_excess'])}")
    print(f"  median bound {format_seconds(r['median_bound'])}; median |error| {format_seconds(r['median_abs_error'])}"
          f" (tightness {r['tightness']:.2f}); reference uncertainty {format_seconds(r['median_reference_uncertainty'])}")
    print(f"  [{'FAIL' if rc else 'PASS'}] violation rate <= {args.max_violation_rate:.3%}")
    return rc


def cmd_timeerror(args):
    from ..masks import load_mask
    from ..timeerror import check, load_limits, time_error

    limits = load_limits(args.limits) if args.limits else None
    masks = [load_mask(m) for m in (args.mask or [])]
    scale = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9}[args.units]
    out, rc = [], 0
    for s in _load_args(args):
        if scale != 1.0:
            s = TimeSeries(t=s.t, offset=s.offset * scale, name=s.name, source_format=s.source_format,
                           extra=s.extra, meta=s.meta)
        r = time_error(s, tau0=args.resample, lpf_hz=args.lpf_hz, cte_window=args.cte_window,
                       input_is_te=args.input_is_te, max_gap=args.max_gap)
        c = check(r, limits, masks)
        if c["passed"] is False:
            rc = 3
        out.append({"name": s.name, **r.as_dict(), "check": c})
        if args.json:
            continue
        print(f"== {s.name}  ({r.n} samples, tau0 {format_seconds(r.tau0)}, {args.lpf_hz:g} Hz filter)")
        rows = [("max|TE|", r.max_abs_te), ("cTE (record)", r.cte),
                (f"max |cTE| over {r.cte_window:g} s windows", r.max_abs_cte_window),
                ("max|TEL|", r.max_abs_tel), ("dTE_L peak-to-peak", r.dte_l_pp), ("dTE_H peak-to-peak", r.dte_h_pp)]
        for label, v in rows:
            print(f"  {label:34} {format_seconds(v):>12}")
        if r.mtie is not None and r.mtie.taus.size:
            print("  dTE_L MTIE / TDEV:")
            td = dict(zip(np.round(r.tdev.taus, 9), r.tdev.dev)) if r.tdev is not None else {}
            for tau, v in zip(r.mtie.taus, r.mtie.dev):
                print(f"    tau {tau:>10g} s  MTIE {format_seconds(v):>10}  TDEV "
                      f"{format_seconds(td.get(round(tau, 9), float('nan'))):>10}")
        for w in r.warnings:
            print(f"  note: {w}")
        for row in c["checks"]:
            verdict = {True: "PASS", False: "FAIL", None: "n/a"}[row["passed"]]
            extra = f"  value {format_seconds(row['value'])}  limit {format_seconds(row['limit'])}" if "limit" in row else ""
            print(f"  [{verdict}] {row['label']}{extra}")
    if args.json:
        print(json.dumps(out, indent=2, default=float))
    return rc


def _fleet_paths(paths: List[str]) -> List[str]:
    out: List[str] = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                out += [os.path.join(root, f) for f in sorted(files) if not f.startswith(".")]
        else:
            out.append(p)
    return out


def cmd_fleet(args):
    from ..analysis import format_seconds as fs
    from ..fleet import Thresholds, alert_rules, fleet, format_age, host_of, hosts_of_paths, summary
    from ..masks import load_mask
    from ..timeerror import _value

    th = Thresholds(max_offset=_value(args.max_offset) if args.max_offset else None,
                    max_jitter=_value(args.max_jitter) if args.max_jitter else None,
                    max_bound=_value(args.max_bound) if args.max_bound else None,
                    max_age=_duration(args.max_age) if args.max_age else None,
                    mask=load_mask(args.mask) if args.mask else None,
                    window=_duration(args.window) if args.window else None)
    if args.rules:
        with open(args.rules, "w", encoding="utf-8") as fh:
            fh.write(alert_rules(th))
        print(f"alert rules with the same thresholds -> {args.rules}", file=sys.stderr)
        if not args.files:
            return 0
    if not args.files:
        raise SystemExit("give log files or directories (one directory per host), or only --rules")
    paths = _fleet_paths(args.files)
    fmt = "columns:" + args.columns if args.columns else args.format
    series, hosts, skipped = [], [], []
    for path, host in zip(paths, hosts_of_paths(paths)):
        try:
            ss = load(path, fmt=fmt) if args.all_peers else [load_one(path, fmt=fmt, peer=args.peer)]
        except (ParseError, ValueError, OSError) as exc:
            skipped.append((path, str(exc)))
            continue
        for s in ss:
            series.append(s)
            hosts.append(host_of(s) if s.meta.get("labels") else host)  # exporter queries name their instance
    if not series:
        raise SystemExit("no host could be read" + "".join(f"\n  {p}: {e}" for p, e in skipped))
    rows = fleet(series, th, now=_parse_time(args.now) if args.now else None, hosts=hosts)
    if args.csv:
        cols = ["rank", "host", "source", "verdict", "worst", "usage", "samples", "offset_median", "offset_max_abs",
                "jitter", "bound_max", "age", "reasons"]
        with open(args.csv, "w", encoding="utf-8") as fh:
            fh.write(",".join(cols) + "\n")
            for r in rows:
                fh.write(",".join('"' + "; ".join(r.get(c) or []) + '"' if c == "reasons" else
                                  ("" if r.get(c) is None else str(r.get(c))) for c in cols) + "\n")
    if args.json:
        print(json.dumps({"thresholds": th.limits, "summary": summary(rows), "hosts": rows,
                          "skipped": [{"path": p, "error": e} for p, e in skipped]}, indent=2, default=str))
    else:
        sm = summary(rows)
        lim = ", ".join(f"{k} {format_age(v) if k == 'age' else fs(v)}" for k, v in th.limits.items())
        print(f"{sm['hosts']} hosts: {sm['fail']} fail, {sm['stale']} stale, {sm['ok']} ok"
              + (f", {sm['unchecked']} unchecked" if sm["unchecked"] else "")
              + (f"; limits {lim}" if lim else "; no limits set (--max-offset, --max-jitter, ...)")
              + (f"; last {format_age(th.window)} of each log" if th.window else ""))
        print(f"{'#':>3}  {'host':24} {'verdict':8} {'usage':>6}  {'|offset| max':>12} {'jitter':>9} "
              f"{'bound max':>10} {'age':>9}  {'source'}")

        def g(r, k):
            return fs(r[k]) if r.get(k) is not None else "-"

        for r in rows:
            u = f"{100 * r['usage']:.0f}%" if r.get("usage") is not None else "-"
            age = format_age(r["age"]) if r.get("age") is not None else "-"
            print(f"{r['rank']:>3}  {str(r['host'])[:24]:24} {r['verdict']:8} {u:>6}  {g(r, 'offset_max_abs'):>12} "
                  f"{g(r, 'jitter'):>9} {g(r, 'bound_max'):>10} {age:>9}  {str(r['source'])[:40]}")
            for why in r.get("reasons", []):
                print(f"{'':5}- {why}")
        for p, e in skipped:
            print(f"skipped {p}: {e}", file=sys.stderr)
    if args.strict and any(r["verdict"] in ("fail", "stale") for r in rows):
        return 3
    return 0


def cmd_validate(args):
    """A disciplined clock, its daemon's bound, its servers and the estimators against an independent reference."""
    from ..refcheck import DEFAULT_ESTIMATORS, validate

    ref = load_one(args.reference, fmt=args.ref_format, peer=args.ref_peer)
    if args.negate_reference:
        extra = {k: (-np.asarray(v) if k == "raw_error" else v) for k, v in ref.extra.items()}
        ref = TimeSeries(t=ref.t, offset=-ref.offset, name=ref.name, extra=extra, meta=ref.meta)
    tracking = load_one(args.tracking, fmt="auto") if args.tracking else None
    meas = load(args.measurements, fmt=args.format) if args.measurements else []
    ests = DEFAULT_ESTIMATORS if args.estimators is None else \
        [e for e in args.estimators.split(",") if e and e != "none"]
    r = validate(ref, tracking, meas, estimators=ests, ref_uncertainty=args.ref_uncertainty, max_gap=args.max_gap,
                 warmup=args.warmup, max_violation_rate=args.max_violation_rate,
                 reference_column="cooked" if args.cooked else "raw")
    rc = 0 if r.passed else 3
    cal = None
    if getattr(args, "calibrate", False) and meas:
        from ..refcheck import calibrate_asymmetry

        cal = calibrate_asymmetry(meas, reference=ref, warmup=args.warmup, max_gap=args.max_gap,
                                  ref_uncertainty=args.ref_uncertainty)
    if args.json:
        doc = r.as_dict()
        if cal is not None:
            doc["calibration"] = cal
        print(json.dumps(doc, indent=2, default=float))
        return rc
    fs = lambda v: format_seconds(v) if v is not None and np.isfinite(v) else "-"  # noqa: E731
    c = r.clock
    print(f"== validation against {r.reference}: {r.samples} samples over {r.span / 3600:.1f} h"
          + (f" after {args.warmup / 60:.0f} min warm-up" if args.warmup else ""))
    print(f"clock error   bias {fs(c.get('bias'))}, rms {fs(c.get('rms'))}, p95 |x| {fs(c.get('p95_abs'))}, "
          f"max |x| {fs(c.get('max_abs'))}")
    if "tdev" in c:
        taus = list(c["tdev"])[:: max(1, len(c["tdev"]) // 6)]
        print("   tau      " + " ".join(f"{float(t):>9g}" for t in taus))
        print("   TDEV     " + " ".join(f"{fs(c['tdev'][t]):>9}" for t in taus))
        print("   MTIE     " + " ".join(f"{fs(c.get('mtie', {}).get(t)):>9}" for t in taus))
    b = r.bound
    if b is None:
        print("daemon bound  - (no tracking log with a maximum error, root delay and root dispersion)")
    else:
        print(f"daemon bound  {b['source']}" + (" (approximate)" if b["approximate"] else ""))
        print(f"   {b['checked']} {b['unit']} over {b['updates']} updates: {b['violations']} outside "
              f"({b['violation_rate']:.2%}, in {b['violated_updates']} update intervals); worst |x|/bound "
              f"{b['worst_ratio']:.3g}; median bound {fs(b['median_bound'])} for a median |x| of "
              f"{fs(b['median_abs_error'])}")
        se = b["self_estimate"]
        if se.get("samples"):
            print(f"   the daemon's own offset estimate: error rms {fs(se['rms'])}, bias {fs(se['bias'])}")
    if r.servers:
        print(f"servers       {'peer':18} {'samples':>7} {'bias':>10} {'std':>10} {'in root dist.':>13} "
              f"{'worst':>6}  (bias = server error + mean path asymmetry)")
        for v in r.servers:
            flag = "  FALSETICKER" if v.get("within_bound", 1.0) < 0.5 else (
                "  violations" if v.get("violations") else "")
            print(f"              {str(v['peer'])[:18]:18} {v['samples']:>7} {fs(v.get('bias')):>10} "
                  f"{fs(v.get('std')):>10} {v.get('within_bound', float('nan')):>13.1%} "
                  f"{v.get('worst_ratio', float('nan')):>6.2f}{flag}")
    if r.estimators:
        print(f"estimators    {'estimator':16} {'peer':18} {'rms':>10} {'bias':>10} {'std':>10}")
        for e in r.estimators[: args.top]:
            if e.get("error"):
                print(f"              {e['estimator']:16} {e['peer'][:18]:18} error: {e['error'][:40]}")
                continue
            print(f"              {e['estimator']:16} {e['peer'][:18]:18} {fs(e.get('rms')):>10} "
                  f"{fs(e.get('bias')):>10} {fs(e.get('std')):>10}")
    if cal:
        print("calibration   per-server near-floor path asymmetry:")
        for row in cal:
            if row.get("samples"):
                print(f"              {row['peer']:18} asym {fs(row['asymmetry'])} "
                      f"(±{fs(row['half_width'])})  ->  {row['chrony_directive']}")
    print("verdict       " + ("PASS: the daemon's bound held" if r.passed else
                              f"FAIL: the daemon's bound was exceeded in {b['violated_updates']} update intervals"))
    return rc
