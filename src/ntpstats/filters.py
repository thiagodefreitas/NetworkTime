# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Clock-state estimation from noisy offset measurements.

Replaces the four ad-hoc Kalman variants of the 2012 prototype (which
assumed a fixed 32 s poll, mixed filtered output back into the raw
timestamps and never modelled the time step) with one standard two-state
(phase, frequency) Kalman filter supporting irregular sampling, plus an
optional Rauch-Tung-Striebel smoother for offline analysis.

State model (continuous-time random-walk FM + white FM clock)::

    x_k   = [phase (s), frequency (s/s)]
    x_k+1 = F(dt) x_k + w,  F = [[1, dt], [0, 1]]
    Q(dt) = q_phase * [[dt, 0], [0, 0]]
          + q_freq  * [[dt^3/3, dt^2/2], [dt^2/2, dt]]
    z_k   = phase + v,  v ~ N(0, r)

``q_phase`` (s^2/s) is the white-FM diffusion and ``q_freq`` (1/s) the
random-walk-FM diffusion; they relate to the Allan variance by
``AVAR(tau) ~= q_phase/tau + q_freq*tau/3``. :func:`fit_noise` estimates
them (and ``r``) from an OADEV curve so the filter can be tuned from data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from .series import TimeSeries


@dataclass
class KalmanResult:
    t: np.ndarray
    phase: np.ndarray  # filtered (or smoothed) offset, s
    freq: np.ndarray  # frequency offset, s/s
    phase_sd: np.ndarray
    freq_sd: np.ndarray
    innovation: np.ndarray
    r: float
    q_phase: float
    q_freq: float
    smoothed: bool


#: the online filter's last noise refit is on this many samples (then the parameters stay fixed)
CAUSAL_FIT = 180
#: (r, q_phase, q_freq) before the first refit: loose process noise, so the filter follows the data
_WARMUP_NOISE = (1e-12, 1e-6, 1e-12)


def fit_noise(series: TimeSeries):
    """Rough (r, q_phase, q_freq) from the series' OADEV.

    Least-squares fit of ``AVAR(tau) = 3 r / tau^2 + q_phase / tau + q_freq tau / 3``
    (white PM + white FM + RW FM) on the octave-spaced OADEV, with
    non-negative coefficients.
    """
    from .stability import series_stability

    (res,) = series_stability(series, kinds=("oadev",), ci=None)
    ok = np.isfinite(res.dev) & (res.dev > 0)
    tau = res.taus[ok]
    avar = res.dev[ok] ** 2
    if tau.size >= 2:
        A = np.column_stack([3 / tau ** 2, 1 / tau, tau / 3])
        # Relative least squares. Weighting each point by its EDF was tried: the online filter got 28-45 %
        # worse on the internet preset, 4-18 % better on lan, unchanged on congested and route-change.
        w = 1 / avar
        coef = _nnls(A * w[:, None], avar * w)
        r, qp, qf = (max(float(c), 0.0) for c in coef)
    else:  # constant or degenerate data: fall back to tiny, positive defaults
        r, qp, qf = 0.0, 0.0, 0.0
    # keep things strictly positive for numerical stability
    scale = float(np.median(np.abs(np.diff(series.offset)))) or 1e-6
    return max(r, (1e-3 * scale) ** 2), max(qp, 1e-30), max(qf, 1e-40)


def _nnls(A, b, iters=200):
    """Tiny projected-gradient NNLS (avoids a SciPy dependency)."""
    x = np.maximum(np.linalg.lstsq(A, b, rcond=None)[0], 0)
    L = np.linalg.norm(A, 2) ** 2
    for _ in range(iters):
        x = np.maximum(x - (A.T @ (A @ x - b)) / L, 0)
    return x


def _causal_delay_excess(delay: np.ndarray, window: int = 128) -> np.ndarray:
    """Causal queueing delay excess: ``delay[k] - nanmin(delay[max(0, k-w+1):k+1])``."""
    d = np.asarray(delay, dtype=float)
    out = np.zeros(d.size, dtype=float)
    w = max(1, int(window))
    for k in range(d.size):
        if not np.isfinite(d[k]):
            continue
        seg = d[max(0, k + 1 - w): k + 1]
        out[k] = d[k] - float(np.nanmin(seg))
    return out


def kalman(
    series: TimeSeries,
    r: Optional[float] = None,
    q_phase: Optional[float] = None,
    q_freq: Optional[float] = None,
    smooth: bool = False,
    gate: Optional[float] = 5.0,
    delay_weighting: bool = True,
    delay_window: int = 128,
) -> KalmanResult:
    """Run the two-state Kalman filter over ``series``.

    Parameters default to :func:`fit_noise` estimates: with ``smooth=False``
    refitted on the samples seen so far every 8 samples up to 180, so the
    online filter is strictly causal (its output at sample k depends on
    samples 0..k only); with ``smooth=True`` fitted on the full series. ``gate`` rejects isolated measurements
    whose normalised innovation exceeds ``gate`` sigmas (popcorn spikes from
    queueing delay); after three consecutive rejections the filter re-locks
    to the new level so a step or route change cannot lock it out. ``None``
    disables gating. With ``smooth=True`` an RTS backward pass gives the
    offline optimum.

    If the series has a ``delay`` column and ``delay_weighting`` is true,
    each measurement's variance is inflated by ``((delay - min_delay)/2)^2``,
    the square of the worst-case error its queueing could cause, so
    low-delay samples dominate (a soft version of NTP's clock filter). When
    ``smooth=False`` the minimum delay is taken over a causal sliding window
    of ``delay_window`` samples.
    """
    s = series.sorted()
    n = len(s)
    if n < 3:
        raise ValueError("need at least 3 samples")
    t, z = s.t, s.offset
    # Noise parameters per sample. Offline (smooth=True): one fit on the whole series. Online: refits on
    # the samples already seen only, every 8 samples up to 180, so the output at k depends on z[0..k]
    # alone (strictly causal; before k = 8 loose defaults make it follow the data).
    if r is None or q_phase is None or q_freq is None:
        if smooth:
            fits = [(0, fit_noise(s))]
        else:
            fits = [(0, _WARMUP_NOISE)]
            for b in (*range(8, CAUSAL_FIT + 1, 8), CAUSAL_FIT):
                if b < n:
                    fits.append((b, fit_noise(s.select(np.arange(b)))))
        given = (r, q_phase, q_freq)
        par = np.empty((n, 3))
        for i, (b, f) in enumerate(fits):
            end = fits[i + 1][0] if i + 1 < len(fits) else n
            par[b:end] = [g if g is not None else v for g, v in zip(given, f)]
        r_k, qp_k, qf_k = par[:, 0], par[:, 1], par[:, 2]
        r = float(r_k[-1])
    else:
        r_k, qp_k, qf_k = np.full(n, float(r)), np.full(n, float(q_phase)), np.full(n, float(q_freq))
        r = float(r)
    q_phase, q_freq = float(qp_k[-1]), float(qf_k[-1])
    xf = np.zeros((n, 2))
    Pf = np.zeros((n, 2, 2))
    xp_all = np.zeros((n, 2))
    Pp_all = np.zeros((n, 2, 2))
    Fs = np.zeros((n, 2, 2))
    innov = np.full(n, np.nan)

    if smooth:  # offline: the initial state may use the whole series
        slope = (z[min(n - 1, 10)] - z[0]) / max(t[min(n - 1, 10)] - t[0], 1e-9)
        x = np.array([z[0], slope])
        P = np.diag([r * 10, (np.std(np.diff(z)) / max(np.median(np.diff(t)), 1e-9)) ** 2 + 1e-18])
    else:  # online: start at the first measurement, frequency unknown (up to ~500 ppm)
        x = np.array([z[0], 0.0])
        P = np.diag([max(r_k[0] * 10, 1e-12), (500e-6) ** 2])
    H = np.array([1.0, 0.0])
    rk = r_k.copy()
    if delay_weighting and "delay" in s.extra and np.isfinite(s.extra["delay"]).any():
        if smooth:
            q = s.extra["delay"] - np.nanmin(s.extra["delay"])
            rk = rk + np.where(np.isfinite(q), (q / 2) ** 2, 0.0)
        else:
            q = _causal_delay_excess(s.extra["delay"], delay_window)
            rk = rk + (q / 2) ** 2
    rej = 0
    eye2 = np.eye(2)
    for k in range(n):
        if k > 0:
            dt = t[k] - t[k - 1]
            F = np.array([[1.0, dt], [0.0, 1.0]])
            Q = qp_k[k] * np.array([[dt, 0.0], [0.0, 0.0]]) + qf_k[k] * np.array(
                [[dt ** 3 / 3, dt ** 2 / 2], [dt ** 2 / 2, dt]]
            )
            x = F @ x
            P = F @ P @ F.T + Q
            Fs[k] = F
        xp_all[k], Pp_all[k] = x, P
        S = H @ P @ H + rk[k]
        e = z[k] - H @ x
        innov[k] = e
        if gate is None or k < 3 or abs(e) <= gate * np.sqrt(S):
            rej = 0
            K = P @ H / S
            x = x + K * e
            i_kh = eye2 - np.outer(K, H)
            P = i_kh @ P @ i_kh.T + rk[k] * np.outer(K, K)
            P = 0.5 * (P + P.T)
        else:
            rej += 1
            if rej >= 3:
                x = np.array([z[k], x[1]])
                P = P.copy()
                P[0, 0] = max(P[0, 0], e * e, rk[k])
                rej = 0
        xf[k], Pf[k] = x, P

    if smooth:
        xs, Ps = xf.copy(), Pf.copy()
        for k in range(n - 2, -1, -1):
            C = Pf[k] @ Fs[k + 1].T @ np.linalg.pinv(Pp_all[k + 1])
            xs[k] = xf[k] + C @ (xs[k + 1] - xp_all[k + 1])
            Ps[k] = Pf[k] + C @ (Ps[k + 1] - Pp_all[k + 1]) @ C.T
        xf, Pf = xs, Ps

    return KalmanResult(
        t=t,
        phase=xf[:, 0],
        freq=xf[:, 1],
        phase_sd=np.sqrt(np.maximum(Pf[:, 0, 0], 0)),
        freq_sd=np.sqrt(np.maximum(Pf[:, 1, 1], 0)),
        innovation=innov,
        r=float(r),
        q_phase=float(q_phase),
        q_freq=float(q_freq),
        smoothed=smooth,
    )


def kalman_series(series: TimeSeries, **kw) -> TimeSeries:
    """Return a new :class:`TimeSeries` holding the filtered offset."""
    res = kalman(series, **kw)
    return TimeSeries(
        t=res.t,
        offset=res.phase,
        name=f"{series.name} ({'RTS smoothed' if res.smoothed else 'Kalman'})",
        source_format=series.source_format,
        extra={"frequency_ppm": res.freq * 1e6, "phase_sd": res.phase_sd},
        meta={"r": res.r, "q_phase": res.q_phase, "q_freq": res.q_freq, "derived_from": series.name},
    )
