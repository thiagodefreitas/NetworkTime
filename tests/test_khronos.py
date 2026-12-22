import glob
import json
import math
import subprocess
import sys
from dataclasses import replace

import numpy as np
import pytest

from ntpstats import estimators
from ntpstats.bench import score
from ntpstats.khronos import capture_probability, interop_khronos, khronos_combine, khronos_guard, khronos_round, trim
from ntpstats.simulate import PRESETS, simulate_multi


def test_trim_drops_both_thirds():
    assert list(trim([5, 1, 4, 2, 3, 6])) == [3, 4]
    assert list(trim([1.0])) == [1.0]
    assert list(trim([1.0, 2.0])) == [1.0, 2.0]


def test_round_normal_mode_trims_minority_of_liars():
    pool = {f"h{i}": 1e-3 * (i % 3) for i in range(10)}
    pool.update({f"evil{i}": 0.5 for i in range(4)})  # fewer than a third of 14
    r = khronos_round(pool, m=14, seed=1)
    assert r.mode == "normal" and r.resamples == 0
    assert abs(r.offset) < 2e-3
    assert not any(s.startswith("evil") for s in r.kept)


def test_round_resamples_then_panics():
    # Two clusters 1 s apart: the middle third always spans both, so condition 1 fails every time.
    pool = {f"a{i}": 0.0 for i in range(6)}
    pool.update({f"b{i}": 1.0 for i in range(6)})
    r = khronos_round(pool, m=12, k=3, seed=1)
    assert r.mode == "panic" and r.resamples == 3
    assert r.offset == pytest.approx(0.5)


def test_round_second_condition_uses_tk_and_err():
    pool = {f"s{i}": 0.1 for i in range(9)}
    assert khronos_round(pool, m=9, tk=0.1, seed=1).mode == "normal"
    assert khronos_round(pool, m=9, tk=0.0, err=0.0, seed=1).mode == "panic"  # 100 ms from tk > ERR + 2w
    assert khronos_round(pool, m=9, tk=0.0, err=0.06, seed=1).mode == "normal"


def test_round_filters_non_responders_and_handles_empty():
    pool = {"a": None, "b": None, "c": 0.01, "d": float("nan")}
    r = khronos_round(pool, m=4, seed=1)
    assert r.offset == pytest.approx(0.01)
    assert khronos_round({}, seed=1).mode == "none"
    assert khronos_round({"a": None}, seed=1).mode == "none"


def test_round_default_randomness_is_system_random():
    pool = {f"s{i}": 0.0 for i in range(30)}
    assert khronos_round(pool, m=15).offset == 0.0  # seed=None: random.SystemRandom


def test_capture_probability_matches_rfc_order_of_magnitude():
    # RFC 9523 s5.2: n=500, m=15, one-seventh malicious: shifting takes years of polls.
    p = capture_probability(500, 500 // 7, 15)
    assert 0 < p < 1e-6
    assert capture_probability(500, 0, 15) == 0.0
    assert capture_probability(15, 15, 15) == 1.0
    assert capture_probability(500, 250, 15) > p
    # exact hypergeometric tail
    want = sum(math.comb(5, x) * math.comb(5, 6 - x) for x in range(5, 6)) / math.comb(10, 6)
    assert capture_probability(10, 5, 6) == pytest.approx(want)
    with pytest.raises(ValueError):
        capture_probability(10, 11, 5)


def test_estimators_registered():
    av = estimators.available()
    assert av["khronos"].multi and av["khronos-guard"].multi


def test_pool_attack_khronos_resists_where_ntp_on_four_follows():
    meas, truth = simulate_multi(replace(PRESETS["pool-attack"], seed=1, duration=12 * 3600))
    assert len(meas) == 24  # larger than M=15 so Khronos samples random subsets
    ntp4 = estimators.rfc5905_combine(meas[:4])
    assert score(ntp4, truth, 1800)["max_abs"] > 0.05  # three of its four servers lie by 60 ms
    kh = khronos_combine(meas)
    assert score(kh, truth, 1800)["max_abs"] < 2e-3
    assert kh.meta["interval"] == pytest.approx(640.0)
    g = khronos_guard(meas)
    assert score(g, truth, 1800)["max_abs"] < 5e-3
    assert g.meta["alarms"] and g.meta["alarms"][0] >= meas[0].t[0] + 6 * 3600
    assert 0.3 < g.meta["khronos_share"] < 0.6


def test_guard_no_false_alarm_on_high_drift_clock():
    from dataclasses import replace as _replace

    from ntpstats.simulate import ClockModel

    # Use honest servers so open-loop rfc5905_combine tracks cleanly during startup.
    honest = [s for s in PRESETS["falseticker"].servers if not s.bias and not s.step]
    sc = _replace(PRESETS["falseticker"], seed=4, duration=6 * 3600,
                  clock=ClockModel(freq_offset=100e-6), servers=honest + honest)
    meas, _ = simulate_multi(sc)
    g = khronos_guard(meas)
    assert not g.meta["alarms"]


def test_khronos_alarm_switches_to_clock_filter():
    meas, _ = simulate_multi(replace(PRESETS["pool-attack"], seed=2, duration=4 * 3600))
    for s in meas:
        s.offset[:] += 1.0  # the local clock is 1 s off: every poll alarms
    kh = khronos_combine(meas, every=4)
    assert kh.extra["alarm"].all() and kh.meta["alarms"]


def test_guard_without_attack_is_ntp():
    meas, truth = simulate_multi(replace(PRESETS["falseticker"], seed=1, duration=6 * 3600))
    g = khronos_guard(meas)
    assert not g.meta["alarms"]
    np.testing.assert_allclose(g.offset, estimators.rfc5905_combine(meas[:4]).offset)


DATASET = sorted(glob.glob("data/interop/2026/*.jsonl"))
needs_dataset = pytest.mark.skipif(not DATASET, reason="the interop dataset is not in the sdist")


def _lines():
    return [ln for f in DATASET for ln in open(f, encoding="utf-8")]


@needs_dataset
def test_interop_khronos_on_dataset():
    rows = interop_khronos(_lines())
    assert len(rows) >= 5
    for r in rows:
        assert r["mode"] == "normal" and not r["alarm"]
        assert r["answered"] >= 6 and abs(r["offset"]) < 5e-3 and r["spread"] <= 2 * 25e-3
        assert r["tolerates"] == math.ceil(2 * len(r["queried"]) / 3) - 1


def test_interop_khronos_flags_outliers_and_alarm():
    base = {"schema": 1, "test": "ntp4", "ok": True, "time": 1.8e9}
    recs = [dict(base, run="2026-01-01T00:00:00Z", server=f"s{i}", offset=0.04 + 1e-4 * i) for i in range(6)]
    recs += [dict(base, run="2026-01-01T00:00:00Z", server="liar", offset=-2.0)]
    recs += [dict(base, run="2026-01-01T00:00:00Z", server="down", ok=False, offset=None)]
    rows = interop_khronos([json.dumps(r) for r in recs])
    (r,) = rows
    assert r["pool"] == 8 and r["answered"] == 7
    assert r["outliers"] == ["liar"] and r["alarm"]


@needs_dataset
def test_cli_dataset_khronos():
    out = subprocess.run([sys.executable, "-m", "ntpstats", "dataset", "data/interop", "--khronos"],
                         capture_output=True, text=True, check=True).stdout
    assert "Khronos (RFC 9523)" in out and "normal" in out
    js = subprocess.run([sys.executable, "-m", "ntpstats", "dataset", "data/interop", "--khronos", "--json",
                         "--test", "ntp4"], capture_output=True, text=True, check=True).stdout
    assert all(r["pool"] == 6 for r in json.loads(js))
