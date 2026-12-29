# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Khronos (RFC 9523): a secure time sampling scheme over a large server pool.

Khronos runs beside an NTPv4 client. Every Khronos poll interval (about ten
NTP polls) it queries ``m`` servers chosen at random from a pool of ``n``,
discards the lowest and the highest third of their offsets, and checks two
conditions on what remains (RFC 9523 section 3.2):

1. the remaining offsets lie within ``2w`` of each other, and
2. their average is within ``ERR + 2w`` of the Khronos inter-poll offset
   ``tk`` (how far the clock moved since the last Khronos poll).

If both hold, the average is the *Khronos time offset*. If not, it samples a
new random subset, up to ``K`` times; then it enters *panic mode*, queries
the whole pool and averages its middle third. A Khronos offset beyond ``H``
means a time-shifting attack: the user is warned and Khronos, not NTPv4,
steers the clock.

This module has

:func:`khronos_round`
    one Khronos poll over a pool of offsets (one per server, ``None`` for a
    server that did not answer), with the RFC's parameters;
:func:`khronos_combine` and :func:`khronos_guard`
    multi-server estimators for the bench and for logs of many servers:
    the Khronos offsets alone (``khronos``) and the deployment RFC 9523
    describes, NTPv4 selection on a few servers with Khronos taking over when
    the two disagree by more than ``H`` (``khronos-guard``);
:func:`capture_probability`
    the chance that one Khronos poll draws more than two-thirds malicious
    servers (the only case its trimming cannot bound, section 5.3);
:func:`interop_khronos`
    what Khronos would have chosen in each run of the open interop dataset.

Randomness: the RFC requires a cryptographically secure choice of servers.
``seed=None`` uses :class:`random.SystemRandom`; a seed gives reproducible
analyses and must not be used by a live client.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .series import TimeSeries

#: RFC 9523 section 3.3: servers per poll, pool size, w (s), K, H (s)
M = 15
N = 500
W = 25e-3
K = 3
H = 30e-3
#: upper bound on the client clock's error rate B (s/s) used for ERR = B x interval; RFC 9523 gives no
#: value, 100 ppm covers a disciplined clock and the worst crystals
B = 100e-6
#: Khronos polls once every this many NTP polls (RFC 9523 section 3)
EVERY = 10


@dataclass
class Round:
    """The outcome of one Khronos poll."""

    offset: Optional[float]
    mode: str  # "normal", "panic" or "none" (no server answered)
    resamples: int = 0
    queried: List[str] = field(default_factory=list)
    kept: List[str] = field(default_factory=list)
    spread: float = float("nan")

    def as_dict(self) -> Dict[str, Any]:
        return {"offset": self.offset, "mode": self.mode, "resamples": self.resamples, "queried": self.queried,
                "kept": self.kept, "spread": self.spread}


def trim(values: Sequence[float], frac: float = 1 / 3) -> np.ndarray:
    """Bi-sided trim: drop the lowest and the highest ``frac`` of the values (at least one value remains)."""
    v = np.sort(np.asarray(values, float))
    k = int(len(v) * frac)
    if len(v) - 2 * k < 1:
        k = (len(v) - 1) // 2
    return v[k: len(v) - k]


def _rng(seed):
    if isinstance(seed, random.Random):
        return seed
    return random.SystemRandom() if seed is None else random.Random(seed)


def _trimmed(names: Sequence[str], pool: Mapping[str, Optional[float]]):
    vals = {s: pool.get(s) for s in names}
    got = sorted((float(v), s) for s, v in vals.items() if v is not None and math.isfinite(float(v)))
    if not got:
        return [], np.array([]), 0
    k = int(len(got) * (1 / 3))
    if len(got) - 2 * k < 1:
        k = (len(got) - 1) // 2
    mid = got[k: len(got) - k]
    return [s for _, s in mid], np.array([v for v, _ in mid]), len(got)


def khronos_round(pool: Mapping[str, Optional[float]], m: int = M, w: float = W, k: int = K,
                  tk: Optional[float] = None, err: float = 0.0, seed: Any = None) -> Round:
    """One Khronos poll (RFC 9523 sections 3.2 and 6) over ``pool``: server name -> offset or ``None``.

    ``tk`` is the Khronos inter-poll offset (``None`` on the first poll: the
    second condition is then not checked) and ``err`` the bound ERR on the
    clock's error since the last poll. Servers that did not answer are
    filtered out; a subset with fewer than a third of ``m`` answers is
    resampled, as is one that fails a condition. After ``k`` resamplings the
    round enters panic mode over the whole pool.
    """
    names = sorted(pool)
    if not names:
        return Round(None, "none")
    rnd = _rng(seed)
    m = max(1, min(int(m), len(names)))
    counter = 0
    queried: List[str] = []
    while counter < k:
        queried = rnd.sample(names, m)
        res = _trimmed(queried, pool)
        if res[0] and res[2] >= m / 3:
            kept, vals, _ = res
            avg = float(np.mean(vals))
            spread = float(np.ptp(vals))
            if spread <= 2 * w and (tk is None or abs(avg - tk) < err + 2 * w):
                return Round(avg, "normal", counter, sorted(queried), kept, spread)
        counter += 1
    res = _trimmed(names, pool)
    if not res[0]:
        return Round(None, "none", counter, names)
    kept, vals, _ = res
    return Round(float(np.mean(vals)), "panic", counter, names, kept, float(np.ptp(vals)))


def capture_probability(n: int = N, bad: int = 0, m: int = M) -> float:
    """Probability that one Khronos poll queries more than two-thirds malicious servers.

    ``n`` servers in the pool, ``bad`` of them controlled by the attacker,
    ``m`` queried at random (hypergeometric). Below that fraction the trimmed
    average is bounded by honest samples (RFC 9523 section 5.3, scenario A);
    above it the attacker may move the result by more than ``w``.
    """
    if not 0 <= bad <= n or m < 1 or m > n:
        raise ValueError("need 0 <= bad <= n and 1 <= m <= n")
    need = math.floor(2 * m / 3) + 1
    total = math.comb(n, m)
    return float(sum(math.comb(bad, x) * math.comb(n - bad, m - x) for x in range(need, min(m, bad) + 1)) / total)


# ------------------------------------------------------------------ estimators
def _peer(s: TimeSeries, i: int) -> str:
    return str(s.meta.get("peer") or s.name or f"server{i}")


def _skip_gap(raw: Sequence[TimeSeries], te: float, stale: float, t0: float, poll: float) -> float:
    """``te`` if some server has a sample within ``stale`` before it, else the first later poll epoch
    at or after the next sample of any server (``inf`` when there is none).

    Epochs with no sample yield no Khronos offset; skipping them keeps the cost proportional to the
    samples, not to the time span (logs far apart in time would otherwise loop over every empty poll).
    """
    nxt = math.inf
    for s in raw:
        j = int(np.searchsorted(s.t, te, side="right"))
        if j > 0 and te - s.t[j - 1] <= stale:
            return te
        if j < len(s):
            nxt = min(nxt, float(s.t[j]))
    if not math.isfinite(nxt):
        return math.inf
    return t0 + poll * math.ceil((nxt - t0) / poll)


def khronos_combine(series_list: Sequence[TimeSeries], m: int = M, w: float = W, k: int = K, h: float = H,
                    max_rate: float = B, every: int = EVERY, interval: Optional[float] = None,
                    seed: Any = 0) -> TimeSeries:
    """Khronos offsets over several servers: one Khronos poll every ``every`` NTP polls.

    In normal operation each server contributes its latest raw sample (no
    clock filter, as RFC 9523 says). After a poll whose offset exceeded ``h``
    (an attack indicated) the next polls use each server's RFC 5905 clock
    filter output, as the RFC prescribes under attack. The output's ``extra``
    has ``mode`` (0 normal, 1 panic), ``resamples`` and ``alarm`` (1 when
    ``|offset| > h``) per poll; ``meta["alarms"]`` lists the alarm times.

    ``tk`` is the previous Khronos offset (this estimator does not steer a
    clock) and ERR is ``max_rate`` times the time since that poll.
    """
    from .estimators import _at, _clock_filter

    if not series_list:
        raise ValueError("khronos: no servers")
    raw = [s.sorted() for s in series_list]
    names = [_peer(s, i) for i, s in enumerate(raw)]
    if len(set(names)) < len(names):
        names = [f"{n}#{i}" for i, n in enumerate(names)]
    poll = interval
    if poll is None:
        polls = [float(np.median(np.diff(s.t))) for s in raw if len(s) > 1]
        poll = (float(np.median(polls)) if polls else 64.0) * max(1, int(every))
    t0 = min(float(s.t[0]) for s in raw if len(s))
    t1 = max(float(s.t[-1]) for s in raw if len(s))
    stale = 4 * poll / max(1, int(every))
    filt: Optional[List[np.ndarray]] = None
    rnd = _rng(seed)
    out_t, out_x, mode, nres, alarm = [], [], [], [], []
    tk: Optional[float] = None
    t_prev: Optional[float] = None
    attacked = False
    te = t0 + poll
    while te <= t1 + 1e-9:
        nxt = _skip_gap(raw, te, stale, t0, poll)
        if nxt != te:
            te = nxt
            continue
        pool: Dict[str, Optional[float]] = {}
        if attacked:
            if filt is None:
                filt = [_clock_filter(s) for s in raw]
            for nm, f in zip(names, filt):
                got = _at(f, te, stale)
                pool[nm] = got[0] if got is not None else None
        else:
            for nm, s in zip(names, raw):
                i = int(np.searchsorted(s.t, te, side="right")) - 1
                pool[nm] = float(s.offset[i]) if i >= 0 and te - s.t[i] <= stale and np.isfinite(s.offset[i]) else None
        err = max_rate * (te - t_prev) if t_prev is not None else 0.0
        r = khronos_round(pool, m=m, w=w, k=k, tk=tk, err=err, seed=rnd)
        if r.offset is not None:
            out_t.append(te)
            out_x.append(r.offset)
            mode.append(1.0 if r.mode == "panic" else 0.0)
            nres.append(float(r.resamples))
            attacked = abs(r.offset) > h
            alarm.append(1.0 if attacked else 0.0)
            tk, t_prev = r.offset, te
        te += poll
    ref = raw[0]
    return TimeSeries(np.array(out_t), np.array(out_x), name="khronos", source_format=ref.source_format,
                      extra={"mode": np.array(mode), "resamples": np.array(nres), "alarm": np.array(alarm)},
                      meta={"estimator": "khronos", "servers": len(raw), "m": m, "w": w, "K": k, "H": h,
                            "interval": poll, "alarms": [t for t, a in zip(out_t, alarm) if a]})


def khronos_guard(series_list: Sequence[TimeSeries], ntp_servers: int = 4, m: int = M, w: float = W, k: int = K,
                  h: float = H, max_rate: float = B, every: int = EVERY, seed: Any = 0) -> TimeSeries:
    """NTPv4 guarded by Khronos, the deployment RFC 9523 section 5.2 describes.

    NTPv4 (:func:`ntpstats.estimators.rfc5905_combine`) runs on the first
    ``ntp_servers`` servers, as a client configured with a few servers does;
    Khronos polls the whole list. While the Khronos offset and NTPv4's agree
    within ``h``, NTPv4's estimate is used; when they differ by more, an
    attack is indicated and the Khronos offset is used until they agree
    again. ``extra["khronos"]`` is 1 where Khronos is in control;
    ``meta["alarms"]`` lists when it took over.
    """
    from .estimators import _at, _clock_filter, rfc5905_combine

    if not series_list:
        raise ValueError("khronos: no servers")
    raw = [s.sorted() for s in series_list]
    names = [_peer(s, i) for i, s in enumerate(raw)]
    if len(set(names)) < len(names):
        names = [f"{n}#{i}" for i, n in enumerate(names)]
    ntp = rfc5905_combine(list(raw[: max(1, ntp_servers)]))
    polls = [float(np.median(np.diff(s.t))) for s in raw if len(s) > 1]
    poll = (float(np.median(polls)) if polls else 64.0) * max(1, int(every))
    t0 = min(float(s.t[0]) for s in raw if len(s))
    t1 = max(float(s.t[-1]) for s in raw if len(s))
    stale = 4 * poll / max(1, int(every))
    filt: Optional[List[np.ndarray]] = None
    rnd = _rng(seed)
    kh_t: List[float] = []
    kh_x: List[float] = []
    tk: Optional[float] = None
    t_prev: Optional[float] = None
    attacked = False
    te = t0 + poll
    while te <= t1 + 1e-9:
        nxt = _skip_gap(raw, te, stale, t0, poll)
        if nxt != te:
            te = nxt
            continue
        pool: Dict[str, Optional[float]] = {}
        if attacked:
            if filt is None:
                filt = [_clock_filter(s) for s in raw]
            for nm, f in zip(names, filt):
                got = _at(f, te, stale)
                pool[nm] = got[0] if got is not None else None
        else:
            for nm, s in zip(names, raw):
                i = int(np.searchsorted(s.t, te, side="right")) - 1
                pool[nm] = float(s.offset[i]) if i >= 0 and te - s.t[i] <= stale and np.isfinite(s.offset[i]) else None
        err = max_rate * (te - t_prev) if t_prev is not None else 0.0
        r = khronos_round(pool, m=m, w=w, k=k, tk=tk, err=err, seed=rnd)
        if r.offset is not None:
            kh_t.append(te)
            kh_x.append(r.offset)
            ni = int(np.searchsorted(ntp.t, te, side="right")) - 1
            attacked = bool(ni >= 0 and abs(float(ntp.offset[ni]) - r.offset) > h)
            tk, t_prev = r.offset, te
        te += poll
    if not kh_t:
        return TimeSeries(ntp.t, ntp.offset, name="khronos-guard", meta={"estimator": "khronos-guard", "alarms": []},
                          extra={"khronos": np.zeros(len(ntp))})
    kh_ta = np.array(kh_t)
    kh_xa = np.array(kh_x)
    idx = np.searchsorted(kh_ta, ntp.t, side="right") - 1
    have = idx >= 0
    j = np.clip(idx, 0, None)
    # Between Khronos polls the Khronos offset is carried forward with the clock frequency it implies
    # (least squares over its last four polls), not with NTPv4's estimate, which may be the attacked one.
    # Before the second Khronos poll, seed freq[0] from the median raw server slope over t <= kh_ta[0]
    # (immune to clock-filter startup lag and clamped to +-500 ppm) so high-drift clocks do not falsely
    # alarm during the second interval.
    freq = np.zeros(len(kh_ta))
    pre_slopes: List[float] = []
    for s in raw:
        m_pre = s.t <= kh_ta[0]
        if m_pre.sum() >= 4 and np.ptp(s.t[m_pre]) > 0:
            pre_slopes.append(float(np.polyfit(s.t[m_pre] - kh_ta[0], s.offset[m_pre], 1)[0]))
    if pre_slopes:
        freq[0] = float(np.clip(float(np.median(pre_slopes)), -500e-6, 500e-6))
    for i in range(1, len(kh_ta)):
        a = max(0, i - 3)
        freq[i] = np.polyfit(kh_ta[a: i + 1] - kh_ta[i], kh_xa[a: i + 1], 1)[0]
    kx = np.where(have, kh_xa[j] + freq[j] * (ntp.t - kh_ta[j]), np.nan)
    # Khronos monitors NTPv4's clock constantly (RFC 9523 section 5.2) and takes over beyond H.
    take = have & (np.abs(ntp.offset - kx) > h)
    out = np.where(take, kx, ntp.offset)
    starts = [float(t) for t, a, b in zip(ntp.t[1:], take[:-1], take[1:]) if b and not a]
    if take.size and take[0]:
        starts.insert(0, float(ntp.t[0]))
    return TimeSeries(ntp.t, out, name="khronos-guard", source_format=ntp.source_format,
                      extra={"khronos": take.astype(float)},
                      meta={"estimator": "khronos-guard", "ntp_servers": ntp_servers, "servers": len(series_list),
                            "alarms": starts, "khronos_share": float(take.mean()) if take.size else 0.0})


# ------------------------------------------------------------------ closed-loop guard
#: RFC 5905's watch interval before the startup frequency measurement (s)
FSET_WATCH = 900.0


def khronos_closed(series_list: Sequence[TimeSeries], ntp_servers: int = 4, m: int = M, w: float = W, k: int = K,
                   h: float = H, max_rate: float = B, every: int = EVERY, seed: Any = 0) -> TimeSeries:
    """Closed-loop NTPv4 guarded by Khronos (RFC 9523 section 5.2).

    Unlike the open-loop :func:`khronos_guard`, this model steers a local clock
    ``(c, freq)`` with the combined residuals so that honest residuals stay near
    zero even on high-drift clocks. Every ``every`` polls, Khronos samples ``m``
    servers from the full pool (switching to RFC 5905 clock-filtered residuals
    while under attack) and takes over steering whenever ``|kh_res| > h`` or
    ``|ntp_res - kh_res| > h``.
    """
    from collections import deque

    from .estimators import _cluster, _intersect

    if not series_list:
        raise ValueError("khronos: no servers")
    raw = [s.sorted() for s in series_list]
    names = [_peer(s, i) for i, s in enumerate(raw)]
    if len(set(names)) < len(names):
        names = [f"{n}#{i}" for i, n in enumerate(names)]
    n_ntp = max(1, min(int(ntp_servers), len(raw)))
    delays = [np.asarray(s.extra.get("delay", np.zeros(len(s))), dtype=float) for s in raw]
    polls = [float(np.median(np.diff(s.t))) for s in raw if len(s) > 1]
    base_poll = float(np.median(polls)) if polls else 64.0
    kh_interval = base_poll * max(1, int(every))
    stale = 4.0 * base_poll

    epochs = np.unique(np.concatenate([s.t for s in raw[:n_ntp] if len(s)]))
    if epochs.size == 0:
        return TimeSeries(np.array([]), np.array([]), name="khronos-closed",
                          meta={"estimator": "khronos-closed", "alarms": []})

    rnd = _rng(seed)
    # Per-server 8-stage clock-filter histories of raw samples (t_sample, measured offset, delay). A
    # residual is formed at use, against the clock as it is then: one formed at ingest would go stale as
    # soon as the clock is steered, and steering on it again would apply the same correction twice.
    rings: List[deque] = [deque(maxlen=8) for _ in raw]
    raw_ptrs = [0] * len(raw)
    last_raw: List[Optional[Tuple[float, float]]] = [None] * len(raw)  # (t_sample, measured offset)

    c = 0.0
    freq = 0.0
    freq_safe = 0.0
    last_t = float(epochs[0])
    last_ctrl_t = last_t
    next_kh = last_t + kh_interval
    tk: Optional[float] = None
    t_prev_kh: Optional[float] = None
    in_attack = False
    est = np.empty(epochs.size, dtype=float)
    take = np.zeros(epochs.size, dtype=bool)
    alarms: List[float] = []
    kh_res: Optional[float] = None
    kh_t_last: Optional[float] = None
    stepped = False
    kp, ki = 0.3, 0.015  # retuned once residuals stopped being applied twice (see the ring comment)
    first_t: Optional[float] = None
    freq_set = False

    def ingest(te: float) -> None:
        for j, s in enumerate(raw):
            p = raw_ptrs[j]
            while p < len(s) and s.t[p] <= te + 1e-9:
                ts = float(s.t[p])
                d_val = float(delays[j][p]) if np.isfinite(delays[j][p]) else 0.0
                rings[j].append((ts, float(s.offset[p]), d_val))
                last_raw[j] = (ts, float(s.offset[p]))
                p += 1
            raw_ptrs[j] = p

    def resid(meas: float, ts: float, te: float) -> float:
        """A sample's residual against the clock now, propagated back to its time."""
        return meas - (c - freq * (te - ts))

    def best_filt(j: int, te: float) -> Optional[Tuple[float, float, float]]:
        ring = rings[j]
        if not ring or te - ring[-1][0] > stale:
            return None
        ordered = sorted(ring, key=lambda x: (x[2], -x[0]))
        res_o = [resid(x[1], x[0], te) for x in ordered]
        r_b = res_o[0]
        jit = math.sqrt(sum((x - r_b) ** 2 for x in res_o) / max(len(res_o) - 1, 1)) if len(res_o) > 1 else 0.0
        return r_b, ordered[0][2], jit

    for idx_e, te_val in enumerate(epochs):
        te = float(te_val)
        dt = te - last_t
        if idx_e > 0:
            c += freq * dt
        last_t = te
        ingest(te)

        # NTPv4 combined residual on the first n_ntp servers.
        cands = []
        for j in range(n_ntp):
            bf = best_filt(j, te)
            if bf is not None:
                r_b, d_b, jit = bf
                cands.append((r_b, d_b / 2.0 + 1e-3 + jit, jit))
        ntp_res: Optional[float] = None
        if cands:
            chimers = _intersect(cands, 1)
            if chimers:
                surv = _cluster(chimers, 3)
                wt = np.array([1.0 / max(sc[1], 1e-12) for sc in surv])
                ntp_res = float(np.sum(wt * np.array([sc[0] for sc in surv])) / wt.sum())

        # Periodic Khronos poll over the full pool.
        was_attack = in_attack
        if te >= next_kh - 1e-9:
            pool: Dict[str, Optional[float]] = {}
            for j, nm in enumerate(names):
                if in_attack:
                    bf = best_filt(j, te)
                    pool[nm] = bf[0] if bf is not None else None
                else:
                    lr = last_raw[j]
                    pool[nm] = resid(lr[1], lr[0], te) if (lr is not None and te - lr[0] <= stale
                                                           and math.isfinite(lr[1])) else None
            err = max_rate * (te - t_prev_kh) if t_prev_kh is not None else 0.0
            rnd_res = khronos_round(pool, m=m, w=w, k=k, tk=tk, err=err, seed=rnd)
            if rnd_res.offset is not None:
                kh_res = rnd_res.offset
                kh_t_last = te
                tk = rnd_res.offset
                t_prev_kh = te
                disagree = ntp_res is not None and abs(ntp_res - kh_res) > h
                # Khronos runs beside a synchronised NTPv4 client (RFC 9523 s5.2): until NTPv4 has set its
                # frequency, a large Khronos offset is the clock still converging, not an attack, so only a
                # disagreement between the two counts then.
                in_attack = bool(disagree or (freq_set and abs(kh_res) > h))
                if in_attack and not was_attack:
                    alarms.append(te)
                elif not in_attack:
                    freq_safe = freq
            next_kh = te + kh_interval

        # Choose steering residual: Khronos during attack, NTPv4 otherwise.
        if in_attack and kh_res is not None and kh_t_last == te:
            res: Optional[float] = kh_res
        elif in_attack:
            res = None
        elif idx_e > 0 and te - last_ctrl_t < base_poll * 0.5:
            res = None
        else:
            res = ntp_res

        if res is not None:
            if not stepped and abs(res) > 0.128:
                c += res
                stepped = True
            elif first_t is None:  # first update: set the phase (RFC 5905 NSET)
                c += res
                first_t = te
            elif not freq_set and not in_attack and te - first_t >= FSET_WATCH:
                # RFC 5905 FSET: after the watch interval, measure the frequency directly from the residual
                # accumulated since the first update, rather than wait for the PI loop to integrate it
                freq = float(np.clip(freq + res / (te - first_t), -500e-6, 500e-6))
                freq_safe = freq
                c += res
                freq_set = True
            elif in_attack and kh_t_last == te:
                if not was_attack:
                    freq = freq_safe  # discard any frequency pull caused by NTPv4 before takeover
                    c += res
                else:
                    freq = float(np.clip(freq + ki * res / kh_interval, -500e-6, 500e-6))
                    c += 0.8 * res
            else:
                dt_eff = max(te - last_ctrl_t, base_poll)
                freq = float(np.clip(freq + ki * res / dt_eff, -500e-6, 500e-6))
                c += kp * res
            last_ctrl_t = te
            if in_attack and kh_t_last == te:
                tk = 0.0  # residual removed relative to steered clock
        est[idx_e] = c
        take[idx_e] = in_attack

    return TimeSeries(
        epochs,
        est,
        name="khronos-closed",
        source_format=raw[0].source_format,
        extra={"khronos": take.astype(float)},
        meta={
            "estimator": "khronos-closed",
            "ntp_servers": n_ntp,
            "servers": len(raw),
            "alarms": alarms,
            "khronos_share": float(take.mean()) if take.size else 0.0,
            "frequency": freq,
        },
    )


# ------------------------------------------------------------------ interop dataset
def interop_khronos(lines: Sequence[str], m: int = M, w: float = W, k: int = K, h: float = H,
                    seed: Any = 0, tests: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """What Khronos would have chosen in each run of the interop dataset.

    The pool of a run is every server probed with an NTP-family test (by
    default those of :data:`ntpstats.research.CONSENSUS_TESTS`), one offset
    per server (the median of its successful probes; ``None`` if all
    failed). Each row has the run, the pool size and answering servers, the
    Khronos offset and mode, the median of the pool for comparison, the
    servers more than ``w`` from the Khronos offset (``outliers``), the
    number of malicious servers the poll would have tolerated (fewer than
    two-thirds of those queried, RFC 9523 section 5.3) and ``alarm`` when
    ``|offset| > h``. Offsets are server - runner clock; the runners keep
    their clocks synchronised, so an alarm means the runner's clock or most
    servers were off.
    """
    from .research import CONSENSUS_TESTS

    tests = tuple(tests or CONSENSUS_TESTS)
    runs: Dict[str, Dict[str, List[Optional[float]]]] = {}
    for ln in lines:
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        rec = json.loads(ln)
        if "schema" not in rec or rec.get("test") not in tests or not rec.get("run"):
            continue
        srv = str(rec.get("server", ""))
        vals = runs.setdefault(rec["run"], {}).setdefault(srv, [])
        vals.append(float(rec["offset"]) if rec.get("ok") and rec.get("offset") is not None else None)
    rnd = _rng(seed)
    out = []
    for run in sorted(runs):
        pool: Dict[str, Optional[float]] = {}
        for srv, vs in runs[run].items():
            good = [v for v in vs if v is not None]
            pool[srv] = float(np.median(good)) if good else None
        r = khronos_round(pool, m=m, w=w, k=k, seed=rnd)
        answered = {s: v for s, v in pool.items() if v is not None}
        q = len(r.queried)
        row: Dict[str, Any] = {"run": run, "pool": len(pool), "answered": len(answered), **r.as_dict(),
                               "median": float(np.median(list(answered.values()))) if answered else None,
                               "tolerates": max(0, math.ceil(2 * q / 3) - 1) if q else 0,
                               "outliers": sorted(s for s, v in answered.items()
                                                  if r.offset is not None and abs(v - r.offset) > w),
                               "alarm": bool(r.offset is not None and abs(r.offset) > h)}
        out.append(row)
    return out
