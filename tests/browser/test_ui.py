# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""The web UI in a real browser: every page renders without script errors (Playwright, Chromium).

Runs when NTPSTATS_BROWSER_TEST=1 (the CI "browser" job); skipped otherwise.
"""

import glob
import os
import shutil
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EX = os.path.join(ROOT, "examples", "data")
pytestmark = pytest.mark.skipif(os.environ.get("NTPSTATS_BROWSER_TEST") != "1",
                                reason="set NTPSTATS_BROWSER_TEST=1 (needs Playwright and Chromium)")
PAGES = ["analyze/overview", "analyze/offset", "analyze/stability", "analyze/distribution", "analyze/network",
         "analyze/spectrum", "analyze/holdover", "analyze/events", "analyze/poll", "analyze/sawtooth",
         "compare/table", "compare/fleet", "compare/reference", "compare/hat", "compare/khronos",
         "comply/timeerror", "comply/audit", "comply/validate", "comply/bounds",
         "lab/simulate", "lab/bench", "lab/chain", "lab/interop", "live/monitor"]


def _launch_chromium(p, **kw):
    env_exe = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
    if env_exe:
        kw.setdefault("executable_path", env_exe)
    else:
        exe = glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome")
        if exe:
            kw.setdefault("executable_path", exe[0])
    try:
        return p.chromium.launch(**kw)
    except Exception:
        if "executable_path" in kw:
            raise
        fallback = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
        if not fallback:
            raise
        return p.chromium.launch(executable_path=fallback, **kw)


@pytest.fixture(scope="module")
def ui():
    sync_api = pytest.importorskip("playwright.sync_api")
    from http.server import ThreadingHTTPServer

    from ntpstats.web import server

    server.STORE.datasets.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    with sync_api.sync_playwright() as p:
        browser = _launch_chromium(p)
        page = browser.new_page(viewport={"width": 1400, "height": 900}, bypass_csp=True)  # waits use eval
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.base = f"http://127.0.0.1:{httpd.server_address[1]}/"
        page.errors = errors
        yield page
        browser.close()
    httpd.shutdown()


def test_every_page_renders(ui):
    ui.goto(ui.base)
    ui.wait_for_selector("#empty-side:not([hidden])")
    ui.set_input_files("#file-input", [os.path.join(EX, "chrony-measurements.log")])
    ui.wait_for_selector("#datasets li", timeout=20000)
    for seed in (1, 2):
        ui.goto(ui.base + "#/lab/simulate")
        ui.fill("#sim-hours", "6")
        ui.fill("#sim-seed", str(seed))
        ui.click("#presets [data-preset=internet]")
        ui.wait_for_function(f"document.querySelectorAll('#datasets li').length >= {2 + seed}", timeout=20000)
    for box in ui.query_selector_all("#datasets li input:not([disabled])")[-2:]:
        box.check()
    for page in PAGES:
        ui.goto(ui.base + "#/" + page)
        ui.wait_for_timeout(700)
        ui.wait_for_function("document.querySelectorAll('.page.active .chart.loading').length === 0", timeout=30000)
        assert ui.evaluate("document.querySelector('.page.active').dataset.page") == page
    assert not ui.errors, ui.errors


def test_charts_and_lab_runs(ui):
    ui.goto(ui.base + "#/analyze/stability")
    ui.wait_for_selector("#chart-stability canvas", timeout=20000)
    ui.goto(ui.base + "#/comply/audit")
    ui.wait_for_selector("#au-verdict .verdict", timeout=20000)
    ui.goto(ui.base + "#/compare/hat")
    ui.wait_for_selector("#chart-hat canvas", timeout=30000)
    ui.goto(ui.base + "#/lab/chain")
    ui.select_option("#ch-dur", "600")
    ui.fill("#ch-hops", "3")
    ui.click("#ch-run")
    ui.wait_for_selector("#ch-table table", timeout=60000)
    ui.goto(ui.base + "#/lab/bench")
    ui.fill("#bench-hours", "2")
    ui.fill("#bench-seeds", "1")
    ui.click("#bench-run")
    ui.wait_for_selector("#bench-table table", timeout=120000)
    assert not ui.errors, ui.errors


def test_palette_keyboard_and_theme(ui):
    ui.goto(ui.base + "#/analyze/overview")
    ui.keyboard.press("Control+k")
    ui.keyboard.type("audit")
    ui.keyboard.press("Enter")
    ui.wait_for_function("location.hash === '#/comply/audit'")
    ui.keyboard.press("4")
    ui.wait_for_timeout(500)
    assert ui.evaluate("location.hash").startswith("#/lab/")
    ui.keyboard.press("t")
    assert ui.evaluate("document.documentElement.dataset.theme") in ("light", "dark")
    ui.keyboard.press("?")
    assert ui.evaluate("document.querySelector('#help').open")
    ui.keyboard.press("Escape")
    assert not ui.evaluate("document.querySelector('#help').open")
    assert not ui.errors, ui.errors


def test_narrow_screen_and_degenerate_data(ui):
    """Phone width: no page scrolls sideways. A dataset whose deviations are zero to numerical precision
    (a noise-free Circular T ramp) must not hang the log-scale charts."""
    ui.set_input_files("#file-input", [os.path.join(EX, "circular-t.example")])
    ui.wait_for_function("[...document.querySelectorAll('#datasets li .nm')].some(e => e.title.includes('circular-t'))",
                         timeout=20000)
    ui.evaluate("() => [...document.querySelectorAll('#datasets li')].find(li => li.querySelector('.nm').title"
                ".includes('circular-t')).click()")
    ui.set_viewport_size({"width": 390, "height": 844})
    before = len(ui.errors)
    try:
        for page in PAGES:
            ui.evaluate(f"() => location.hash = '#/{page}'")
            ui.wait_for_function("document.querySelector('#busy').hidden && "
                                 "!document.querySelector('.page.active .chart.loading')", timeout=15000)
            over = ui.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert over <= 1, f"{page} scrolls sideways by {over}px at 390 px"
        assert ui.errors[before:] == []
        # superseded renders must not leave charts of other pages marked as loading
        assert ui.evaluate("() => document.querySelectorAll('.page:not(.active) .chart.loading').length") == 0
    finally:
        ui.set_viewport_size({"width": 1400, "height": 900})


def test_column_mapping_dialog(ui, tmp_path):
    f = tmp_path / "instrument.csv"
    f.write_text("Time,TIE (ns),Delay (ns),Status\n"
                 + "".join(f"2026-10-20T10:00:{k:02d}Z,{12 + k % 3},{1520 + k},OK\n" for k in range(30)))
    ui.goto(ui.base + "#/analyze/overview")
    n = ui.evaluate("document.querySelectorAll('#datasets li').length")
    ui.set_input_files("#file-input", [str(f)])
    ui.wait_for_selector("#colmap[open]", timeout=20000)  # auto-detection fails, so the mapping dialog opens
    assert ui.input_value("#cm-units") == "ns" and ui.input_value("#cm-qty") == "te"
    assert "time=Time:iso" in ui.text_content("#cm-spec")
    ui.click("#colmap button[value=load]")
    ui.wait_for_function(f"document.querySelectorAll('#datasets li').length === {n + 1}", timeout=20000)
    assert "instrument.csv" in ui.text_content("#datasets")
    assert not ui.errors, ui.errors


def test_overview_health_strip(ui):
    ui.goto(ui.base + "#/analyze/overview")
    ui.wait_for_selector("#ov-health:not([hidden])", timeout=20000)
    ui.select_option("#ov-target", "0.1")
    ui.wait_for_function("document.querySelector('#ov-verdict').textContent !== '–'", timeout=20000)
    assert "max |offset|" in ui.text_content("#ov-health-text")
    assert ui.evaluate("localStorage.getItem('ntpstats.target')") == "0.1"
    assert not ui.errors, ui.errors


def test_phase4_pages_and_controls(ui):
    # Ensure 3 overlapping simulated internet datasets are selected (active + 2 ticked).
    for seed in (11, 12, 13):
        ui.goto(ui.base + "#/lab/simulate")
        ui.fill("#sim-hours", "6")
        ui.fill("#sim-seed", str(seed))
        before = ui.evaluate("document.querySelectorAll('#datasets li').length")
        ui.click("#presets [data-preset=internet]")
        ui.wait_for_function(f"document.querySelectorAll('#datasets li').length === {before + 1}", timeout=20000)
    ui.evaluate("""() => {
        const items = [...document.querySelectorAll('#datasets li')];
        for (const li of items) {
            const cb = li.querySelector('input[type=checkbox]');
            if (cb && !cb.disabled && cb.checked) cb.click();
        }
        const sims = items.filter(li => li.querySelector('.nm').title.includes('simulated internet (seed 1'));
        for (const li of sims.slice(0, -1)) {
            const cb = li.querySelector('input[type=checkbox]');
            if (cb && !cb.disabled && !cb.checked) cb.click();
        }
    }""")

    ui.goto(ui.base + "#/analyze/poll")
    ui.wait_for_selector("#po-cards .card", timeout=20000)
    ui.wait_for_selector("#po-table table", timeout=20000)
    ui.wait_for_selector("#chart-poll canvas", timeout=20000)

    ui.goto(ui.base + "#/compare/hat")
    ui.select_option("#hat-ci", "klts")
    ui.wait_for_selector("#chart-hat canvas", timeout=30000)
    ui.wait_for_function("document.querySelector('#hat-note').textContent.includes('KLTS')", timeout=20000)

    ui.goto(ui.base + "#/compare/khronos")
    ui.wait_for_selector("#chart-khronos canvas", timeout=30000)
    ui.wait_for_selector("#kh-table table", timeout=30000)

    ui.goto(ui.base + "#/comply/validate")
    ui.wait_for_selector("#va-verdict .verdict", timeout=20000)
    ui.wait_for_selector("#va-cards .card", timeout=20000)

    ui.goto(ui.base + "#/lab/chain")
    ui.select_option("#ch-class", "D")
    ui.select_option("#ch-delay", "p2p")
    ui.check("#ch-synce")
    ui.fill("#ch-tc", "2")
    ui.fill("#ch-hops", "3")
    ui.select_option("#ch-dur", "600")
    ui.click("#ch-run")
    ui.wait_for_function("document.querySelector('#ch-note').textContent.includes('IEEE 802.1AS')", timeout=60000)
    assert ui.query_selector("#ch-table table") is not None
    assert not ui.errors, ui.errors


def test_overhaul_tools_and_pages(ui):
    # Ensure a simulated dataset is active for bounds + offset scoring
    ui.goto(ui.base + "#/lab/simulate")
    ui.fill("#sim-hours", "6")
    ui.fill("#sim-seed", "21")
    before = ui.evaluate("document.querySelectorAll('#datasets li').length")
    ui.click("#presets [data-preset=internet]")
    ui.wait_for_function(f"document.querySelectorAll('#datasets li').length === {before + 1}", timeout=20000)

    # Comply -> Bounds against simulator truth + click row to switch envelope
    ui.goto(ui.base + "#/comply/bounds")
    ui.wait_for_selector("#bo-verdict .verdict", timeout=20000)
    ui.wait_for_selector("#chart-bounds canvas", timeout=20000)
    ui.wait_for_selector("#bo-table table", timeout=20000)
    ui.click("#bo-table tr[data-model=truetime]")
    ui.wait_for_function("document.querySelector('#bo-table tr[data-model=truetime]')?.classList.contains('selected')", timeout=10000)

    # Analyze -> Offset overlay + score strip
    ui.goto(ui.base + "#/analyze/offset")
    ui.select_option("#overlay", "kalman-dw")
    ui.wait_for_selector("#offset-scores:not([hidden])", timeout=20000)
    assert "better" in ui.text_content("#offset-scores") or "worse" in ui.text_content("#offset-scores")

    # Analyze -> Stability preset + noise TOML copy button
    ui.goto(ui.base + "#/analyze/stability")
    ui.click("#stab-presets [data-sp=metrology]")
    ui.wait_for_function("document.querySelector('#kinds [data-kind=pdev]').classList.contains('on')", timeout=10000)
    ui.check("#noisefit")
    ui.wait_for_selector("#noise-wrap:not([hidden])", timeout=20000)
    assert ui.query_selector("#copy-noise-toml") is not None

    # Lab -> Interop bundled dataset + test filter reload
    ui.goto(ui.base + "#/lab/interop")
    ui.click("#io-bundled")
    ui.wait_for_selector("#io-cards .card", timeout=30000)
    ui.select_option("#io-view", "summary")
    ui.wait_for_selector("#io-table table", timeout=20000)
    ui.select_option("#io-test", "ntp4")
    ui.wait_for_selector("#io-table table", timeout=20000)
    ui.select_option("#io-test", "")
    ui.wait_for_selector("#io-table table", timeout=20000)

    # Lab -> Simulate custom scenario builder
    ui.goto(ui.base + "#/lab/simulate")
    ui.evaluate("document.querySelector('#sim-custom-details').open = true")
    before = ui.evaluate("document.querySelectorAll('#datasets li').length")
    ui.fill("#sim-custom-form input[name=hours]", "4")
    ui.fill("#sim-custom-form input[name=name]", "custom-ui")
    ui.click("#sim-custom-form button[type=submit]")
    ui.wait_for_function(f"document.querySelectorAll('#datasets li').length === {before + 1}", timeout=20000)

    # Timing calculator dialog
    ui.click("#calc-btn")
    ui.wait_for_selector("#calc[open]", timeout=10000)
    ui.fill("#calc-freq", "10")
    assert "864 ms/day" in ui.text_content("#calc-freq-out")
    ui.keyboard.press("Escape")
    assert not ui.evaluate("document.querySelector('#calc').open")
    assert not ui.errors, ui.errors
