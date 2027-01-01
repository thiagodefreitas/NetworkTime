# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""Phase 4 tests: modular CLI package, new Web UI endpoints, and static asset parity."""

import glob
import json
import os
import re

import numpy as np
import pytest

import ntpstats.cli as cli_mod
from ntpstats.series import TimeSeries
from ntpstats.web import server as S

EX = os.path.join(os.path.dirname(__file__), "..", "examples", "data")
STATIC = os.path.join(os.path.dirname(__file__), "..", "src", "ntpstats", "web", "static")


def call(method, path, body=b""):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    r = S.dispatch(method, path, {"X-Filename": "f"}, body)
    return r.status, (json.loads(r.body) if r.content_type.startswith("application/json") else r.body)


@pytest.fixture()
def clean_store():
    S.STORE.datasets.clear()
    yield S.STORE
    S.STORE.datasets.clear()


# ---------------------------------------------------------------- CLI package
def test_cli_is_modular_package():
    assert hasattr(cli_mod, "__path__")
    assert callable(cli_mod.main) and callable(cli_mod.build_parser)
    parser = cli_mod.build_parser()
    sub = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
    for cmd in (
        "info", "stability", "network", "report", "columns", "plugins",
        "noise", "spectrum", "hat", "holdover", "poll", "sawtooth", "cv",
        "audit", "events", "prom", "bounds", "timeerror", "fleet", "validate",
        "simulate", "bench", "trace", "chain",
        "query", "roughtime", "monitor", "watch", "dataset", "ui",
    ):
        assert cmd in sub.choices, cmd


def test_cli_simulate_accepts_all_presets():
    from ntpstats.simulate import PRESETS

    parser = cli_mod.build_parser()
    sub = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
    sim = sub.choices["simulate"]
    preset_arg = next(a for a in sim._actions if a.dest == "preset")
    assert set(PRESETS) == set(preset_arg.choices)


def test_cli_smoke_submodules(capsys):
    log = os.path.join(EX, "chrony-measurements.log")
    assert cli_mod.main(["info", log, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows and rows[0]["samples"] > 0
    assert cli_mod.main(["poll", log, "--target", "100ms", "--uncertainty", "0", "--json"]) == 0
    poll_out = json.loads(capsys.readouterr().out)
    assert poll_out and "intervals" in poll_out[0]


# --------------------------------------------------------------- Web API v4
def test_web_poll_endpoint(clean_store):
    st, ds = call("POST", "/api/simulate", {"preset": "internet", "duration": 12 * 3600, "seed": 1})
    assert st == 200
    sid = ds[0]["id"]
    st, p = call("GET", f"/api/poll/{sid}?target=10ms&model=frequency&uncertainty=0")
    assert st == 200 and p["id"] == sid and "intervals" in p and "error" in p and len(p["intervals"]) > 0
    st, err = call("GET", f"/api/poll/{sid}?model=bogus")
    assert st == 400 and "unknown poll model" in err["error"]


def test_web_sawtooth_endpoint_embedded_and_companion(clean_store):
    rng = np.random.default_rng(7)
    n = 120
    t = 1700000000.0 + np.arange(n, dtype=float)
    qerr = rng.uniform(-10e-9, 10e-9, n)
    raw = qerr + rng.normal(0.0, 0.5e-9, n)
    sid_plain = clean_store.add(TimeSeries(t, raw, name="pps-plain"))
    st, err = call("GET", f"/api/sawtooth/{sid_plain}")
    assert st == 400 and "qErr" in err["error"]

    sid_emb = clean_store.add(TimeSeries(t, raw, name="pps-qerr", extra={"qerr": qerr}))
    st, r = call("GET", f"/api/sawtooth/{sid_emb}")
    assert st == 200 and r["meta"]["matched"] == n
    assert r["meta"]["diff_rms_after"] < r["meta"]["diff_rms_before"]
    assert len(r["t"]) == len(r["raw"]) == len(r["corrected"])

    sid_qe = clean_store.add(TimeSeries(t, qerr, name="ubx-tim-tp"))
    st, r2 = call("GET", f"/api/sawtooth/{sid_plain}?ubx={sid_qe}")
    assert st == 200 and r2["meta"]["diff_rms_after"] < r2["meta"]["diff_rms_before"]


def test_web_validate_endpoint(clean_store):
    n = 200
    t = 1700000000.0 + np.arange(n, dtype=float)
    rng = np.random.default_rng(3)
    ref_s = TimeSeries(t, rng.normal(0.0, 5e-7, n), name="pps-ref")
    tr_s = TimeSeries(
        t,
        rng.normal(0.0, 2e-5, n),
        name="chrony-tracking",
        extra={
            "max_error": np.full(n, 5e-4),
            "root_delay": np.full(n, 1e-3),
            "root_dispersion": np.full(n, 2e-4),
        },
    )
    sid_ref = clean_store.add(ref_s)
    sid_tr = clean_store.add(tr_s)
    st, v = call("GET", f"/api/validate/{sid_tr}?ref={sid_ref}&warmup=0&calibrate=1")
    assert st == 200 and v["ref_name"] == "pps-ref" and v["samples"] > 0 and "calibration" in v
    st, err = call("GET", f"/api/validate/{sid_tr}?ref=missing")
    assert st == 404


def test_web_khronos_endpoint(clean_store):
    sims = [call("POST", "/api/simulate", {"preset": "internet", "duration": 6 * 3600, "seed": k})[1][0]["id"]
            for k in (1, 2, 3)]
    st, err = call("GET", f"/api/khronos?ids={sims[0]},{sims[1]}")
    assert st == 400 and "three" in err["error"]
    st, k = call("GET", f"/api/khronos?ids={','.join(sims)}&w=0.025&h=0.03")
    assert st == 200 and len(k["t"]) > 0
    assert len(k["khronos"]) == len(k["guard"]) == len(k["rfc5905"]) == len(k["t"])
    assert "alarms" in k and "summary" in k


def test_web_phase3_upgrades_network_hat_holdover_chain(clean_store):
    sims = [call("POST", "/api/simulate", {"preset": "internet", "duration": 6 * 3600, "seed": k})[1][0]["id"]
            for k in (1, 2, 3)]
    st, net = call("GET", f"/api/network/{sims[0]}")
    assert st == 200 and isinstance(net["pdv"], dict) and "robust_floor" in net["pdv"]

    st, h = call("GET", f"/api/hat?ids={','.join(sims)}&ci_method=klts")
    assert st == 200 and h["ci_method"] == "klts" and len(h["sources"]) == 3

    st, ho = call("GET", f"/api/holdover/{sims[0]}?horizon=3600&temp_swing=5")
    assert st == 200 and len(ho["t"]) > 0

    st, ch = call("POST", "/api/chain", {
        "hops": 3, "duration": 600, "sync_rate": 4, "cls": "D",
        "synce": True, "delay_mechanism": "p2p", "tc_hops": [2],
    })
    assert st == 200 and "ieee8021as_bound" in ch and ch["ieee8021as_bound"]["worst_case_te"] > 0


# ------------------------------------------------------- static asset parity
def test_static_html_matches_app_js_pages():
    with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as fh:
        html = fh.read()
    with open(os.path.join(STATIC, "app.js"), encoding="utf-8") as fh:
        js = fh.read()

    html_pages = set(re.findall(r'data-page="([^"]+)"', html))
    render_block = re.search(r"const RENDER = \{(.*?)\};", js, re.S)
    assert render_block is not None
    render_pages = set(re.findall(r'"([a-z]+/[a-z]+)":', render_block.group(1)))
    assert html_pages == render_pages
    for required in ("analyze/poll", "analyze/sawtooth", "compare/khronos", "comply/validate",
                     "comply/bounds", "lab/interop"):
        assert required in html_pages
    assert '"pdev"' not in js or "pdev:" in js


# ---------------------------------------------------------------- input validation (review fixes)
def test_web_rejects_bad_numbers_and_unbounded_work(clean_store):
    import time

    sid = call("POST", "/api/simulate", {"preset": "internet", "duration": 3 * 3600, "seed": 1})[1][0]["id"]
    for q in ("ci=nan", "ci=1", "ci=0", "uncertainty=100000", "uncertainty=-1"):
        st, err = call("GET", f"/api/poll/{sid}?{q}")
        assert st == 400, q
    t0 = time.perf_counter()
    st, err = call("POST", "/api/chain", {"hops": 50_000_000, "tc_hops": "1", "duration": 1})
    assert st == 400 and "hops" in err["error"] and time.perf_counter() - t0 < 1.0
    st, err = call("POST", "/api/chain", {"hops": 5, "tc_hops": 5, "duration": 60})
    assert st == 400 and "tc_hops" in err["error"]
    st, ch = call("POST", "/api/chain", {"hops": 2, "duration": 60, "sync_rate": 4, "synce": "false"})
    assert st == 200 and ch["synce"] is False

    sims = [call("POST", "/api/simulate", {"preset": "internet", "duration": 3 * 3600, "seed": k})[1][0]["id"]
            for k in (1, 2, 3)]
    ids = ",".join(sims)
    for q in ("w=nan", "w=0", "h=-1", "m=-3", "m=0"):
        st, err = call("GET", f"/api/khronos?ids={ids}&{q}")
        assert st == 400, q


def test_khronos_cost_follows_samples_not_time_span():
    import time

    from ntpstats.khronos import khronos_combine, khronos_guard

    t = 64.0 * np.arange(10)
    srcs = [TimeSeries(t, np.zeros(10), meta={"peer": "a"}), TimeSeries(t + 0.3, np.zeros(10), meta={"peer": "b"}),
            TimeSeries(t + 1.7e8, np.zeros(10), meta={"peer": "c"})]  # 5 years apart: millions of empty polls
    t0 = time.perf_counter()
    khronos_combine(srcs)
    khronos_guard(srcs)
    assert time.perf_counter() - t0 < 2.0


def test_python_m_ntpstats_cli_runs():
    import subprocess
    import sys

    out = subprocess.run([sys.executable, "-m", "ntpstats.cli", "--version"], capture_output=True, text=True,
                         check=True).stdout
    assert out.startswith("ntpstats ")


def test_web_ui_overhaul_endpoints(clean_store):
    st, ds = call("POST", "/api/simulate", {"preset": "internet", "duration": 6 * 3600, "seed": 5})
    assert st == 200
    sid = ds[0]["id"]

    # bounds against simulator truth
    st, b = call("GET", f"/api/bounds/{sid}?model=all")
    assert st == 200 and b["ref_name"] == "true_offset"
    assert {"clockbound", "truetime", "chrony", "graham"} <= set(b["models"])
    assert len(b["t"]) == len(b["bound"]) == len(b["error"]) and len(b["t"]) > 1
    assert max(v for v in b["bound"] if v is not None) > 0
    st, b_tt = call("GET", f"/api/bounds/{sid}?model=all&plot_model=truetime")
    assert st == 200 and b_tt["selected"] == "truetime" and max(v for v in b_tt["bound"] if v is not None) > 0

    # overlay estimators + scoring + filtered CSV export
    for ov in ("kalman-dw", "hull"):
        st, sr = call("GET", f"/api/series/{sid}?overlay={ov}")
        assert st == 200 and "overlay" in sr and "scores" in sr and sr["scores"]["overlay"]["rms"] >= 0
    r_csv = S.dispatch("GET", f"/api/export/{sid}/filtered.csv?overlay=kalman")
    assert r_csv.status == 200 and b"offset" in r_csv.body

    # gapped ADEV on stability
    st, stab = call("GET", f"/api/stability/{sid}?kinds=oadev&gapped=1")
    assert st == 200 and "gapped_adev" in stab

    # noise TOML and INET snippet
    st, nz = call("GET", f"/api/noise/{sid}")
    assert st == 200 and "[clock]" in nz["scenario_toml"] and "inet_ini" in nz

    # holdover backtest
    st, ho = call("GET", f"/api/holdover/{sid}?horizon=3600&backtest=4")
    assert st == 200 and "backtest" in ho

    # custom scenario simulation
    st, cds = call("POST", "/api/simulate", {
        "custom": {"name": "ui-custom", "duration": 4 * 3600, "poll": 64, "queue_mean": 0.002,
                   "burst_corr": 0.3, "delay_ramp": 1e-7, "seed": 9}
    })
    assert st == 200 and cds[0]["name"] == "ui-custom" and cds[0]["samples"] > 100

    # interop endpoint (synthetic JSONL + bundled if present)
    sample = "\n".join([
        json.dumps({"run": "2026-12-01T00:00:00Z", "time": 1796083200.0, "schema": 1, "test": "ntp4",
                    "server": "a.example", "address": "192.0.2.1", "ok": True, "offset": 0.001, "delay": 0.02}),
        json.dumps({"run": "2026-12-01T00:00:00Z", "time": 1796083201.0, "schema": 1, "test": "ntp4",
                    "server": "b.example", "address": "192.0.2.2", "ok": True, "offset": -0.001, "delay": 0.02}),
    ]).encode()
    r_io = S.dispatch("POST", "/api/interop", {"Content-Type": "text/plain"}, sample)
    assert r_io.status == 200, r_io.body
    io_doc = json.loads(r_io.body)
    assert io_doc["lines"] == 2 and "robustness" in io_doc and "summary" in io_doc

    if glob.glob("data/interop/**/*.jsonl", recursive=True):
        st, bundled = call("POST", "/api/interop", {"bundled": True})
        assert st == 200 and bundled["lines"] > 0 and "robustness" in bundled

    # regressions: native bounds without bound column -> 400 (not 404)
    st, nb = call("GET", f"/api/bounds/{sid}?model=native")
    assert st == 400 and "bound" in nb["error"]

    # regressions: delay-requiring overlays degrade gracefully with overlay_error on delay-less series
    nodelay_id = S.STORE.add(TimeSeries(np.arange(100.0) * 64.0, np.zeros(100), name="nodelay"))
    for ov in ("mindelay", "hull"):
        st, sr = call("GET", f"/api/series/{nodelay_id}?overlay={ov}")
        assert st == 200 and "overlay_error" in sr and "overlay" not in sr

    # regressions: bench bounds_model works for multi-server presets & estimators
    st, br = call("POST", "/api/bench", {
        "scenarios": ["falseticker"], "estimators": ["raw", "rfc5905"],
        "seeds": [1], "duration": 7200, "bounds_model": "truetime",
    })
    assert st == 200
    assert {row["estimator"] for row in br["bounds"]} == {"raw", "rfc5905"}

    # regressions: custom simulation input validation -> 400
    for bad in (
        {"duration": -10, "poll": 64},
        {"duration": 3600, "poll": 64, "loss": 1.2},
        {"duration": 3600, "poll": 64, "burst_corr": 1.5},
        {"duration": 3600, "poll": 64, "pareto_alpha": 0.5},
    ):
        st, err = call("POST", "/api/simulate", {"custom": bad})
        assert st == 400 and "error" in err

    # regressions: roughtime bounds validation -> 400
    st, err = call("POST", "/api/roughtime", {"rounds": 99})
    assert st == 400 and "rounds" in err["error"]
