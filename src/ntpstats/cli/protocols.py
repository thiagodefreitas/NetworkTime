# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Live protocol, monitoring, dataset, and web UI subcommands."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import List

from ..analysis import format_seconds
from .common import _family, _utc


def cmd_dataset(args):
    import glob

    from ..research import interop_summary, interop_trend

    files = sorted(glob.glob(os.path.join(args.path, "**", "*.jsonl"), recursive=True)) \
        if os.path.isdir(args.path) else [args.path]
    lines: List[str] = []
    for f in files:
        with open(f, encoding="utf-8") as fh:
            lines += fh.read().splitlines()
    if args.trend:
        return _dataset_trend(interop_trend(lines, shift=args.shift), files, args)
    if args.khronos:
        return _dataset_khronos(lines, files, args)
    if args.robustness:
        return _dataset_robustness(lines, files, args)
    rows = interop_summary(lines)
    if args.test:
        rows = [r for r in rows if r["test"] == args.test]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print(f"{len(files)} files, {sum(r['probes'] for r in rows)} probes")
    print(f"{'test':16} {'server':34} {'runs':>4} {'avail':>6} {'median offset':>14} {'median delay':>13}  note")
    for r in rows:
        note = ", ".join(f"{k.replace('_', ' ')} {r[k]:.0%}" for k in ("interleaved", "offers_v5") if k in r)
        if r["last_error"] and r["availability"] < 1:
            note = (note + "; " if note else "") + f"last error: {str(r['last_error'])[:50]}"
        off = format_seconds(r["median_offset"]) if r["median_offset"] is not None else "-"
        dly = format_seconds(r["median_delay"]) if r["median_delay"] is not None else "-"
        print(f"{r['test']:16} {r['server'][:34]:34} {r['runs']:>4} {r['availability']:>6.0%} {off:>14} {dly:>13}  {note}")
    return 0


def _dataset_robustness(lines, files, args):
    from ..research import interop_robustness

    rep = interop_robustness(lines, tests=[args.test] if args.test else None)
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0
    pv = rep["providers"]
    print(f"{len(files)} files, {rep['runs']} runs, {rep['servers']} servers, {rep['unique_addresses']} unique IPs")
    print(f"concentration top-1 {pv['top1_share']:.0%}, top-3 {pv['top3_share']:.0%}, "
          f"HHI {pv['hhi']:.3f}, effective independent {pv['effective_independent']:.1f}")
    sec = rep["security"]
    print(f"security      NTS {len(sec['nts'])}, NTPv5 {len(sec['ntpv5'])}, "
          f"interleaved {len(sec['interleaved'])}, Roughtime {len(sec['roughtime'])}")
    if rep["aliases"]:
        print(f"aliases       {len(rep['aliases'])} potential group(s):")
        for a in rep["aliases"]:
            print(f"              {a['reason']}: {', '.join(a['servers'])}")
    if rep["paired_nts_ntp4"]:
        print("paired NTS/v4 " + ", ".join(
            f"{p['server']} (dOff {format_seconds(p['offset_diff_median']) if p['offset_diff_median'] is not None else '-'})"
            for p in rep["paired_nts_ntp4"]))
    return 0


def _dataset_khronos(lines, files, args):
    from ..khronos import interop_khronos

    rows = interop_khronos(lines, m=args.m, w=args.w, h=args.h, seed=args.seed,
                           tests=[args.test] if args.test else None)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print(f"{len(files)} files, {len(rows)} runs; Khronos (RFC 9523) over each run's NTP servers, "
          f"m={args.m} w={format_seconds(args.w)} H={format_seconds(args.h)}")
    print(f"{'run':20} {'pool':>4} {'ans':>4} {'Khronos offset':>15} {'median':>10} {'spread':>10} {'mode':>7} "
          f"{'resamp':>6} {'tolerates':>9}  outliers")
    fs = lambda v: format_seconds(v) if v is not None else "-"  # noqa: E731
    for r in rows:
        flag = "  ALARM" if r["alarm"] else ""
        print(f"{r['run']:20} {r['pool']:>4} {r['answered']:>4} {fs(r['offset']):>15} {fs(r['median']):>10} "
              f"{fs(r['spread']):>10} {r['mode']:>7} {r['resamples']:>6} {r['tolerates']:>9}  "
              f"{', '.join(r['outliers']) or '-'}{flag}")
    return 3 if args.strict and any(r["alarm"] for r in rows) else 0


def _dataset_trend(rows, files, args):
    if args.test:
        rows = [r for r in rows if r["test"] == args.test]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    runs = sorted({t[0] for r in rows for t in r["timeline"]})
    print(f"{len(files)} files, {len(runs)} runs ({runs[0][:10]} to {runs[-1][:10]}); offsets relative to "
          "the median of the NTP servers in each run")
    print(f"{'test':12} {'server':32} {'runs':>4} {'avail':>6} {'rel. offset first -> last':>27} "
          f"{'per week':>10} {'delay first -> last':>21}  status")
    fs = lambda v: format_seconds(v) if v is not None else "-"  # noqa: E731
    for r in rows:
        rel = f"{fs(r['rel_first'])} -> {fs(r['rel_last'])}"
        dl = f"{fs(r['delay_first'])} -> {fs(r['delay_last'])}"
        print(f"{r['test']:12} {r['server'][:32]:32} {r['runs']:>4} {r['availability']:>6.0%} {rel:>27} "
              f"{fs(r['slope_per_week']):>10} {dl:>21}  {r['status']}")
    flagged = [r for r in rows if r["status"] in ("gone", "shift")]
    return 3 if flagged and args.strict else 0


def cmd_query(args):
    from ..sntp import KissOfDeath, NTPError, query

    rc = 0
    nts_sessions = {}
    if args.probe_v5:
        from ..sntp import supports_v5

        for server in args.servers:
            try:
                ok = supports_v5(server, timeout=args.timeout, family=_family(args))
                print(f"{server}: NTPv5 ({'draft upgrade supported' if ok else 'not offered'})")
            except (NTPError, OSError) as exc:
                print(f"{server}: {exc}")
                rc = 1
        return rc
    if args.pool:
        from ..nts import NTSError, pool_sessions

        for server in args.servers:
            try:
                sessions = pool_sessions(server, n=args.pool, timeout=args.timeout, family=_family(args))
                for sess in sessions:
                    r = sess.query()
                    print(f"{server} -> {sess.keys.server}:{sess.keys.port} (denied: {', '.join(sess.deny) or '-'}): "
                          f"offset {format_seconds(r.offset)}, delay {format_seconds(r.delay)} [NTS authenticated]")
            except (NTSError, NTPError, OSError) as exc:
                print(f"{server}: {exc}")
                rc = 1
        return rc
    for server in args.servers:
        for i in range(args.count):
            if i:
                time.sleep(args.spacing)
            try:
                if args.nts:
                    from ..nts import NTSSession

                    if server not in nts_sessions:
                        nts_sessions[server] = NTSSession(server, timeout=args.timeout, family=_family(args))
                    r = nts_sessions[server].query()
                elif args.interleaved:
                    from ..sntp import query_interleaved

                    r = query_interleaved(server, timeout=args.timeout, family=_family(args))
                else:
                    r = query(server, timeout=args.timeout, version=5 if args.ntpv5 else 4, family=_family(args))
            except KissOfDeath as exc:
                print(f"{server}: {exc}")
                return 2
            except (NTPError, OSError) as exc:
                print(f"{server}: {exc}")
                rc = 1
                continue
            if args.json:
                print(json.dumps(r.as_dict()))
            else:
                v5 = f" NTPv5 {r.timescale} era {r.era} ({r.draft or 'no draft id'})" if r.version == 5 else ""
                v5 += " [NTS authenticated]" if r.auth == "nts" else ""
                if args.interleaved:
                    v5 += " [interleaved, RFC 9769]" if r.interleaved else " [server answered in basic mode]"
                print(f"{server} ({r.address}) stratum {r.stratum} refid {r.refid}: offset {format_seconds(r.offset)}, "
                      f"delay {format_seconds(r.delay)}, root delay {format_seconds(r.root_delay)}, "
                      f"root disp {format_seconds(r.root_dispersion)}, leap {r.leap}{v5}")
    return rc


def cmd_roughtime(args):
    from .. import roughtime as rt

    if args.verify_report:
        with open(args.verify_report, encoding="utf-8") as fh:
            try:
                chain = rt.verify_report(json.load(fh))
            except (rt.RoughtimeError, KeyError, ValueError) as exc:
                print(f"invalid report: {exc}")
                return 1
        bad = rt.causal_violations(chain)
        print(f"{len(chain)} signed responses, chained in order; "
              + (f"{len(bad)} causal violations: malfeasance proven" if bad else "times consistent"))
        return 3 if bad else 0
    try:
        known = rt.load_servers(args.list)
        servers = [rt.Server.parse(x, known) for x in args.servers] if args.servers else known
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(f"roughtime: {exc}") from None
    m = rt.measure(servers, rounds=args.rounds, timeout=args.timeout, tcp=args.tcp, retries=args.retries,
                   family=_family(args))
    doc = m.as_dict()
    b = m.local_bound()
    if args.json:
        print(json.dumps(doc, indent=2))
    else:
        for r in m.responses:
            print(f"{r.server:28s} {_utc(r.midp)} UTC +- {r.radi:g} s  offset {r.offset:+.3f} s  "
                  f"(bound {r.bound:.3f} s, rtt {format_seconds(r.rtt)}, version {r.version:#x})")
        for name, err in m.errors:
            print(f"{name:28s} error: {err}")
        if m.responses:
            print(f"{len(m.responses)} signed responses: "
                  + ("consistent" if m.consistent else f"{len(m.violations)} CAUSAL VIOLATIONS (malfeasance)"))
            if b:
                print(f"local clock: true - local within [{b[0]:+.3f}, {b[1]:+.3f}] s")
    if not m.responses:
        return 1
    if not m.consistent and args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(m.malfeasance_report(), fh, indent=2)
        if not args.json:
            print(f"malfeasance report written to {args.report}")
    if not m.consistent or (args.check_local and (b is None or not b[0] <= 0 <= b[1])):
        return 3
    return 0


def cmd_monitor(args):
    from ..monitor import MIN_PUBLIC_INTERVAL, Monitor

    if args.interval < MIN_PUBLIC_INTERVAL:
        print(f"note: polling faster than every {MIN_PUBLIC_INTERVAL:g} s is only appropriate for your own servers",
              file=sys.stderr)

    reg = _metrics(args)

    def show(r):
        if reg is not None:
            reg.observe_ntp(r)
        print(f"{_utc(r.t4)} {r.server:24} offset {format_seconds(r.offset):>10}  delay {format_seconds(r.delay):>10}",
              flush=True)

    def err(server, exc):
        if reg is not None:
            from ..metrics import error_kind

            reg.error(server, error_kind(exc))
        print(f"{_utc(time.time())} {server:24} error: {exc}", file=sys.stderr, flush=True)

    m = Monitor(args.servers, args.interval, out_path=args.output, on_sample=show, on_error=err, count=args.count,
                version=5 if args.ntpv5 else 4, nts=args.nts)
    print(f"logging to {args.output}; Ctrl+C to stop", file=sys.stderr)
    try:
        m.run()
    except KeyboardInterrupt:
        pass


def _metrics(args):
    """Start the OpenMetrics endpoint (--metrics-port) and/or OTLP push (--otlp); returns the registry."""
    port, otlp = getattr(args, "metrics_port", None), getattr(args, "otlp", None)
    if not port and not otlp:
        return None
    from ..metrics import Registry, serve

    reg = Registry(window=args.metrics_window)
    if port:
        serve(reg, args.metrics_host, port)
        print(f"metrics on http://{args.metrics_host}:{port}/metrics", file=sys.stderr)
    if otlp:
        import atexit

        from ..otlp import Pusher

        pusher = Pusher(reg, None if otlp == "env" else otlp, interval=args.otlp_interval)
        pusher.start()
        atexit.register(pusher.stop)
        print(f"OpenTelemetry metrics to {pusher.url} every {args.otlp_interval:g} s", file=sys.stderr)
    return reg


def _metrics_args(s) -> None:
    s.add_argument("--metrics-port", type=int, metavar="PORT", help="serve OpenMetrics/Prometheus metrics on this port")
    s.add_argument("--metrics-host", default="127.0.0.1", help="address for --metrics-port (default 127.0.0.1)")
    s.add_argument("--metrics-window", type=int, default=1024, help="samples kept per source for rolling TDEV/stddev")
    s.add_argument("--otlp", nargs="?", const="env", metavar="URL",
                   help="push metrics to an OpenTelemetry collector over OTLP/HTTP (default: OTEL_EXPORTER_OTLP_* "
                        "environment, else http://localhost:4318)")
    s.add_argument("--otlp-interval", type=float, default=60.0, help="seconds between OTLP pushes (default 60)")


def cmd_watch(args):
    from ..sources import LocalWatch

    reg = _metrics(args)

    def show(d):
        if reg is not None:
            reg.observe_watch(args.daemon, d)
        if "frequency_ppm" in d:
            tail = f"freq {d['frequency_ppm']:+.3f} ppm"
        elif d.get("source") in ("PPS", "TOFF"):
            tail = f"{d['source']} {d['device']}" + ("" if d.get("qerr") != d.get("qerr") else
                                                     f", qErr {format_seconds(d['qerr'])}")
        elif "bound" in d:
            tail = f"bound ±{format_seconds(d['bound'])}" + (f", {d['status']}" if d.get("status") else "")
        elif "whole_seconds" in d:
            tail = (f"PHC {d.get('device')}, {int(d['whole_seconds'])} s removed, read "
                    f"{format_seconds(d['read_window'])}" + ("" if d.get("gnss_sync") is None else
                                                             f", GNSS {'sync' if d['gnss_sync'] == 1 else 'lost'}"))
        elif d.get("port_states"):
            tail = f"path delay {format_seconds(d.get('mean_path_delay', float('nan')))}, ports {d['port_states']}"
        elif "min_uncertainty" in d:
            tail = f"{int(d['sources'])} sources, best ±{format_seconds(d['min_uncertainty'])}"
        else:
            tail = f"path delay {format_seconds(d.get('mean_path_delay', float('nan')))}"
        print(f"{_utc(d['time'])} {args.daemon:8} offset {format_seconds(d['offset']):>10}  {tail}", flush=True)

    def err(src, exc):
        if reg is not None:
            from ..metrics import error_kind

            reg.error(args.daemon, error_kind(exc))
        print(f"{_utc(time.time())} {src}: {exc}", file=sys.stderr, flush=True)

    cmd = args.command_override.split() if args.command_override else None
    w = LocalWatch(args.daemon, args.interval, out_path=args.output, on_sample=show, on_error=err,
                   count=args.count, cmd=cmd)
    print(f"watching local {args.daemon}, logging to {args.output}; Ctrl+C to stop", file=sys.stderr)
    try:
        w.run()
    except KeyboardInterrupt:
        pass


def cmd_ui(args):
    from ..web.server import serve

    serve(args.files, host=args.host, port=args.port, open_browser=not args.no_browser, fmt=args.format,
          log_dir=args.log_dir)
