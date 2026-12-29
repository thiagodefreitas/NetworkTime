# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Phase 2 (3.11) tests: bound coverage, closed-loop multi-source disciplines,
attack injection and detectors, pool robustness, and path-asymmetry calibration."""

import glob
import json
from dataclasses import replace

import numpy as np
import pytest

from ntpstats import api
from ntpstats import bench as B
from ntpstats import bounds as BD
from ntpstats import estimators as E
from ntpstats import events as EV
from ntpstats.cli import main
from ntpstats.parsers import load
from ntpstats.refcheck import calibrate_asymmetry, synthetic_campaign
from ntpstats.research import interop_robustness
from ntpstats.series import TimeSeries
from ntpstats.simulate import (
    PRESETS,
    ClockModel,
    PathModel,
    Scenario,
    ServerSpec,
    simulate_multi,
    simulate_ntp,
)

DATASET = sorted(glob.glob("data/interop/2026/*.jsonl"))
needs_dataset = pytest.mark.skipif(not DATASET, reason="the interop dataset is not in the sdist")


# ------------------------------------------------------------ generalized bounds
def test_compute_and_evaluate_bounds_on_simulator_truth():
    meas, truth = simulate_ntp(replace(PRESETS["lan"], duration=2 * 3600, seed=3))
    temp = TimeSeries(meas.t, 25.0 + 3.0 * np.sin(2 * np.pi * (meas.t - meas.t[0]) / 3600.0))
    ev = BD.evaluate_bounds(
        meas,
        truth,
        models=("clockbound", "truetime", "chrony", "graham"),
        reference_uncertainty=0.0,
        temperature=temp,
        tempco=1e-7,
    )
    assert set(ev) == {"clockbound", "truetime", "chrony", "graham"}
    assert ev["truetime"]["violation_rate"] < 0.05
    assert ev["graham"]["median_bound"] < ev["truetime"]["median_bound"]
    sb = B.score_bounds(meas, truth, model="truetime", warmup=600)
    assert sb["compared"] > 0 and sb["violation_rate"] < 0.05


def test_bounds_cli_with_model(tmp_path, capsys):
    p = synthetic_campaign(str(tmp_path), hours=2, seed=2, falseticker=False)
    rc = main(["bounds", p["tracking"], p["refclocks"], "--model", "chrony", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["compared"] > 0 and doc["violation_rate"] == 0.0


# ------------------------------------------------------------ closed-loop multi-source
def test_closed_loop_multi_source_estimators_registered():
    av = E.available()
    for name in ("khronos-closed", "chrony-multi", "statime"):
        assert name in av and av[name].multi


def test_khronos_closed_resists_pool_attack_and_high_drift():
    meas, truth = simulate_multi(replace(PRESETS["pool-attack"], seed=1, duration=12 * 3600))
    out = api.khronos_closed(meas)
    assert out.meta["alarms"] and out.meta["alarms"][0] >= meas[0].t[0] + 6 * 3600
    assert 0.3 < out.meta["khronos_share"] < 0.7
    # Overall p95 stays sub-ms; after the first Khronos poll detects the attack, max error stays < 5 ms.
    assert B.score(out, truth, 1800)["p95_abs"] < 1e-3
    post = out.meta["alarms"][0] - meas[0].t[0] + 64
    assert B.score(out, truth, post)["max_abs"] < 5e-3

    # Before detection the clock follows the attacker (60 ms) plus its own drift, never beyond: a stale
    # clock-filter residual steered on repeatedly used to push it past the attack (85 ms at 6.2 h).
    assert B.score(out, truth, 1800)["max_abs"] < 0.070

    sc_drift = replace(PRESETS["falseticker"], seed=3, duration=6 * 3600, clock=ClockModel(freq_offset=100e-6))
    meas_d, truth_d = simulate_multi(sc_drift)
    out_d = api.khronos_closed(meas_d)
    assert not out_d.meta["alarms"]
    assert B.score(out_d, truth_d, 1800)["rms"] < 2e-3
    # A 100 ppm clock still converging at the first Khronos poll is not an attack (seed 2 used to alarm
    # at 640 s and hand the clock to Khronos: 60 ms RMS).
    for seed in (2, 4):
        m2, t2 = simulate_multi(replace(sc_drift, seed=seed))
        o2 = api.khronos_closed(m2)
        assert not o2.meta["alarms"] and B.score(o2, t2, 1800)["rms"] < 2e-3


def test_chrony_multi_and_statime_reject_falsetickers():
    meas, truth = simulate_multi(replace(PRESETS["falseticker"], seed=2, duration=12 * 3600))
    raw_rms = B.score(meas[0], truth, 1800)["rms"]
    cm = api.chrony_multi_discipline(meas)
    st = api.statime_discipline(meas)
    cm_s = B.score(cm, truth, 1800)
    st_s = B.score(st, truth, 1800)
    assert cm_s["rms"] < 5e-3 and cm_s["rms"] < raw_rms
    assert st_s["rms"] < 5e-3 and st_s["rms"] < raw_rms


# ------------------------------------------------------------ attacks & detectors
def test_bursty_and_pareto_path_models():
    rng_b = np.random.default_rng(1)
    pm_b = PathModel(base=5e-3, queue_mean=2e-3, load=0.9, burst_corr=0.85)
    d_b = pm_b.sample(4000, rng_b)
    ac1 = float(np.corrcoef(d_b[:-1], d_b[1:])[0, 1])
    assert ac1 > 0.3

    pm_p = PathModel(base=5e-3, queue_mean=2e-3, load=1.0, pareto_alpha=2.5)
    pm_e = PathModel(base=5e-3, queue_mean=2e-3, load=1.0)
    d_p = pm_p.sample(10000, np.random.default_rng(2))
    d_e = pm_e.sample(10000, np.random.default_rng(2))
    assert np.percentile(d_p, 99.5) > np.percentile(d_e, 99.5)


def test_delay_attack_and_cyclic_asymmetry_presets_and_detectors():
    m_da, _ = simulate_ntp(replace(PRESETS["delay-attack"], seed=1, duration=12 * 3600))
    rel = m_da.t - m_da.t[0]
    assert np.median(m_da.extra["delay"][(rel >= 9 * 3600) & (rel < 10 * 3600)]) > \
        np.median(m_da.extra["delay"][rel < 5 * 3600]) + 15e-3

    m_ca, _ = simulate_ntp(replace(PRESETS["cyclic-asymmetry"], seed=1))
    cyc = EV.cyclic_asymmetry(m_ca)
    assert len(cyc) == 1
    assert cyc[0].detail["period_s"] == pytest.approx(600.0, rel=0.1)
    assert cyc[0].detail["delay_coherent"] is True

    # Ensure zero false alarms on stationary noise via detect().
    for seed in range(5):
        t = 1.8e9 + np.arange(2000) * 16.0
        rng = np.random.default_rng(seed)
        s = TimeSeries(t, rng.normal(0, 1e-6, t.size), extra={"delay": 0.01 + rng.exponential(2e-4, t.size)})
        assert EV.detect(s) == []


def test_kernel_injection_and_clock_consistency():
    sc = Scenario(
        duration=4 * 3600,
        poll=16.0,
        seed=1,
        clock=ClockModel(freq_offset=0.0, drift=0.0, white_fm_adev1=0.0, rw_fm_adev1=0.0,
                         kernel_step_at=2 * 3600, kernel_offset_step=5e-3,
                         kernel_skew_at=2 * 3600, kernel_skew=1e-6),
        forward=PathModel(base=1e-3, queue_mean=0.0, load=0.0),
        backward=PathModel(base=1e-3, queue_mean=0.0, load=0.0),
        server_noise=0.0,
    )
    meas, truth = simulate_ntp(sc)
    assert "kernel_error" in meas.extra
    # Wire offset stays near zero while OS clock truth diverges by > 5 ms.
    assert np.allclose(meas.offset, 0.0, atol=1e-12)
    div = EV.clock_consistency(meas, truth, threshold=1e-3)
    assert len(div) == 1 and div[0].kind == "clock_divergence"
    assert abs(div[0].magnitude) > 5e-3


# ------------------------------------------------------------ pool robustness
def test_interop_robustness_synthetic_and_cli(tmp_path, capsys):
    base = {"schema": 1, "test": "ntp4", "ok": True, "time": 1.8e9, "run": "2026-01-01T00:00:00Z"}
    recs = [
        dict(base, server="a.example.com", address="192.0.2.1", stratum=2, refid="10.0.0.1",
             offset=0.001, delay=0.010, root_dispersion=0.0005),
        dict(base, server="b.example.com", address="192.0.2.1", stratum=2, refid="10.0.0.1",
             offset=0.0012, delay=0.011, root_dispersion=0.0006),
        dict(base, server="c.other.net", address="198.51.100.2", stratum=2, refid="10.0.0.2",
             offset=0.002, delay=0.015, root_dispersion=0.0008),
        dict(base, test="nts", server="c.other.net", address="198.51.100.2", stratum=2, refid="10.0.0.2",
             offset=0.0025, delay=0.017, root_dispersion=0.0008),
    ]
    lines = [json.dumps(r) for r in recs]
    rep = interop_robustness(lines)
    assert rep["servers"] == 3 and rep["unique_addresses"] == 2
    assert any(a["reason"] == "shared_address" for a in rep["aliases"])
    assert rep["providers"]["counts"]["example.com"] == 2
    assert rep["security"]["nts"] == ["c.other.net"]
    assert len(rep["paired_nts_ntp4"]) == 1
    assert rep["paired_nts_ntp4"][0]["offset_diff_median"] == pytest.approx(0.0005)
    assert rep["paired_nts_ntp4"][0]["delay_overhead_median"] == pytest.approx(0.002)

    p = tmp_path / "interop.jsonl"
    p.write_text("\n".join(lines) + "\n")
    assert main(["dataset", str(p), "--robustness", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["unique_addresses"] == 2


@needs_dataset
def test_interop_robustness_on_real_dataset():
    lines = [ln for f in DATASET for ln in open(f, encoding="utf-8")]
    rep = interop_robustness(lines)
    assert rep["runs"] >= 5 and rep["servers"] >= 6
    assert 0.0 < rep["providers"]["hhi"] <= 1.0


# ------------------------------------------------------------ asymmetry calibration
def test_calibrate_asymmetry_with_and_without_reference(tmp_path, capsys):
    p = synthetic_campaign(str(tmp_path), hours=3, seed=2, falseticker=False)
    ref = load(p["refclocks"])[0]
    meas = load(p["measurements"])
    cal = calibrate_asymmetry(meas, reference=ref, warmup=1800)
    by_peer = {r["peer"]: r for r in cal}
    assert by_peer["192.0.2.1"]["asymmetry"] == pytest.approx(2e-4, abs=5e-5)
    assert by_peer["192.0.2.1"]["chrony_directive"].startswith("server 192.0.2.1 offset ")
    assert by_peer["192.0.2.2"]["asymmetry"] == pytest.approx(-2e-3, abs=5e-4)

    # Multi-server reference-free bounds tighten when one peer has a much smaller floor delay.
    sc = Scenario(
        duration=2 * 3600, poll=16.0, seed=1,
        clock=ClockModel(freq_offset=0.0, drift=0.0, white_fm_adev1=0.0, rw_fm_adev1=0.0),
        servers=[
            ServerSpec("fast", PathModel(base=1e-3, queue_mean=0.0, load=0.0),
                       PathModel(base=1e-3, queue_mean=0.0, load=0.0), noise=1e-6),
            ServerSpec("asym", PathModel(base=20e-3, queue_mean=0.0, load=0.0),
                       PathModel(base=10e-3, queue_mean=0.0, load=0.0), noise=1e-6),
        ],
    )
    ms, _ = simulate_multi(sc)
    rf = calibrate_asymmetry(ms)
    by_name = {r["peer"]: r for r in rf}
    assert by_name["asym"]["half_width"] <= by_name["asym"]["delay_floor"] / 2.0
    assert by_name["asym"]["asymmetry"] == pytest.approx(5e-3, abs=1.5e-3)

    rc = main(["validate", p["refclocks"], "--tracking", p["tracking"], "--measurements", p["measurements"],
               "--warmup", "30m", "-e", "none", "--calibrate", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert "calibration" in doc and len(doc["calibration"]) == 3


def test_simulate_multi_white_pm_is_measurement_noise_only():
    from dataclasses import replace

    from ntpstats.simulate import PRESETS, simulate_multi

    sc = PRESETS["falseticker"]
    sc = replace(sc, seed=1, duration=3 * 3600, clock=replace(sc.clock, white_pm=1e-3))
    meas, truth = simulate_multi(sc)
    for m in meas:
        np.testing.assert_allclose(m.extra["true_offset"], np.interp(m.t, truth.t, truth.offset), atol=1e-12)
        assert np.std(m.offset - m.extra["true_offset"]) > 5e-4  # the white PM is in the measurement


def test_compute_bound_keeps_unknown_bounds_out_of_validation():
    from ntpstats import bounds as B
    from ntpstats.series import TimeSeries

    t = np.arange(100.0) * 16
    dl = np.full(100, 4e-3)
    dl[10:20] = np.nan  # no delay: no bound (not a zero-width one)
    s = TimeSeries(t, np.full(100, 1e-3), extra={"delay": dl})
    b = B.compute_bound(s, "clockbound")
    assert np.isnan(b.extra["bound"][10:20]).all() and np.isfinite(b.extra["bound"][:10]).all()
    v = B.validate(b, TimeSeries(t, np.full(100, 1e-3)))
    assert v["compared"] == 90 and v["violations"] == 0


def test_robustness_reports_each_alias_group_once_and_ip_literals_as_themselves():
    import json

    from ntpstats import research as R

    recs = [{"schema": 1, "test": "ntp4", "run": "r1", "server": s, "ok": True, "refid": "X1", "stratum": 2,
             "offset": 0.001, "root_dispersion": 0.002} for s in ("a.ex.org", "b.ex.org", "c.ex.org")]
    al = R.interop_robustness([json.dumps(r) for r in recs])["aliases"]
    assert [a["servers"] for a in al] == [["a.ex.org", "b.ex.org", "c.ex.org"]]
    assert R._provider_domain("203.0.113.5") != R._provider_domain("198.51.113.5")
    assert R._provider_domain("192.0.2.10") == "192.0.2.10" and R._provider_domain("[2001:db8::1]") == "2001:db8::1"
    assert R._provider_domain("time.example.co.uk") == "example.co.uk"
