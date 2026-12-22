# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Metrology, noise fitting, holdover, polling, GNSS sawtooth, and common-view subcommands."""

from __future__ import annotations

import json

import numpy as np

from .. import __version__
from ..analysis import format_seconds
from ..parsers import load, load_one
from ..series import TimeSeries
from .common import _duration, _interval, _load_args, _utc


def cmd_noise(args):
    from ..noisefit import ALPHAS, fit_series
    from ..stability import NOISE_NAMES

    out = []
    for s in _load_args(args):
        nf = fit_series(s, kinds=args.kinds.split(","), spectrum=args.spectrum, ci=args.ci,
                        bootstrap=args.bootstrap, detrend=args.detrend if args.detrend != "none" else None,
                        drift=args.drift)
        out.append({"name": s.name, **nf.as_dict()})
        if args.scenario:
            with open(args.scenario, "w", encoding="utf-8") as fh:
                fh.write(f"# statistically equivalent clock for {s.name} (ntpstats {__version__})\n[clock]\n"
                         "freq_offset = 0.0\ndrift = 0.0\n[clock.h_alpha]\n")
                for a, v in nf.h.items():
                    if v > 0:
                        fh.write(f'"{a}" = {v:.6e}\n')
        if args.inet:
            from ..simio import inet_oscillator

            osc = inet_oscillator(nf.h, drift=nf.drift, change_interval=args.inet_interval, tau0=nf.tau0)
            with open(args.inet, "w", encoding="utf-8") as fh:
                fh.write(f"# INET oscillator for {s.name} (ntpstats {__version__}); include it in omnetpp.ini\n")
                fh.write(osc["ini"])
            out[-1]["inet"] = {k: v for k, v in osc.items() if k != "ini"}
        if args.json:
            continue
        print(f"== {s.name}  (tau0 {format_seconds(nf.tau0)}, {nf.meta['points']} points from "
              f"{', '.join(nf.meta['inputs'])}; intervals: {nf.method}, {args.ci:.0%})")
        print(f"  {'noise':16} {'alpha':>5} {'h_alpha':>12} {'interval':>27}")
        for a in ALPHAS:
            v = nf.h[a]
            ci_txt = f"[{nf.lo[a]:.3e}, {nf.hi[a]:.3e}]" if v > 0 else f"< {nf.hi[a]:.3e}"
            print(f"  {NOISE_NAMES[a]:16} {a:>5} {v:>12.3e} {ci_txt:>27}")
        if nf.drift:
            print(f"  drift {nf.drift:.3e} /s ({nf.drift * 86400:.3e} per day)")
        print(f"  reduced chi2 {nf.reduced_chi2:.2f} ({nf.dof} dof)")
        for c in nf.corners:
            print(f"  corner at tau ~ {c['tau']:g} s: {c['from']} -> {c['to']}")
        if args.scenario:
            print(f"  simulator scenario written to {args.scenario}")
        if args.inet:
            lost = ", ".join(x["noise"] for x in out[-1]["inet"]["lost"]) or "nothing"
            print(f"  INET RandomDriftOscillator written to {args.inet} (random-walk FM kept; not representable: {lost})")
    if args.json:
        print(json.dumps(out, indent=2, default=float))
    return 0


def cmd_spectrum(args):
    from ..spectrum import series_spectrum

    out = []
    for s in _load_args(args):
        sp = series_spectrum(s, kind=args.kind, method=args.method,
                             per_decade=None if args.per_decade == 0 else args.per_decade)
        d = {"name": s.name, **sp.as_dict()}
        if args.carrier:
            d["lf_dbc"] = sp.lf_dbc(args.carrier).tolist()
        out.append(d)
        if args.json:
            continue
        unit = "s^2/Hz" if args.kind == "x" else "1/Hz"
        print(f"# {s.name}: S_{args.kind}(f) [{unit}], {sp.meta['method']}, {sp.meta['segments']} segments")
        print("f_hz,psd,dof" + (",L_dbc_hz" if args.carrier else ""))
        lf = d.get("lf_dbc")
        for i, (f, p_, k) in enumerate(zip(sp.f, sp.psd, sp.dof)):
            print(f"{f:.6g},{p_:.6g},{k:.4g}" + (f",{lf[i]:.2f}" if lf else ""))
    if args.json:
        print(json.dumps(out, indent=2, default=float))
    return 0


def cmd_hat(args):
    from ..hat import hat_series

    series = _load_args(args)
    if len(series) < 3:
        raise SystemExit("hat: give at least three sources (files, or --all-peers on a multi-peer log)")
    r = hat_series(series, method=args.method, ci=args.ci, ci_method=args.ci_method)
    if args.json:
        print(json.dumps(r.as_dict(), indent=2, default=float))
        return 0
    label = {"gcov": "Groslambert covariance", "3ch": "three-cornered hat", "nch": "N-cornered hat"}[r.method]
    print(f"Individual ADEV by {label} ({r.ci:.0%} intervals; * = negative variance, not resolvable)")
    print(f"{'tau':>10} " + " ".join(f"{n[:22]:>24}" for n in r.names))
    for t in range(r.taus.size):
        cells = []
        for i in range(len(r.names)):
            if r.negative[i, t]:
                cells.append(f"{'*  < ' + format(r.hi[i, t], '.2e'):>24}")
            else:
                cells.append(f"{r.dev[i, t]:.2e} [{r.lo[i, t]:.1e},{r.hi[i, t]:.1e}]".rjust(24))
        print(f"{r.taus[t]:>10g} " + " ".join(cells))
    if r.meta.get("negative_variances"):
        print(f"note: {r.meta['negative_variances']} negative variances (a source much quieter than the others, "
              "or correlated noise between sources)")
    return 0


def cmd_holdover(args):
    from ..holdover import backtest, holdover_series, phase_from
    from ..timeerror import _value

    limits = [_value(v) for v in (args.limit or [])]
    horizon = _duration(args.horizon)
    window = _duration(args.window) if args.window else None
    temp_series = load_one(args.temperature) if args.temperature else None
    rc, out = 0, []
    for s in _load_args(args):
        r = holdover_series(s, horizon, source=args.source, model=args.model, window=window, ci=args.ci,
                            limits=limits, uncertainty=args.uncertainty,
                            temperature=temp_series, temp_swing=args.temp_swing)
        d = {"name": s.name, **r.as_dict()}
        if args.backtest:
            _, x, tau0 = phase_from(s, args.source)
            try:
                d["backtest"] = backtest(x, tau0, horizon, trials=args.backtest, model=args.model, window=window,
                                         ci=args.ci)
            except ValueError as exc:
                d["backtest"] = {"error": str(exc)}
        if args.min_holdover and limits:
            need = _duration(args.min_holdover)
            t = r.time_to(limits[0])["envelope"]
            d["min_holdover_met"] = t is None or t >= need
            rc = 0 if d["min_holdover_met"] else 3
        out.append(d)
        if args.json:
            continue
        print(f"== {s.name}: reference lost at {_utc(r.meta['loss_time'])} UTC; {r.model} holdover "
              f"(frequency {r.frequency * 1e9:+.3f} ppb, drift {r.drift * 86400e9:+.3g} ppb/day, "
              f"window {format_seconds(r.window)})")
        print(f"  {'after':>10} {'mean TIE':>11} {f'{r.ci:.0%} envelope':>28}")
        for i in np.unique(np.linspace(0, r.t.size - 1, 12).astype(int)):
            print(f"  {format_seconds(r.t[i]):>10} {format_seconds(r.mean[i]):>11} "
                  f"[{format_seconds(r.lo[i]):>11}, {format_seconds(r.hi[i]):>11}]")
        for lim, tt in r.limits.items():
            env, mean = tt["envelope"], tt["mean"]
            print(f"  limit {format_seconds(float(lim))}: may be exceeded after "
                  f"{format_seconds(env) if env else f'> {format_seconds(horizon)}'} ({r.ci:.0%} envelope), "
                  f"expected after {format_seconds(mean) if mean else f'> {format_seconds(horizon)}'}")
        if "warning" in r.meta:
            print(f"  note: {r.meta['warning']}")
        if "thermal" in r.meta:
            th = r.meta["thermal"]
            print(f"  thermal: tempco {th['tempco'] * 1e9:+.2f} ppb/K (±{th['tempco_se'] * 1e9:.2f}), "
                  f"R² {th['r2']:.3f}")
        if "backtest" in d and "error" in d["backtest"]:
            print(f"  backtest not possible: {d['backtest']['error']}")
        elif "backtest" in d:
            b = d["backtest"]
            print(f"  backtest: real TIE inside the envelope {b['coverage']:.1%} of the time over {b['trials']} "
                  f"simulated losses (target {r.ci:.0%})")
        if "min_holdover_met" in d:
            print(f"  [{'PASS' if d['min_holdover_met'] else 'FAIL'}] holds {format_seconds(limits[0])} for "
                  f"{args.min_holdover}")
    if args.json:
        print(json.dumps(out, indent=2, default=float))
    return rc


def cmd_poll(args):
    from ..polladvice import poll_advice
    from ..timeerror import _value

    target = _value(args.target) if args.target else None
    max_interval = _duration(args.max_interval) if args.max_interval else None
    rc, out = 0, []
    for s in _load_args(args):
        a = poll_advice(s, target=target, ci=args.ci, model=args.model, min_samples=args.min_samples,
                        max_interval=max_interval, uncertainty=args.uncertainty)
        out.append({"name": s.name, **a.as_dict()})
        if target is not None and a.recommended is None:
            rc = 3
        if args.json:
            continue
        print(f"== {s.name}: error just before the next poll ({a.ci:.0%} bound), {a.model} model between polls")
        print(f"  {'poll interval':<22} {'bound':>11} {'mean':>11} {'samples':>8}")
        for T, b, mu, n in zip(a.intervals, a.error, a.mean, a.samples):
            mark = "  <- longest within target" if a.recommended is not None and T == a.recommended else ""
            print(f"  {_interval(T):<22} {format_seconds(b):>11} {format_seconds(mu):>11} {int(n):>8}{mark}")
        if target is not None:
            if a.recommended is None:
                print(f"  [FAIL] no interval keeps the error within {format_seconds(target)}")
            else:
                print(f"  [PASS] poll every {_interval(a.recommended)} or more often to stay within "
                      f"{format_seconds(target)}")
        print("  intervals are limited to what the log can show: at least "
              f"{args.min_samples} measurements after decimation")
    if args.json:
        print(json.dumps(out, indent=2, default=float))
    return rc


def cmd_sawtooth(args):
    from ..stability import compute
    from ..ubx import apply_qerr

    pps = load_one(args.pps, fmt=args.format, peer=args.peer)
    if args.ubx:
        qe = [s for s in load(args.ubx, fmt="ubx") if s.meta.get("message") == "UBX-TIM-TP"]
        if not qe:
            raise ValueError(f"{args.ubx}: no UBX-TIM-TP messages (enable TIM-TP output on the receiver)")
    elif "qerr" in pps.extra:  # e.g. gpsd PPS messages carry the receiver's qErr
        ok = np.isfinite(pps.extra["qerr"])
        qe = [TimeSeries(pps.t[ok], pps.extra["qerr"][ok], name="qErr")]
    else:
        raise ValueError("give the receiver's UBX log (the PPS file has no qErr column)")
    sign = args.sign if args.sign == "auto" else int(args.sign)
    out = apply_qerr(pps, qe[0], sign=sign, max_dt=args.max_dt)
    m = out.meta
    print(f"{out.name}: {m['matched']} PPS samples paired with qErr ({m['unmatched']} without), "
          f"sign {m['qerr_sign']:+d} ({m['sign_choice']})")
    print(f"   sample-to-sample rms  {format_seconds(m['diff_rms_before']):>10} -> {format_seconds(m['diff_rms_after']):>10}")
    tau0 = float(np.median(np.diff(out.t))) if len(out) > 1 else 1.0
    taus = [x for x in (1, 10, 100, 1000) if x * tau0 * 4 <= out.t[-1] - out.t[0]]
    if taus:
        before = compute(out.extra["uncorrected"], tau0, "tdev", taus=[x * tau0 for x in taus])
        after = compute(out.offset, tau0, "tdev", taus=[x * tau0 for x in taus])
        print("   TDEV  " + "  ".join(f"τ={t:g}s {format_seconds(b)} -> {format_seconds(a)}"
                                      for t, b, a in zip(before.taus, before.dev, after.dev)))
    if args.output:
        out.to_csv(args.output)
        print(f"wrote {args.output}")


def cmd_cv(args):
    from ..research import common_view

    def lines(p):
        import gzip

        op = gzip.open if p.endswith(".gz") else open
        with op(p, "rt", encoding="latin-1") as fh:
            return fh.read().splitlines()

    s = common_view(lines(args.a), lines(args.b), mode=args.mode, min_sats=args.min_sats)
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(f"# {s.name}: {s.meta['quantity']} (ntpstats {__version__})\nunix_time,offset,satellites\n")
        for t, v, n in zip(s.t, s.offset, s.extra["satellites"]):
            fh.write(f"{t:.1f},{v:.12e},{int(n)}\n")
    print(f"{s.name}: {len(s)} epochs, mean {format_seconds(float(np.mean(s.offset)))}, "
          f"std {format_seconds(float(np.std(s.offset)))} -> {args.output}")
    return 0
