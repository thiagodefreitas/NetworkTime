# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Core analysis, conversion, reporting, and plugin subcommands."""

from __future__ import annotations

import json
import os
import sys

import numpy as np

from ..analysis import format_seconds, summary
from ..parsers import load_one
from ..series import TimeSeries
from ..stability import DESCRIPTIONS, KINDS, NOISE_NAMES, series_stability
from .common import _load_args, _utc


def cmd_convert(args):
    from ..interop import write_stable32

    series = _load_args(args)
    if args.to == "omnetpp-vec":  # every series in one vector file
        from ..simio import write_omnetpp_vec

        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(write_omnetpp_vec(series))
        print(f"{len(series)} series -> {args.output} (OMNeT++ vector file)", file=sys.stderr)
        return
    if len(series) > 1 and "{n}" not in args.output:
        raise SystemExit("several series: put {n} in --output (e.g. out-{n}.dat)")
    for i, s in enumerate(series):
        path = args.output.replace("{n}", str(i))
        if args.to == "csv":
            with open(path, "w", encoding="utf-8") as fh:
                cols = ["unix_time", "offset"] + list(s.extra)
                fh.write(",".join(cols) + "\n")
                for k in range(len(s)):
                    vals = [s.t[k], s.offset[k]] + [s.extra[c][k] for c in s.extra]
                    fh.write(",".join(f"{float(v):.15g}" for v in vals) + "\n")
            rows = len(s)
        elif args.to == "ns3":
            from ..simio import write_columns

            with open(path, "w", encoding="utf-8") as fh:
                fh.write(write_columns(s))
            rows = len(s)
        elif args.to == "parquet":
            try:
                s.to_parquet(path)
            except ImportError as exc:
                raise SystemExit(str(exc)) from None
            rows = len(s)
        else:
            rows = write_stable32(s, path, data_type=args.to.split("-")[1], timetags=not args.no_timetags,
                                  tau0=args.resample, max_gap=args.max_gap)
        print(f"{s.name}: {rows} rows -> {path}", file=sys.stderr)


def cmd_info(args):
    rows = [summary(s) for s in _load_args(args)]
    if args.json:
        print(json.dumps(rows, indent=2, default=float))
        return
    for r in rows:
        print(f"== {r['name']}  [{r['format']}]")
        print(f"   samples      {r['samples']}   {_utc(r['start'])} .. {_utc(r['end'])} UTC ({r['span_s'] / 3600:.2f} h)")
        print(f"   interval     median {r.get('median_interval_s', float('nan')):.4g} s, regularity {r.get('regularity', 1):.0%}, "
              f"gaps {r.get('gaps', 0)} (longest {r.get('longest_gap_s', 0):.4g} s)")
        print(f"   offset       mean {format_seconds(r['mean'])}, std {format_seconds(r['std'])}, rms {format_seconds(r['rms'])}")
        p = r["percentiles"]
        print(f"   percentiles  p1 {format_seconds(p['p1'])}  p5 {format_seconds(p['p5'])}  p50 {format_seconds(p['p50'])}  "
              f"p95 {format_seconds(p['p95'])}  p99 {format_seconds(p['p99'])}")
        print(f"   90% range    {format_seconds(r['range_90'])}    98% range {format_seconds(r['range_98'])}")
        if "offset_slope_ppm" in r:
            print(f"   trend        {r['offset_slope_ppm']:+.4f} ppm (LSQ), {r['offset_slope_robust_ppm']:+.4f} ppm (Theil-Sen); "
                  f"detrended rms {format_seconds(r['residual_rms'])}; {r['outliers_5mad']} outliers >5 MAD")
        extras = [k for k in r if k.endswith("_median")]
        if extras:
            print("   columns      " + ", ".join(f"{k[:-7]} {r[k]:.4g}" for k in extras))


def cmd_plugins(args):
    from ..plugins import listing

    data = listing()
    if args.json:
        print(json.dumps(data, indent=2))
        return 1 if data.get("errors") else 0
    for kind, rows in data.items():
        print(f"{kind}:")
        ext = [r for r in rows if r["source"] != "built-in"]
        shown = rows if args.all or kind == "errors" else ext
        for r in shown:
            print(f"  {r['name']:24} {r['source']:28} {r['description']}")
        hidden = len(rows) - len(shown)
        if hidden:
            print(f"  ({hidden} built-in; --all to list)")
        if not rows:
            print("  (none)")
    return 1 if data.get("errors") else 0


def cmd_columns(args):
    from ..profiles import check_profile, columns_profile, columns_spec, guess_columns, parse_with_profile, profile_toml

    with open(args.file, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    try:
        g = guess_columns(lines)
    except ValueError as exc:
        raise SystemExit(f"{args.file}: {exc}") from None
    prof = columns_profile(args.columns) if args.columns else g["profile"]
    if args.name:
        prof["name"] = args.name
    check_profile(prof)
    try:
        s = parse_with_profile(lines, prof, os.path.basename(args.file), tau0=args.tau0)
    except ValueError as exc:
        s, err = None, str(exc)
    if args.json:
        print(json.dumps({"columns": g["columns"], "profile": prof, "spec": columns_spec(prof), "notes": g["notes"],
                          "samples": len(s) if s is not None else 0}, indent=2, default=str))
    else:
        print(f"{args.file}: {len(g['columns'])} columns" + (", with a header" if g["header"] else ", no header"))
        for c in g["columns"]:
            print(f"  {c['index']:>3}  {str(c['name'])[:28]:28} {c['kind']:8} {c['example']}")
        print(f"\nproposed mapping: --columns '{columns_spec(prof)}'")
        if not args.columns:
            for n in g["notes"]:
                print(f"  - {n}")
        if s is not None:
            print(f"\n{len(s)} samples, {format_seconds(float(s.t[-1] - s.t[0]))} span; offset (reference - local) "
                  f"first {format_seconds(float(s.offset[0]))}, median {format_seconds(float(np.median(s.offset)))}"
                  + (f"; {s.meta['skipped_lines']} lines skipped" if s.meta.get("skipped_lines") else ""))
        else:
            print(f"\nthe mapping does not read the file: {err}")
    if args.save:
        with open(args.save, "w", encoding="utf-8") as fh:
            fh.write(profile_toml(prof))
        print(f"profile written to {args.save}; use it with -f profile:{args.save}", file=sys.stderr)
    return 0 if s is not None else 1


def cmd_stability(args):
    kinds = args.kinds.split(",")
    for k in kinds:
        if k not in KINDS:
            raise SystemExit(f"unknown statistic {k}; choose from {', '.join(KINDS)}")
    taus = args.taus
    if "," in taus or taus.isdigit():
        taus = [int(v) for v in taus.split(",")]
    mask = None
    if args.mask:
        from ..masks import load_mask

        mask = load_mask(args.mask, kind=args.mask_kind)
    all_out = []
    rc = 0
    for s in _load_args(args):
        results = series_stability(s, kinds=kinds, taus=taus, tau0=args.resample or args.tau0, max_gap=args.max_gap,
                                   detrend=args.detrend, ci=args.ci, max_work=0 if args.exact else None,
                                   bias_correction=not args.raw_mtot)
        for r in results:
            terms = r.meta.get("theobr_ratio_terms", [0, 0])
            if max(r.meta.get("stride") or [1]) > 1 or terms[0] < terms[1]:
                print(f"note: {r.kind} was sampled for speed (subsequence stride per tau {r.meta.get('stride')}"
                      f"{', TheoBR ratio terms %d of %d' % tuple(terms) if terms[0] < terms[1] else ''}); "
                      "--exact computes the full definition", file=sys.stderr)
        checks = {}
        if mask is not None:
            from ..masks import check

            checks = {r.kind: check(r, mask) for r in results if r.kind == mask.kind}
            if not checks:
                print(f"note: mask {mask.name} is for {mask.kind.upper()}, which was not computed (-k)", file=sys.stderr)
            if any(c["passed"] is False for c in checks.values()):
                rc = 3
        if args.json:
            all_out.append({"name": s.name, "results": [dict(r.as_dict(), mask=checks.get(r.kind)) for r in results]})
            continue
        if args.csv:
            for r in results:
                r.to_csv(sys.stdout)
            continue
        meta = results[0].meta
        print(f"== {s.name}: tau0 = {results[0].tau0:.6g} s, grid {meta['grid_points']} points, "
              f"{meta['gap_points']} in gaps, regularity {meta['regularity']:.0%}")
        for r in results:
            print(f"-- {DESCRIPTIONS[r.kind]}" + (f"  ({r.ci:.1%} CI)" if r.ci else ""))
            c = checks.get(r.kind)
            head = f"   {'tau [s]':>12} {'dev':>12} {'lo':>12} {'hi':>12} {'n':>7}"
            print(head + (f" {'limit':>11} {'margin':>7}" if c else "") + "  noise")
            for i in range(r.taus.size):
                lo = f"{r.lo[i]:12.4e}" if r.lo is not None else " " * 12
                hi = f"{r.hi[i]:12.4e}" if r.hi is not None else " " * 12
                nz = NOISE_NAMES.get(int(r.alpha[i]), "") if r.alpha is not None and np.isfinite(r.alpha[i]) else ""
                extra = ""
                if c:
                    lim, mar = c["limit"][i], c["margin"][i]
                    extra = (f" {lim:11.3e} {mar:7.2f}" + ("" if mar >= 1 else " FAIL")) if lim else " " * 20
                print(f"   {r.taus[i]:12.6g} {r.dev[i]:12.4e} {lo} {hi} {int(r.n[i]):7d}{extra}  {nz}")
            if c:
                verdict = "n/a" if c["passed"] is None else ("PASS" if c["passed"] else "FAIL")
                print(f"   mask {c['mask']}: {verdict} (worst margin {c['worst_margin']})")
    if args.json:
        print(json.dumps(all_out, indent=2))
    return rc


def cmd_dynamic(args):
    from ..stability import dynamic

    for s in _load_args(args):
        d = dynamic(s, kind=args.kind, window=args.window, step=args.step, detrend=args.detrend)
        if args.json:
            print(json.dumps(dict(d.as_dict(), name=s.name)))
            continue
        print("# " + s.name + f": {args.kind} window {d.window:g} s step {d.step:g} s")
        print("time," + ",".join(f"{t:g}" for t in d.taus))
        for t, row in zip(d.times, d.dev):
            print(f"{t:.3f}," + ",".join("" if not np.isfinite(v) else f"{v:.6e}" for v in row))


def cmd_plot(args):
    from ..plotting import report_figure

    series = _load_args(args)
    fig = report_figure(series, kinds=args.kinds.split(","), detrend=args.detrend)
    fig.savefig(args.output, dpi=args.dpi)
    print(f"wrote {args.output}")


def cmd_network(args):
    from ..analysis import detrend as _detrend
    from ..network import delay_stats, floor_packet_percentage, pdv_metrics

    for s in _load_args(args):
        # offset statistics are meaningless while a frequency offset dominates
        s = TimeSeries(s.t, _detrend(s.t, s.offset, args.detrend or "linear"), s.name, s.source_format,
                       dict(s.extra), dict(s.meta))
        try:
            d = delay_stats(s, cluster=args.cluster)
        except ValueError as exc:
            print(f"{s.name}: {exc}", file=sys.stderr)
            continue
        pdv = pdv_metrics(s, window=args.window, cluster=args.cluster) if args.pdv else None
        if args.json:
            doc = {"name": s.name, **d}
            if pdv is not None:
                doc["pdv"] = pdv
            print(json.dumps(doc, indent=2))
            continue
        print(f"== {s.name}")
        print(f"   delay        min {format_seconds(d['delay_min'])}, median {format_seconds(d['delay_median'])}, "
              f"p95 {format_seconds(d['delay_p95'])}, max {format_seconds(d['delay_max'])}")
        print(f"   floor        {d['floor_fraction']:.1%} of packets within {format_seconds(d['cluster_width'])} of the floor")
        print(f"   offset std   all {format_seconds(d['offset_all_std'])}, floor packets {format_seconds(d['offset_at_floor_std'])}")
        print(f"   asymmetry    indicator {format_seconds(d['asymmetry_indicator'])}, "
              f"offset/delay correlation {d['offset_delay_correlation']:+.3f}")
        _, fpp = floor_packet_percentage(s, window=args.window, cluster=args.cluster or 150e-6)
        if fpp.size:
            print(f"   FPP          window {args.window:g} s: min {fpp.min():.1f}%, median {np.median(fpp):.1f}% "
                  f"({fpp.size} windows)")
        if pdv is not None:
            print(f"   G.8260 PDV   robust floor {format_seconds(pdv['robust_floor'])}, "
                  f"p1 PDV med {format_seconds(pdv['percentile_pdv_median'])}, "
                  f"band mean {format_seconds(pdv['band_mean_median'])}, "
                  f"5% cluster {format_seconds(pdv['cluster_range_median'])}, "
                  f"exceptional {pdv['exceptional_windows']}/{pdv['windows']}")


def cmd_filter(args):
    from ..filters import kalman_series
    from ..network import min_delay_filter

    for s in _load_args(args):
        if args.method == "mindelay":
            out = min_delay_filter(s, args.window)
        else:
            out = kalman_series(s, smooth=args.method == "rts", delay_weighting=not args.no_delay_weighting)
        out.to_csv(args.output if args.output else sys.stdout)
        if args.output:
            print(f"wrote {args.output}", file=sys.stderr)


def cmd_report(args):
    from ..report import dataset_report

    series = _load_args(args)
    doc = dataset_report(series, kinds=args.kinds.split(","), detrend=args.detrend, ci=args.ci, inputs=args.files,
                         title=args.title, time_error_section=args.time_error)
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(doc)
    print(f"wrote {args.output} ({len(doc) / 1024:.0f} kB, self-contained)")


def cmd_compare(args):
    """Error of one source against a reference (both from any supported log)."""
    from ..analysis import compare as _compare
    from ..stability import compute

    est = load_one(args.estimate, fmt=args.format, peer=args.peer)
    ref = load_one(args.reference, fmt=args.ref_format, peer=args.ref_peer)
    c = _compare(est, ref)
    r = ref.sorted()
    e = est.sorted().between(r.t[0], r.t[-1])
    err = TimeSeries(e.t, e.offset - np.interp(e.t, r.t, r.offset), name=f"{e.name} - {r.name}")
    _, x, tau0 = err.to_uniform()
    stats = {k: compute(x, tau0, k, "octave", ci=None) for k in ("tdev", "mtie")}
    if args.json:
        print(json.dumps({"estimate": est.name, "reference": ref.name, **c,
                          **{k: v.as_dict() for k, v in stats.items()}}, indent=2))
        return 0
    print(f"== {est.name}\n   vs reference {ref.name}  ({c['samples']} overlapping samples)")
    print(f"   error        bias {format_seconds(c['bias'])}, rms {format_seconds(c['rms'])}, std {format_seconds(c['std'])}, "
          f"p95 |e| {format_seconds(c['p95_abs'])}, max |e| {format_seconds(c['max_abs'])}")
    print(f"   {'tau [s]':>12} {'TDEV':>12} {'MTIE':>12}")
    mt = dict(zip(np.round(stats["mtie"].taus, 6), stats["mtie"].dev))
    for t, v in zip(stats["tdev"].taus, stats["tdev"].dev):
        print(f"   {t:12.6g} {format_seconds(v):>12} {format_seconds(mt.get(round(t, 6), float('nan'))):>12}")
    if args.output:
        err.to_csv(args.output)
        print(f"wrote error series to {args.output}")
    return 0
