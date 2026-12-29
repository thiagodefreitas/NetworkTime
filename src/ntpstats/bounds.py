# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Validate clock-error bounds (uncertainty windows) against a reference.

Services such as AWS **ClockBound**, Meta's **fbclock** or a TrueTime-style
API report a window ``[earliest, latest]`` that should contain true time.
Given a better reference for the same host (a PTP/PPS comparison, or NTS
measurements when the bound is much wider than their delay), this module
checks how often the window really contains true time, and how tight it is.

Inputs are :class:`TimeSeries` with ``offset`` = window centre - local clock
(reference - local convention) and an ``extra["bound"]`` half-width:

* ClockBound example output, one line per call (``... true time was somewhere
  within A and B seconds since Jan 1 1970 ...``). ClockBound builds its window
  around the system clock reading, so the centre is the local time and the
  offset is 0.
* a CSV with ``earliest`` and ``latest`` columns (POSIX seconds) and optionally
  ``unix_time``, the local clock reading taken together with the window
  (needed for windows that are not centred on the system clock, e.g. fbclock,
  which is PHC-based) and ``status``.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

import numpy as np

from .series import TimeSeries

_CB = re.compile(r"within\s+([\d.]+)\s+and\s+([\d.]+)\s+seconds.*?(?:status is\s+\"?([A-Za-z ]+?)\"?\s*\.?)?\s*$", re.I)


def _ns(v: str) -> int:
    """Decimal seconds string -> integer ns, exactly (a float cannot hold ns at 1.8e9 s)."""
    v = v.strip()
    neg = v.startswith("-")
    whole, _, frac = v.lstrip("+-").partition(".")
    ns = int(whole or 0) * 1_000_000_000 + int((frac + "000000000")[:9])
    return -ns if neg else ns


def parse_bounds(lines: List[str], name: str = "bounds") -> List[TimeSeries]:
    """ClockBound example lines, or a CSV with ``earliest``/``latest`` columns."""
    from .parsers import ParseError, _finish

    t, off, half, status = [], [], [], []
    rows = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    if rows and "earliest" in rows[0].lower() and "latest" in rows[0].lower():
        hdr = [h.strip().lower() for h in re.split(r"[,;\t]", rows[0])]
        ix = {h: k for k, h in enumerate(hdr)}
        for ln in rows[1:]:
            parts = [p.strip() for p in re.split(r"[,;\t]", ln)]
            try:
                e, la = _ns(parts[ix["earliest"]]), _ns(parts[ix["latest"]])
                local = _ns(parts[ix["unix_time"]]) if "unix_time" in ix else (e + la) // 2
            except (ValueError, IndexError):
                continue
            t.append(local / 1e9)
            off.append(((e + la) // 2 - local) / 1e9)  # integer ns: a float of 3.5e18 ns is off by 256 ns
            half.append((la - e) / 2e9)
            status.append(parts[ix["status"]] if "status" in ix and ix["status"] < len(parts) else "")
        source = "csv"
    else:
        for ln in rows:
            m = _CB.search(ln)
            if not m:
                continue
            e, la = _ns(m.group(1)), _ns(m.group(2))
            t.append((e + la) / 2e9)
            off.append(0.0)
            half.append((la - e) / 2e9)
            status.append((m.group(3) or "").strip())
        source = "clockbound"
    if not t:
        raise ParseError("no clock-error bounds found (expected earliest/latest columns or ClockBound output)")
    synced = np.array([s.lower() in ("", "synchronized", "synchronised") for s in status], dtype=float)
    return [_finish(t, off, name, "bounds", extra={"bound": half, "synchronized": synced},
                    meta={"bounds_source": source,
                          "statuses": sorted({s for s in status if s})})]


def validate(bounds: TimeSeries, reference: TimeSeries, max_gap: Optional[float] = None,
             reference_uncertainty: Optional[float] = None) -> Dict[str, object]:
    """Check how often true time (from ``reference``) lies inside the windows.

    ``reference`` offsets (reference - local) are interpolated linearly to each
    window time, only between reference samples closer than ``max_gap``
    seconds (default: 3 median reference intervals). The reference's own
    uncertainty is ``reference_uncertainty`` if given, else half its
    round-trip ``delay`` column when present, else 0. Each window is then:

    * **inside** when ``|error| + u <= bound``,
    * **violated** when ``|error| - u > bound``,
    * **indeterminate** otherwise (the reference is not good enough to tell),

    where ``error`` is true time minus the window centre.
    """
    rt, ro = reference.t, reference.offset
    order = np.argsort(rt)
    rt, ro = rt[order], ro[order]
    if rt.size < 2:
        raise ValueError("reference needs at least 2 samples")
    gap = max_gap if max_gap is not None else 3 * float(np.median(np.diff(rt)))
    ok = (bounds.t >= rt[0]) & (bounds.t <= rt[-1])
    jj = np.clip(np.searchsorted(rt, bounds.t, side="right"), 1, rt.size - 1)
    near = ok & ((rt[jj] - rt[jj - 1]) <= gap)
    ref_at = np.interp(bounds.t, rt, ro)
    if reference_uncertainty is not None:
        u = np.full(bounds.t.shape, float(reference_uncertainty))
    elif "delay" in reference.extra:
        u = np.interp(bounds.t, rt, np.abs(reference.extra["delay"][order])) / 2
    else:
        u = np.zeros(bounds.t.shape)
    b = bounds.extra["bound"]
    err = ref_at - bounds.offset
    use = near & np.isfinite(err) & np.isfinite(b)
    inside = use & (np.abs(err) + u <= b)
    violated = use & (np.abs(err) - u > b)
    n = int(use.sum())
    excess = np.abs(err[use]) - b[use]
    return {
        "compared": n,
        "inside": int(inside.sum()),
        "violations": int(violated.sum()),
        "indeterminate": int(n - inside.sum() - violated.sum()),
        "violation_rate": float(violated.sum() / n) if n else float("nan"),
        "worst_excess": float(excess.max()) if n else float("nan"),
        "median_bound": float(np.median(b[use])) if n else float("nan"),
        "median_abs_error": float(np.median(np.abs(err[use]))) if n else float("nan"),
        "tightness": float(np.median(np.abs(err[use])) / np.median(b[use])) if n else float("nan"),
        "median_reference_uncertainty": float(np.median(u[use])) if n else float("nan"),
        "violation_times": bounds.t[violated].tolist()[:100],
    }


BOUND_MODELS = ("clockbound", "truetime", "chrony", "graham")


def compute_bound(
    series: TimeSeries,
    model: str = "clockbound",
    max_drift: Optional[float] = None,
    sync_error: Optional[float] = None,
    dispersion: float = 0.0,
    temperature: Optional[TimeSeries] = None,
    tempco: float = 0.0,
) -> TimeSeries:
    """Construct an advertised uncertainty window ``[earliest, latest]`` from a measurement or tracking series.

    Models:

    * ``"clockbound"``: local-clock centred bound ``|offset| + delay/2 + root_delay/2 + dispersion + root_dispersion``.
    * ``"chrony"``: local-clock centred bound from ``max_error`` (if present), else ``|offset| + |remaining_corr| + root_delay/2 + root_dispersion + dispersion``.
    * ``"truetime"``: offset-centred TrueTime-style ``epsilon = sync_error + max_drift * dt`` (default ``max_drift = 200 ppm``).
    * ``"graham"``: offset-centred drift-aware bound (default ``max_drift = 100 ppb``), optionally adding ``|tempco * (T - median(T))| * dt``.
    """
    if model not in BOUND_MODELS:
        raise ValueError(f"model must be one of {', '.join(BOUND_MODELS)}")
    s = series.sorted()
    n = len(s)
    if n == 0:
        raise ValueError("series is empty")
    ex = s.extra
    delay: np.ndarray = np.abs(np.asarray(ex.get("delay", np.zeros(n)), dtype=float))
    rdelay: np.ndarray = np.abs(np.asarray(ex.get("root_delay", np.zeros(n)), dtype=float))
    disp: np.ndarray = np.abs(np.asarray(ex.get("dispersion", np.zeros(n)), dtype=float)) + float(dispersion)
    rdisp: np.ndarray = np.abs(np.asarray(ex.get("root_dispersion", np.zeros(n)), dtype=float))
    dt = np.concatenate((np.array([0.0]), np.maximum(np.diff(s.t), 0.0)))
    centre: np.ndarray
    half: np.ndarray
    if model == "clockbound":
        centre = np.zeros(n, dtype=float)
        half = np.abs(s.offset) + delay / 2.0 + rdelay / 2.0 + disp + rdisp
    elif model == "chrony":
        centre = np.zeros(n, dtype=float)
        if "max_error" in ex and np.isfinite(ex["max_error"]).any():
            half = np.abs(np.asarray(ex["max_error"], dtype=float))
        else:
            rem = np.abs(np.asarray(ex.get("remaining_corr", np.zeros(n)), dtype=float))
            half = np.abs(s.offset) + rem + rdelay / 2.0 + rdisp + disp
    elif model == "truetime":
        drift_rate = 200e-6 if max_drift is None else float(max_drift)
        eps0: np.ndarray = (np.full(n, float(sync_error)) if sync_error is not None
                            else (delay / 2.0 + rdelay / 2.0 + disp + rdisp))
        centre = np.asarray(s.offset, dtype=float).copy()
        half = eps0 + drift_rate * dt
    else:  # graham
        drift_rate = 1e-7 if max_drift is None else float(max_drift)
        eps0 = np.full(n, float(sync_error)) if sync_error is not None else (delay / 2.0 + rdelay / 2.0 + disp + rdisp)
        drift_term: np.ndarray = drift_rate * dt
        if temperature is not None and len(temperature) >= 2 and tempco:
            ts = temperature.sorted()
            temp_vals = np.interp(s.t, ts.t, ts.offset)
            t_med = float(np.median(temp_vals))
            drift_term = drift_term + np.abs(float(tempco) * (temp_vals - t_med)) * dt
        centre = np.asarray(s.offset, dtype=float).copy()
        half = eps0 + drift_term
    return TimeSeries(
        s.t,
        centre,
        name=f"{s.name} ({model} bound)",
        source_format="bounds",
        extra={"bound": half},  # NaN where a term is unknown: validate() skips it (0 would be a false violation)
        meta={"bound_model": model},
    )


def evaluate_bounds(
    series: TimeSeries,
    reference: TimeSeries,
    models: tuple = ("clockbound", "truetime", "chrony"),
    max_gap: Optional[float] = None,
    reference_uncertainty: Optional[float] = None,
    **kw,
) -> Dict[str, Dict[str, object]]:
    """Score multiple uncertainty-bound models on ``series`` against ``reference``."""
    return {
        m: validate(
            compute_bound(series, model=m, **kw),
            reference,
            max_gap=max_gap,
            reference_uncertainty=reference_uncertainty,
        )
        for m in models
    }
