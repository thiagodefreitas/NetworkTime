# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Phase 3 (3.12) tests: thermal oscillator/holdover, PDEV, gapped frequency AVAR,
Howe-Schlossberger gaps, KLTS Bayesian CIs, G.8260 Amd. 1 PDV, and PTP chains v2."""

import json

import numpy as np
import pytest

from ntpstats import api, edf, hat, holdover, noisefit
from ntpstats import ptpsim as P
from ntpstats import stability as st
from ntpstats.cli import main
from ntpstats.hwclocks import read_hwmon_temperature
from ntpstats.series import TimeSeries
from ntpstats.simulate import ClockModel, PathModel, powerlaw_phase
from ntpstats.sources import SourceError


# ------------------------------------------------------------ thermal oscillator & holdover
def test_clock_model_external_temp_series_and_quad():
    t = 1.8e9 + np.arange(0, 86400, 60.0)
    temp = TimeSeries(t, 25.0 + 4.0 * np.sin(2.0 * np.pi * (t - t[0]) / 86400.0))
    cm = ClockModel(freq_offset=0.0, drift=0.0, white_fm_adev1=0.0, rw_fm_adev1=0.0,
                    temp_series=temp, tempco=1e-7, temp_quad=1e-9, temp_ref=25.0)
    x = cm.phase(t, 1)
    y = np.diff(x) / 60.0
    d_t = 0.5 * (temp.offset[:-1] + temp.offset[1:]) - 25.0
    np.testing.assert_allclose(y, 1e-7 * d_t + 1e-9 * d_t ** 2, rtol=1e-2, atol=1e-9)


def test_fit_temperature_and_compensated_holdover(tmp_path, capsys):
    tau0 = 60.0
    n = 1440
    t = 1.8e9 + tau0 * np.arange(n)
    temp_vals = 25.0 + 5.0 * np.sin(2.0 * np.pi * (t - t[0]) / 43200.0)
    temp_ts = TimeSeries(t, temp_vals, name="temp")
    cm = ClockModel(freq_offset=0.0, drift=0.0, white_fm_adev1=1e-10, rw_fm_adev1=0.0,
                    temp_series=temp_ts, tempco=2e-7, temp_ref=25.0)
    x = cm.phase(t, 2)
    tf = holdover.fit_temperature(x, temp_vals, tau0)
    assert tf["tempco"] == pytest.approx(2e-7, rel=0.05)
    assert tf["r2"] > 0.95

    res = holdover.predict(x, tau0, 3600.0, temperature=temp_vals, temp_swing=5.0, uncertainty=0)
    th = res.meta["thermal"]
    assert th["compensated_drift_bound"] < th["uncompensated_drift_bound"] / 10.0

    # CLI check
    p_log = tmp_path / "clock.csv"
    p_tmp = tmp_path / "temp.csv"
    p_log.write_text("unix_time,offset\n" + "".join(f"{a:.1f},{b:.12e}\n" for a, b in zip(t, -x)))
    p_tmp.write_text("unix_time,offset\n" + "".join(f"{a:.1f},{b:.6f}\n" for a, b in zip(t, temp_vals)))
    assert main(["holdover", str(p_log), "--temperature", str(p_tmp), "--temp-swing", "5",
                 "--horizon", "1h", "--uncertainty", "0", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)[0]
    assert "thermal" in doc["meta"]


def test_read_hwmon_temperature(tmp_path):
    with pytest.raises(SourceError):
        read_hwmon_temperature(sysfs_root=str(tmp_path))
    hw = tmp_path / "hwmon0"
    hw.mkdir()
    (hw / "name").write_text("coretemp\n")
    (hw / "temp1_label").write_text("Package id 0\n")
    (hw / "temp1_input").write_text("42500\n")
    res = read_hwmon_temperature(sensor="coretemp", sysfs_root=str(tmp_path))
    assert res["celsius"] == pytest.approx(42.5)
    assert res["sensor"] == "coretemp/Package id 0"


# ------------------------------------------------------------ PDEV & gapped AVAR
def test_pdev_matches_direct_filter_and_slopes():
    rng = np.random.default_rng(7)
    x = rng.normal(0.0, 1e-6, 400)
    tau0 = 1.0
    def vernotte(x, m, tau0):  # the published sum, term by term (Vernotte et al. 2016; Stable32, allantools)
        n_terms = len(x) - 2 * m + 1
        acc = 0.0
        for i in range(n_terms):
            s = sum(((m - 1) / 2 - k) * (x[i + k] - x[i + k + m]) for k in range(m))
            acc += s * s
        return float(np.sqrt(72.0 * acc / (n_terms * m ** 4 * (m * tau0) ** 2))), n_terms

    for m in (2, 3, 4, 8, 16):
        c, _ = edf._estimator_filter("pdev", m)
        assert abs(c.sum()) < 1e-12 and c.size == 2 * m
        z = np.convolve(x, c[::-1], mode="valid")
        want, n_terms = vernotte(x, m, tau0)
        assert float(np.sqrt(72.0 * np.mean(z * z) / (m ** 4 * (m * tau0) ** 2))) == pytest.approx(want, rel=1e-11)
        r = st.compute(x, tau0, "pdev", [m], ci=None)
        assert r.dev[0] == pytest.approx(want, rel=1e-11)
        assert r.n[0] == n_terms

    # m=1 equals OADEV identically.
    r_p = st.compute(x, tau0, "pdev", [1], ci=None)
    r_o = st.compute(x, tau0, "oadev", [1], ci=None)
    assert r_p.dev[0] == pytest.approx(r_o.dev[0], rel=1e-12)

    # White PM slope ~ -1.5; White FM PDEV/OADEV ~ sqrt(6/5).
    xw = rng.normal(0.0, 1e-9, 8192)
    rp = st.compute(xw, 1.0, "pdev", [4, 8, 16, 32], ci=None)
    slope = np.polyfit(np.log10(rp.taus), np.log10(rp.dev), 1)[0]
    assert slope == pytest.approx(-1.5, abs=0.1)

    xf = powerlaw_phase(16384, 0, 1e-9, rng=3)
    p_fm = st.compute(xf, 1.0, "pdev", [16], ci=0.95)
    o_fm = st.compute(xf, 1.0, "oadev", [16], ci=None)
    assert p_fm.dev[0] / o_fm.dev[0] == pytest.approx(np.sqrt(6.0 / 5.0), rel=0.05)
    assert p_fm.lo is not None and p_fm.hi is not None and p_fm.lo[0] < p_fm.dev[0] < p_fm.hi[0]

    # noisefit accepts pdev results.
    nf = noisefit.fit([st.compute(xf, 1.0, "pdev", "octave", ci=0.683)])
    assert nf.h[0] > 0


def test_gapped_freq_adev_and_howe_schlossberger_phase_gaps():
    rng = np.random.default_rng(11)
    y = rng.normal(0.0, 1e-9, 8192)
    full = api.gapped_freq_adev(y, 1.0, [1, 2, 4, 8, 16])
    # Without gaps, equals standard non-overlapping AVAR of integrated phase.
    x = np.concatenate((np.array([0.0]), np.cumsum(y)))
    ref = st.compute(x, 1.0, "adev", [1, 2, 4, 8, 16], ci=None)
    np.testing.assert_allclose(full.dev, ref.dev, rtol=1e-11)

    yg = y.copy()
    yg[rng.random(yg.size) < 0.2] = np.nan
    gap = api.gapped_freq_adev(yg, 1.0, [4, 8, 16])
    assert gap.meta["method"] == "galleani-sesia"
    np.testing.assert_allclose(gap.dev, full.dev[2:], rtol=0.15)

    # Howe-Schlossberger multi-gap check on white FM phase data.
    xf = powerlaw_phase(8192, 0, 1e-9, rng=12)
    xfg = xf.copy()
    for start in range(200, 8000, 600):
        xfg[start: start + 120] = np.nan
    for kind in ("oadev", "mdev", "pdev"):
        r0 = st.compute(xf, 1.0, kind, [4, 8, 16], ci=None)
        rg = st.compute(xfg, 1.0, kind, [4, 8, 16], ci=None)
        np.testing.assert_allclose(rg.dev, r0.dev, rtol=0.2)


# ------------------------------------------------------------ KLTS Bayesian CIs
def test_hat_klts_intervals_and_cli(tmp_path, capsys):
    rng = np.random.default_rng(5)
    n = 1024
    common = powerlaw_phase(n, 0, 1e-7, rng)
    levels = [2e-9, 5e-9, 1e-8]
    X = np.array([powerlaw_phase(n, 0, lv, rng) - common for lv in levels])
    r = hat.hat(X, 1.0, method="gcov", ci=0.95, ci_method="klts")
    assert r.meta["ci_method"] == "klts"
    assert np.all(np.isfinite(r.hi)) and np.all(r.lo >= 0) and np.all(r.hi >= r.lo)

    # Quiet-clock (negative variance) case still produces valid non-negative KLTS upper bound.
    Xq = np.array([powerlaw_phase(n, 0, lv, rng) - common for lv in (1e-10, 1e-8, 1e-8)])
    rq = hat.hat(Xq, 1.0, method="3ch", ci=0.95, ci_method="klts")
    assert np.all(rq.lo >= 0) and np.all(rq.hi > 0)

    paths = []
    for i, row in enumerate(X):
        p = tmp_path / f"s{i}.csv"
        p.write_text("unix_time,offset\n" + "".join(f"{1.8e9 + k:.1f},{v:.12e}\n" for k, v in enumerate(row)))
        paths.append(str(p))
    assert main(["hat", *paths, "--ci-method", "klts", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["meta"]["ci_method"] == "klts"


# ------------------------------------------------------------ G.8260 Amd. 1 PDV
def test_pdv_metrics_and_exceptional_window(capsys):
    rng = np.random.default_rng(1)
    t = 1.8e9 + np.arange(0, 1200, 1.0)
    d = 0.010 + rng.exponential(2e-4, t.size) * (rng.random(t.size) < 0.4)
    # Inject a 200 s congestion/route shift window so FPP drops to 0.
    d[(t >= t[0] + 600) & (t < t[0] + 800)] += 0.005
    s = TimeSeries(t, np.zeros(t.size), extra={"delay": d}, name="pdvtest")
    m = api.pdv_metrics(s, window=200.0, cluster=150e-6)
    assert m["windows"] == 6
    assert m["exceptional_windows"] >= 1
    assert m["fpp_min"] == 0.0
    assert m["cluster_range_median"] >= 0.0
    assert m["floor_drift_pp"] > 4e-3


# ------------------------------------------------------------ PTP Chains v2
def test_ptp_chains_v2_class_d_synce_tc_p2p_and_8021as_bound():
    assert P.CLASS_LIMITS["D"]["max_te"] == 5e-9
    sc_free = P.ChainScenario(hops=4, duration=900.0, sync_rate=4.0, seed=1, synce=False,
                              oscillator=ClockModel(freq_offset=0.0, rw_fm_adev1=1e-9, white_fm_adev1=1e-10))
    sc_synce = P.ChainScenario(hops=4, duration=900.0, sync_rate=4.0, seed=1, synce=True,
                               oscillator=ClockModel(freq_offset=0.0, rw_fm_adev1=1e-9, white_fm_adev1=1e-10))
    r_free = P.simulate_chain(sc_free)
    r_synce = P.simulate_chain(sc_synce)
    assert r_synce.nodes[-1]["max_te"] < r_free.nodes[-1]["max_te"]

    sc_tc = P.ChainScenario(hops=5, duration=600.0, sync_rate=4.0, seed=2,
                            node_types=("bc", "tc", "bc", "tc", "bc"),
                            link=P.Link(pdv=PathModel(queue_mean=1e-6, load=0.5)))
    r_tc = P.simulate_chain(sc_tc)
    assert r_tc.as_dict()["node_types"] == ["bc", "tc", "bc", "tc", "bc"]
    assert r_tc.hops[1]["max_te"] < r_tc.hops[0]["max_te"]

    sc_p2p = P.ChainScenario(hops=4, duration=900.0, sync_rate=8.0, delay_mechanism="p2p", seed=3)
    r_p2p = P.simulate_chain(sc_p2p)
    assert r_p2p.check(cls="B")["passed"]
    bnd = api.ieee8021as_bound(hops=4, sync_interval=1.0 / 8.0, freq_error=100e-6,
                               residence_time=1e-3, timestamp_error=8e-9)
    assert r_p2p.nodes[-1]["max_te"] < bnd["worst_case_te"]

    rc = main(["chain", "--hops", "4", "--duration", "600", "--sync-rate", "4",
               "--synce", "--delay-mechanism", "p2p", "--tc-hops", "2", "--class", "D"])
    assert rc in (0, 3)


def test_ptp_tc_hop_adds_asymmetry_like_a_bc_and_p2p_is_its_own_exchange():
    from dataclasses import replace

    sc = P.ChainScenario(hops=2, seed=3, duration=600.0)
    sc = replace(sc, link=replace(sc.link, asymmetry=200e-9), asymmetry_spread=0.0, tc_noise=0.0)
    end = {}
    for nt in (("bc", "bc"), ("bc", "tc")):
        r = P.simulate_chain(replace(sc, node_types=nt), metrics=False)
        k = r.t > 300
        end[nt] = float(np.mean(r.te[-1][k]))
    # each hop adds -a/2 = -100 ns, whether it is a boundary or a (noiseless) transparent clock
    assert end[("bc", "bc")] == pytest.approx(-200e-9, abs=5e-9)
    assert end[("bc", "tc")] == pytest.approx(-200e-9, abs=5e-9)

    a = P.simulate_chain(replace(sc, delay_mechanism="e2e"), metrics=False)
    b = P.simulate_chain(replace(sc, delay_mechanism="p2p"), metrics=False)
    assert max(float(np.max(np.abs(x - y))) for x, y in zip(a.te, b.te)) > 1e-9  # not an algebraic copy of E2E
    k = a.t > 300
    assert float(np.mean(b.te[-1][k])) == pytest.approx(float(np.mean(a.te[-1][k])), abs=10e-9)


def test_klts_interval_resolves_sharp_posteriors_and_refuses_improper_ones():
    from ntpstats.hat import _klts_interval

    # source variances v_i = 1, v_j = 2.25, v_k = 4 -> S = [[3.25, 1], [1, 5]]: the interval must contain 1
    # at every nu, and shrink around it (the old 14x14 grid excluded it at nu = 340 and 1000)
    widths = []
    for nu in (50, 340, 1000):
        lo, hi = _klts_interval(3.25, 5.0, 1.0, nu, 0.683)
        assert lo < 1.0 < hi
        widths.append(hi - lo)
    assert widths[0] > widths[1] > widths[2]
    lo, hi = _klts_interval(3.25, 5.0, 1.0, 1000, 0.683)
    assert lo == pytest.approx(0.931, abs=0.01) and hi == pytest.approx(1.063, abs=0.01)  # brute-force reference
    for nu in (1, 2, 3):  # flat prior: improper posterior
        assert all(np.isnan(_klts_interval(1.0, 1.0, 0.5, nu, 0.683)))
