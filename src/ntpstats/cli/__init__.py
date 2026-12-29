# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""``ntpstats`` command-line interface."""

from __future__ import annotations

import argparse
import os
import sys

from .. import __version__
from ..parsers import ParseError
from ..simulate import PRESETS
from ..stability import KINDS
from .bench import cmd_bench, cmd_chain, cmd_simulate, cmd_trace
from .common import COLUMNS_HELP, FORMAT_HELP, _columns, _common, _duration, _fmt, _parse_time, _time_value
from .core import (
    cmd_columns,
    cmd_compare,
    cmd_convert,
    cmd_dynamic,
    cmd_filter,
    cmd_info,
    cmd_network,
    cmd_plot,
    cmd_plugins,
    cmd_report,
    cmd_stability,
)
from .metrology import cmd_cv, cmd_hat, cmd_holdover, cmd_noise, cmd_poll, cmd_sawtooth, cmd_spectrum
from .ops import cmd_audit, cmd_bounds, cmd_events, cmd_fleet, cmd_prom, cmd_timeerror, cmd_validate
from .protocols import _metrics_args, cmd_dataset, cmd_monitor, cmd_query, cmd_roughtime, cmd_ui, cmd_watch

__all__ = ["build_parser", "main"]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ntpstats", description="NTP / network time offset and stability analysis toolkit")
    p.add_argument("--version", action="version", version=f"ntpstats {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("info", help="summary statistics of offset logs")
    _common(s)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("timeerror", aliases=["te"],
                       help="time-error metrics: max|TE|, cTE, dTE_L/dTE_H, max|TEL|, MTIE/TDEV of dTE_L")
    _common(s)
    s.add_argument("--limits", help="file of 'metric,value' limits (max_te, cte, cte_window, max_tel, dte_l_pp, "
                                    "dte_h_pp; e.g. '30ns'); exit code 3 on failure")
    s.add_argument("--mask", action="append", help="MTIE or TDEV mask CSV for dTE_L (repeatable)")
    s.add_argument("--lpf-hz", type=float, default=0.1, help="low-pass bandwidth for TEL/dTE_L (default 0.1 Hz)")
    s.add_argument("--cte-window", type=float, default=1000.0, help="cTE averaging window, s (default 1000)")
    s.add_argument("--input-is-te", action="store_true",
                   help="values are already TE = local - reference (e.g. a TIC measuring DUT - REF)")
    s.add_argument("--units", choices=("s", "ms", "us", "ns"), default="s", help="units of the input values")
    s.add_argument("--resample", type=float, metavar="TAU0", help="grid spacing (default: median sample interval)")
    s.add_argument("--max-gap", type=float, default=3.0, help="gaps longer than this many tau0 are not bridged")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_timeerror)

    s = sub.add_parser("audit", help="UTC traceability evidence: per-sample error bound, windows, coverage, "
                                     "HTML/JSON report with input hashes")
    _common(s)
    s.add_argument("--limit", required=True, help="maximum allowed error to UTC, e.g. 100us or 1ms")
    s.add_argument("--window", default="1h", help="evaluation window (default 1h)")
    s.add_argument("--reference-uncertainty", help="uncertainty of the top of the chain against UTC, e.g. 100ns")
    s.add_argument("--asymmetry", help="path-asymmetry allowance when the log has no delay column")
    s.add_argument("--upstream", help="source-to-UTC allowance when the log has no root delay/dispersion")
    s.add_argument("--max-gap", type=float, default=3.0, help="a sample covers at most this many median intervals")
    s.add_argument("--min-coverage", type=float, default=0.9, help="required monitored fraction (default 0.9)")
    s.add_argument("--events", action="store_true", help="list detected events (steps, route changes, ...)")
    s.add_argument("--html", help="write the report as a self-contained HTML file")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("events", help="detect phase steps, spikes, frequency changes, route changes and leap smears")
    _common(s)
    s.add_argument("--step-k", type=float, default=8.0, help="phase-step threshold in robust sigmas (default 8)")
    s.add_argument("--freq-threshold", type=float, default=5.0, help="CUSUM threshold for frequency changes")
    s.add_argument("--min-freq-change-ppm", type=float, default=0.1, help="smallest frequency change reported, ppm")
    s.add_argument("--floor-block", type=int, default=16, help="samples per block for delay-floor tracking")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_events)

    s = sub.add_parser("prom", help="fetch a Prometheus range query (e.g. ntpd-rs or chrony_exporter offsets) "
                                    "to a JSON file any command can read")
    s.add_argument("url", help="Prometheus base URL, e.g. http://localhost:9090")
    s.add_argument("query", help="PromQL, e.g. ntp_source_offset_seconds")
    s.add_argument("--since", default="24h", help="how far back when --start is not given (e.g. 6h, 7d)")
    s.add_argument("--start", type=_parse_time)
    s.add_argument("--end", type=_parse_time)
    s.add_argument("--step", default="60", help="resolution in seconds (default 60)")
    s.add_argument("--timeout", type=float, default=30.0)
    s.add_argument("-o", "--output", default="prometheus.json")
    s.set_defaults(func=cmd_prom)

    s = sub.add_parser("bounds", help="validate clock-error bounds (ClockBound, fbclock, CSV) against a reference")
    s.add_argument("bounds", help="ClockBound output lines, CSV with earliest,latest[,unix_time,status], or a log with --model")
    s.add_argument("reference", help="better reference for the same host (PTP/PPS log, NTS monitor CSV, ...)")
    s.add_argument("-f", "--format", default="auto", type=_fmt, help="format of the bounds input when using --model")
    s.add_argument("--peer", help="select a source in a multi-peer input when using --model")
    s.add_argument("--model", choices=("clockbound", "truetime", "chrony", "graham"),
                   help="compute uncertainty bounds from a measurement/tracking log using this model")
    s.add_argument("--max-drift", type=float, metavar="RATE", help="max drift rate (s/s) for --model truetime/graham")
    s.add_argument("--ref-format", default="auto", type=_fmt)
    s.add_argument("--ref-peer", help="select a source in a multi-peer reference log")
    s.add_argument("--negate-reference", action="store_true", help="the reference logs local - reference")
    s.add_argument("--ref-uncertainty", type=float, metavar="S",
                   help="reference uncertainty in s (default: half its round-trip delay, else 0)")
    s.add_argument("--max-gap", type=float, metavar="S", help="largest reference gap to interpolate across, s")
    s.add_argument("--max-violation-rate", type=float, default=0.0, help="exit code 3 above this rate (default 0)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_bounds)

    s = sub.add_parser("convert", help="write a log as a Stable32 data file (phase or frequency), plain CSV or Parquet")
    _common(s)
    s.add_argument("-o", "--output", required=True, help="output path; {n} is replaced by the series index")
    s.add_argument("--to", choices=("stable32-phase", "stable32-freq", "csv", "parquet", "omnetpp-vec", "ns3"),
                   default="stable32-phase")
    s.add_argument("--no-timetags", action="store_true", help="Stable32: values only, no MJD column")
    s.add_argument("--resample", type=float, metavar="TAU0", help="grid spacing (default: median sample interval)")
    s.add_argument("--max-gap", type=float, default=3.0, help="gaps longer than this many tau0 are marked as gaps")
    s.set_defaults(func=cmd_convert)

    s = sub.add_parser("noise", help="fit the power-law noise model h_-2..h_2 (with intervals, corner taus); "
                       "--scenario writes an equivalent simulator clock")
    _common(s)
    s.add_argument("--kinds", default="oadev", help="statistics to fit (oadev, mdev, hdev, ...; default oadev)")
    s.add_argument("--spectrum", action="store_true", help="also fit the frequency spectrum S_y(f)")
    s.add_argument("--ci", type=float, default=0.95)
    s.add_argument("--bootstrap", type=int, default=100, help="bootstrap refits for the intervals (0: analytic, fast)")
    s.add_argument("--detrend", choices=("none", "linear", "quadratic"), default="linear")
    s.add_argument("--drift", action="store_true", help="also fit a linear frequency drift (so it is not taken for RW FM)")
    s.add_argument("--scenario", metavar="TOML", help="write a [clock] table with these h_alpha for 'simulate'")
    s.add_argument("--inet", metavar="INI", help="write omnetpp.ini lines for an INET RandomDriftOscillator with this "
                                                "random-walk FM (other noise types are listed as not representable)")
    s.add_argument("--inet-interval", type=float, default=1.0, help="changeInterval of the INET oscillator, s")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_noise)

    s = sub.add_parser("spectrum", aliases=["psd"], help="phase or frequency PSD (Welch or multitaper), L(f)")
    _common(s)
    s.add_argument("--kind", choices=("x", "y"), default="y", help="x: phase S_x(f); y: frequency S_y(f)")
    s.add_argument("--method", choices=("welch", "multitaper"), default="welch")
    s.add_argument("--per-decade", type=int, default=10, help="log-spaced bins per decade (0: raw ordinates)")
    s.add_argument("--carrier", type=float, metavar="HZ", help="with --kind x: also L(f) in dBc/Hz for this carrier")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_spectrum)

    s = sub.add_parser("hat", help="separate each source's stability from pairwise differences "
                       "(three-cornered hat, N-cornered hat, Groslambert covariance)")
    _common(s)
    s.add_argument("--method", choices=("gcov", "3ch", "nch"), default="gcov")
    s.add_argument("--ci", type=float, default=0.95)
    s.add_argument("--ci-method", choices=("normal", "klts"), default="normal",
                   help="confidence interval method: normal approximation or KLTS Bayesian credible intervals "
                   "(defined for more than 3 degrees of freedom; NaN below)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_hat)

    s = sub.add_parser("holdover", help="predicted time error if the reference were lost now; time to violate limits")
    _common(s)
    s.add_argument("--limit", action="append", help="TIE limit, e.g. 1.1us (repeatable)")
    s.add_argument("--horizon", default="1d", help="how far to predict (e.g. 4h, 1d; default 1d)")
    s.add_argument("--window", help="fit frequency (and drift) over this much recent data (default: all)")
    s.add_argument("--model", choices=("frequency", "drift"), default="frequency",
                   help="what the clock applies in holdover: last frequency, or frequency and drift")
    s.add_argument("--source", choices=("offset", "frequency"), default="offset",
                   help="phase from the offset column, or integrate a frequency column (chrony tracking, ppm)")
    s.add_argument("--ci", type=float, default=0.95)
    s.add_argument("--uncertainty", type=int, default=40,
                   help="bootstrap noise models mixed into the envelope (0: point estimate only)")
    s.add_argument("--backtest", type=int, metavar="N", help="check calibration on N simulated losses in the log")
    s.add_argument("--temperature", metavar="FILE", help="temperature series (CSV/log, offset column in C/K) for thermal compensation")
    s.add_argument("--temp-swing", type=float, metavar="K", help="expected temperature swing (K) during holdover")
    s.add_argument("--min-holdover", metavar="DURATION", help="exit 3 unless the first limit holds this long")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_holdover)

    s = sub.add_parser("poll", help="predicted error versus poll interval; the longest interval that meets a "
                       "target (exit code 3 if none does)")
    _common(s)
    s.add_argument("--target", help="accuracy target, e.g. 10ms")
    s.add_argument("--ci", type=float, default=0.95)
    s.add_argument("--model", choices=("frequency", "drift"), default="frequency",
                   help="what the clock applies between polls: last frequency, or frequency and drift")
    s.add_argument("--min-samples", type=int, default=32,
                   help="offer an interval only if the decimated log keeps this many measurements")
    s.add_argument("--max-interval", help="longest interval to consider, e.g. 1d")
    s.add_argument("--uncertainty", type=int, default=20, help="bootstrap noise models per prediction")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_poll)

    s = sub.add_parser("plugins", help="list installed plugins (parsers, estimators, detectors, masks, profiles)")
    s.add_argument("--all", action="store_true", help="also list the built-ins")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_plugins)

    s = sub.add_parser("fleet", help="many hosts at once: rank logs or exporter queries by offset, jitter, error "
                       "bound, age and mask verdict; --rules writes matching Prometheus alert rules")
    s.add_argument("files", nargs="*", help="log files, or directories with one sub-directory per host")
    s.add_argument("-f", "--format", default="auto", type=_fmt, help=FORMAT_HELP)
    s.add_argument("--columns", type=_columns, metavar="SPEC", help=COLUMNS_HELP)
    s.add_argument("--peer", help="select a peer/source in multi-peer logs")
    s.add_argument("--all-peers", action="store_true",
                   help="one row per series of each file (e.g. every instance of a Prometheus range query)")
    s.add_argument("--max-offset", default="1ms", help="largest |offset| in the window (default 1ms; '' to skip)")
    s.add_argument("--max-jitter", help="largest standard deviation of the offset in the window, e.g. 100us")
    s.add_argument("--max-bound", help="largest error bound |offset| + delay/2 + root delay/2 + root dispersion")
    s.add_argument("--max-age", help="stale when the last sample is older than this, e.g. 10m (relative to --now)")
    s.add_argument("--mask", help="TDEV or MTIE limit mask CSV checked on each host's window")
    s.add_argument("--window", default="24h", help="assess the last WINDOW of each log (default 24h; '' = all)")
    s.add_argument("--now", help="reference time for --max-age (POSIX s or ISO 8601; default: now)")
    s.add_argument("--rules", metavar="FILE.yml", help="write Prometheus alerting rules with the same thresholds")
    s.add_argument("--csv", metavar="FILE", help="write the ranked table as CSV")
    s.add_argument("--json", action="store_true")
    s.add_argument("--strict", action="store_true", help="exit code 3 if a host fails or is stale")
    s.set_defaults(func=cmd_fleet)

    s = sub.add_parser("columns", help="propose a column mapping for a CSV/TSV export (instruments, scripts) and "
                       "save it as a profile")
    s.add_argument("file")
    s.add_argument("--columns", type=_columns, metavar="SPEC", help="try this mapping instead of the proposed one")
    s.add_argument("--save", metavar="FILE.toml", help="write the mapping as a profile for -f profile:FILE.toml")
    s.add_argument("--name", help="profile name (default: columns)")
    s.add_argument("--tau0", type=float, help="sample interval when there is no time column")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_columns)

    s = sub.add_parser("dataset", help="summarise the open interop dataset (data/interop): availability, "
                       "offsets, protocol support per server")
    s.add_argument("path", nargs="?", default="data/interop")
    s.add_argument("--test", help="only this test (ntp4, nts, ntpv5, interleaved, nts-pool, roughtime)")
    s.add_argument("--trend", action="store_true", help="per server over the runs: offset relative to the run's "
                   "consensus, delay, availability; flags servers that shifted, appeared or disappeared")
    s.add_argument("--shift", type=float, default=1e-3, help="--trend: a change of the relative offset beyond "
                   "both runs' error bounds (delay/2, Roughtime radius) plus this many seconds is a shift "
                   "(default 1e-3)")
    s.add_argument("--khronos", action="store_true", help="per run, the offset Khronos (RFC 9523) would have "
                   "chosen over the run's NTP servers, its mode, resamplings and the servers beyond w")
    s.add_argument("--robustness", action="store_true", help="pool-robustness view: aliases, provider "
                   "concentration, security coverage and paired NTS vs NTPv4")
    s.add_argument("--m", type=int, default=15, help="--khronos: servers queried per poll (default 15)")
    s.add_argument("--w", type=float, default=25e-3, help="--khronos: w, seconds (default 0.025)")
    s.add_argument("--h", type=float, default=30e-3, help="--khronos: alarm threshold H, seconds (default 0.03)")
    s.add_argument("--seed", type=int, default=0, help="--khronos: seed of the server choice (default 0)")
    s.add_argument("--strict", action="store_true", help="--trend: exit code 3 if a server shifted or is gone; "
                   "--khronos: if a run alarmed")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_dataset)

    s = sub.add_parser("chain", help="simulate a PTP grandmaster and N boundary clocks (servo, sync rate, "
                       "asymmetry, PDV) and check the time error per hop and at the end; exit code 3 on failure")
    s.add_argument("--hops", type=int, help="number of boundary clocks (default 10)")
    s.add_argument("--servo", choices=("pi", "linreg"), help="slave servo (default pi, as linuxptp)")
    s.add_argument("--kp", type=float, help="PI proportional gain (1/s; default linuxptp's, ~1.6 at 16 Sync/s)")
    s.add_argument("--ki", type=float, help="PI integral gain per sample (default linuxptp's, ~0.1 at 16 Sync/s)")
    s.add_argument("--duration", type=_duration, help="simulated time, e.g. 3600 or 1h (default 1h)")
    s.add_argument("--sync-rate", type=float, help="Sync messages per second (default 16)")
    s.add_argument("--delay-rate", type=float, help="Delay_Req per second (default: the Sync rate)")
    s.add_argument("--asymmetry", type=_time_value, help="link asymmetry per hop, e.g. 10ns (master->slave longer)")
    s.add_argument("--asymmetry-spread", type=_time_value, help="random per-hop asymmetry within +-this, e.g. 20ns")
    s.add_argument("--timestamp-noise", type=_time_value, help="rms per timestamp, e.g. 4ns (default 4 ns)")
    s.add_argument("--pdv", type=_time_value, help="mean queueing delay between boundary clocks (switches without "
                                                  "PTP support), e.g. 2us")
    s.add_argument("--trace", help="replay the delays of a capture or log on every link (bootstrap)")
    s.add_argument("--class", dest="cls", choices=("A", "B", "C", "D"), default="B",
                   help="per-hop limits of a G.8273.2 T-BC class (default B)")
    s.add_argument("--synce", action="store_true", help="enable physical-layer SyncE frequency lock on BC nodes")
    s.add_argument("--delay-mechanism", choices=("e2e", "p2p"), help="PTP delay mechanism (default e2e)")
    s.add_argument("--tc-hops", metavar="LIST", help="comma-separated 1-based hop numbers modelled as T-TCs")
    s.add_argument("--limits", help="file of per-hop 'metric,value' limits instead of a class "
                                    "(max_te, cte, dte_l_mtie, dte_h_pp, ...)")
    s.add_argument("--budget", type=_time_value, default=1.1e-6,
                   help="end-of-chain max|TE| budget (default 1.1us, the G.8271.1 network limit)")
    s.add_argument("--warmup", type=float, help="seconds excluded from the metrics (default: from the servo's "
                                                "lock time, at least 300 s)")
    s.add_argument("--scenario", help="TOML/JSON chain scenario ([chain], [chain.link], [chain.oscillator])")
    s.add_argument("--seed", type=int)
    s.add_argument("--csv", help="write the time error of every node (1 row per second)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_chain)

    s = sub.add_parser("sawtooth", help="remove the GNSS PPS quantization sawtooth with the receiver's qErr (u-blox TIM-TP)")
    s.add_argument("pps", help="time-interval-counter measurements of the receiver's PPS (any supported format)")
    s.add_argument("ubx", nargs="?", help="u-blox UBX log of the same period with UBX-TIM-TP messages "
                                           "(not needed when the PPS file has a qErr column, e.g. gpsd PPS)")
    s.add_argument("-f", "--format", default="auto", type=_fmt, help="format of the PPS file")
    s.add_argument("--peer", help="select a series of the PPS file")
    s.add_argument("--sign", choices=("auto", "+1", "-1"), default="auto",
                   help="sign with which qErr is applied (default: the one that removes the sawtooth)")
    s.add_argument("--max-dt", type=float, default=0.5, help="max time between a PPS sample and its qErr, s")
    s.add_argument("-o", "--output", help="write the corrected series as CSV (with qerr and uncorrected columns)")
    s.set_defaults(func=cmd_sawtooth)

    s = sub.add_parser("trace", help="extract per-direction network delays from a capture or log, to replay in "
                       "the bench (ntpstats bench trace:FILE)")
    s.add_argument("file", help="NTP/PTP capture, chrony measurements.log, peerstats, rawstats, or an exported trace")
    s.add_argument("-f", "--format", default="auto", type=_fmt, help=FORMAT_HELP)
    s.add_argument("--peer", help="select a peer/flow (substring of its address)")
    s.add_argument("--detrend", choices=("floor", "linear", "none"), default="floor",
                   help="how the clock offset between the two ends is removed (default floor: minimum-delay "
                        "exchanges per window)")
    s.add_argument("--window", type=float, help="detrend window, s (default max(16 exchanges, 900 s))")
    s.add_argument("--asymmetry", type=float, default=0.0,
                   help="known floor asymmetry, s (to-reference floor - from-reference floor)")
    s.add_argument("--csv", help="write the trace (unix_time,offset,delay,to_ref,from_ref)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_trace)

    s = sub.add_parser("cv", help="GNSS time transfer: REF(A) - REF(B) from two CGGTTS files (common view or all in view)")
    s.add_argument("a")
    s.add_argument("b")
    s.add_argument("--mode", choices=("cv", "aiv"), default="cv")
    s.add_argument("--min-sats", type=int, default=1, help="minimum common satellites per epoch (cv)")
    s.add_argument("-o", "--output", default="timetransfer.csv")
    s.set_defaults(func=cmd_cv)

    s = sub.add_parser("stability", aliases=["adev"], help="ADEV/MDEV/TDEV/HDEV/MTIE with confidence intervals")
    _common(s)
    s.add_argument("-k", "--kinds", default="oadev,mdev,tdev", help=f"comma list from {','.join(KINDS)}")
    s.add_argument("--taus", default="octave", help="octave|decade|dense|all or comma list of averaging factors")
    s.add_argument("--detrend", choices=("linear", "quadratic"), help="remove frequency offset / drift first")
    s.add_argument("--resample", type=float, metavar="TAU0", help="grid spacing (default: median sample interval)")
    s.add_argument("--max-gap", type=float, default=3.0, help="gaps longer than this many tau0 are not interpolated")
    s.add_argument("--ci", type=float, default=0.683, help="confidence level for intervals (0 disables)")
    s.add_argument("--mask", help="CSV of tau,limit to check against (exit code 3 on failure)")
    s.add_argument("--mask-kind", choices=KINDS, help="statistic the mask applies to (default: header, else tdev)")
    s.add_argument("--exact", action="store_true",
                   help="MTOT/Theo1/TheoBR/TheoH: use every subsequence and ratio term, however long it takes")
    s.add_argument("--raw-totals", "--raw-mtot", dest="raw_mtot", action="store_true",
                   help="TOTDEV, MTOT, TTOT and HTOT without the noise-type bias correction of NIST SP 1065")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--csv", action="store_true")
    s.set_defaults(func=cmd_stability)

    s = sub.add_parser("dynamic", help="sliding-window (dynamic) stability, CSV matrix time x tau")
    _common(s)
    s.add_argument("-k", "--kind", default="oadev", choices=[k for k in KINDS if k != "mtie"])
    s.add_argument("--window", type=float, help="window length, s (default: 1/8 of the record)")
    s.add_argument("--step", type=float, help="step, s (default: window/4)")
    s.add_argument("--detrend", choices=("linear", "quadratic"))
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_dynamic)

    s = sub.add_parser("plot", help="write a static report figure (PNG/PDF/SVG; needs matplotlib)")
    _common(s)
    s.add_argument("-o", "--output", default="ntpstats-report.png")
    s.add_argument("-k", "--kinds", default="oadev,mdev")
    s.add_argument("--detrend", choices=("linear", "quadratic"))
    s.add_argument("--dpi", type=int, default=150)
    s.set_defaults(func=cmd_plot)

    s = sub.add_parser("network", help="delay floor, asymmetry and floor-packet-percentage metrics")
    _common(s)
    s.add_argument("--cluster", type=float, help="cluster width above floor delay, s")
    s.add_argument("--window", type=float, default=200.0, help="FPP window, s (G.8260 uses 200 s)")
    s.add_argument("--pdv", action="store_true", help="include ITU-T G.8260 Amd. 1 PDV metrics")
    s.add_argument("--detrend", choices=("linear", "quadratic"), help="trend removed before offset stats (default linear)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_network)

    s = sub.add_parser("filter", help="Kalman / RTS / min-delay filtering, output CSV")
    _common(s)
    s.add_argument("-m", "--method", choices=("kalman", "rts", "mindelay"), default="kalman")
    s.add_argument("--window", type=int, default=8, help="min-delay filter window (samples)")
    s.add_argument("--no-delay-weighting", action="store_true")
    s.add_argument("-o", "--output")
    s.set_defaults(func=cmd_filter)

    s = sub.add_parser("simulate", help="simulate NTP or PTP exchanges with ground truth; benchmark filters")
    s.add_argument("--preset", choices=tuple(PRESETS),
                   default="internet", help="ptp-* presets simulate PTP Sync/Delay_Req exchanges")
    s.add_argument("--scenario", metavar="TOML", help="scenario file (e.g. a [clock] with h_alpha from 'ntpstats noise')")
    s.add_argument("--duration", type=float, help="seconds")
    s.add_argument("--poll", type=float, help="seconds between exchanges")
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("-o", "--output", help="write measurements as CSV (with true_offset column)")
    s.add_argument("--benchmark", action="store_true", help="score the built-in estimators against the truth")
    s.set_defaults(func=cmd_simulate)

    s = sub.add_parser("bench", help="benchmark estimators on simulated scenarios with ground truth")
    s.add_argument("scenarios", nargs="*", help="preset names or TOML/JSON scenario files (default: internet)")
    s.add_argument("-e", "--estimators", help="comma list (default: all registered, see --list)")
    s.add_argument("--seeds", default="1-3", help="e.g. 1-10 or 1,4,7")
    s.add_argument("--duration", type=float, help="override scenario duration, s")
    s.add_argument("--warmup", type=float, default=1800.0, help="seconds excluded from scoring (default 1800)")
    s.add_argument("--csv", help="write per-run rows")
    s.add_argument("--html", help="write a self-contained HTML report")
    s.add_argument("--json", action="store_true")
    s.add_argument("--list", action="store_true", help="list estimators and preset scenarios")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_bench)

    s = sub.add_parser("report", help="write a self-contained HTML report (offset, stability with CIs, network)")
    _common(s)
    s.add_argument("-o", "--output", default="ntpstats-report.html")
    s.add_argument("-k", "--kinds", default="oadev,mdev,tdev")
    s.add_argument("--detrend", choices=("linear", "quadratic"))
    s.add_argument("--ci", type=float, default=0.683)
    s.add_argument("--title", default="ntpstats report")
    s.add_argument("--time-error", action="store_true", help="add time-error metrics and a TE/TEL chart per dataset")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("compare", help="error of a source against a reference (e.g. NTP client vs PPS/GNSS)")
    s.add_argument("estimate", help="log with the offsets to evaluate")
    s.add_argument("reference", help="log with the reference offsets (same sign convention, overlapping time)")
    s.add_argument("-f", "--format", default="auto", type=_fmt)
    s.add_argument("--ref-format", default="auto", type=_fmt)
    s.add_argument("--peer")
    s.add_argument("--ref-peer")
    s.add_argument("-o", "--output", help="write the error series as CSV")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_compare)

    s = sub.add_parser("validate", help="a disciplined clock against an independent reference (e.g. a PPS "
                       "refclock with noselect): clock error, the daemon's bound, servers' correctness intervals and "
                       "every estimator on the real exchanges; exit code 3 if the daemon's bound fails")
    s.add_argument("reference", help="the clock's true error, reference - local (chrony refclocks.log, gpsd, "
                   "TICC, any log)")
    s.add_argument("--tracking", help="the daemon's own record (chrony tracking.log)")
    s.add_argument("--measurements", help="per-server exchanges (chrony measurements.log, ntpd peerstats, pcap)")
    s.add_argument("-f", "--format", default="auto", type=_fmt, help="format of --measurements")
    s.add_argument("--ref-format", default="auto", type=_fmt)
    s.add_argument("--ref-peer", help="select a source in a multi-source reference log (e.g. the PPS refid)")
    s.add_argument("--negate-reference", action="store_true", help="the reference logs local - reference")
    s.add_argument("--cooked", action="store_true", help="chrony refclocks.log: use the cooked offset (minus the "
                   "correction still being slewed) instead of the raw error of the system clock")
    s.add_argument("--ref-uncertainty", type=float, default=1e-6, metavar="S",
                   help="added to every bound (default 1e-6: a timing receiver's PPS)")
    s.add_argument("--max-gap", type=float, default=4.0, metavar="S",
                   help="largest reference gap to interpolate across (default 4 s)")
    s.add_argument("--warmup", type=_duration, default=0.0, metavar="S", help="exclude the start (e.g. 30m)")
    s.add_argument("--calibrate", action="store_true", help="emit per-server path-asymmetry calibration directives")
    s.add_argument("-e", "--estimators", help="comma-separated estimators to score ('none' to skip; default: "
                   "raw, mindelay, kalman-dw, regression, hull, ntpd and the multi-server ones)")
    s.add_argument("--top", type=int, default=12, help="estimator rows to print (default 12)")
    s.add_argument("--max-violation-rate", type=float, default=0.0)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_validate)

    s = sub.add_parser("query", help="one-shot SNTP measurement")
    s.add_argument("servers", nargs="+")
    s.add_argument("-c", "--count", type=int, default=1)
    s.add_argument("--spacing", type=float, default=2.0)
    s.add_argument("--timeout", type=float, default=2.0)
    s.add_argument("--json", action="store_true")
    s.add_argument("--ntpv5", action="store_true", help="use the experimental NTPv5 format (draft-10, falling back to draft-09)")
    s.add_argument("--probe-v5", action="store_true", help="only test whether servers offer NTPv5 (upgrade probe)")
    s.add_argument("--pool", type=int, metavar="N",
                   help="NTS pool: N sessions with different servers, using NTS-KE server deny records")
    s.add_argument("--interleaved", action="store_true",
                   help="RFC 9769 interleaved mode (two exchanges; precise server transmit time when supported)")
    s.add_argument("--nts", action="store_true", help="authenticate with NTS, RFC 8915 (pip install 'ntpstats[nts]')")
    fam = s.add_mutually_exclusive_group()
    fam.add_argument("-4", dest="ipv4", action="store_true", help="IPv4 only")
    fam.add_argument("-6", dest="ipv6", action="store_true", help="IPv6 only")
    s.set_defaults(func=cmd_query)

    s = sub.add_parser("roughtime", help="signed coarse time from several Roughtime servers, "
                       "with chained nonces and malfeasance reports (RFC 10049)")
    s.add_argument("servers", nargs="*", help="names from the list, or host:port=BASE64KEY (default: all listed)")
    s.add_argument("--list", metavar="JSON", help="server list (RFC 10049 JSON format; default: bundled list)")
    s.add_argument("--rounds", type=int, default=2, help="query sequence repetitions (default 2, per the draft)")
    s.add_argument("--timeout", type=float, default=3.0)
    s.add_argument("--retries", type=int, default=0, help="retries with exponential backoff (1.5^n s)")
    s.add_argument("--tcp", action="store_true", help="use TCP (paths that drop 1 KiB datagrams)")
    s.add_argument("--report", metavar="FILE", help="write a malfeasance report here if servers disagree")
    s.add_argument("--verify-report", metavar="FILE", help="only verify a malfeasance report")
    s.add_argument("--check-local", action="store_true",
                   help="exit 3 if the local clock is outside what the signed responses allow")
    s.add_argument("--json", action="store_true")
    fam = s.add_mutually_exclusive_group()
    fam.add_argument("-4", dest="ipv4", action="store_true", help="IPv4 only")
    fam.add_argument("-6", dest="ipv6", action="store_true", help="IPv6 only")
    s.set_defaults(func=cmd_roughtime)

    s = sub.add_parser("monitor", help="poll servers periodically and log offsets to CSV")
    s.add_argument("servers", nargs="+")
    s.add_argument("-o", "--output", default="ntpstats-monitor.csv")
    s.add_argument("-i", "--interval", type=float, default=64.0)
    s.add_argument("-n", "--count", type=int, help="stop after N rounds")
    s.add_argument("--ntpv5", action="store_true", help="use the experimental NTPv5 format (draft-10, falling back to draft-09)")
    s.add_argument("--nts", action="store_true", help="authenticate with NTS, RFC 8915 (pip install 'ntpstats[nts]')")
    _metrics_args(s)
    s.set_defaults(func=cmd_monitor)

    s = sub.add_parser("watch", help="log the local chrony, ntpd/NTPsec, ntpd-rs, ptp4l, ptpcheck, gpsd, a PHC, "
                       "an OCP Time Card, ClockBound or fbclock (no log files needed)")
    s.add_argument("daemon", choices=("chrony", "ntpd", "ntpd-rs", "statime", "ptp4l", "ptpcheck", "gpsd", "phc",
                                      "timecard", "clockbound", "fbclock"),
                   help="chrony (chronyc), ntpd/NTPsec (ntpq), ntpd-rs (ntp-ctl, or --command-override URL of "
                        "its metrics exporter), statime (ntpd-rs from 2.0: statime status, or --command-override URL of statime-metrics), ptp4l (linuxptp pmc, every port's state), ptpcheck (facebook/time), "
                        "gpsd (PPS; --command-override host:port), phc (PHC - system clock; --command-override "
                        "'/dev/ptp1 [TAI-UTC]'), timecard (OCP Time Card; --command-override "
                        "/sys/class/timecard/ocp1), clockbound (libclockbound) or fbclock (ptpcheck fbclock)")
    s.add_argument("-o", "--output", default="ntpstats-watch.csv")
    s.add_argument("-i", "--interval", type=float, default=16.0)
    s.add_argument("-n", "--count", type=int, help="stop after N samples")
    s.add_argument("--command-override", metavar="CMD", help="e.g. 'ssh host chronyc' to watch a remote host")
    _metrics_args(s)
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("ui", help="start the local web UI")
    s.add_argument("files", nargs="*")
    s.add_argument("-f", "--format", default="auto", type=_fmt)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8123)
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--log-dir", help="directory to confine monitor logs written from the UI (required on non-loopback binds)")
    s.set_defaults(func=cmd_ui)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "ci", None) == 0:
        args.ci = None
    try:
        rc = args.func(args)
    except BrokenPipeError:  # output piped into head & co.: stop quietly, like other Unix tools
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1
    except (FileNotFoundError, IsADirectoryError, PermissionError) as exc:  # a usage error, not a crash
        print(f"ntpstats: error: {exc.strerror or exc}: {exc.filename}", file=sys.stderr)
        return 2
    except (ParseError, ValueError) as exc:  # bad input or options: a message, not a traceback
        if os.environ.get("NTPSTATS_DEBUG"):
            raise
        print(f"ntpstats: error: {exc}", file=sys.stderr)
        return 2
    return int(rc or 0)
