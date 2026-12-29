# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Lightweight local web UI: stdlib HTTP server + a static single-page app.

No web framework, no Node toolchain, no CDN: the page and its only
library (uPlot, ~50 kB) are served from this package, so it works offline
and uses a few MB of RAM. Heavy lifting (parsing, statistics) stays in
Python/numpy; the browser only draws decimated data.

Security: binds to 127.0.0.1 by default, rejects foreign ``Host`` headers
(DNS rebinding) and requires a custom request header on every mutating
call (cross-site requests cannot set it without a CORS preflight, which is
never granted).
"""

from __future__ import annotations

import io
import json
import math
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import traceback
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

import numpy as np

from .. import __version__
from ..analysis import detrend as _detrend
from ..analysis import remove_outliers, summary
from ..filters import kalman
from ..masks import check as mask_check
from ..masks import load_mask
from ..monitor import Monitor
from ..network import delay_stats, floor_packet_percentage, min_delay_filter, wedge
from ..parsers import ParseError, load
from ..pcap import is_capture
from ..series import TimeSeries
from ..simulate import PRESETS, simulate_ntp
from ..sntp import NTPError, query
from ..sources import SourceError
from ..stability import (
    DESCRIPTIONS,
    KINDS,
    TIME_KINDS,
    dynamic,
    identify_noise,
    series_stability,
)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
VENDOR_DIR = os.path.join(os.path.dirname(__file__), "vendor")
MAX_UPLOAD = 512 * 1024 * 1024
CSRF_HEADER = "X-NTPStats"
#: False in the in-browser (Pyodide) edition: no sockets, so no live NTP/NTS, monitor or local daemons
LIVE_AVAILABLE = sys.platform != "emscripten"


# ------------------------------------------------------------------- state
class Store:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.datasets: Dict[str, TimeSeries] = {}
        self._next = 1
        self.monitor: Optional[Any] = None  # Monitor or sources.LocalWatch
        self.monitor_id: Optional[str] = None
        self.monitor_log: List[str] = []
        self.masks: Dict[str, object] = {}
        self.log_dir: Optional[str] = None
        self.remote_exposed: bool = False

    def add(self, s: TimeSeries) -> str:
        with self.lock:
            sid = f"d{self._next}"
            self._next += 1
            self.datasets[sid] = s
            return sid

    def get(self, sid: str) -> TimeSeries:
        with self.lock:
            if sid not in self.datasets:
                raise KeyError(sid)
            return self.datasets[sid]

    def describe(self, sid: str) -> dict:
        s = self.get(sid)
        return {
            "id": sid,
            "name": s.name,
            "format": s.source_format,
            "samples": len(s),
            "peer": s.meta.get("peer"),
            "start": float(s.t[0]) if len(s) else None,
            "end": float(s.t[-1]) if len(s) else None,
            "columns": sorted(s.extra),
            "live": sid == self.monitor_id,
            "spark": _spark(s),
        }


STORE = Store()


def _spark(s: TimeSeries, n: int = 48) -> List[Optional[float]]:
    """A tiny min/max-decimated outline of the offset for the dataset list."""
    if len(s) < 2:
        return []
    edges = np.linspace(0, len(s), min(n, len(s)) + 1).astype(int)
    out: List[Optional[float]] = []
    for a, b in zip(edges[:-1], edges[1:]):
        seg = s.offset[a:b]
        seg = seg[np.isfinite(seg)]
        out.append(float(np.median(seg)) if seg.size else None)
    return out


# ----------------------------------------------------------------- helpers
def _disposition(filename: str) -> str:
    """Content-Disposition safe against header injection and non-latin-1 names (RFC 6266)."""
    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[:150] or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename[:150], safe='')}"


def _decimate(t: np.ndarray, y: np.ndarray, max_points: int) -> np.ndarray:
    """Indices for min/max-per-bucket decimation (keeps spikes visible)."""
    n = t.size
    if n <= max_points:
        return np.arange(n)
    buckets = max(1, max_points // 2)
    edges = np.linspace(0, n, buckets + 1).astype(int)
    idx: List[int] = []
    yy = np.where(np.isfinite(y), y, 0.0)
    for a, b in zip(edges[:-1], edges[1:]):
        if b <= a:
            continue
        seg = yy[a:b]
        i, j = a + int(np.argmin(seg)), a + int(np.argmax(seg))
        idx.extend(sorted({i, j}))
    return np.unique(np.array(idx + [0, n - 1]))


def _f(v):
    """JSON-safe float list (NaN/inf -> null)."""
    a = np.asarray(v, dtype=float)
    return [None if not np.isfinite(x) else float(x) for x in a]


def _q(params, key, default=None, cast=str):
    v = params.get(key, [default])[0]
    if v in (None, ""):
        return default
    return cast(v)


def _num(name: str, v, lo: Optional[float] = None, hi: Optional[float] = None, strict_lo: bool = False):
    """A finite number within [lo, hi] (``(lo, hi]`` with ``strict_lo``), else ValueError (a 400)."""
    x = float(v)
    if not math.isfinite(x) or (lo is not None and (x <= lo if strict_lo else x < lo)) or \
            (hi is not None and x > hi):
        span = f"{'(' if strict_lo else '['}{lo if lo is not None else '-inf'}, {hi if hi is not None else 'inf'}]"
        raise ValueError(f"{name} must be a finite number in {span}, got {v!r}")
    return x


def _flag(v) -> bool:
    """A JSON or query boolean: true, 1, "1", "true", "yes", "on" (``bool("false")`` would be True)."""
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _prepare(sid: str, params) -> TimeSeries:
    s = STORE.get(sid)
    start = _q(params, "start", None, float)
    end = _q(params, "end", None, float)
    if start is not None or end is not None:
        s = s.between(start, end)
    k = _q(params, "outliers", None, float)
    if k:
        s = remove_outliers(s, k)
    if len(s) < 3:
        raise ValueError("fewer than 3 samples in the selected range")
    return s


def _json_default(o):
    if isinstance(o, (np.floating,)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, np.ndarray):
        return _f(o)
    return str(o)


def _clean(o):
    if isinstance(o, float) and not np.isfinite(o):
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


# ----------------------------------------------------------------- handlers
def api_series(sid, params):
    s = _prepare(sid, params)
    det = _q(params, "detrend", None)
    max_points = _q(params, "max_points", 4000, int)
    y = _detrend(s.t, s.offset, det) if det and det != "none" else s.offset
    idx = _decimate(s.t, y, max_points)
    out = {
        "id": sid,
        "name": s.name,
        "t": _f(s.t[idx]),
        "offset": _f(y[idx]),
        "extra": {k: _f(v[idx]) for k, v in s.extra.items()},
        "summary": _clean(summary(s)),
        "decimated": bool(idx.size < len(s)),
    }
    overlay = _q(params, "overlay", None)
    trend = s.offset - y  # what detrending removed, re-applied to overlays
    if overlay in ("kalman", "rts"):
        kr = kalman(s, smooth=overlay == "rts")
        out["overlay"] = {
            "label": "RTS smoother" if overlay == "rts" else "Kalman filter",
            "t": out["t"],
            "offset": _f((kr.phase - trend)[idx]),
            "params": {"r": kr.r, "q_phase": kr.q_phase, "q_freq": kr.q_freq},
        }
    elif overlay == "mindelay" and "delay" in s.extra:
        md = min_delay_filter(s)
        keep = np.searchsorted(s.t, md.t)
        out["overlay"] = {"label": "min-delay filter", "t": _f(md.t), "offset": _f(md.offset - trend[keep])}
    if "true_offset" in s.extra:
        out["truth"] = _f((s.extra["true_offset"] - trend)[idx])
    return out


def api_stability(sid, params):
    s = _prepare(sid, params)
    kinds = [k for k in _q(params, "kinds", "oadev").split(",") if k]
    for k in kinds:
        if k not in KINDS:
            raise ValueError(f"unknown statistic {k}")
    taus = _q(params, "taus", "octave")
    det = _q(params, "detrend", None)
    det = None if det in (None, "none") else det
    max_gap = _q(params, "max_gap", 3.0, float)
    tau0 = _q(params, "tau0", None, float)
    ci = _q(params, "ci", 0.683, float) or None
    results = series_stability(s, kinds=kinds, taus=taus, tau0=tau0, max_gap=max_gap, detrend=det, ci=ci)
    mask = STORE.masks.get(_q(params, "mask", ""))
    out = []
    for r in results:
        d = dict(r.as_dict(), description=DESCRIPTIONS[r.kind], meta=r.meta,
                 noise=identify_noise(r) if r.kind not in TIME_KINDS else [])
        if mask is not None and mask.kind == r.kind:
            d["mask"] = dict(mask_check(r, mask), taus=mask.taus.tolist(), limits=mask.limits.tolist())
        out.append(d)
    return {"id": sid, "name": s.name, "results": out}


def api_dynamic(sid, params):
    s = _prepare(sid, params)
    det = _q(params, "detrend", None)
    det = None if det in (None, "none") else det
    d = dynamic(s, kind=_q(params, "kind", "oadev"), window=_q(params, "window", None, float),
                step=_q(params, "step", None, float), detrend=det)
    return dict(d.as_dict(), id=sid, name=s.name)


def api_histogram(sid, params):
    s = _prepare(sid, params)
    det = _q(params, "detrend", "linear")
    y = _detrend(s.t, s.offset, det) if det and det != "none" else s.offset
    bins = _q(params, "bins", 60, int)
    counts, edges = np.histogram(y, bins=bins, density=True)
    mu, sd = float(np.mean(y)), float(np.std(y))
    centers = 0.5 * (edges[1:] + edges[:-1])
    gauss = np.exp(-0.5 * ((centers - mu) / sd) ** 2) / (sd * np.sqrt(2 * np.pi)) if sd > 0 else np.zeros_like(centers)
    return {"id": sid, "name": s.name, "centers": _f(centers), "density": _f(counts), "gauss": _f(gauss), "mean": mu, "std": sd}


def api_events(sid, params):
    from ..events import detect, summary

    s = _prepare(sid, params)
    ev = detect(s)
    return _clean({"id": sid, "name": s.name, "events": [e.as_dict() for e in ev], "summary": summary(ev)})


def api_timeerror(sid, params):
    from ..timeerror import time_error

    s = _prepare(sid, params)
    r = time_error(s, lpf_hz=_q(params, "lpf_hz", 0.1, float), cte_window=_q(params, "cte_window", 1000.0, float))
    d = r.as_dict()
    d.update({"id": sid, "name": s.name})
    if _q(params, "series", None):  # arrays for the TE/TEL chart
        idx = _decimate(r.t, np.nan_to_num(r.te), _q(params, "max_points", 4000, int))
        d.update({"t": _f(r.t[idx]), "te": _f(r.te[idx]), "tel": _f(r.tel[idx])})
    return _clean(d)


def api_noise(sid, params):
    """Power-law noise fit (fast analytic intervals by default) and model curves for the stability chart."""
    from ..noisefit import ALPHAS, fit_series

    s = _prepare(sid, params)
    kinds = [k for k in _q(params, "kinds", "oadev").split(",") if k in ("adev", "oadev", "mdev", "tdev", "hdev", "pdev")]
    nf = fit_series(s, kinds=["oadev"], bootstrap=_q(params, "bootstrap", 0, int), ci=0.95, drift=True)
    top = float(nf.meta.get("max_tau", nf.tau0 * 1e3))
    taus = nf.tau0 * np.unique(np.round(np.logspace(0, np.log10(max(top / nf.tau0, 2.0)), 40)).astype(int))
    curves = {k: {"taus": _f(taus), "dev": _f(nf.predict(k, taus))} for k in kinds}
    d = nf.as_dict()
    d.update({"id": sid, "name": s.name, "curves": curves, "alphas": list(ALPHAS)})
    return _clean(d)


def api_spectrum(sid, params):
    from ..noisefit import fit_series, spectrum_basis
    from ..spectrum import series_spectrum

    s = _prepare(sid, params)
    kind = _q(params, "kind", "y")
    sp = series_spectrum(s, kind="x" if kind == "x" else "y", method=_q(params, "method", "welch"))
    out = {"id": sid, "name": s.name, "kind": sp.kind, "f": _f(sp.f), "psd": _f(sp.psd), "dof": _f(sp.dof),
           "meta": _clean(sp.meta)}
    carrier = _q(params, "carrier", None, float)
    if carrier and sp.kind == "x":
        out["lf_dbc"] = _f(sp.lf_dbc(carrier))
    try:
        nf = fit_series(s, bootstrap=0)
        out["model"] = _f(sum(v * spectrum_basis(sp.kind, sp.f, a, sp.tau0) for a, v in nf.h.items() if v > 0))
    except ValueError:
        pass
    return out


def api_holdover(sid, params):
    from ..holdover import holdover_series
    from ..timeerror import _value

    s = _prepare(sid, params)
    limits = [_value(v) for v in (_q(params, "limit", "") or "").split(",") if v.strip()]
    horizon = _q(params, "horizon", 86400.0, float)
    temp_id = _q(params, "temperature", None)
    temp_series = STORE.get(temp_id) if temp_id else None
    temp_swing = _q(params, "temp_swing", None, float)
    r = holdover_series(s, horizon, source=_q(params, "source", "offset"), model=_q(params, "model", "frequency"),
                        limits=limits, uncertainty=int(_num("uncertainty", _q(params, "uncertainty", 20, int), 0, 200)), points=50,
                        temperature=temp_series, temp_swing=temp_swing)
    d = r.as_dict()
    d.update({"id": sid, "name": s.name})
    return _clean(d)


def api_poll(sid, params):
    from ..polladvice import poll_advice
    from ..timeerror import _value

    s = _prepare(sid, params)
    target_raw = _q(params, "target", "1ms")
    target = _value(target_raw) if target_raw else None
    model = _q(params, "model", "frequency")
    if model not in ("frequency", "drift"):
        raise ValueError(f"unknown poll model {model!r} (choose 'frequency' or 'drift')")
    ci = _num("ci", _q(params, "ci", 0.95, float), 0.0, 1.0, strict_lo=True)
    if ci >= 1.0:
        raise ValueError("ci must be below 1")
    uncertainty = int(_num("uncertainty", _q(params, "uncertainty", 0, int), 0, 200))  # cost grows with it
    r = poll_advice(s, target=target, ci=ci, model=model, uncertainty=uncertainty)
    d = r.as_dict()
    d.update({"id": sid, "name": s.name})
    return _clean(json.loads(json.dumps(d, default=_json_default)))


def api_sawtooth(sid, params):
    from ..ubx import apply_qerr

    pps = _prepare(sid, params)
    ubx_id = _q(params, "ubx", None)
    if ubx_id:
        qe = STORE.get(ubx_id)
    elif "qerr" in pps.extra:
        ok = np.isfinite(pps.extra["qerr"])
        if int(ok.sum()) < 3:
            raise ValueError("fewer than 3 finite qErr samples in this dataset")
        qe = TimeSeries(pps.t[ok], pps.extra["qerr"][ok], name="qErr")
    else:
        raise ValueError("this dataset has no qErr column; select a UBX-TIM-TP dataset")
    sign_raw = _q(params, "sign", "auto")
    sign = sign_raw if sign_raw == "auto" else int(sign_raw)
    max_dt = _q(params, "max_dt", 0.5, float)
    corr = apply_qerr(pps, qe, sign=sign, max_dt=max_dt)
    uncorr = TimeSeries(corr.t, corr.extra["uncorrected"], name=f"{pps.name} (uncorrected)")
    stab_before = [r.as_dict() for r in series_stability(uncorr, kinds=["oadev", "tdev"], ci=None)] if len(corr) >= 8 else []
    stab_after = [r.as_dict() for r in series_stability(corr, kinds=["oadev", "tdev"], ci=None)] if len(corr) >= 8 else []
    idx = _decimate(corr.t, corr.offset, _q(params, "max_points", 2000, int))
    return _clean(json.loads(json.dumps({
        "id": sid,
        "name": corr.name,
        "meta": corr.meta,
        "before": summary(uncorr),
        "after": summary(corr),
        "t": _f(corr.t[idx]),
        "raw": _f(corr.extra["uncorrected"][idx]),
        "corrected": _f(corr.offset[idx]),
        "qerr": _f(corr.extra["qerr"][idx]) if "qerr" in corr.extra else [],
        "stability_before": stab_before,
        "stability_after": stab_after,
    }, default=_json_default)))


def api_validate(sid, params):
    from ..refcheck import calibrate_asymmetry, validate

    tracking = _prepare(sid, params)
    ref_id = _q(params, "ref", "")
    ref = STORE.get(ref_id)
    meas_ids = [i for i in (_q(params, "measurements", "") or "").split(",") if i]
    meas_list = [STORE.get(i) for i in meas_ids]
    warmup = _q(params, "warmup", 3600.0, float)
    res = validate(ref, tracking, measurements=meas_list or None, warmup=warmup)
    out = res.as_dict()
    out.update({"id": sid, "name": tracking.name, "ref_name": ref.name})
    cal_flag = _q(params, "calibrate", "")
    if cal_flag in ("1", "true", "yes") and meas_list:
        out["calibration"] = calibrate_asymmetry(meas_list, reference=ref, warmup=warmup)
    elif cal_flag in ("1", "true", "yes"):
        out["calibration"] = []
    return _clean(json.loads(json.dumps(out, default=_json_default)))


def api_khronos(params):
    from ..estimators import rfc5905_combine
    from ..khronos import khronos_combine, khronos_guard

    ids = [i for i in (_q(params, "ids", "") or "").split(",") if i]
    if len(ids) < 3:
        raise ValueError("Khronos requires three or more peer datasets")
    series_list = [_prepare(i, params) for i in ids]  # the zoom range and outlier settings apply, as elsewhere
    m_raw = _q(params, "m", None, int)
    m = int(_num("m", m_raw, 1)) if m_raw is not None else min(12, len(series_list))
    w = _num("w", _q(params, "w", 0.025, float), 0.0, strict_lo=True)
    h = _num("h", _q(params, "h", 0.03, float), 0.0, strict_lo=True)
    k_res = khronos_combine(series_list, m=m, w=w, h=h)
    g_res = khronos_guard(series_list, m=m, w=w, h=h)
    r_res = rfc5905_combine(series_list)
    t_grid = g_res.t if len(g_res.t) else k_res.t
    kx = np.interp(t_grid, k_res.t, k_res.offset) if len(k_res.t) and len(t_grid) else np.full_like(t_grid, np.nan)
    gx = g_res.offset if len(g_res.t) else np.full_like(t_grid, np.nan)
    rx = np.interp(t_grid, r_res.t, r_res.offset) if len(r_res.t) and len(t_grid) else np.full_like(t_grid, np.nan)
    idx = _decimate(t_grid, np.nan_to_num(gx), _q(params, "max_points", 3000, int))
    return _clean(json.loads(json.dumps({
        "ids": ids,
        "names": [s.name for s in series_list],
        "m": m,
        "w": w,
        "h": h,
        "t": _f(t_grid[idx]),
        "khronos": _f(kx[idx]),
        "guard": _f(gx[idx]),
        "rfc5905": _f(rx[idx]),
        "alarms": {
            "khronos": k_res.meta.get("alarms", []),
            "guard": g_res.meta.get("alarms", []),
        },
        "summary": {
            "khronos_rms": float(np.sqrt(np.nanmean(kx ** 2))) if np.isfinite(kx).any() else None,
            "guard_rms": float(np.sqrt(np.nanmean(gx ** 2))) if np.isfinite(gx).any() else None,
            "rfc5905_rms": float(np.sqrt(np.nanmean(rx ** 2))) if np.isfinite(rx).any() else None,
            "khronos_share": float(g_res.meta.get("khronos_share", 0.0)),
            "alarm_count": len(k_res.meta.get("alarms", [])),
            "takeover_count": len(g_res.meta.get("alarms", [])),
        },
    }, default=_json_default)))


def api_network(sid, params):
    s = _prepare(sid, params)
    # Offset-vs-delay analysis is meaningless while a frequency offset
    # dominates the offsets, so always remove at least a linear trend.
    det = _q(params, "detrend", "linear")
    det = "linear" if det in (None, "none", "mean") else det
    s = TimeSeries(s.t, _detrend(s.t, s.offset, det), s.name, s.source_format, dict(s.extra), dict(s.meta))
    cluster = _q(params, "cluster", None, float)
    stats = delay_stats(s, cluster=cluster)
    idx = _decimate(s.t, s.extra["delay"], _q(params, "max_points", 4000, int))
    q, x, _ = wedge(s)
    ok = np.isfinite(q) & np.isfinite(x)
    q, x = q[ok], x[ok]
    if q.size > 4000:
        pick = np.random.default_rng(0).choice(q.size, 4000, replace=False)
        q, x = q[pick], x[pick]
    order = np.argsort(q, kind="stable")
    win = _q(params, "window", None, float) or max(200.0, 32 * s.median_interval())
    ft, fpp = floor_packet_percentage(s, window=win, cluster=stats["cluster_width"])
    pdv: Optional[Dict[str, Any]] = None
    try:
        from ..network import pdv_metrics

        pm = pdv_metrics(s, window=win, cluster=cluster)
        pdv = {k: pm[k] for k in (
            "windows", "cluster_width", "robust_floor", "percentile_pdv_median",
            "band_mean_median", "cluster_range_median", "floor_drift_pp", "exceptional_windows",
        ) if k in pm}
    except ValueError:
        pdv = None
    return {
        "id": sid,
        "name": s.name,
        "timestamping": s.meta.get("timestamping"),
        "stats": _clean(stats),
        "pdv": _clean(pdv),
        "t": _f(s.t[idx]),
        "delay": _f(s.extra["delay"][idx]),
        "wedge": {"q": _f(q[order]), "offset": _f(x[order])},
        "fpp": {"t": _f(ft), "pct": _f(fpp), "window": win},
        "detrend": det,
    }


def _audit_run(sid, params):
    from ..audit import AuditConfig, audit
    from ..events import detect
    from ..timeerror import _value

    s = _prepare(sid, params)
    limit = _value(_q(params, "limit", "1ms"))
    cfg = AuditConfig(limit=limit, window=_q(params, "window", 3600.0, float),
                      reference_uncertainty=_value(_q(params, "reference_uncertainty", "0s")),
                      asymmetry=(_value(_q(params, "asymmetry")) if _q(params, "asymmetry") else None))
    return s, audit(s, cfg, events=detect(s))


def api_audit(sid, params):
    s, r = _audit_run(sid, params)
    t, bound = r.pop("_t"), r.pop("_bound")
    idx = _decimate(t, bound, _q(params, "max_points", 3000, int))
    r["t"], r["bound"] = _f(t[idx]), _f(bound[idx])
    r["offset"] = _f(np.interp(t[idx], s.t, s.offset))
    r.update({"id": sid, "name": s.name})
    return _clean(json.loads(json.dumps(r, default=_json_default)))


def api_trace(sid, params):
    from ..trace import from_series

    s = _prepare(sid, params)
    tr = from_series(s, detrend=_q(params, "detrend_trace", "floor"), window=_q(params, "window", None, float),
                     asymmetry=_q(params, "asymmetry", 0.0, float))
    idx = _decimate(tr.t, np.nan_to_num(tr.to_ref + tr.from_ref), _q(params, "max_points", 4000, int))
    return _clean({"id": sid, "name": s.name, "stats": tr.stats(), "t": _f(tr.t[idx] + s.t[0]),
                   "to_ref": _f(tr.to_ref[idx]), "from_ref": _f(tr.from_ref[idx])})


def api_compare(sid, params):
    from ..analysis import compare

    est = _prepare(sid, params)
    ref = STORE.get(_q(params, "ref", ""))
    lo, hi = max(est.t[0], ref.t[0]), min(est.t[-1], ref.t[-1])
    if hi <= lo:
        raise ValueError("the two datasets do not overlap in time")
    est = est.between(lo, hi)
    diff = est.offset - np.interp(est.t, ref.t, ref.offset)
    d = TimeSeries(est.t, diff, name=f"{est.name} - {ref.name}")
    stats = compare(est, ref)
    res = series_stability(d, kinds=["tdev", "mtie"], ci=0.683) if len(d) >= 8 else []
    idx = _decimate(d.t, diff, _q(params, "max_points", 4000, int))
    return _clean({"id": sid, "ref": ref.name, "name": est.name, "stats": stats, "t": _f(d.t[idx]),
                   "diff": _f(diff[idx]), "stability": [r.as_dict() for r in res]})


def api_hat(params):
    from ..hat import hat_series

    ids = [i for i in (_q(params, "ids", "") or "").split(",") if i]
    if len(ids) < 3:
        raise ValueError("the cornered hat needs three or more datasets")
    ci_method = _q(params, "ci_method", "normal")
    res = hat_series([STORE.get(i) for i in ids], method=_q(params, "method", "gcov"), ci_method=ci_method)
    d = res.as_dict()
    d["ids"] = ids
    d["ci_method"] = ci_method
    return _clean(json.loads(json.dumps(d, default=_json_default)))


def api_estimators():
    from ..estimators import available

    return {"estimators": [{"name": n, "description": e.description, "multi": bool(e.multi)}
                           for n, e in sorted(available().items())],
            "presets": list(PRESETS)}


def api_bench(body):
    from dataclasses import replace as _replace

    from ..bench import run_bench, summarize
    from ..trace import TracePath, from_series

    scenarios = []
    for spec in body.get("scenarios") or ["internet"]:
        spec = str(spec)
        if spec in PRESETS:
            scenarios.append((spec, _replace(PRESETS[spec], name=spec)))
        elif spec.startswith("trace:"):  # replay the delays of a loaded dataset
            src = STORE.get(spec[6:])
            tr = from_series(src)
            scenarios.append((f"trace: {src.name}", _replace(PRESETS["internet"], name=src.name, poll=tr.interval,
                                                            duration=tr.duration, trace=TracePath(tr))))
        else:
            raise ValueError(f"unknown scenario {spec}")
    seeds = [int(x) for x in body.get("seeds", [1, 2])][:10]
    duration = float(body["duration"]) if body.get("duration") else None
    if duration and duration > 7 * 86400:
        raise ValueError("duration too long for the UI (at most 7 days)")
    rows = run_bench(scenarios, body.get("estimators") or None, seeds, duration=duration,
                     warmup=float(body.get("warmup", 1800.0)))
    return _clean({"rows": rows, "table": summarize(rows)})


def api_chain(body):
    from .. import ptpsim as P
    from ..simulate import PathModel

    hops = int(body.get("hops", 10))
    if not 1 <= hops <= 64:  # before anything is sized by it
        raise ValueError("chain too large for the UI: hops must be 1..64")
    delay_mechanism = str(body.get("delay_mechanism", "e2e"))
    if delay_mechanism not in ("e2e", "p2p"):
        raise ValueError(f"unknown delay mechanism {delay_mechanism!r}")
    synce = _flag(body.get("synce", False))
    tc_raw = body.get("tc_hops")
    node_types: Optional[tuple] = None
    if tc_raw:
        if isinstance(tc_raw, str):
            tokens = [tok.strip() for tok in tc_raw.split(",") if tok.strip()]
        elif isinstance(tc_raw, (list, tuple)):
            tokens = [str(tok).strip() for tok in tc_raw if str(tok).strip()]
        else:
            raise ValueError("tc_hops must be a comma list or an array of hop numbers")
        if tokens:
            nt = ["bc"] * hops
            for tok in tokens:
                idx_h = int(tok) - 1
                if not 0 <= idx_h < hops:
                    raise ValueError(f"tc_hops entry {tok!r} out of range 1..{hops}")
                nt[idx_h] = "tc"
            node_types = tuple(nt)
    link = P.Link(asymmetry=float(body.get("asymmetry", 0.0)), timestamp_noise=float(body.get("timestamp_noise", 4e-9)),
                  pdv=PathModel(queue_mean=float(body["pdv"]), load=0.5) if body.get("pdv") else None)
    opts = {k: float(body[k]) for k in ("kp", "ki") if body.get(k) not in (None, "")}
    sc = P.ChainScenario(hops=hops, duration=float(body.get("duration", 1800.0)),
                         sync_rate=float(body.get("sync_rate", 16.0)), servo=str(body.get("servo", "pi")),
                         servo_options=opts, link=link, asymmetry_spread=float(body.get("asymmetry_spread", 0.0)),
                         seed=int(body.get("seed", 1)), synce=synce, delay_mechanism=delay_mechanism,
                         node_types=node_types)
    if not 1 <= sc.hops <= 64 or sc.duration * sc.sync_rate * sc.hops > 4e6:
        raise ValueError("chain too large for the UI (hops x duration x sync rate)")
    res = P.simulate_chain(sc)
    cls = body.get("cls") or "B"
    verdict = res.check(cls=cls if cls in P.CLASS_LIMITS else None, budget=float(body.get("budget", P.NETWORK_LIMIT)))
    step = max(1, int(round(sc.sync_rate)))  # one point per second
    te = {str(i): _f(res.te[i][::step]) for i in range(1, len(res.te))}
    out = {**res.as_dict(), "verdict": verdict, "t": _f(res.t[::step]), "te": te}
    if delay_mechanism == "p2p":
        out["ieee8021as_bound"] = P.ieee8021as_bound(sc.hops)
    if body.get("store"):
        ids = [STORE.add(res.series(i)) for i in range(1, len(res.te))]
        out["datasets"] = [STORE.describe(i) for i in ids]
    return _clean(json.loads(json.dumps(out, default=_json_default)))


def api_simulate(body):
    preset = str(body.get("preset", "internet"))
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset}")
    from dataclasses import replace as _replace

    sc = _replace(PRESETS[preset], seed=int(body.get("seed", 1)))
    if body.get("duration"):
        sc.duration = float(body["duration"])
    if body.get("poll"):
        sc.poll = float(body["poll"])
    if sc.duration / sc.poll > 2e6:
        raise ValueError("simulation too large")
    meas, _truth = simulate_ntp(sc, name=f"simulated {preset} (seed {sc.seed})")
    return [STORE.describe(STORE.add(meas))]


def api_health(sid, params):
    """One dataset against a target, as the fleet view assesses a host (whole selected range)."""
    from ..fleet import Thresholds, assess

    s = _prepare(sid, params)
    target = _q(params, "target", 1e-3, float)
    r = assess(s, Thresholds(max_offset=target, max_bound=target, window=None), host=s.name)
    off = np.abs(np.asarray(s.offset, dtype=float))
    off = off[np.isfinite(off)]
    out = {k: r.get(k) for k in ("verdict", "usage", "worst", "reasons", "offset_max_abs", "jitter", "bound_max",
                                 "samples")}
    out["target"] = target
    out["offset_p95_abs"] = float(np.percentile(off, 95)) if off.size else None
    d = np.asarray(s.extra.get("delay", []), dtype=float)
    d = d[np.isfinite(d)] if d.size else d
    out["delay_median"] = float(np.median(d)) if d.size else None
    out["delay_floor"] = float(np.min(d)) if d.size else None
    return out


def _fleet_thresholds(params):
    from ..fleet import Thresholds
    from ..timeerror import _value

    def val(key, parse=_value):
        v = _q(params, key, "")
        return parse(v) if v else None
    mid = _q(params, "mask", None)
    return Thresholds(max_offset=val("max_offset"), max_jitter=val("max_jitter"), max_bound=val("max_bound"),
                      max_age=val("max_age", float), window=val("window", float),
                      mask=STORE.masks.get(mid) if mid else None)


def api_fleet(params):
    """Every loaded dataset as a host, ranked against the same thresholds (``ntpstats fleet``)."""
    from ..fleet import fleet, summary

    with STORE.lock:
        items = list(STORE.datasets.items())
    th = _fleet_thresholds(params)
    rows = fleet([s for _, s in items], th, now=_q(params, "now", None, float), hosts=[s.name for _, s in items])
    for r in rows:
        r["id"] = items[r.pop("index")][0]
    return {"thresholds": th.limits, "summary": summary(rows), "hosts": rows}


def export_csv(sid, params) -> str:
    s = _prepare(sid, params)
    det = _q(params, "detrend", None)
    if det and det != "none":
        s = TimeSeries(s.t, _detrend(s.t, s.offset, det), s.name, s.source_format, dict(s.extra), dict(s.meta))
    buf = io.StringIO()
    s.to_csv(buf)
    return buf.getvalue()


def export_stability_csv(sid, params) -> str:
    data = api_stability(sid, params)
    buf = io.StringIO()
    buf.write("kind,tau,dev,err,n\n")
    for r in data["results"]:
        for t, d, e, n in zip(r["taus"], r["dev"], r["err"], r["n"]):
            buf.write(f"{r['kind']},{t:.9g},{d:.9g},{e:.9g},{n}\n")
    return buf.getvalue()


def _monitor_sample(r, sid):
    with STORE.lock:
        # the dataset id is bound when the monitor starts, so a late sample from a
        # stopped monitor can never leak into a newer live dataset
        old = STORE.datasets.get(sid)
        if old is None:
            return
        if isinstance(r, dict):  # local daemon sample (sources.LocalWatch)
            t, off = float(r["time"]), float(r["offset"])
            vals = {k: float(r[k]) for k in old.extra if isinstance(r.get(k), (int, float))}
        else:
            t, off = (r.t1 + r.t4) / 2, r.offset
            vals = {"delay": r.delay, "stratum": float(r.stratum)}
        extra = {k: np.append(v, vals.get(k, np.nan)) for k, v in old.extra.items()}
        STORE.datasets[sid] = TimeSeries(np.append(old.t, t), np.append(old.offset, off), old.name, "live", extra, old.meta)


def _monitor_error(server, exc):
    with STORE.lock:
        STORE.monitor_log.append(f"{time.strftime('%H:%M:%S')} {server}: {exc}")
        del STORE.monitor_log[:-50]


LOCAL_SOURCES = ("chrony", "ntpd", "ntpd-rs", "statime", "ptp4l", "ptpcheck", "gpsd", "phc", "timecard", "clockbound", "fbclock")


def api_monitor_start(body):
    source = str(body.get("source", "sntp"))
    servers = [s.strip() for s in str(body.get("servers", "")).replace(",", " ").split() if s.strip()]
    interval = float(body.get("interval", 64))
    if interval < 1:
        raise ValueError("interval must be >= 1 s")
    if source == "sntp" and not servers:
        raise ValueError("no server given")
    api_monitor_stop({})
    with STORE.lock:
        raw_log = body.get("log") or None
        out: Optional[str] = None
        if raw_log:
            if STORE.log_dir:
                base = os.path.realpath(STORE.log_dir)
                cand = os.path.realpath(os.path.join(base, os.path.basename(str(raw_log))))
                if not cand.startswith(base + os.sep):
                    raise ValueError("monitor log path must stay inside --log-dir")
                out = cand
            elif STORE.remote_exposed:
                raise ValueError("writing monitor logs from the UI requires --log-dir when listening on a non-loopback address")
            else:
                out = str(raw_log)
        if source in LOCAL_SOURCES:
            from ..sources import NUMERIC_EXTRAS, LocalWatch

            cols = {k: np.array([]) for k in NUMERIC_EXTRAS[source]}
            label, servers = f"live: local {source}", [f"local {source}"]
        else:
            version = int(body.get("version", 4))
            cols = {"delay": np.array([]), "stratum": np.array([])}
            label = f"live{' NTPv5' if version == 5 else ''}: {', '.join(servers)}"
        sid = STORE.add(TimeSeries(np.array([]), np.array([]), label, "live", cols, {"peer": servers[0]}))

        def on_sample(r, sid=sid):
            _monitor_sample(r, sid)

        if source in LOCAL_SOURCES:
            mon = LocalWatch(source, interval, out_path=out, on_sample=on_sample, on_error=_monitor_error)
        else:
            mon = Monitor(servers, interval, out_path=out, on_sample=on_sample, on_error=_monitor_error,
                          version=version)
        STORE.monitor_id = sid
        STORE.monitor_log = []
        STORE.monitor = mon.start()
    return {"id": sid, "servers": servers, "interval": interval}


def api_monitor_stop(_body):
    with STORE.lock:
        m = STORE.monitor
        STORE.monitor = None
    if m:
        m.stop()
    return {"stopped": bool(m)}


def api_monitor_status():
    with STORE.lock:
        m = STORE.monitor
        return {
            "running": bool(m and m.running),
            "id": STORE.monitor_id if m else None,
            "samples": m.samples if m else 0,
            "servers": m.servers if m else [],
            "interval": m.interval if m else None,
            "log": list(STORE.monitor_log[-10:]),
        }


# ------------------------------------------------------------------ server
@dataclass
class ApiResponse:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: Dict[str, str] = field(default_factory=dict)


def _json_response(obj, status: int = 200) -> ApiResponse:
    return ApiResponse(status, json.dumps(obj, default=_json_default, allow_nan=False).encode())


def _err(status: int, msg: str) -> ApiResponse:
    return _json_response({"error": msg}, status)


def dispatch(method: str, path: str, headers: Optional[Dict[str, str]] = None, body: bytes = b"") -> ApiResponse:
    """Answer one ``/api/...`` request. Used by the HTTP server and by the in-browser (Pyodide) edition.

    Transport concerns (Host and CSRF header checks, static files) stay in the
    HTTP handler; this function only routes and computes.
    """
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    url = urlparse(path)
    params = parse_qs(url.query)
    parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
    if not parts or parts[0] != "api":
        return _err(404, "not found")
    route = parts[1:]
    try:
        if method == "GET":
            return _dispatch_get(route, params)
        if method == "POST":
            return _dispatch_post(route, params, headers, body)
        if method == "DELETE":
            if len(route) == 2 and route[0] == "datasets":
                with STORE.lock:
                    if route[1] == STORE.monitor_id:
                        api_monitor_stop({})
                        STORE.monitor_id = None
                    existed = STORE.datasets.pop(route[1], None) is not None
                return _json_response({"deleted": existed})
            return _err(404, "unknown endpoint")
        return _err(405, "method not allowed")
    except KeyError:
        return _err(404, "unknown dataset")
    except (ValueError, ParseError, NTPError, SourceError, OSError) as exc:
        return _err(400, str(exc))
    except Exception as exc:  # pragma: no cover - surfaced to the UI
        traceback.print_exc()
        return _err(500, f"{type(exc).__name__}: {exc}")


_GET_ROUTES = {
    "series": lambda sid, p: api_series(sid, p), "stability": lambda sid, p: api_stability(sid, p),
    "histogram": lambda sid, p: api_histogram(sid, p), "network": lambda sid, p: api_network(sid, p),
    "events": lambda sid, p: api_events(sid, p), "timeerror": lambda sid, p: api_timeerror(sid, p),
    "noise": lambda sid, p: api_noise(sid, p), "spectrum": lambda sid, p: api_spectrum(sid, p),
    "holdover": lambda sid, p: api_holdover(sid, p), "dynamic": lambda sid, p: api_dynamic(sid, p),
    "audit": lambda sid, p: api_audit(sid, p), "trace": lambda sid, p: api_trace(sid, p),
    "compare": lambda sid, p: api_compare(sid, p), "health": lambda sid, p: api_health(sid, p),
    "poll": lambda sid, p: api_poll(sid, p), "sawtooth": lambda sid, p: api_sawtooth(sid, p),
    "validate": lambda sid, p: api_validate(sid, p),
}


def _dispatch_get(route, params) -> ApiResponse:
    if route == ["info"]:
        from ..parsers import format_descriptions

        return _json_response({"version": __version__, "kinds": {k: DESCRIPTIONS[k] for k in KINDS},
                               "formats": [{"name": f, "description": d} for f, d in format_descriptions().items()],
                               "live": LIVE_AVAILABLE})
    if route == ["datasets"]:
        with STORE.lock:
            return _json_response([STORE.describe(i) for i in STORE.datasets])
    if route == ["monitor"]:
        return _json_response(api_monitor_status())
    if route == ["hat"]:
        return _json_response(api_hat(params))
    if route == ["khronos"]:
        return _json_response(api_khronos(params))
    if route == ["estimators"]:
        return _json_response(api_estimators())
    if route == ["fleet"]:
        return _json_response(api_fleet(params))
    if route == ["fleet", "rules.yml"]:
        from ..fleet import alert_rules

        return ApiResponse(200, alert_rules(_fleet_thresholds(params)).encode(), "text/yaml; charset=utf-8",
                           {"Content-Disposition": _disposition("ntpstats-fleet-rules.yml")})
    if len(route) == 2 and route[0] in _GET_ROUTES:
        return _json_response(_GET_ROUTES[route[0]](route[1], params))
    if len(route) == 3 and route[0] == "export":
        sid, what = route[1], route[2]
        name = STORE.get(sid).name.replace(" ", "_").replace("/", "_")
        if what == "series.csv":
            text = export_csv(sid, params)
        elif what == "stability.csv":
            text = export_stability_csv(sid, params)
        elif what == "report.html":
            from ..report import dataset_report

            kinds = [k for k in _q(params, "kinds", "oadev,mdev,tdev").split(",") if k in KINDS]
            det = _q(params, "detrend", None)
            text = dataset_report([_prepare(sid, params)], kinds=kinds or ["oadev"],
                                  detrend=None if det in (None, "none") else det,
                                  ci=_q(params, "ci", 0.683, float) or 0.683, title=f"ntpstats report: {name}")
            return ApiResponse(200, text.encode(), "text/html; charset=utf-8",
                               {"Content-Disposition": _disposition(f"{name}-report.html")})
        elif what == "audit.html":
            from ..audit import to_html

            _s, res = _audit_run(sid, params)
            text = to_html([res], inputs=[], title=f"UTC traceability audit: {name}")
            return ApiResponse(200, text.encode(), "text/html; charset=utf-8",
                               {"Content-Disposition": _disposition(f"{name}-audit.html")})
        elif what == "summary.json":
            text = json.dumps(_clean(summary(_prepare(sid, params))), indent=2)
        else:
            return _err(404, "unknown export")
        ctype = "application/json" if what.endswith(".json") else "text/csv"
        return ApiResponse(200, text.encode(), ctype, {"Content-Disposition": _disposition(f"{name}-{what}")})
    return _err(404, "unknown endpoint")


def _dispatch_post(route, params, headers, raw: bytes) -> ApiResponse:
    if len(raw) > MAX_UPLOAD:
        return _err(400, "upload too large")
    if route == ["upload"]:
        name = unquote(headers.get("x-filename") or "upload")
        fmt = _q(params, "format", "auto")
        tau0 = _q(params, "tau0", None, float)
        binary = is_capture(raw[:4]) or (fmt in ("auto", "ubx") and b"\xb5\x62" in raw[:4096])  # captures, u-blox logs
        src = raw if binary else io.StringIO(raw.decode("utf-8", errors="replace"))
        series = load(src, fmt=fmt, tau0=tau0, name=name)
        ids = [STORE.add(s) for s in series]
        return _json_response([STORE.describe(i) for i in ids])
    if route == ["columns"]:  # propose a column mapping for a file the detector does not know
        from ..profiles import columns_profile, guess_columns

        lines = raw[:1 << 20].decode("utf-8", errors="replace").splitlines()[:-1 if len(raw) > 1 << 20 else None]
        g = guess_columns(lines)
        spec = _q(params, "spec", None)
        if spec:  # check a mapping the user edited
            g["profile"], g["spec"] = columns_profile(spec), spec
        return _json_response(g)
    if route == ["mask"]:
        name = unquote(headers.get("x-filename") or "mask")
        mask = load_mask(io.StringIO(raw.decode("utf-8", errors="replace")), name=name, kind=_q(params, "kind", None))
        with STORE.lock:
            mid = f"m{len(STORE.masks) + 1}"
            STORE.masks[mid] = mask
        return _json_response(dict(mask.as_dict(), id=mid))
    body = json.loads(raw or b"{}")
    if route == ["query"]:
        r = query(str(body.get("server", "")).strip(), timeout=float(body.get("timeout", 2.0)),
                  version=int(body.get("version", 4)))
        return _json_response(r.as_dict())
    if route == ["simulate"]:
        return _json_response(api_simulate(body))
    if route == ["bench"]:
        return _json_response(api_bench(body))
    if route == ["chain"]:
        return _json_response(api_chain(body))
    if route == ["monitor", "start"]:
        return _json_response(api_monitor_start(body))
    if route == ["monitor", "stop"]:
        return _json_response(api_monitor_stop(body))
    if len(route) == 2 and route[0] == "rename":
        with STORE.lock:
            STORE.get(route[1]).name = str(body.get("name", ""))[:200]
        return _json_response(STORE.describe(route[1]))
    return _err(404, "unknown endpoint")


class Handler(BaseHTTPRequestHandler):
    server_version = f"ntpstats/{__version__}"
    allowed_hosts = ("127.0.0.1", "localhost", "[::1]")

    def log_message(self, fmt, *args):  # quieter default logging
        if os.environ.get("NTPSTATS_DEBUG"):
            super().log_message(fmt, *args)

    # -- plumbing
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0] if not (self.headers.get("Host") or "").startswith("[") else (self.headers.get("Host") or "").split("]")[0] + "]"
        if getattr(self.server, "any_host", False):
            return True
        return host in self.allowed_hosts or host in getattr(self.server, "extra_hosts", ())

    def _send(self, code, body: bytes, ctype="application/json", extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; connect-src 'self'",
        )
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=_json_default, allow_nan=False).encode())

    def _error(self, code, msg):
        self._json({"error": msg}, code)

    def _body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("invalid Content-Length") from None
        if n < 0:
            raise ValueError("invalid Content-Length")
        if n > MAX_UPLOAD:
            raise ValueError("upload too large")
        return self.rfile.read(n) if n else b""

    def _static(self, path):
        base = VENDOR_DIR if path.startswith("vendor/") else STATIC_DIR
        rel = path[len("vendor/"):] if path.startswith("vendor/") else path
        full = os.path.realpath(os.path.join(base, rel))
        if not full.startswith(os.path.realpath(base) + os.sep) or not os.path.isfile(full):
            return self._error(404, "not found")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as fh:
            self._send(200, fh.read(), ctype, {"Cache-Control": "no-cache"})

    def _reply(self, r: "ApiResponse"):
        self._send(r.status, r.body, r.content_type, r.headers)

    # -- verbs
    def do_GET(self):
        if not self._host_ok():
            return self._error(403, "forbidden host")
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        if not parts:
            return self._static("index.html")
        if parts[0] in ("static", "vendor"):
            return self._static("/".join(parts[1:]) if parts[0] == "static" else "/".join(parts))
        return self._reply(dispatch("GET", self.path))

    def do_POST(self):
        if not self._host_ok():
            return self._error(403, "forbidden host")
        if self.headers.get(CSRF_HEADER) != "1":
            return self._error(403, "missing request header")
        try:
            body = self._body()
        except ValueError as exc:
            return self._error(400, str(exc))
        return self._reply(dispatch("POST", self.path, {k: v for k, v in self.headers.items()}, body))

    def do_DELETE(self):
        if not self._host_ok() or self.headers.get(CSRF_HEADER) != "1":
            return self._error(403, "forbidden")
        return self._reply(dispatch("DELETE", self.path))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    any_host = False  # accept any Host header (explicit non-loopback bind)
    extra_hosts: tuple = ()


class _ServerV6(_Server):
    address_family = socket.AF_INET6


def serve(
    files=(),
    host: str = "127.0.0.1",
    port: int = 8123,
    open_browser: bool = True,
    fmt: str = "auto",
    log_dir: Optional[str] = None,
):
    for path in files:
        for s in load(path, fmt=fmt):
            STORE.add(s)
    STORE.log_dir = os.path.abspath(log_dir) if log_dir else None
    STORE.remote_exposed = host not in ("127.0.0.1", "localhost", "::1")
    server_cls = _ServerV6 if ":" in host else _Server  # IPv6 literal -> AF_INET6
    httpd = server_cls((host, port), Handler)
    httpd.daemon_threads = True
    if STORE.remote_exposed:
        # Explicitly exposed: accept any Host header (DNS-rebinding protection is
        # only meaningful for loopback binds); the custom-header CSRF check stays.
        httpd.any_host = host in ("0.0.0.0", "::")
        httpd.extra_hosts = (host, f"[{host}]")
        print(f"warning: listening on {host}; the UI has no authentication")
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{httpd.server_address[1]}/"
    print(f"ntpstats UI running at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        api_monitor_stop({})
        httpd.server_close()
    return httpd
