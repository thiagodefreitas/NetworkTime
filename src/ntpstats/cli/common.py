# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Shared argument-parsing and loading helpers for the ``ntpstats`` CLI."""

from __future__ import annotations

import argparse
import calendar
import math
import time
from typing import List, Optional

from ..analysis import remove_outliers
from ..parsers import ParseError, load, load_one
from ..series import TimeSeries

FORMAT_HELP = ("input format (default: auto-detect); profile:NAME or profile:FILE.toml for instrument exports, "
               "columns:SPEC as --columns")
COLUMNS_HELP = ("map the columns of a CSV/TSV file without a profile, e.g. 'time=Time:iso,te=TIE,units=ns' "
                "(keys: time[:unix|iso|mjd|elapsed], te= or offset=, units, tau0, delimiter, skip, extra=A+B); "
                "'ntpstats columns FILE' proposes one")


def _parse_time(v: Optional[str]) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return float(calendar.timegm(time.strptime(v.rstrip("Z"), fmt)))
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"cannot parse time {v!r} (use POSIX seconds or ISO 8601 UTC)")


def _load_args(args) -> List[TimeSeries]:
    out = []
    if getattr(args, "columns", None):
        if args.format != "auto":
            raise SystemExit("--columns and -f/--format are exclusive")
        args.format = "columns:" + args.columns
    for path in args.files:
        if args.peer or not args.all_peers:
            try:
                s = [load_one(path, fmt=args.format, peer=args.peer, tau0=args.tau0)]
            except ParseError as exc:
                raise SystemExit(f"{path}: {exc}") from None
        else:
            s = load(path, fmt=args.format, tau0=args.tau0)
        for x in s:
            if getattr(args, "negate", False):
                x = TimeSeries(t=x.t, offset=-x.offset, name=x.name, source_format=x.source_format,
                               extra=x.extra, meta=dict(x.meta, negated=True))
            if args.start is not None or args.end is not None:
                x = x.between(args.start, args.end)
            if args.outliers:
                x = remove_outliers(x, args.outliers)
            if len(x) < 3:
                raise SystemExit(f"{x.name}: fewer than 3 samples after filtering")
            out.append(x)
    return out


def _family(args) -> int:
    import socket

    return socket.AF_INET if getattr(args, "ipv4", False) else socket.AF_INET6 if getattr(args, "ipv6", False) else 0


def _utc(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t))


def _fmt(v: str) -> str:
    from ..parsers import all_formats

    if v == "auto" or v.startswith(("profile:", "columns:")) or v in all_formats():
        return v
    raise argparse.ArgumentTypeError(f"invalid format {v!r}; choose auto, {', '.join(all_formats())}, "
                                     "profile:NAME|FILE or columns:SPEC")


def _columns(v: str) -> str:
    from ..profiles import columns_profile

    try:
        columns_profile(v)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return v


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("files", nargs="+", help="log files (loopstats, peerstats, rawstats, chrony logs, CSV...)")
    p.add_argument("-f", "--format", default="auto", type=_fmt, help=FORMAT_HELP)
    p.add_argument("--columns", type=_columns, metavar="SPEC", help=COLUMNS_HELP)
    p.add_argument("--negate", action="store_true", help="flip the sign of the offsets (for sources that log "
                                                          "local - reference)")
    p.add_argument("--peer", help="select a peer/source (substring of its address) in multi-peer logs")
    p.add_argument("--all-peers", action="store_true", help="analyse every peer in multi-peer logs")
    p.add_argument("--start", type=_parse_time, help="ignore samples before this time (POSIX s or ISO 8601 UTC)")
    p.add_argument("--end", type=_parse_time, help="ignore samples after this time")
    p.add_argument("--outliers", type=float, metavar="K", help="drop samples more than K*MAD from the detrended median")
    p.add_argument("--tau0", type=float, help="sample interval of single-column files; also the stability grid")


def _duration(v: str) -> float:
    m = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    v = v.strip()
    return float(v[:-1]) * m[v[-1]] if v and v[-1] in m else float(v)


def _interval(seconds: float) -> str:
    """A poll interval as seconds with its power of two and a readable duration, e.g. 1024 s (2^10, 17.1 min)."""
    s = float(seconds)
    e = math.log2(s) if s > 0 else 0.0
    exp = f"2^{round(e)}, " if abs(e - round(e)) < 1e-6 else ""
    for unit, size in (("d", 86400.0), ("h", 3600.0), ("min", 60.0)):
        if s >= size:
            return f"{s:.0f} s ({exp}{s / size:.3g} {unit})"
    return f"{s:.3g} s" + (f" ({exp[:-2]})" if exp else "")


def _time_value(v: str) -> float:
    from ..timeerror import _value

    return _value(v)
