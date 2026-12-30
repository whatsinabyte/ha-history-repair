"""Browser tests for the frontend, driven against a real running server.

These exist because the JavaScript is where the user actually works — reading
the graph, clicking a bad point, correcting it — and none of it is exercised
by the Python suite. A rendered Chart.js canvas cannot be asserted on
pixel-by-pixel, but everything around it can: that the page loads its data,
that clicking a point opens the panel with the right values, that saving
reaches the API and the graph updates, and that the warnings a user must not
miss are actually on screen.

The server runs in-process against FakeAdapter, so no database is needed and
these run in CI alongside everything else.

Skipped unless Playwright and its browser are installed:

    .venv-check/bin/python -m pip install pytest-playwright
    .venv-check/bin/playwright install chromium

The engine is Chromium unless HR_BROWSER says otherwise, for a run in Safari's:

    .venv-check/bin/playwright install webkit
    HR_BROWSER=webkit .venv-check/bin/python -m pytest tests/test_browser.py
"""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import threading
import time
from collections.abc import Iterator
from socketserver import ThreadingMixIn
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import pytest

from hr_fakes import SEED_TIMESTAMPS, FakeAdapter
from hr_models import HealthReport, Quality, SensorTraits, SensorType

BROWSER = os.environ.get("HR_BROWSER", "chromium")

playwright_api = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_api.sync_playwright
expect = playwright_api.expect


class _QuietHandler(WSGIRequestHandler):
    """Keep the request log out of the pytest output."""

    def log_message(self, *args: Any) -> None:
        pass


class _ThreadedServer(ThreadingMixIn, WSGIServer):
    """One thread a request: a browser opens several connections at once, and
    WebKit waits on all of them, so a slow response must not block the rest."""

    daemon_threads = True


@pytest.fixture
def live_server(app: Any) -> Iterator[str]:
    """Serve the Flask app on an ephemeral port for the duration of a test.

    Port 0 lets the OS choose a free port, so parallel workers cannot collide
    on a fixed one.
    """
    server = make_server(
        "127.0.0.1", 0, app, server_class=_ThreadedServer, handler_class=_QuietHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.fixture
def page(live_server: str) -> Iterator[Any]:
    with sync_playwright() as playwright:
        browser = getattr(playwright, BROWSER).launch()
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        browser_page = context.new_page()
        errors: list[str] = []
        browser_page.on("pageerror", lambda exc: errors.append(str(exc)))
        browser_page.base_url = live_server  # type: ignore[attr-defined]
        yield browser_page
        context.close()
        browser.close()
        # A JavaScript exception must fail the test even when the assertions
        # happened to pass around it.
        assert not errors, f"JavaScript errors on the page: {errors}"


def _goto(page: Any, path: str) -> None:
    page.goto(f"{page.base_url}{path}", wait_until="networkidle")


ENTITY = "sensor.living_room_temperature"


_CONTRAST_RATIO_JS = """
(selector) => {
  const el = document.querySelector(selector);
  const style = getComputedStyle(el);
  // Pills and links don't paint their own background, so this walks up to
  // find the nearest ancestor that actually does.
  let bgEl = el;
  let bg = getComputedStyle(bgEl).backgroundColor;
  while (bgEl && bg === 'rgba(0, 0, 0, 0)') {
    bgEl = bgEl.parentElement;
    bg = bgEl ? getComputedStyle(bgEl).backgroundColor : 'rgb(255, 255, 255)';
  }
  function toRgb(c) {
    const m = c.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : [0, 0, 0];
  }
  function luminance([r, g, b]) {
    const [rs, gs, bs] = [r, g, b].map((c) => {
      const v = c / 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * rs + 0.7152 * gs + 0.0722 * bs;
  }
  const l1 = luminance(toRgb(style.color));
  const l2 = luminance(toRgb(bg));
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}
"""


class TestNoHorizontalOverflow:
    """No page should ever need a horizontal scrollbar, at any width.

    Every previous overflow report turned out to be a real bug in one
    specific element at one specific width — the table's column sizing, the
    heading's word-breaking, the header row's flex-wrap — found and fixed one
    at a time. This checks the general property directly, across a spread of
    real device widths and both the worst-case (very long names) and normal
    seeded data, so a *new* overflow-causing element gets caught here instead
    of by another manual report.
    """

    @pytest.mark.parametrize("width", [320, 375, 480, 600, 640, 700, 800, 1024])
    def test_entities_page_never_overflows(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        adapter.add_entity("sensor." + "x" * 80)
        adapter.add_entity("sensor.energy_total", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.energy_total", mean_type=0, has_sum=True)
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, "/")
        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= width, f"entities page overflows at {width}px: {body_width}px"

    @pytest.mark.parametrize("width", [320, 375, 480, 600, 640, 700, 800, 1024])
    def test_audit_page_never_overflows(self, page: Any, adapter: FakeAdapter, width: int) -> None:
        long_id = "sensor." + "y" * 80
        adapter.add_entity(long_id)
        adapter.add_state(long_id, 99, 1_700_000_000.0, "1.0")
        adapter.apply_correction(
            entity_id=long_id,
            state_id=99,
            expected_original="1.0",
            new_value="2.0",
            quality=Quality.SPIKE,
            note="a" * 80,
            created_by="a fairly long username",
        )
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, "/audit")
        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= width, f"audit page overflows at {width}px: {body_width}px"

    @pytest.mark.parametrize("width", [320, 375, 480, 600, 640, 700, 800, 1024])
    def test_entity_graph_page_never_overflows(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        long_id = "sensor." + "z" * 80
        adapter.add_entity(long_id)
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, f"/entity/{long_id}")
        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= width, f"entity page overflows at {width}px: {body_width}px"

    @pytest.mark.parametrize("width", [320, 375, 480, 600, 640, 700, 800, 1024])
    def test_onboarding_page_never_overflows(self, fresh_app: Any, width: int) -> None:
        # fresh_app (not yet onboarded) needs its own server, the same way
        # TestOnboarding below does — the shared `page`/`live_server`
        # fixtures are tied to the already-onboarded `app` fixture instead.
        server = make_server("127.0.0.1", 0, fresh_app, handler_class=_QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as playwright:
                browser = getattr(playwright, BROWSER).launch()
                page = browser.new_page()
                page.set_viewport_size({"width": width, "height": 900})
                page.goto(base, wait_until="networkidle")
                body_width = page.evaluate("() => document.documentElement.scrollWidth")
                assert body_width <= width, (
                    f"onboarding page overflows at {width}px: {body_width}px"
                )
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _banner_content_box(page: Any) -> dict[str, float]:
    return page.evaluate("""() => {
        const banner = document.querySelector('.banner');
        const cs = getComputedStyle(banner);
        const rect = banner.getBoundingClientRect();
        return {
            left: rect.left + parseFloat(cs.paddingLeft) + parseFloat(cs.borderLeftWidth),
            right: rect.right - parseFloat(cs.paddingRight) - parseFloat(cs.borderRightWidth),
        };
    }""")


class TestTableWidth:
    """The entities and corrections tables should be sized and positioned
    to exactly match .banner's own content box, not derived independently.

    Two earlier attempts each shrank the table by a number reasoned out on
    its own (a calc() on the table, then extra container padding, then a
    further shrink after a rounded-corner clash) — every one of them passed
    its own test yet still didn't look right, because each invented its own
    number instead of reusing one already agreed to be correct: .banner's.
    This checks the table's left and right edges land exactly where
    .banner's text does, since both containers (.card and .banner) already
    sit at the same left/right position in the page.
    """

    def test_the_entity_table_matches_the_banner_exactly(self, page: Any) -> None:
        page.set_viewport_size({"width": 900, "height": 900})
        _goto(page, "/")
        banner_box = _banner_content_box(page)
        table_box = page.evaluate("""() => {
            const rect = document.querySelector('.entity-table').getBoundingClientRect();
            return {left: rect.left, right: rect.right};
        }""")
        assert abs(table_box["left"] - banner_box["left"]) < 1
        assert abs(table_box["right"] - banner_box["right"]) < 1

    def test_the_audit_table_matches_the_banner_exactly(self, page: Any) -> None:
        page.set_viewport_size({"width": 900, "height": 900})
        _goto(page, "/audit")
        banner_box = _banner_content_box(page)
        table_box = page.evaluate("""() => {
            const rect = document.querySelector('.audit-table').getBoundingClientRect();
            return {left: rect.left, right: rect.right};
        }""")
        assert abs(table_box["left"] - banner_box["left"]) < 1
        assert abs(table_box["right"] - banner_box["right"]) < 1


class TestMobileStackedRowsFitTheScreen:
    """Below the 640px breakpoint, each table row becomes its own block-level
    "card" (.stack-table tr), inset from the screen edge by its own 12px
    side margin.

    That margin combined with an explicit `width: 100%` on the same rule
    computed to 24px *wider* than the table itself — width and margin are
    independent in CSS, so `width: 100%` does not leave room for margin the
    way `width: auto` does. On a narrow phone this pushed each row a few
    pixels past the right edge of the actual viewport. Found on a real
    iPhone via Safari's dev tools — this project's own browser tests all run
    at desktop-ish sizes and never exercised a viewport this narrow with
    `TestNoHorizontalOverflow`'s style of check on the *rows themselves*
    (that suite checks `document.documentElement.scrollWidth`, which missed
    this because the ~3px row overflow never actually forced the whole page
    to grow — WebKit and Chromium both just let the row visually spill past
    its own container without enlarging the document).
    """

    @pytest.mark.parametrize("width", [320, 375, 390, 414, 480, 600])
    def test_no_row_extends_past_the_viewport(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        adapter.add_entity("sensor." + "x" * 80)
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, "/")
        max_row_right = page.evaluate("""() => {
            const rows = Array.from(document.querySelectorAll('.entity-table tbody tr'));
            return Math.max(...rows.map((tr) => tr.getBoundingClientRect().right));
        }""")
        assert max_row_right <= width, f"a row extends to {max_row_right}px at {width}px wide"


class TestColorContrast:
    """WCAG-style contrast checks, in both the light and dark palettes.

    Not a full accessibility audit — just the specific pattern that was
    reported unreadable: a semantic colour (accent/danger/warn/ok) used
    directly as text or a pill's colour, against whatever surface it sits on.
    Home Assistant add-ons cannot ask the viewer which theme they use —
    Ingress has no such setting — so both prefers-color-scheme palettes have
    to hold up on their own.
    """

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    def test_pill_colours_are_readable_against_their_background(
        self, page: Any, adapter: FakeAdapter, scheme: str
    ) -> None:
        adapter.add_entity("sensor.energy_total", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.energy_total", mean_type=0, has_sum=True)
        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        page.emulate_media(color_scheme=scheme)
        _goto(page, "/")

        # 3:1 is the WCAG AA threshold for large/bold text and UI components
        # (not the stricter 4.5:1 for small body text) — pills use a bold,
        # small-but-not-tiny label, which is the category that threshold
        # actually covers.
        for selector in (".pill.measurement", ".pill.counter", ".pill.corrected"):
            ratio = page.evaluate(_CONTRAST_RATIO_JS, selector)
            assert ratio >= 3.0, f"{selector} in {scheme} mode: contrast {ratio:.2f}, need >= 3.0"

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    def test_bare_links_are_readable_against_their_background(self, page: Any, scheme: str) -> None:
        # Regression: "Export CSV" is a plain <a> with no rule of its own
        # matching it (unlike td a, or .topbar nav a) — it fell back to the
        # browser's unstyled default link colour, a fixed dark blue that
        # never adapted to this app's theme and read as barely legible
        # dark-blue-on-black once the surface actually went dark.
        page.emulate_media(color_scheme=scheme)
        _goto(page, "/audit")
        ratio = page.evaluate(_CONTRAST_RATIO_JS, "#export-csv")
        assert ratio >= 3.0, f"#export-csv in {scheme} mode: contrast {ratio:.2f}, need >= 3.0"


class TestEntityBrowser:
    def test_every_column_header_has_hover_help(self, page: Any) -> None:
        _goto(page, "/")
        headers = page.locator(".entity-table thead th")
        count = headers.count()
        assert count == 5
        for i in range(count):
            title = headers.nth(i).get_attribute("title")
            assert title, f"column {i} has no hover help"

    def test_lists_entities_with_their_sensor_type(self, page: Any) -> None:
        _goto(page, "/")
        row = page.locator("tr", has_text=ENTITY)
        expect(row).to_be_visible()
        expect(row.locator(".pill")).to_have_text("measurement")

    def test_a_removed_entity_shows_its_last_reading_and_says_it_was_removed(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        adapter.add_entity("sensor.gone", SensorType.MEASUREMENT)
        adapter.add_state("sensor.gone", 800, SEED_TIMESTAMPS[0] - 7200, "21.5")
        adapter.add_state("sensor.gone", 801, SEED_TIMESTAMPS[0] - 3600, "")
        _goto(page, "/")
        row = page.locator("tr", has_text="sensor.gone")
        expect(row).to_contain_text("21.5")
        expect(row.locator(".pill", has_text="removed")).to_be_visible()
        expect(
            page.locator("tr", has_text=ENTITY).locator(".pill", has_text="removed")
        ).to_have_count(0)

    def test_search_filters_the_table(self, page: Any, adapter: FakeAdapter) -> None:
        adapter.add_entity("sensor.garden_humidity")
        _goto(page, "/")
        page.fill("#search", "garden")
        expect(page.locator("tr", has_text="sensor.garden_humidity")).to_be_visible()
        expect(page.locator("tr", has_text=ENTITY)).to_have_count(0)

    def test_an_entity_links_through_to_its_graph(self, page: Any) -> None:
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        # It opens under its row, in the overview, rather than replacing it.
        frame = page.frame_locator("tr.detail iframe")
        expect(frame.locator("h1")).to_contain_text(ENTITY)
        expect(page.locator("#search")).to_be_visible()
        page.click("tr.detail >> text=Close")
        expect(page.locator("tr.detail")).to_have_count(0)

    def test_an_open_sensor_lines_up_with_the_cards_on_a_phone(self, page: Any) -> None:
        page.set_viewport_size({"width": 375, "height": 812})
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        expect(page.frame_locator("tr.detail iframe").locator("h1")).to_be_visible()
        edges = page.evaluate(
            """() => ['#entity-rows tr:not(.detail)', 'tr.detail'].map((s) => {
                const r = document.querySelector(s).getBoundingClientRect();
                return [r.left, r.right];
            })"""
        )
        # The open sensor has the same left and right edge as the cards.
        assert abs(edges[0][0] - edges[1][0]) <= 3
        assert abs(edges[0][1] - edges[1][1]) <= 3
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 375

    def test_escape_closes_an_open_sensor_and_returns_to_its_row(self, page: Any) -> None:
        _goto(page, "/")
        link = page.locator(f"#entity-rows a[href*='{ENTITY}']")
        link.click()
        frame = page.frame_locator("tr.detail iframe")
        expect(frame.locator("h1")).to_be_visible()
        # From inside the sensor, and from the overview around it.
        frame.locator("h1").click()
        page.keyboard.press("Escape")
        expect(page.locator("tr.detail")).to_have_count(0)
        expect(link).to_be_focused()
        link.click()
        expect(frame.locator("h1")).to_be_visible()
        page.locator("h1").first.click()
        page.keyboard.press("Escape")
        expect(page.locator("tr.detail")).to_have_count(0)

    def test_back_closes_an_open_sensor_and_forward_opens_it_again(self, page: Any) -> None:
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        expect(page.locator("tr.detail")).to_have_count(1)
        assert ENTITY in page.url
        page.go_back()
        expect(page.locator("tr.detail")).to_have_count(0)
        assert "#open=" not in page.url
        page.go_forward()
        expect(page.locator("tr.detail")).to_have_count(1)
        # Close uses the same step, so Back afterwards stays in the app.
        page.click("tr.detail >> text=Close")
        expect(page.locator("tr.detail")).to_have_count(0)
        assert page.url.rstrip("/").split("/")[-1] == "" or "#open=" not in page.url

    def test_the_bar_names_the_open_sensor(self, page: Any) -> None:
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        expect(page.locator("tr.detail .detail-title")).to_contain_text("living")

    @pytest.mark.parametrize("width", [375, 1200])
    def test_the_bar_with_the_close_button_stays_in_view_while_the_sensor_is_read(
        self, page: Any, width: int
    ) -> None:
        # On a phone the row is a card; on a desktop it is a table row, whose scroll wrapper
        # must not become the thing the bar sticks to.
        page.set_viewport_size({"width": width, "height": 500})
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        expect(
            page.frame_locator("tr.detail iframe, li.detail iframe").locator("h1")
        ).to_be_visible()
        bar = page.locator(".detail .detail-bar")
        page.evaluate(
            "() => { const d = document.querySelector('.detail');"
            " const r = d.getBoundingClientRect();"
            " d.querySelector('iframe').style.height = '2000px';"
            " window.scrollTo(0, window.scrollY + r.top + 600); }"
        )
        top = bar.evaluate("el => el.getBoundingClientRect().top")
        assert -1 <= top <= 4, f"the bar scrolled out of view (top {top}px)"

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    def test_the_bar_hides_what_scrolls_under_it(self, page: Any, scheme: str) -> None:
        # A see-through bar lets the sensor's own text run through its title.
        page.emulate_media(color_scheme=scheme)
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        expect(page.locator("tr.detail .detail-bar")).to_be_visible()
        alpha = page.locator("tr.detail .detail-bar").evaluate(
            "el => { const c = getComputedStyle(el).backgroundColor;"
            " const m = c.match(/[\\d.]+/g).map(Number);"
            " return c.startsWith('color(') ? (m.length > 4 ? m[m.length - 1] : 1)"
            " : (m.length > 3 ? m[3] : 1); }"
        )
        assert alpha == 1, f"the bar's background is not opaque: alpha {alpha}"

    def test_the_close_button_is_on_the_right_and_large_enough_on_a_phone(self, page: Any) -> None:
        page.set_viewport_size({"width": 375, "height": 812})
        _goto(page, "/")
        page.click(f"a[href*='{ENTITY}']")
        button = page.locator("tr.detail .detail-bar button")
        expect(button).to_be_visible()
        box = button.bounding_box()
        assert box is not None
        assert box["height"] >= 44
        assert box["x"] + box["width"] > 375 / 2

    def test_an_open_sensor_is_opened_again_from_the_address(self, page: Any) -> None:
        _goto(page, f"/#open={ENTITY}")
        # The list loads first and the frame after it, which a loaded machine can stretch.
        expect(page.frame_locator("tr.detail iframe").locator("h1")).to_contain_text(
            ENTITY, timeout=15000
        )

    def test_the_entity_table_fits_a_phone_screen_without_page_overflow(self, page: Any) -> None:
        page.set_viewport_size({"width": 375, "height": 812})  # iPhone-sized
        _goto(page, "/")
        row = page.locator("tr", has_text=ENTITY)
        expect(row).to_be_visible()

        # The table's own .table-scroll wrapper may scroll internally, but the
        # page itself must never need a horizontal scrollbar — that was the
        # actual complaint (the table was "way too wide").
        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= 375

        # Below this width the table stops looking like a table at all — each
        # row becomes its own card, and the header (which only made sense
        # labelling columns side by side) disappears entirely.
        expect(page.locator("thead")).to_be_hidden()

        # Hidden at this width to make room, not merely scrolled off — it is
        # the lowest-priority field for finding and jumping into an entity.
        expect(row.locator("td[data-label='Last updated']")).to_be_hidden()

        # The remaining fields must still actually be there and readable —
        # stacking must not have silently dropped anything.
        expect(row.locator("td[data-label='Type']")).to_be_visible()
        expect(row.locator("td[data-label='Corrections']")).to_be_visible()

    def test_a_very_long_entity_name_does_not_break_the_tables_alignment(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Regression: auto table layout sizes each column to its widest cell —
        # one long, unbreakable entity_id stretched that whole column (and
        # therefore the table's width), shifting every other row out of
        # alignment with the header above it, however short their own values
        # were. A width just above the mobile stacking breakpoint (640px), so
        # this is testing the desktop table layout, not the stacked cards.
        page.set_viewport_size({"width": 700, "height": 900})
        long_id = "sensor." + "x" * 120
        adapter.add_entity(long_id)
        _goto(page, "/")
        row = page.locator("tr", has_text=long_id)
        expect(row).to_be_visible()

        table_width = page.evaluate(
            "() => document.querySelector('.entity-table').getBoundingClientRect().width"
        )
        # Fixed layout means every row's columns line up at the same x
        # position regardless of content — checking the header and the long
        # row's first column share a boundary is a direct check of exactly
        # what "alignment" means here, not just that nothing overflows.
        header_cell_right = page.evaluate(
            "() => document.querySelector('.entity-table thead th').getBoundingClientRect().right"
        )
        long_row_cell_right = page.evaluate(
            "(el) => el.getBoundingClientRect().right", row.locator("td").first.element_handle()
        )
        assert abs(header_cell_right - long_row_cell_right) < 1

        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= 700
        assert table_width <= 700

    def test_the_filter_survives_a_round_trip_through_the_topbar_nav(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Distinct from the "?from=" back-link tests below: this is the
        # topbar's own "Entities"/"Corrections" links, which carry no query
        # string of their own — a bare "/" navigation, exactly what used to
        # silently reset the search and type filter every time.
        adapter.add_entity("sensor.garden_humidity")
        _goto(page, "/")
        page.fill("#search", "garden")
        expect(page.locator("tr", has_text=ENTITY)).to_have_count(0)

        page.click(".topbar nav a:has-text('Corrections')")
        page.wait_for_load_state("networkidle")
        expect(page.locator("h1")).to_contain_text("Corrections")

        page.click(".topbar nav a:has-text('Entities')")
        page.wait_for_load_state("networkidle")
        expect(page.locator("#search")).to_have_value("garden")
        expect(page.locator("tr", has_text="sensor.garden_humidity")).to_be_visible()
        expect(page.locator("tr", has_text=ENTITY)).to_have_count(0)

    def test_back_to_entities_preserves_the_search_filter(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Regression: "Back to entities" used to be a plain link to "/",
        # always resetting to the first page with no filter — losing exactly
        # the search a user had just used to find the entity they clicked.
        adapter.add_entity("sensor.garden_humidity")
        _goto(page, "/")
        page.fill("#search", "garden")
        # Both entities are present in the unfiltered list, so waiting for
        # garden_humidity to appear proves nothing about whether the debounced
        # search has actually applied yet — waiting for the *other* entity to
        # disappear is what proves the filtered reload (and its URL update)
        # has completed.
        expect(page.locator("tr", has_text=ENTITY)).to_have_count(0)

        page.click("a[href*='sensor.garden_humidity']")
        expect(page.frame_locator("tr.detail iframe").locator("h1")).to_contain_text(
            "sensor.garden_humidity"
        )
        # The search is untouched while a sensor is open, and after closing it.
        expect(page.locator("#search")).to_have_value("garden")
        page.click("tr.detail >> text=Close")
        expect(page.locator("#search")).to_have_value("garden")
        expect(page.locator("tr", has_text="sensor.garden_humidity")).to_be_visible()
        expect(page.locator("tr", has_text=ENTITY)).to_have_count(0)

    def test_back_to_entities_preserves_the_page_offset(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Regression: paging to page 2 and then clicking through to an entity
        # used to lose the offset the same way search was lost above — and,
        # separately, an earlier fix for this relied on document.referrer /
        # history.back(), which does not work at all once Home Assistant's
        # real Ingress panel renders the add-on inside an iframe (iframes get
        # a "no-referrer" policy, so referrer is empty there even though it
        # is populated in this test's plain, non-iframed page).
        for i in range(60):
            adapter.add_entity(f"sensor.extra_{i:02d}")
        _goto(page, "/")
        expect(page.locator("#page-info")).to_contain_text("1–50")

        page.click("#next")
        expect(page.locator("#page-info")).to_contain_text("51–")
        first_row = page.locator("#entity-rows tr").first
        first_row_text = first_row.inner_text()

        first_row.locator("a").first.click()
        expect(page.frame_locator("tr.detail iframe").locator("h1")).to_be_visible()
        page.click("tr.detail >> text=Close")
        expect(page.locator("tr.detail")).to_have_count(0)
        expect(page.locator("#page-info")).to_contain_text("51–")
        assert page.locator("#entity-rows tr").first.inner_text() == first_row_text

    def test_the_type_filter_narrows_the_table(self, page: Any, adapter: FakeAdapter) -> None:
        adapter.add_entity("sensor.energy_total", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.energy_total", mean_type=0, has_sum=True)
        _goto(page, "/")
        expect(page.locator("tr", has_text=ENTITY)).to_be_visible()

        page.select_option("#type-filter", "counter")
        expect(page.locator("tr", has_text=ENTITY)).to_have_count(0)
        expect(page.locator("tr", has_text="sensor.energy_total")).to_be_visible()

    def test_clicking_a_sortable_header_toggles_direction(self, page: Any) -> None:
        _goto(page, "/")
        expect(page.locator("tr", has_text=ENTITY)).to_be_visible()

        header = page.locator("th.sortable[data-sort='entity_id']")
        page.click("th.sortable[data-sort='entity_id']")
        page.wait_for_load_state("networkidle")
        expect(header).to_have_class(re.compile(r"sort-desc"))

        page.click("th.sortable[data-sort='entity_id']")
        page.wait_for_load_state("networkidle")
        expect(header).to_have_class(re.compile(r"sort-asc"))

    def test_sorting_by_corrections_puts_the_corrected_entity_first(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Alphabetically this would sort before ENTITY; a correction-count
        # sort has to actually reorder the table, not just relabel a header.
        adapter.add_entity("sensor.aaa_first_alphabetically")
        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        _goto(page, "/")
        expect(page.locator("tr", has_text=ENTITY)).to_be_visible()

        page.click("th.sortable[data-sort='corrections']")
        page.wait_for_load_state("networkidle")
        first_row = page.locator("#entity-rows tr").first
        expect(first_row).to_contain_text(ENTITY)


class TestHiddenAttributeActuallyHides:
    """Every element that starts with the `hidden` attribute in the templates
    must actually render hidden — not just report `.hidden === true` on the
    DOM property, which a broken stylesheet can leave true while the element
    still paints.

    This exists because of a real bug: `.row` and `.readout` both set
    `display: flex` with no `[hidden]` exception, and an author stylesheet
    rule always beats the browser's own UA default for `[hidden]` — even at
    matching specificity — so every `.row`/`.readout` element rendered
    regardless of its `hidden` attribute. `p-cascade-ack-row` (a `.row`)
    showed the counter-cascade checkbox for every entity, permanently,
    whether or not it was ever a counter — reported as "the checkbox has no
    effect on Save", which traced back to this rather than to any JS logic.
    Checking `to_be_hidden()` (real rendered visibility) for every
    `hidden`-attributed element on first load, across both pages that use
    this pattern, catches the whole class rather than one element at a time.
    """

    def test_every_initially_hidden_element_on_the_entity_page_is_hidden(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        ids = page.evaluate("() => [...document.querySelectorAll('[hidden]')].map((el) => el.id)")
        assert ids, "expected at least one hidden element on the entity page"
        for element_id in ids:
            expect(page.locator(f"#{element_id}")).to_be_hidden()

    def test_every_hidden_element_inside_the_open_correction_panel_is_hidden(
        self, page: Any
    ) -> None:
        # A hidden descendant nested inside another correctly-hidden ancestor
        # (#panel, whose own `hidden` handling works) stays invisible either
        # way, masking a broken `hidden` rule on the descendant itself until
        # the ancestor becomes visible — exactly what let `.row`'s bug hide
        # from the check above. Opening the panel is what actually exposes
        # p-cascade-ack-row (a non-counter entity, so it should stay hidden
        # once the panel is open) to a real rendering check.
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        found = page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const index = chart.data.datasets[0].data.findIndex((p) => p.y === -2000);
                if (index < 0) return false;
                chart.options.onClick(null, [{ datasetIndex: 0, index }], chart);
                return true;
            }"""
        )
        assert found
        expect(page.locator("#panel")).to_be_visible()
        ids = page.evaluate(
            "() => [...document.querySelectorAll('#panel [hidden]')].map((el) => el.id)"
        )
        assert ids, "expected at least one hidden element inside the open panel"
        for element_id in ids:
            expect(page.locator(f"#{element_id}")).to_be_hidden()

    def test_every_hidden_element_inside_the_open_bulk_panel_is_hidden(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Same masking risk as the correction panel above, for #bulk-panel's
        # own descendants (bulk-skip-row is a .readout, bulk-cascade-ack-row
        # is a .row — both classes that had this exact bug).
        entity_id = "sensor.hidden_check_bulk"
        adapter.add_entity(entity_id, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(entity_id, mean_type=1, has_sum=False)
        base = SEED_TIMESTAMPS[0] - 7200
        for i in range(12):
            adapter.add_state(entity_id, 600 + i, base + i * 300, "20.0")
        _goto(page, f"/entity/{entity_id}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        page.click("#bulk-toggle")
        coords = page.evaluate(
            """([startTs, endTs]) => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const rect = document.getElementById('chart').getBoundingClientRect();
                return {
                    x1: rect.left + chart.scales.x.getPixelForValue(startTs * 1000),
                    x2: rect.left + chart.scales.x.getPixelForValue(endTs * 1000),
                    y: rect.top + rect.height / 2,
                };
            }""",
            [base + 150, base + 3150],
        )
        page.mouse.move(coords["x1"], coords["y"])
        page.mouse.down()
        page.mouse.move(coords["x2"], coords["y"], steps=8)
        page.mouse.up()
        expect(page.locator("#bulk-panel")).to_be_visible()
        ids = page.evaluate(
            "() => [...document.querySelectorAll('#bulk-panel [hidden]')].map((el) => el.id)"
        )
        assert ids, "expected at least one hidden element inside the open bulk panel"
        for element_id in ids:
            expect(page.locator(f"#{element_id}")).to_be_hidden()

    def test_every_initially_hidden_element_on_the_audit_page_is_hidden(self, page: Any) -> None:
        _goto(page, "/audit")
        ids = page.evaluate("() => [...document.querySelectorAll('[hidden]')].map((el) => el.id)")
        for element_id in ids:
            if not element_id:
                continue
            expect(page.locator(f"#{element_id}")).to_be_hidden()


class TestGraphPage:
    def test_points_are_at_their_final_position_immediately_no_entrance_animation(
        self, page: Any
    ) -> None:
        # Chart.js's default ~1000ms entrance animation re-runs on every
        # range change and every prev/next page, not just the first load —
        # and hit-testing happens against wherever a point currently is
        # mid-animation, so a real click right after the data changes could
        # land on the wrong point, or none, on a slower device before it
        # settles. Verified directly: a point's rendered position is
        # compared immediately after load against its own position a moment
        # later — if animation were still running, those would differ.
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        immediately, later = page.evaluate(
            """() => new Promise((resolve) => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const meta = () => {
                    const m = chart.getDatasetMeta(0).data[0];
                    return { x: m.x, y: m.y };
                };
                const first = meta();
                setTimeout(() => resolve([first, meta()]), 300);
            })"""
        )
        assert immediately == later, (
            f"point moved after render ({immediately} -> {later}) — animation is not off"
        )

    def test_the_30_day_axis_labels_do_not_overlap_on_a_phone_screen(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Reported: on an iPhone-width screen, the 30-day view's date labels
        # ("28 Aug 2026") ran into each other. Confirmed by measuring actual
        # rendered label bounding boxes (canvas text has no DOM box to read
        # directly) at several phone widths — Chart.js's own autoSkip left
        # adjacent labels overlapping by up to 14px, using its default 3px
        # autoSkipPadding, too tight for this axis's actual label width.
        # Checks the real rendered gap between every adjacent pair of ticks,
        # not just that *a* fix was applied, so a future change that
        # reintroduces crowding — e.g. a longer date format — fails this too.
        entity_id = "sensor.month_of_data"
        adapter.add_entity(entity_id, SensorType.MEASUREMENT)
        now = time.time()
        for i in range(32 * 24):
            adapter.add_state(entity_id, 2000 + i, now - i * 3600, "20.0")
        page.set_viewport_size({"width": 375, "height": 812})
        _goto(page, f"/entity/{entity_id}")
        page.select_option("#range", "2592000")
        page.wait_for_load_state("networkidle")

        boxes = page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const scale = chart.scales.x;
                const ticks = scale.ticks;
                const ctx = chart.ctx;
                const computed = getComputedStyle(chart.canvas);
                ctx.font = `${computed.fontSize} ${computed.fontFamily}`;
                return ticks.map((t, i) => {
                    const x = scale.getPixelForTick(i);
                    const w = ctx.measureText(t.label).width;
                    return { label: t.label, left: x - w / 2, right: x + w / 2 };
                });
            }"""
        )
        assert len(boxes) >= 2, "expected more than one tick on a 30-day view"
        for prev, cur in itertools.pairwise(boxes):
            gap = cur["left"] - prev["right"]
            assert gap >= 0, f"{prev['label']!r} overlaps {cur['label']!r} by {-gap:.1f}px"

    def test_the_header_row_wraps_instead_of_overflowing_on_a_phone_screen(self, page: Any) -> None:
        # Regression: .spread (title block + sensor-type pill + "Back to
        # entities") had no flex-wrap, so a long entity_id squeezed against
        # the pill and button overflowed the screen instead of stacking —
        # unlike the entities and corrections tables, which stack cleanly.
        page.set_viewport_size({"width": 375, "height": 812})
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#picker-toggle")).to_be_visible()

        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= 375

    def test_a_long_entity_id_wraps_instead_of_overflowing_the_heading(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Regression: flex-wrap on .spread (fixed above) only lets the *row*
        # wrap — the <h1> and the entity_id subtitle beneath it are each a
        # single long unbroken string with no spaces, which overflows its own
        # container width rather than wrapping onto a second line regardless
        # of whether the row around it wraps.
        long_id = "sensor." + "x" * 60
        adapter.add_entity(long_id)
        page.set_viewport_size({"width": 375, "height": 812})
        _goto(page, f"/entity/{long_id}")
        expect(page.locator("h1")).to_contain_text(long_id)

        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= 375

    def test_a_slow_period_change_shows_a_visible_loading_state(
        self, page: Any, adapter: FakeAdapter, monkeypatch: Any
    ) -> None:
        # The chart canvas does not clear while new data loads, so on a fast
        # connection switching period could look like nothing happened until
        # the new data suddenly appears — this is the regression that
        # complaint described. Delaying the server's own response (rather
        # than intercepting the request in Playwright) is what makes the
        # in-flight window long enough to assert on: Playwright's sync API
        # cannot resume an intercepted route from a background thread without
        # blocking its own driver thread, which would stall this test's
        # assertions right along with the request.
        real_fetch_states = adapter.fetch_states

        def _slow_fetch_states(*args: Any, **kwargs: Any) -> Any:
            time.sleep(0.5)
            return real_fetch_states(*args, **kwargs)

        monkeypatch.setattr(adapter, "fetch_states", _slow_fetch_states)

        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")

        page.click("#range-prev")
        expect(page.locator("#chart-loading")).to_be_visible()
        expect(page.locator("#range-prev")).to_be_disabled()
        expect(page.locator("#range-next")).to_be_disabled()
        expect(page.locator("#range")).to_be_disabled()

        page.wait_for_load_state("networkidle")
        expect(page.locator("#chart-loading")).to_be_hidden()
        expect(page.locator("#range")).to_be_enabled()

    def test_the_chart_renders_with_the_loaded_points(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#chart")).to_be_visible()
        # The count only appears once load() has finished and the dataset is in.
        expect(page.locator("#point-count")).to_contain_text("points plotted")

        plotted = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart')).data.datasets[0].data.length"
        )
        assert plotted == 3

    def test_readings_that_are_not_numbers_are_marked_and_counted(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # "unknown" and "unavailable" are real readings (a dropout, an integration
        # restart). They are marked along the bottom of the graph and counted, never
        # silently left out.
        adapter.add_state(ENTITY, 900, SEED_TIMESTAMPS[2] + 100, "unknown")
        adapter.add_state(ENTITY, 901, SEED_TIMESTAMPS[2] + 200, "unavailable")
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text(
            "2 readings unavailable or unknown, marked along the bottom"
        )
        marks = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart'))"
            ".data.datasets[1].data.map((d) => d.text)"
        )
        assert sorted(marks) == ["unavailable", "unknown"]
        # The marks have a scale of their own: the readings stay on the value scale.
        axes = page.evaluate(
            "() => { const c = Chart.getChart(document.getElementById('chart'));"
            " return [c.getDatasetMeta(0).yAxisID, c.getDatasetMeta(1).yAxisID]; }"
        )
        assert axes == ["y", "marks"]

    def test_a_graph_without_such_readings_says_nothing_about_them(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        expect(page.locator("#point-count")).not_to_contain_text("unavailable")
        marks = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart')).data.datasets[1].data.length"
        )
        assert marks == 0

    def test_clicking_a_mark_explains_it_and_offers_no_correction(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        adapter.add_state(ENTITY, 900, SEED_TIMESTAMPS[2] + 100, "unavailable")
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("unavailable or unknown")
        page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const mark = chart.getDatasetMeta(1).data[0].getProps(['x', 'y'], true);
                const canvas = document.getElementById('chart');
                const box = canvas.getBoundingClientRect();
                canvas.dispatchEvent(new MouseEvent('click', {
                    clientX: box.left + mark.x, clientY: box.top + mark.y, bubbles: true,
                }));
            }"""
        )
        expect(page.locator("#panel")).to_be_visible()
        expect(page.locator("#p-value")).to_have_text("unavailable")
        expect(page.locator("#p-not-a-number")).to_be_visible()
        expect(page.locator("#p-form")).to_be_hidden()
        expect(page.locator("#p-extend")).to_be_hidden()

    def test_backfilled_points_are_shown_explained_and_not_clickable(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # A range reaching further back than raw states survive backfills
        # from long-term statistics — see docs/long-term-statistics-graph-design.md.
        # The web-layer merge itself is covered by test_web.py's
        # TestStatesApiBackfill; this confirms the frontend actually renders
        # the result distinctly, explains it, and refuses to open the
        # correction panel for one.
        from hr_statistics import HOURLY_SECONDS

        entity_id = "sensor.long_history"
        adapter.add_entity(entity_id, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(entity_id, mean_type=1, has_sum=False)
        earliest_state_ts = SEED_TIMESTAMPS[0]
        adapter.add_state(entity_id, 900, earliest_state_ts, "20.0")
        adapter.add_hourly_statistics(entity_id, earliest_state_ts - HOURLY_SECONDS, mean=15.0)

        _goto(page, f"/entity/{entity_id}")
        page.select_option("#range", "2592000")  # 30 days, reaches past the seeded gap
        page.wait_for_timeout(300)

        # Only what can be corrected is drawn until the averages are asked for.
        expect(page.locator("#backfill-notice")).to_contain_text("No readings before")
        plotted = (
            "() => Chart.getChart(document.getElementById('chart'))"
            ".data.datasets[0].data.map(p => p.source)"
        )
        assert set(page.evaluate(plotted)) == {"state"}

        page.click("#backfill-toggle")
        expect(page.locator("#backfill-notice")).to_contain_text("view only")

        sources = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart'))"
            ".data.datasets[0].data.map(p => p.source)"
        )
        assert "statistics" in sources
        assert "state" in sources

        # Clicking the backfilled point must not open the correction panel —
        # there is nothing there to correct.
        index = sources.index("statistics")
        page.evaluate(
            f"""() => {{
                const chart = Chart.getChart(document.getElementById('chart'));
                const meta = chart.getDatasetMeta(0);
                const rect = meta.data[{index}].getProps(['x', 'y'], true);
                const canvas = document.getElementById('chart');
                const box = canvas.getBoundingClientRect();
                canvas.dispatchEvent(new MouseEvent('click', {{
                    clientX: box.left + rect.x, clientY: box.top + rect.y, bubbles: true,
                }}));
            }}"""
        )
        expect(page.locator("#panel")).to_be_hidden()
        expect(page.locator("#toast")).to_contain_text("not corrected")

    def test_the_statistics_notice_is_shown(self, page: Any) -> None:
        # Corrections now rebuild the statistics buckets as well, but Home
        # Assistant caches statistics in memory, so the user has to be told a
        # restart may be needed before they conclude nothing happened.
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator(".notice", has_text="Statistics are corrected too")).to_be_visible()
        expect(page.locator(".notice", has_text="restart Home Assistant")).to_be_visible()

    def test_a_counter_sensor_warns_about_its_running_totals(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        adapter.add_entity("sensor.energy_total", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.energy_total", mean_type=0, has_sum=True)
        adapter.add_state("sensor.energy_total", 9, 1_700_000_000.0, "999999.0")
        _goto(page, "/entity/sensor.energy_total")
        expect(page.locator(".notice", has_text="Counter.")).to_be_visible()

    def test_truncation_is_announced_when_the_range_holds_more(
        self, page: Any, adapter: FakeAdapter, monkeypatch: Any
    ) -> None:
        from hr_models import StateSeries

        real = adapter.fetch_states

        def _small(
            entity_id: str, start: float, end: float, limit: int = 20000, **_: Any
        ) -> StateSeries:
            return real(entity_id, start, end, limit=2)

        monkeypatch.setattr(adapter, "fetch_states", _small)
        _goto(page, f"/entity/{ENTITY}")
        notice = page.locator("#truncation-notice")
        expect(notice).to_be_visible()
        expect(notice).to_contain_text("Showing the newest 2 readings")

    def test_the_seeded_outlier_is_highlighted_as_a_candidate(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("suspect")

        flagged = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart'))"
            ".data.datasets[0].data.filter((p) => p.candidate).map((p) => p.y)"
        )
        assert flagged == [-2000.0]

    def test_the_chart_uses_a_fixed_date_time_format(self, page: Any) -> None:
        # Not locale-derived: relying on the ambient browser/WebView locale
        # was tried and found to render US-style 12-hour dates inside Home
        # Assistant's own Ingress panel for a viewer whose system was actually
        # set to 24-hour, day-month-year — the browser's default locale is not
        # a reliable stand-in for the viewer's real preference. A fixed format
        # is deterministic and correct everywhere instead.
        _goto(page, f"/entity/{ENTITY}")
        options = page.evaluate("() => Chart.getChart(document.getElementById('chart')).options")
        assert options["scales"]["x"]["time"]["tooltipFormat"] == "d MMM yyyy, HH:mm:ss"

    def test_the_axis_ticks_include_a_year_like_every_other_date_in_the_app(
        self, page: Any
    ) -> None:
        # Before this, a 7- or 30-day graph's day/week axis ticks read
        # "28 Aug" — no year — while hovering the same point, the correction
        # panel, and every other date in the app always show one. The one
        # place a date looked like a different, shorter format than
        # everywhere else.
        _goto(page, f"/entity/{ENTITY}")
        display_formats = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart'))"
            ".options.scales.x.time.displayFormats"
        )
        assert display_formats["day"] == "d MMM yyyy"
        assert display_formats["week"] == "d MMM yyyy"
        assert display_formats["month"] == "MMM yyyy"

    def test_dragging_the_suspects_slider_asks_for_that_many(self, page: Any) -> None:
        # Proof the slider reaches the API at all, independent of any
        # particular fixture's deviation numbers.
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("suspect")

        slider = page.locator("#sensitivity")
        with page.expect_request(lambda r: "suspects=50" in r.url):
            slider.fill("3")
            slider.dispatch_event("input")
        expect(slider).to_have_attribute("aria-valuetext", "Up to 50")

    @staticmethod
    def _spiky(adapter: FakeAdapter, entity: str, spikes: int) -> None:
        adapter.add_entity(entity, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(entity, mean_type=1, has_sum=False)
        now = time.time()
        for index in range(spikes * 8):
            wobble = (0.0, 0.1, -0.1, 0.2, -0.2)[index % 5]
            spike = 7.0 + index / 4 if index % 8 == 4 else 0.0
            adapter.add_state(
                entity, 900 + index, now - (spikes * 8 - index) * 600, str(20 + wobble + spike)
            )

    def test_a_slow_answer_for_an_old_count_does_not_overwrite_a_newer_one(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # The slider stays usable while a request is out, so answers can arrive out of
        # order. The list must end up showing the count the slider is at.
        entity = "sensor.noisy_e2e"
        self._spiky(adapter, entity, 30)
        _goto(page, f"/entity/{entity}")
        held: list[Any] = []

        def hold_the_first(route: Any) -> None:
            if "suspects=5&" in route.request.url + "&" and not held:
                held.append(route)  # answered later, by the test
            else:
                route.continue_()

        page.route("**/api/entities/*/states*", hold_the_first)
        slider = page.locator("#sensitivity")
        slider.fill("0")
        slider.dispatch_event("input")
        page.wait_for_timeout(600)  # the 200 ms debounce has fired and the request is held
        assert held, "the first request was not made"
        slider.fill("2")
        slider.dispatch_event("input")
        expect(page.locator("#suspect-list li")).to_have_count(20)
        held[0].continue_()  # now the old answer arrives, late
        page.wait_for_timeout(800)
        expect(page.locator("#suspect-list li")).to_have_count(20)

    def test_the_page_keeps_its_place_across_a_reload(self, page: Any) -> None:
        page.set_viewport_size({"width": 1280, "height": 500})
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        page.evaluate("() => window.scrollTo(0, 600)")
        page.wait_for_timeout(200)
        before = page.evaluate("() => window.scrollY")
        assert before > 300

        def slowly(route: Any) -> None:
            # Until the readings arrive the page is short, and the browser moves it up.
            page.wait_for_timeout(1200)
            route.continue_()

        page.route("**/api/entities/*/states*", slowly)
        page.reload(wait_until="load")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        page.wait_for_timeout(300)
        assert abs(page.evaluate("() => window.scrollY") - before) < 50

    def test_a_fresh_visit_does_not_open_at_an_old_scroll_position(self, page: Any) -> None:
        page.set_viewport_size({"width": 1280, "height": 500})
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        page.evaluate("() => window.scrollTo(0, 600)")
        page.wait_for_timeout(200)
        assert page.evaluate("() => window.scrollY") > 300
        page.click("#side-overview")  # leave, then open the same sensor again by a plain visit
        expect(page.locator("#problems-summary")).to_be_visible()
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        page.wait_for_timeout(300)
        assert page.evaluate("() => window.scrollY") < 50

    def test_the_overview_tries_again_when_the_first_scan_is_still_running(self, page: Any) -> None:
        calls = {"count": 0}

        def busy_once(route: Any) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                route.fulfill(
                    status=503,
                    headers={"Retry-After": "1", "Content-Type": "application/json"},
                    body='{"error": "The sensors are being scanned.", "kind": "scanning"}',
                )
            else:
                route.continue_()

        page.route("**/api/problems*", busy_once)
        _goto(page, "/")
        summary = page.locator("#problems-summary")
        expect(summary).not_to_have_text("Scanning…", timeout=8000)
        expect(summary).not_to_contain_text("being scanned")
        assert calls["count"] >= 2

    def test_the_range_buttons_show_and_set_the_range(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        seven = page.locator("#range-buttons button[data-range='604800']")
        expect(seven).to_have_attribute("aria-pressed", "true")
        with page.expect_request(lambda r: "/states" in r.url):
            page.click("#range-buttons button[data-range='86400']")
        expect(page.locator("#range")).to_have_value("86400")
        expect(seven).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#range-buttons button[data-range='86400']")).to_have_attribute(
            "aria-pressed", "true"
        )

    def test_the_listed_hour_can_be_returned_to(self, page: Any) -> None:
        hour = int(time.time() // 3600 - 30) * 3600
        _goto(page, f"/entity/{ENTITY}?at={hour}")
        expect(page.locator("#to-listed")).to_be_hidden()
        page.click("#range-next")
        expect(page.locator("#to-listed")).to_be_visible()
        page.click("#to-listed")
        expect(page.locator("#to-listed")).to_be_hidden()

    def test_the_slider_sets_how_many_suspects_are_listed(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # More suspects than the default lists: moving the slider has to show a different
        # number, and the note under the list has to say how many there are in all.
        self._spiky(adapter, "sensor.spiky", 14)
        _goto(page, "/entity/sensor.spiky")
        items, note = page.locator("#suspect-list li"), page.locator("#suspects-note")
        expect(items).to_have_count(10)
        expect(note).to_contain_text("The worst 10 of 14")

        slider = page.locator("#sensitivity")
        slider.fill("2")
        slider.dispatch_event("input")
        expect(items).to_have_count(14)
        expect(note).to_be_hidden()

        slider.fill("0")
        slider.dispatch_event("input")
        expect(items).to_have_count(5)
        expect(note).to_contain_text("The worst 5 of 14")
        expect(page.locator("#point-count")).to_contain_text("5 suspects")


class TestRangeNavigation:
    """Paging the graph window further back than the longest preset (30d)."""

    def test_next_is_disabled_at_the_latest_window(self, page: Any) -> None:
        # The seeded history sits within the last hour, so the default (most
        # recent) window is already showing "now" — there is nothing later.
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#range-next")).to_be_disabled()

    def test_prev_pages_to_an_earlier_empty_window_and_back(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")

        page.click("#range-prev")
        page.wait_for_load_state("networkidle")
        # A window a full range-width earlier holds none of the seeded data,
        # which sits within the last hour.
        expect(page.locator("#empty-notice")).to_be_visible()
        expect(page.locator("#range-next")).to_be_enabled()

        page.click("#range-next")
        page.wait_for_load_state("networkidle")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        expect(page.locator("#range-next")).to_be_disabled()

    def test_changing_the_range_jumps_back_to_the_latest_window(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        page.click("#range-prev")
        page.wait_for_load_state("networkidle")
        expect(page.locator("#empty-notice")).to_be_visible()

        page.select_option("#range", "86400")
        page.wait_for_load_state("networkidle")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        expect(page.locator("#range-next")).to_be_disabled()


class TestCorrectionFlow:
    """The path a user actually takes: spot the bad point, fix it, undo it."""

    def _open_panel(self, page: Any, match: str = "p.y === -2000") -> None:
        """Open the correction panel for the first point matching `match`.

        Selection goes through the chart's own onClick handler rather than
        reaching into the page's internals, so the wiring between Chart.js and
        the panel is genuinely under test. `match` is a JavaScript expression
        over a datapoint `p`; once a point has been corrected its value is no
        longer the outlier, so callers switch to `p.corrected`.
        """
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        found = page.evaluate(
            """(match) => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const index = chart.data.datasets[0].data
                    .findIndex((p) => eval(match));
                if (index < 0) return false;
                chart.options.onClick(null, [{ datasetIndex: 0, index }], chart);
                return true;
            }""",
            match,
        )
        assert found, f"no datapoint matched {match!r}"
        expect(page.locator("#panel")).to_be_visible()

    def test_clicking_a_point_shows_its_recorded_value(self, page: Any) -> None:
        self._open_panel(page)
        expect(page.locator("#p-value")).to_have_text("-2000.0")

    def test_the_cascade_checkbox_is_actually_hidden_for_a_non_counter_entity(
        self, page: Any
    ) -> None:
        # `#p-cascade-ack-row` uses both `class="row"` (display: flex, no
        # exception for [hidden]) and the `hidden` attribute — an author
        # stylesheet rule always beats the browser's own UA default for
        # [hidden], even at matching specificity, so `.row { display: flex }`
        # alone silently overrode it: the DOM's `hidden` property read `true`
        # correctly, but the checkbox rendered anyway, permanently, for
        # every entity regardless of whether it was ever a counter. A
        # reported "the cascade checkbox has no effect on Save" traced back
        # to exactly this — the entity being tested was never a counter, so
        # Save being enabled was already correct, and the visible checkbox
        # was the actual bug. `to_be_hidden()` checks real rendered
        # visibility, unlike reading `.hidden` off the element directly,
        # which would have passed even with the bug present.
        self._open_panel(page)
        expect(page.locator("#p-cascade-ack-row")).to_be_hidden()

    def test_correcting_a_point_updates_the_graph(self, page: Any, adapter: FakeAdapter) -> None:
        self._open_panel(page)
        page.fill("#p-new", "20.2")
        page.select_option("#p-quality", "bad_comm")
        page.fill("#p-note", "modem reboot")
        page.click("#p-save")

        expect(page.locator("#toast")).to_contain_text("Correction saved")
        expect(page.locator("#point-count")).to_contain_text("1 corrected")

        # The write really reached the database, not just the UI.
        assert adapter.states[2][2] == "20.2"
        correction = next(iter(adapter.corrections.values()))
        assert correction.note == "modem reboot"
        assert correction.quality.value == "bad_comm"

    def test_a_non_numeric_value_is_rejected_with_a_message(self, page: Any) -> None:
        self._open_panel(page)
        page.fill("#p-new", "twenty")
        page.click("#p-save")
        expect(page.locator("#toast")).to_contain_text("not a number")

    def test_a_corrected_point_offers_restore_instead_of_a_second_correction(
        self, page: Any
    ) -> None:
        self._open_panel(page)
        page.fill("#p-new", "20.2")
        page.click("#p-save")
        expect(page.locator("#point-count")).to_contain_text("1 corrected")

        self._open_panel(page, "p.corrected")
        # Correcting again would record the correction as the "original" and
        # lose the real one, so the form is replaced by a restore button.
        expect(page.locator("#p-restore")).to_be_visible()
        expect(page.locator("#p-form")).to_be_hidden()
        expect(page.locator("#p-orig")).to_have_text("-2000.0")

    def test_restore_puts_the_original_value_back(self, page: Any, adapter: FakeAdapter) -> None:
        self._open_panel(page)
        page.fill("#p-new", "20.2")
        page.click("#p-save")
        expect(page.locator("#point-count")).to_contain_text("1 corrected")

        self._open_panel(page, "p.corrected")
        page.click("#p-restore")
        expect(page.locator("#toast")).to_contain_text("restored")
        assert adapter.states[2][2] == "-2000.0"

    def test_pressing_enter_before_the_cascade_is_acknowledged_does_not_submit(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # The Save button is disabled until the counter cascade checkbox is
        # ticked — but a disabled submit button does not necessarily stop a
        # <form> from submitting via the Enter key in a text field, which is
        # a separate browser mechanism (implicit submission). If it did fire
        # here, a counter correction would go through without the user ever
        # having seen or acknowledged how many statistics rows it rewrites.
        adapter.add_entity("sensor.energy_total", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.energy_total", mean_type=0, has_sum=True)
        adapter.add_state("sensor.energy_total", 9, SEED_TIMESTAMPS[0], "999999.0")
        _goto(page, "/entity/sensor.energy_total")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        found = page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const index = chart.data.datasets[0].data.findIndex((p) => p.y === 999999.0);
                if (index < 0) return false;
                chart.options.onClick(null, [{ datasetIndex: 0, index }], chart);
                return true;
            }"""
        )
        assert found
        expect(page.locator("#panel")).to_be_visible()
        expect(page.locator("#p-save")).to_be_disabled()
        expect(page.locator("#p-cascade-ack")).not_to_be_checked()

        page.fill("#p-new", "1100.0")
        page.fill("#p-note", "test")
        page.press("#p-note", "Enter")

        # Give any submission a moment to actually reach the server before
        # asserting nothing happened.
        page.wait_for_timeout(300)
        assert "sensor.energy_total" not in [c.entity_id for c in adapter.corrections.values()]
        assert adapter.states[9][2] == "999999.0"
        expect(page.locator("#panel")).to_be_visible()

    def test_an_unknown_sensor_type_can_still_be_corrected(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # No statistics_meta row at all, so no cascade — but the state value
        # itself is still correctable, per the "states-only" notice.
        entity_id = "sensor.mystery"
        adapter.add_entity(entity_id, SensorType.UNKNOWN)
        adapter.add_state(entity_id, 900, SEED_TIMESTAMPS[0], "5.0")

        _goto(page, f"/entity/{entity_id}")
        expect(page.get_by_text("States only")).to_be_visible()

        found = page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const index = chart.data.datasets[0].data.findIndex((p) => p.y === 5.0);
                if (index < 0) return false;
                chart.options.onClick(null, [{ datasetIndex: 0, index }], chart);
                return true;
            }"""
        )
        assert found
        expect(page.locator("#panel")).to_be_visible()

        page.fill("#p-new", "6.0")
        page.click("#p-save")
        expect(page.locator("#toast")).to_contain_text("Correction saved")
        assert adapter.states[900][2] == "6.0"


class TestBulkCorrectionFlow:
    """Drag across the graph to select a range, then fill it in one action."""

    BULK_ENTITY = "sensor.bulk_drag_test"

    def _seed(self, adapter: FakeAdapter) -> float:
        """Twelve 5-minute readings; returns the base timestamp."""
        adapter.add_entity(self.BULK_ENTITY, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(self.BULK_ENTITY, mean_type=1, has_sum=False)
        base = SEED_TIMESTAMPS[0] - 7200  # comfortably in the past
        for i in range(12):
            value = "-999.0" if 4 <= i <= 7 else "20.0"
            adapter.add_state(self.BULK_ENTITY, 500 + i, base + i * 300, value)
        return base

    def _drag_select(self, page: Any, start_ts: float, end_ts: float) -> None:
        """Drag on the real canvas between the pixels for these timestamps.

        Goes through the actual mousedown/mousemove/mouseup flow the feature
        is built on, rather than calling its JS handlers directly — the pixel
        positions are computed from the chart's own scale so the drag lands
        exactly on the intended range regardless of chart size.

        Callers should land start_ts/end_ts strictly between two readings,
        not exactly on one: getPixelForValue/getValueForPixel round to whole
        pixels, so a boundary chosen exactly at a data point's timestamp can
        round to either side of it and include one extra or one fewer row.
        A real drag lands between points anyway, so this matches actual use.
        """
        coords = page.evaluate(
            """([startTs, endTs]) => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const rect = document.getElementById('chart').getBoundingClientRect();
                return {
                    x1: rect.left + chart.scales.x.getPixelForValue(startTs * 1000),
                    x2: rect.left + chart.scales.x.getPixelForValue(endTs * 1000),
                    y: rect.top + rect.height / 2,
                };
            }""",
            [start_ts, end_ts],
        )
        page.mouse.move(coords["x1"], coords["y"])
        page.mouse.down()
        page.mouse.move(coords["x2"], coords["y"], steps=8)
        page.mouse.up()

    def test_toggling_range_mode_updates_the_hint(self, page: Any, adapter: FakeAdapter) -> None:
        self._seed(adapter)
        _goto(page, f"/entity/{self.BULK_ENTITY}")
        expect(page.locator("#chart-hint")).to_contain_text("Click a point")
        page.click("#bulk-toggle")
        expect(page.locator("#chart-hint")).to_contain_text("Drag across")
        expect(page.locator("#chart-wrap")).to_have_class("chart-wrap bulk-mode")

    def test_dragging_a_range_opens_the_bulk_panel_with_a_preview(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        base = self._seed(adapter)
        _goto(page, f"/entity/{self.BULK_ENTITY}")
        expect(page.locator("#point-count")).to_contain_text("points plotted")

        page.click("#bulk-toggle")
        # Indices 4..7 are the bad readings; select comfortably around them.
        self._drag_select(page, base + 3.5 * 300, base + 7.5 * 300)

        expect(page.locator("#bulk-panel")).to_be_visible()
        expect(page.locator("#bulk-total")).to_have_text("4")

    def test_a_short_click_does_not_open_the_panel(self, page: Any, adapter: FakeAdapter) -> None:
        base = self._seed(adapter)
        _goto(page, f"/entity/{self.BULK_ENTITY}")
        page.click("#bulk-toggle")
        self._drag_select(page, base + 3 * 300, base + 3 * 300)
        expect(page.locator("#bulk-panel")).to_be_hidden()

    def test_constant_strategy_corrects_the_dragged_range(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        base = self._seed(adapter)
        _goto(page, f"/entity/{self.BULK_ENTITY}")
        page.click("#bulk-toggle")
        self._drag_select(page, base + 3.5 * 300, base + 7.5 * 300)
        expect(page.locator("#bulk-panel")).to_be_visible()

        page.click("#bulk-strategy >> text=One value")
        page.fill("#bulk-value", "20.5")
        page.select_option("#bulk-quality", "bad_comm")
        page.click("#bulk-save")

        expect(page.locator("#toast")).to_contain_text("Corrected 4 readings")
        expect(page.locator("#bulk-panel")).to_be_hidden()
        # Bulk mode exits automatically after a successful save.
        expect(page.locator("#chart-hint")).to_contain_text("Click a point")

        for i in (4, 5, 6, 7):
            assert adapter.states[500 + i][2] == "20.5"
        for i in (0, 1, 2, 3, 8, 9, 10, 11):
            assert adapter.states[500 + i][2] == "20.0"

    def test_interpolate_strategy_ramps_between_the_edges(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        base = self._seed(adapter)
        # Distinct anchor values either side of the bad range, so a ramp is
        # visibly different from a flat correction.
        adapter.states[503] = (self.BULK_ENTITY, base + 3 * 300, "10.0")
        adapter.states[508] = (self.BULK_ENTITY, base + 8 * 300, "30.0")

        _goto(page, f"/entity/{self.BULK_ENTITY}")
        page.click("#bulk-toggle")
        self._drag_select(page, base + 3.5 * 300, base + 7.5 * 300)
        expect(page.locator("#bulk-panel")).to_be_visible()

        page.click("#bulk-save")  # interpolate is the default strategy
        expect(page.locator("#toast")).to_contain_text("Corrected 4 readings")

        values = [float(adapter.states[500 + i][2]) for i in (4, 5, 6, 7)]
        assert values == sorted(values)
        assert 10.0 < values[0] < values[-1] < 30.0

    def test_closing_the_panel_discards_the_selection(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        base = self._seed(adapter)
        _goto(page, f"/entity/{self.BULK_ENTITY}")
        page.click("#bulk-toggle")
        self._drag_select(page, base + 3.5 * 300, base + 7.5 * 300)
        expect(page.locator("#bulk-panel")).to_be_visible()

        page.click("#bulk-panel-close")
        expect(page.locator("#bulk-panel")).to_be_hidden()
        for i in (4, 5, 6, 7):
            assert adapter.states[500 + i][2] == "-999.0"

    def test_a_counter_range_shows_the_cascade_warning_and_gates_saving(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        adapter.add_entity("sensor.bulk_counter_drag", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.bulk_counter_drag", mean_type=0, has_sum=True)
        base = SEED_TIMESTAMPS[0] - 7200
        values = ["100.0", "105.0", "99999.0", "99999.0", "120.0", "125.0"]
        for i, value in enumerate(values):
            adapter.add_state("sensor.bulk_counter_drag", 600 + i, base + i * 300, value)

        _goto(page, "/entity/sensor.bulk_counter_drag")
        page.click("#bulk-toggle")
        self._drag_select(page, base + 1.5 * 300, base + 3.5 * 300)
        expect(page.locator("#bulk-panel")).to_be_visible()
        expect(page.locator("#bulk-cascade-warning")).to_be_visible()

        # The save button stays disabled until the cascade is acknowledged.
        page.click("#bulk-strategy >> text=One value")
        page.fill("#bulk-value", "110.0")
        expect(page.locator("#bulk-save")).to_be_disabled()
        page.check("#bulk-cascade-ack")
        expect(page.locator("#bulk-save")).to_be_enabled()

        page.click("#bulk-save")
        expect(page.locator("#toast")).to_contain_text("Corrected")


class TestAuditPage:
    def test_every_column_header_has_hover_help(self, page: Any) -> None:
        _goto(page, "/audit")
        headers = page.locator(".audit-table thead th")
        # The last header is the empty restore-action column; skip it since
        # a header labelling no data has nothing to explain.
        count = headers.count()
        assert count == 7
        for i in range(count - 1):
            title = headers.nth(i).get_attribute("title")
            assert title, f"column {i} has no hover help"

    def test_lists_a_correction_and_restores_it(self, page: Any, adapter: FakeAdapter) -> None:
        from hr_models import Quality

        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note="from a test",
            created_by="pytest",
        )

        _goto(page, "/audit")
        row = page.locator("tr", has_text=ENTITY)
        expect(row).to_contain_text("-2000.0")
        expect(row).to_contain_text("20.2")
        expect(row).to_contain_text("Spike")

        page.check("[data-id]")
        page.click("#restore-selected")
        expect(page.locator("#toast")).to_contain_text("Restored 1 reading.")
        assert adapter.states[2][2] == "-2000.0"

    def test_the_restored_timestamp_is_shown_in_local_time_not_a_raw_iso_string(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # created_at/restored_at/dismissed_at come from the database as
        # `.isoformat()` strings, not epoch seconds like state_ts — and
        # MariaDB/PostgreSQL hand back a naive driver datetime with no
        # timezone offset at all ("2026-01-02T00:00:00" — FakeAdapter mirrors
        # this exact shape). The audit page used to print that string
        # straight onto the page: a viewer saw raw UTC ISO text instead of
        # their own local time, in a visibly different format from every
        # other date in the app.
        from hr_models import Quality

        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note="from a test",
            created_by="pytest",
        )
        _goto(page, "/audit")
        page.check("[data-id]")
        page.click("#restore-selected")
        expect(page.locator("#toast")).to_contain_text("Restored 1 reading.")

        row = page.locator("tr", has_text=ENTITY)
        expect(row).to_contain_text("Restored")
        text = row.inner_text()
        assert "2026-01-02T00:00:00" not in text
        assert re.search(r"\d{1,2} \w{3} 2026", text), text

    @pytest.mark.parametrize("width", [700, 900, 1024, 1280])
    def test_the_restore_tick_fits_inside_its_own_cell(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        # The action column was sized with a percentage (6% of the table's
        # width), which shrinks along with the table — the Restore button
        # inside it does not, since it has its own fixed padding and text.
        # Measured directly: the button rendered 82.5px wide while a 6%
        # column gave it only 67.8px, clipping roughly 15px of it against
        # `.table-scroll`'s `overflow-x: hidden`, on an ordinary desktop
        # window (not a phone, where the table stacks into cards instead).
        from hr_models import Quality

        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note="from a test",
            created_by="pytest",
        )
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, "/audit")
        fits = page.evaluate("""() => {
            const btn = document.querySelector('[data-id]').closest('label');
            const td = btn.closest('td');
            return btn.getBoundingClientRect().right <= td.getBoundingClientRect().right + 0.5;
        }""")
        assert fits, f"Restore button overflows its cell at {width}px"

    def test_a_very_long_entity_name_does_not_break_the_tables_alignment(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        from hr_models import Quality

        # Same fix as the entity browser's table, and the same reason it is
        # needed here too: this table's first column is also an entity_id,
        # just as capable of being one long unbreakable string.
        long_id = "sensor." + "x" * 120
        adapter.add_entity(long_id)
        adapter.add_state(long_id, 99, 1_700_000_000.0, "1.0")
        adapter.apply_correction(
            entity_id=long_id,
            state_id=99,
            expected_original="1.0",
            new_value="2.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        page.set_viewport_size({"width": 700, "height": 900})
        _goto(page, "/audit")
        row = page.locator("tr", has_text=long_id)
        expect(row).to_be_visible()

        header_cell_right = page.evaluate(
            "() => document.querySelector('.audit-table thead th').getBoundingClientRect().right"
        )
        long_row_cell_right = page.evaluate(
            "(el) => el.getBoundingClientRect().right", row.locator("td").first.element_handle()
        )
        assert abs(header_cell_right - long_row_cell_right) < 1

        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= 700

    def test_the_table_stacks_into_cards_on_a_phone_screen(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        from hr_models import Quality

        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        page.set_viewport_size({"width": 375, "height": 812})
        _goto(page, "/audit")
        row = page.locator("tr", has_text=ENTITY)
        expect(row).to_be_visible()

        body_width = page.evaluate("() => document.documentElement.scrollWidth")
        assert body_width <= 375
        expect(page.locator("thead")).to_be_hidden()

        # Every field survives stacking, not just the ones that happened to
        # fit — including "Reason", which has no data-label of its own value
        # visible in a real table row without the header above it.
        expect(row.locator("td[data-label='Original']")).to_contain_text("-2000.0")
        expect(row.locator("td[data-label='Corrected to']")).to_contain_text("20.2")
        expect(row.locator("td[data-label='Reason']")).to_contain_text("Spike")

    def test_restored_corrections_can_be_hidden(self, page: Any, adapter: FakeAdapter) -> None:
        from hr_models import Quality

        correction = adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        adapter.restore_correction(correction.id, "pytest")

        _goto(page, "/audit")
        expect(page.locator("tbody tr")).to_have_count(1)
        page.check("#hide-restored")
        expect(page.locator("tbody tr", has_text=ENTITY)).to_have_count(0)

    def test_hide_restored_survives_a_round_trip_through_the_topbar_nav(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        from hr_models import Quality

        correction = adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        adapter.restore_correction(correction.id, "pytest")

        _goto(page, "/audit")
        page.check("#hide-restored")
        expect(page.locator("tbody tr", has_text=ENTITY)).to_have_count(0)

        page.click(".topbar nav a:has-text('Entities')")
        page.wait_for_load_state("networkidle")
        page.click(".topbar nav a:has-text('Corrections')")
        page.wait_for_load_state("networkidle")

        expect(page.locator("#hide-restored")).to_be_checked()
        expect(page.locator("tbody tr", has_text=ENTITY)).to_have_count(0)


class TestRestoreSelected:
    """Ticked corrections are restored with one button."""

    ENTITY_ID = "sensor.restore_many"

    def _seed(self, adapter: FakeAdapter) -> None:
        adapter.add_entity(self.ENTITY_ID, SensorType.MEASUREMENT)
        for index in range(4):
            adapter.add_state(self.ENTITY_ID, 950 + index, 1_700_000_000.0 + index * 60, "9.0")
            adapter.apply_correction(
                entity_id=self.ENTITY_ID,
                state_id=950 + index,
                expected_original="9.0",
                new_value="1.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )

    @pytest.mark.parametrize("width", [375, 1280])
    def test_one_tick_takes_readings_saved_together(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        self._seed(adapter)
        page.set_viewport_size({"width": width, "height": 812})
        _goto(page, "/audit")
        expect(page.locator("#restore-selected")).to_be_disabled()
        expect(page.locator("tr[data-group]").first).to_be_hidden()
        page.check("[data-select-group]")
        expect(page.locator("#restore-selected")).to_have_text("Restore selected (4)")
        page.click("#restore-selected")
        expect(page.locator("#toast")).to_contain_text("Restored 4 readings")
        assert [adapter.states[950 + i][2] for i in range(4)] == ["9.0"] * 4

    def test_select_all_takes_only_what_the_filter_shows(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        self._seed(adapter)
        adapter.apply_correction(
            entity_id=ENTITY,
            state_id=2,
            expected_original="-2000.0",
            new_value="20.2",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        _goto(page, "/audit")
        page.check("#select-all")
        expect(page.locator("#restore-selected")).to_have_text("Restore selected (5)")
        page.fill("#filter", "restore_many")
        expect(page.locator("#restore-selected")).to_have_text("Restore selected (4)")
        page.fill("#filter", "living")
        expect(page.locator("#restore-selected")).to_be_disabled()
        page.check("#select-all")
        page.click("#restore-selected")
        expect(page.locator("#toast")).to_contain_text("Restored 1 reading.")
        assert adapter.states[2][2] == "-2000.0"
        assert adapter.states[950][2] == "1.0"

    def test_single_readings_can_be_picked_from_a_group(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        self._seed(adapter)
        _goto(page, "/audit")
        page.click("[data-show]")
        page.locator("[data-id]").first.check()
        page.locator("[data-id]").last.check()
        assert page.eval_on_selector("[data-select-group]", "b => b.indeterminate")
        page.click("#restore-selected")
        expect(page.locator("#toast")).to_contain_text("Restored 2 readings")
        assert sorted(adapter.states[950 + i][2] for i in range(4)) == ["1.0", "1.0", "9.0", "9.0"]


@contextlib.contextmanager
def _onboarding_page(fresh_app: Any) -> Iterator[Any]:
    """A browser page on the not-yet-onboarded app, which needs its own server: the
    shared `page`/`live_server` fixtures are tied to the already-onboarded `app`."""
    server = make_server("127.0.0.1", 0, fresh_app, handler_class=_QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = getattr(playwright, BROWSER).launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            assert page.url.endswith("/onboarding")
            try:
                yield page
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)


class TestOnboarding:
    def test_the_wizard_gates_on_backup_and_connection(self, fresh_app: Any) -> None:
        with _onboarding_page(fresh_app) as page:
            finish = page.locator("#finish")
            expect(finish).to_be_disabled()

            # The backup acknowledgement alone is not enough.
            page.check("#backup-ack")
            expect(finish).to_be_disabled()

            page.click("#test-connection")
            expect(page.locator("#connection-status")).to_contain_text("Connected")
            expect(finish).to_be_enabled()

            page.click("#finish")
            page.wait_for_load_state("networkidle")
            expect(page.locator("h1")).to_have_text("Entities")

    def test_a_passing_connection_test_shows_what_was_checked(self, fresh_app: Any) -> None:
        with _onboarding_page(fresh_app) as page:
            page.click("#test-connection")
            detail = page.locator("#health-detail")
            expect(detail).to_contain_text("10.11.6-MariaDB")
            expect(detail).to_contain_text("48")
            expect(detail).to_contain_text("May write")
            expect(detail).to_contain_text("yes")

    def test_a_failed_check_is_explained_and_keeps_the_button_locked(
        self, fresh_app: Any, adapter: FakeAdapter
    ) -> None:
        adapter.health = HealthReport(
            connected=True,
            schema_version=20,
            server_version="10.11.6-MariaDB",
            errors=["Recorder schema 20 is too old."],
            warnings=["The recorder is busy."],
        )
        with _onboarding_page(fresh_app) as page:
            page.check("#backup-ack")
            page.click("#test-connection")

            expect(page.locator("#connection-status")).to_contain_text("Checks failed")
            expect(page.locator("#health-detail .notice.error")).to_have_text(
                "Recorder schema 20 is too old."
            )
            expect(page.locator("#health-detail .notice.warn")).to_have_text(
                "The recorder is busy."
            )
            expect(page.locator("#finish")).to_be_disabled()
            expect(page.locator("#test-connection")).to_be_enabled()

    def test_an_unreachable_server_is_reported_and_keeps_the_button_locked(
        self, fresh_app: Any
    ) -> None:
        with _onboarding_page(fresh_app) as page:
            page.route("**/api/health", lambda route: route.abort())
            page.check("#backup-ack")
            page.click("#test-connection")

            expect(page.locator("#health-detail .notice.error")).to_be_visible()
            expect(page.locator("#finish")).to_be_disabled()
            expect(page.locator("#test-connection")).to_be_enabled()

    def test_a_refused_finish_says_why_and_can_be_retried(self, fresh_app: Any) -> None:
        with _onboarding_page(fresh_app) as page:
            page.check("#backup-ack")
            page.click("#test-connection")
            expect(page.locator("#finish")).to_be_enabled()

            page.route(
                "**/api/onboarding",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body='{"error": "Could not create the audit table."}',
                ),
            )
            page.click("#finish")

            expect(page.locator("#toast")).to_contain_text("Could not create the audit table.")
            expect(page.locator("#finish")).to_be_enabled()
            assert page.url.endswith("/onboarding")

    def test_the_dashboard_yaml_can_be_copied(self, fresh_app: Any) -> None:
        with _onboarding_page(fresh_app) as page:
            page.evaluate(
                """() => {
                    window.__copied = null;
                    Object.defineProperty(navigator, 'clipboard', {
                        configurable: true,
                        value: { writeText: async (text) => { window.__copied = text; } },
                    });
                }"""
            )
            page.click("#copy-yaml")

            expect(page.locator("#toast")).to_contain_text("YAML copied")
            copied = page.evaluate("window.__copied")
            assert copied == page.inner_text("#card-yaml")
            assert "type: iframe" in copied

    def test_a_blocked_clipboard_tells_the_user_to_copy_by_hand(self, fresh_app: Any) -> None:
        with _onboarding_page(fresh_app) as page:
            page.evaluate(
                """() => Object.defineProperty(navigator, 'clipboard', {
                    configurable: true,
                    value: { writeText: async () => { throw new Error('blocked'); } },
                })"""
            )
            page.click("#copy-yaml")

            expect(page.locator("#toast")).to_contain_text("Copy failed")


class TestEmptyRange:
    def test_an_empty_range_keeps_the_suspects_section_so_the_page_does_not_shrink(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        adapter.add_entity("sensor.silent", SensorType.MEASUREMENT)
        adapter.add_statistics_metadata("sensor.silent")
        _goto(page, "/entity/sensor.silent")
        expect(page.locator("#empty-notice")).to_be_visible()
        expect(page.locator("#suspects")).to_be_visible()
        expect(page.locator("#suspects-empty")).to_be_visible()

    def test_an_empty_range_explains_itself_instead_of_showing_a_blank_chart(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # Real cause: a sensor that stopped reporting, or a recorder purge.
        # Found by the browser suite, which rendered a blank canvas with no
        # explanation and looked identical to a broken page.
        adapter.add_entity("sensor.silent", SensorType.MEASUREMENT)
        _goto(page, "/entity/sensor.silent")
        expect(page.locator("#empty-notice")).to_be_visible()
        expect(page.locator("#empty-notice")).to_contain_text("No readings in this range")


class TestEntityFilterRow:
    """The entities page's type dropdown and search box, and the gap between
    that row and the table below it.

    A `<select>` does not honour the padding/line-height combination that
    gives a text input its height — measured side-by-side, the dropdown came
    out 38px against the search box's 40.5px, a visible misalignment. The
    filter row also had no bottom margin at all: its bottom edge and the
    table's top edge landed on the exact same pixel, so the controls sat
    flush against the table with no breathing room.
    """

    def test_the_filter_and_search_box_are_the_same_height(self, page: Any) -> None:
        page.set_viewport_size({"width": 1024, "height": 900})
        _goto(page, "/")
        heights = page.evaluate("""() => ({
            select: document.getElementById('type-filter').getBoundingClientRect().height,
            search: document.getElementById('search').getBoundingClientRect().height,
        })""")
        assert heights["select"] == heights["search"]

    def test_the_filter_row_leaves_a_gap_above_the_table(self, page: Any) -> None:
        page.set_viewport_size({"width": 1024, "height": 900})
        _goto(page, "/")
        gap = page.evaluate("""() => {
            const spreadBottom = document.querySelector('.spread').getBoundingClientRect().bottom;
            const tableTop = document.querySelector('.table-scroll').getBoundingClientRect().top;
            return tableTop - spreadBottom;
        }""")
        assert gap >= 10


class TestAuditFilterRow:
    """The corrections page's "Hide restored" checkbox and Export CSV button
    sit in the same kind of row as the entities page's filter/search box, and
    share the same `.spread`/`.row` rules — so the entities page's gap fixes
    (margin below the row, spacing between controls) apply here too. Checked
    directly rather than assumed, since the two pages' markup differs enough
    (a checkbox+label pairing instead of a dropdown) that a shared class does
    not guarantee a shared result.
    """

    def test_the_row_leaves_a_gap_above_the_table(self, page: Any) -> None:
        page.set_viewport_size({"width": 1024, "height": 900})
        _goto(page, "/audit")
        gap = page.evaluate("""() => {
            const spreadBottom = document.querySelector('.spread').getBoundingClientRect().bottom;
            const tableTop = document.querySelector('.table-scroll').getBoundingClientRect().top;
            return tableTop - spreadBottom;
        }""")
        assert gap >= 10

    def test_the_checkbox_and_its_label_do_not_touch(self, page: Any) -> None:
        page.set_viewport_size({"width": 1024, "height": 900})
        _goto(page, "/audit")
        gap = page.evaluate("""() => {
            const checkbox = document.getElementById('hide-restored');
            const span = document.querySelector('.spread .row label span');
            return span.getBoundingClientRect().left - checkbox.getBoundingClientRect().right;
        }""")
        assert gap >= 6

    def test_the_checkbox_label_and_export_button_do_not_touch(self, page: Any) -> None:
        page.set_viewport_size({"width": 1024, "height": 900})
        _goto(page, "/audit")
        gap = page.evaluate("""() => {
            const label = document.querySelector('.spread .row label');
            const exportBtn = document.getElementById('export-csv');
            return exportBtn.getBoundingClientRect().left - label.getBoundingClientRect().right;
        }""")
        assert gap >= 10


class TestTableNeverScrolls:
    """The entity and audit tables must never become horizontally scrollable
    at a width where the full table layout (not the mobile stacked-card one)
    is in effect.

    A prior version of the right-hand gap fix shrank the table itself to
    `width: calc(100% - 18px)`, leaving its parent `.table-scroll` at the
    container's full width — two independently-computed numbers that only
    avoid overflowing each other by arithmetic coincidence. A real device was
    seen to render it scrolled anyway, and this suite reproduced it: at
    700px with a long entity_id present, a fixed-layout table's percentage
    column widths (which sum to exactly 100 on paper) rendered the table 2px
    wider than its container — a border-collapse rounding effect, not a
    coincidence of the calc(). `.table-scroll`'s own `scrollWidth` still
    reflects that 2px surplus even after the fix (browsers report a box's
    true content size regardless of whether overflow is visible), so the
    only assertion that actually distinguishes "looks fine" from "quietly
    scrollable" is whether the container can be scrolled at all — `overflow-x:
    hidden` (not `auto`) makes it so it never can, at the cost of silently
    clipping a rounding-error's worth of pixel, which `overflow-wrap: anywhere`
    guarantees is never a character a user needed to read. Checked here under
    both Chromium (`page`, the shared fixture) and WebKit (Safari's engine,
    closer to the iOS Home Assistant app that originally showed the bug) at a
    width above the 640px mobile breakpoint, with a long entity_id present.
    """

    @pytest.mark.parametrize("width", [700, 800, 1024])
    def test_entity_table_chromium(self, page: Any, adapter: FakeAdapter, width: int) -> None:
        # A real user cannot set scrollLeft directly, so the check drives a
        # wheel gesture over the table instead — the same input a trackpad
        # swipe or an iOS touch-drag would send, and the one a visible
        # scrollbar would previously have responded to.
        adapter.add_entity("sensor.a_fairly_long_but_realistic_entity_name_for_a_sensor")
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, "/")
        box = page.locator(".table-scroll").bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(delta_x=300, delta_y=0)
        left_after_wheel = page.evaluate("() => document.querySelector('.table-scroll').scrollLeft")
        assert left_after_wheel == 0, (
            f"table-scroll is scrollable at {width}px (scrollLeft moved to {left_after_wheel})"
        )

    def test_entity_table_webkit(self, app: Any, adapter: FakeAdapter) -> None:
        adapter.add_entity("sensor.a_fairly_long_but_realistic_entity_name_for_a_sensor")
        server = make_server("127.0.0.1", 0, app, handler_class=_QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as playwright:
                browser = playwright.webkit.launch()
                webkit_page = browser.new_page()
                webkit_page.set_viewport_size({"width": 700, "height": 900})
                webkit_page.goto(base, wait_until="networkidle")
                box = webkit_page.locator(".table-scroll").bounding_box()
                webkit_page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                webkit_page.mouse.wheel(delta_x=300, delta_y=0)
                left_after_wheel = webkit_page.evaluate(
                    "() => document.querySelector('.table-scroll').scrollLeft"
                )
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        assert left_after_wheel == 0, (
            f"table-scroll is scrollable under WebKit (scrollLeft moved to {left_after_wheel})"
        )


class TestCascadeGateStartsDisabledUnderWebkit:
    def test_a_real_click_on_a_counter_point_starts_save_disabled_under_webkit(
        self, app: Any, adapter: FakeAdapter
    ) -> None:
        # Reported against real Safari: the Save button started enabled on
        # the very first popup for a counter point, only reacting correctly
        # to the checkbox from the first manual toggle onward — not
        # reproduced here even with a genuine mouse click routed through
        # Chart.js's own hit-testing (rather than calling onClick directly)
        # under Playwright's WebKit build, so the exact mechanism stays
        # unconfirmed. A `requestAnimationFrame` re-assertion was tried as a
        # defensive fix and made things worse (it broke the checkbox's own
        # toggle reacting at all, reported directly, reverted without ever
        # being root-caused) — kept here only as coverage for what actually
        # shipped: `<button id="p-save" disabled>`'s static HTML default
        # (entity.html), so a JS failure/race fails safe rather than
        # silently permissive.
        adapter.add_entity("sensor.energy_total", SensorType.COUNTER)
        adapter.add_statistics_metadata("sensor.energy_total", mean_type=0, has_sum=True)
        adapter.add_state("sensor.energy_total", 9, SEED_TIMESTAMPS[0], "999999.0")
        server = make_server("127.0.0.1", 0, app, handler_class=_QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as playwright:
                browser = playwright.webkit.launch()
                webkit_page = browser.new_page()
                webkit_page.goto(f"{base}/entity/sensor.energy_total", wait_until="networkidle")
                # Chart.js's default entrance animation moves each point from
                # y=0 up into place over ~1000ms — reading its pixel position
                # before that settles gets an intermediate, still-animating
                # coordinate rather than the final one, and the click below
                # misses the real point. Not visible locally on a fast,
                # otherwise-idle machine, but reliably reproduced on a slower,
                # shared CI runner.
                webkit_page.wait_for_timeout(1500)
                point = webkit_page.evaluate(
                    """() => {
                        const chart = Chart.getChart(document.getElementById('chart'));
                        const index = chart.data.datasets[0].data.findIndex((p) => p.y === 999999.0);
                        if (index < 0) return null;
                        const meta = chart.getDatasetMeta(0).data[index];
                        const rect = chart.canvas.getBoundingClientRect();
                        return { x: rect.left + meta.x, y: rect.top + meta.y };
                    }"""
                )
                assert point is not None
                webkit_page.mouse.click(point["x"], point["y"])
                webkit_page.wait_for_timeout(200)
                assert webkit_page.eval_on_selector("#panel", "el => el.hidden") is False
                assert webkit_page.eval_on_selector("#p-save", "el => el.disabled") is True
                assert (
                    webkit_page.eval_on_selector("#p-cascade-ack-row", "el => el.hidden") is False
                )
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)


class TestQuickUsability:
    @pytest.mark.skipif(BROWSER != "chromium", reason="drives touch through Chromium's protocol")
    def test_a_touch_drag_selects_a_range(self, live_server: str, adapter: FakeAdapter) -> None:
        # Range selection listened for mouse events only, so on a phone a
        # finger drag scrolled the page and selected nothing.
        with sync_playwright() as playwright:
            browser = getattr(playwright, BROWSER).launch()
            context = browser.new_context(
                viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
            )
            page = context.new_page()
            page.goto(f"{live_server}/entity/{ENTITY}", wait_until="networkidle")
            page.click("#bulk-toggle")
            page.locator("#chart").scroll_into_view_if_needed()
            box = page.locator("#chart").bounding_box()
            session = context.new_cdp_session(page)
            y = box["y"] + box["height"] / 2

            def touch(kind: str, x: float | None = None) -> None:
                points = [] if x is None else [{"x": x, "y": y}]
                session.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

            touch("touchStart", box["x"] + 60)
            for step in range(1, 9):
                touch("touchMove", box["x"] + 60 + step * 25)
            touch("touchEnd")
            expect(page.locator("#bulk-panel")).to_be_visible()
            browser.close()

    def test_one_wild_value_does_not_flatten_the_graph(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        entity_id = "sensor.wild"
        adapter.add_entity(entity_id, SensorType.MEASUREMENT)
        now = time.time()
        for index in range(40):
            value = "-2000.0" if index == 20 else f"{20 + index % 3 * 0.1:.1f}"
            adapter.add_state(entity_id, 500 + index, now - (40 - index) * 60, value)
        _goto(page, f"/entity/{entity_id}")
        y_min = "() => Chart.getChart(document.getElementById('chart')).scales.y.min"
        assert page.evaluate(y_min) > 0
        expect(page.locator("#full-scale-row")).to_contain_text("1 off the graph")
        page.check("#full-scale")
        assert page.evaluate(y_min) <= -2000

    def test_an_ordinary_series_offers_no_scale_toggle(self, page: Any) -> None:
        _goto(page, "/entity/" + ENTITY)
        expect(page.locator("#chart")).to_be_visible()
        expect(page.locator("#full-scale-row")).to_be_hidden()


class TestSuspectList:
    ENTITY_ID = "sensor.suspects"

    def _seed(self, adapter: FakeAdapter) -> None:
        adapter.add_entity(self.ENTITY_ID, SensorType.MEASUREMENT)
        now = time.time()
        bad = {10: "55.0", 25: "-999.0"}
        for index in range(40):
            value = bad.get(index, f"{20 + index % 3 * 0.1:.1f}")
            adapter.add_state(self.ENTITY_ID, 700 + index, now - (40 - index) * 60, value)

    def test_fixing_one_moves_on_to_the_next(self, page: Any, adapter: FakeAdapter) -> None:
        self._seed(adapter)
        _goto(page, f"/entity/{self.ENTITY_ID}")
        rows = page.locator("#suspect-list li")
        expect(rows.first).to_contain_text("-999")
        rows.first.get_by_role("button", name="Fix").click()
        expect(page.locator("#p-new")).not_to_have_value("-999")
        expect(page.locator("#p-quality")).to_have_value("spike")
        page.click("#p-save")
        expect(page.locator("#p-value")).to_have_text("55.0")
        assert adapter.states[725][2] != "-999.0"


CONTRAST_JS = """
() => {
  const parse = (s) => {
    let m = s.match(/rgba?\\(([^)]+)\\)/);
    if (m) { const p = m[1].split(/[ ,\\/]+/).filter(Boolean).map(Number); return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; }
    m = s.match(/color\\(srgb ([^)]+)\\)/);
    if (m) { const p = m[1].split(/[ \\/]+/).filter(Boolean).map(Number); return [p[0]*255, p[1]*255, p[2]*255, p.length > 3 ? p[3] : 1]; }
    return null;
  };
  const over = (top, bottom) => {
    const a = top[3] + bottom[3] * (1 - top[3]);
    return a === 0 ? [0, 0, 0, 0]
      : [0, 1, 2].map((i) => (top[i] * top[3] + bottom[i] * bottom[3] * (1 - top[3])) / a).concat([a]);
  };
  const lum = (c) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
  };
  const dark = matchMedia('(prefers-color-scheme: dark)').matches;
  const page = dark ? [17, 20, 24, 1] : [245, 245, 245, 1];
  const background = (el) => {
    const layers = [];
    for (let e = el; e; e = e.parentElement) {
      const bg = parse(getComputedStyle(e).backgroundColor);
      if (bg && bg[3] > 0) layers.push(bg);
      if (bg && bg[3] >= 1) break;
    }
    return layers.reduceRight((acc, layer) => over(layer, acc), page);
  };
  const failures = [];
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1 || el.closest('[hidden], .sr-only') || el.disabled) continue;
    if (!['OPTION', 'SCRIPT', 'STYLE', 'CANVAS'].includes(el.tagName) &&
        [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) {
      const cs = getComputedStyle(el);
      const bg = background(el);
      let fg = parse(cs.color);
      if (fg[3] < 1) fg = over(fg, bg);
      const l1 = lum(fg), l2 = lum(bg);
      const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      const large = parseFloat(cs.fontSize) >= 24 || (parseFloat(cs.fontSize) >= 18.66 && Number(cs.fontWeight) >= 700);
      if (ratio < (large ? 3 : 4.5)) failures.push(el.tagName + '.' + el.className + ' ' + ratio.toFixed(2) + ' ' + el.textContent.trim().slice(0, 25));
    }
  }
  return failures;
}
"""


class TestProblemScan:
    @pytest.mark.parametrize("width", [375, 1200])
    def test_the_bar_with_the_close_button_stays_in_view_in_the_problem_list(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        entity_id = "sensor.scanned"
        adapter.add_entity(entity_id, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(entity_id, mean_type=1, has_sum=False)
        first = (time.time() // 3600 - 200) * 3600
        adapter.add_state(entity_id, 800, first, "20.0")
        for hour in range(48):
            high = 900.0 if hour == 10 else 21.0 + hour % 4
            adapter.add_hourly_statistics(
                entity_id, first + hour * 3600, mean=20.0, min=19.0, max=high
            )
        adapter.add_state(entity_id, 801, first + 10 * 3600 + 60, "900.0")
        page.set_viewport_size({"width": width, "height": 500})
        _goto(page, "/")
        page.click("#unusual-toggle")
        page.locator("#problem-list a.entity-link").click()
        expect(page.frame_locator("#problem-list iframe").locator("h1")).to_be_visible()
        page.evaluate(
            "() => { const d = document.querySelector('#problem-list .detail');"
            " d.querySelector('iframe').style.height = '2000px';"
            " window.scrollTo(0, window.scrollY + d.getBoundingClientRect().top + 600); }"
        )
        top = page.locator("#problem-list .detail-bar").evaluate(
            "el => el.getBoundingClientRect().top"
        )
        assert -1 <= top <= 4, f"the bar scrolled out of view (top {top}px)"

    def test_a_problem_links_to_the_graph_around_it(self, page: Any, adapter: FakeAdapter) -> None:
        entity_id = "sensor.scanned"
        adapter.add_entity(entity_id, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(entity_id, mean_type=1, has_sum=False)
        first = (time.time() // 3600 - 200) * 3600
        adapter.add_state(entity_id, 800, first, "20.0")
        for hour in range(48):
            high = 900.0 if hour == 10 else 21.0 + hour % 4
            adapter.add_hourly_statistics(
                entity_id, first + hour * 3600, mean=20.0, min=19.0, max=high
            )
        adapter.add_state(entity_id, 801, first + 10 * 3600 + 60, "900.0")

        _goto(page, "/")
        # Only unusual, not impossible, so it waits behind the button.
        expect(page.locator("#problem-list li")).to_have_count(0)
        page.click("#unusual-toggle")
        expect(page.locator("#problem-list li")).to_have_count(1)
        page.locator("#problem-list a.entity-link").click()
        frame = page.frame_locator("#problem-list iframe")
        expect(frame.locator("#range")).to_have_value("86400")
        expect(frame.locator("#point-count")).to_contain_text("points plotted")
        assert page.frames[-1].evaluate(
            "() => Chart.getChart(document.getElementById('chart')).data.datasets[0].data"
            ".some((p) => p.value === 900)"
        )

    def test_the_list_is_refreshed_after_a_change(self, page: Any, adapter: FakeAdapter) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#side-problems")).to_be_hidden()
        with page.expect_request("**/api/problems"):
            page.evaluate("() => document.dispatchEvent(new Event('hr:corrected'))")

    def test_the_sensor_page_leads_back_to_the_overview(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator(".topbar nav a.on")).to_have_count(0)
        page.click("#side-overview")
        expect(page.locator("#problem-list")).to_be_attached()


class TestWorkspace:
    def test_the_sidebar_moves_between_sensors(self, page: Any, adapter: FakeAdapter) -> None:
        adapter.add_entity("sensor.other")
        _goto(page, f"/entity/{ENTITY}")
        page.fill("#side-search", "other")
        expect(page.locator("#side-list a")).to_have_count(1)
        page.locator("#side-list a").click()
        expect(page.locator("h1")).to_contain_text("sensor.other")
        expect(page.locator("#side-list a")).to_have_attribute("aria-current", "page")

    def test_on_a_phone_the_sidebar_is_a_drawer(self, page: Any) -> None:
        page.set_viewport_size({"width": 390, "height": 844})
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#sidebar")).to_be_hidden()
        page.click("#picker-toggle")
        expect(page.locator("#sidebar")).to_be_visible()

    def test_the_correction_form_leaves_the_graph_uncovered(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        _goto(page, f"/entity/{ENTITY}")
        page.click("#bulk-toggle")
        box = page.locator("#chart").bounding_box()
        page.mouse.move(box["x"] + 60, box["y"] + 100)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] - 5, box["y"] + 100, steps=5)
        page.mouse.up()
        expect(page.locator("#bulk-panel")).to_be_visible()
        # Chart.js resizes its canvas a frame or two after the layout changes.
        page.wait_for_function(
            "() => document.getElementById('chart').getBoundingClientRect().right"
            " <= document.getElementById('bulk-panel').getBoundingClientRect().left + 1"
        )

    def test_on_a_phone_the_form_leaves_the_graph_in_view(self, page: Any) -> None:
        page.set_viewport_size({"width": 390, "height": 844})
        _goto(page, f"/entity/{ENTITY}")
        page.locator("#suspect-list button").first.click()
        expect(page.locator("#panel")).to_be_visible()
        page.wait_for_function(
            "() => document.getElementById('chart').getBoundingClientRect().bottom"
            " <= document.getElementById('panel').getBoundingClientRect().top + 1"
        )

    def test_selecting_a_range_does_not_select_page_text(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        # An element with `auto` is as selectable as its parent, and WebKit
        # reports `auto` rather than what it resolves to, so look upwards.
        selectable = """(selector) => {
            for (let e = document.querySelector(selector); e; e = e.parentElement) {
                const style = getComputedStyle(e);
                if ((style.userSelect || style.webkitUserSelect) === 'none') return false;
            }
            return true; }"""
        assert not page.evaluate(selectable, ".chart-wrap")
        assert page.evaluate(selectable, "h1")
        page.click("#bulk-toggle")
        assert not page.evaluate(selectable, "h1")
        assert page.evaluate(selectable, "#bulk-note")
        page.click("#bulk-toggle")
        assert page.evaluate(selectable, "h1")

    def test_a_typed_comma_shows_what_will_be_saved(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        page.click("#bulk-toggle")
        page.evaluate(
            """() => { const i = document.getElementById('p-new');
                i.value = '21,5'; i.dispatchEvent(new Event('input')); }"""
        )
        expect(page.locator("#p-new-hint")).to_have_text("Will be saved as 21.5")

    def test_on_a_phone_the_save_button_is_in_view_and_says_why_not(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        page.set_viewport_size({"width": 390, "height": 664})
        adapter.add_entity("sensor.meter", SensorType.COUNTER)
        now = time.time()
        for index in range(20):
            adapter.add_state("sensor.meter", 3000 + index, now - (20 - index) * 3600, str(index))
        _goto(page, "/entity/sensor.meter")
        page.click("#bulk-toggle")
        page.locator("#chart").scroll_into_view_if_needed()
        box = page.locator("#chart").bounding_box()
        y = box["y"] + box["height"] / 2
        page.mouse.move(box["x"] + box["width"] * 0.3, y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.6, y)
        page.mouse.up()

        expect(page.locator("#bulk-why")).to_have_text("Tick the box above to save.")
        expect(page.locator("#bulk-save")).to_be_in_viewport()
        page.check("#bulk-cascade-ack")
        expect(page.locator("#bulk-why")).to_be_hidden()
        expect(page.locator("#bulk-save")).to_be_enabled()


class TestLongSeries:
    ENTITY_ID = "sensor.long_series"

    def test_every_reading_is_kept_while_the_line_is_thinned(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        adapter.add_entity(self.ENTITY_ID, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(self.ENTITY_ID, mean_type=1, has_sum=False)
        start = time.time() - 6 * 86400
        for index in range(8000):
            # A long stretch far off the scale, which no neighbourhood flags.
            value = "900.0" if 100 <= index < 140 else f"{20 + index % 7 * 0.1:.1f}"
            adapter.add_state(self.ENTITY_ID, 2000 + index, start + index * 60, value)

        _goto(page, f"/entity/{self.ENTITY_ID}")

        expect(page.locator("#point-count")).to_contain_text("8000 of 8000")
        expect(page.locator("#point-count")).to_contain_text("thinned")
        drawn = page.evaluate(
            "() => Chart.getChart(document.getElementById('chart')).data.datasets[0].data.length"
        )
        assert drawn <= 3000
        first = page.locator("#suspect-list li").first
        expect(first).to_contain_text("40 readings, up to 900.0")
        first.get_by_role("button", name="Fix").click()
        expect(page.locator("#bulk-total")).to_have_text("40")


class TestRangeEditor:
    """A range is proposed from a suspect and adjusted one reading at a time."""

    ENTITY_ID = "sensor.bad_run"

    def _seed(self, adapter: FakeAdapter) -> None:
        adapter.add_entity(self.ENTITY_ID, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(self.ENTITY_ID, mean_type=1, has_sum=False)
        now = time.time()
        bad = {20: "900.0", 21: "905.0", 22: "902.0"}
        for index in range(40):
            value = bad.get(index, f"{20 + index % 3 * 0.1:.1f}")
            adapter.add_state(self.ENTITY_ID, 800 + index, now - (40 - index) * 60, value)

    def _open(self, page: Any, adapter: FakeAdapter) -> None:
        self._seed(adapter)
        _goto(page, f"/entity/{self.ENTITY_ID}")
        page.locator("#suspect-list button").first.click()
        expect(page.locator("#bulk-panel")).to_be_visible()

    @pytest.mark.parametrize("width", [390, 1280])
    def test_the_panel_heading_keeps_close_at_the_right_and_in_view(
        self, page: Any, adapter: FakeAdapter, width: int
    ) -> None:
        page.set_viewport_size({"width": width, "height": 520})
        self._open(page, adapter)
        close = page.locator("#bulk-panel-close")
        assert close.inner_text().startswith("\u2715"), "Close has no cross, as the other one has"
        geometry = page.evaluate(
            "() => { const p = document.querySelector('#bulk-panel').getBoundingClientRect();"
            " const b = document.querySelector('#bulk-panel-close').getBoundingClientRect();"
            " const h = document.querySelector('#bulk-panel h2').getBoundingClientRect();"
            " return { right: p.right - b.right, sameLine: Math.abs((b.top + b.bottom) / 2"
            " - (h.top + h.bottom) / 2) < b.height }; }"
        )
        assert geometry["right"] <= 24, f"Close is {geometry['right']}px from the right edge"
        assert geometry["sameLine"], "Close sits below the heading"
        page.evaluate(
            "() => { const p = document.querySelector('#bulk-panel');"
            " p.scrollTop = p.scrollHeight; }"
        )
        offset = page.evaluate(
            "() => document.querySelector('#bulk-panel .panel-head').getBoundingClientRect().top"
            " - document.querySelector('#bulk-panel').getBoundingClientRect().top"
        )
        assert -1 <= offset <= 1, f"the heading scrolled away ({offset}px)"

    def test_the_panel_heading_keeps_close_at_the_right_in_the_list(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        page.set_viewport_size({"width": 390, "height": 800})
        self._seed(adapter)
        _goto(page, f"/entity/{self.ENTITY_ID}?embed=1")
        page.locator("#suspect-list button").first.click()
        expect(page.locator("#bulk-panel")).to_be_visible()
        # A long span, as a range over many hours has, makes the heading wrap.
        page.evaluate(
            "() => { document.querySelector('#bulk-span').textContent ="
            " ' \u00b7 12 h 40 min over the whole of the night'; }"
        )
        gap = page.evaluate(
            "() => document.querySelector('#bulk-panel').getBoundingClientRect().right"
            " - document.querySelector('#bulk-panel-close').getBoundingClientRect().right"
        )
        assert gap <= 24, f"Close is {gap}px from the right edge"

    def test_a_suspect_preselects_the_whole_bad_run(self, page: Any, adapter: FakeAdapter) -> None:
        self._open(page, adapter)
        expect(page.locator("#bulk-total")).to_have_text("3")
        expect(page.locator("#bulk-start")).to_contain_text("900.0")
        expect(page.locator("#bulk-end")).to_contain_text("902.0")

        page.click("#bulk-save")
        expect(page.locator("#toast")).to_contain_text("Corrected 3 readings")
        for index in (20, 21, 22):
            assert float(adapter.states[800 + index][2]) < 30
        assert adapter.states[819][2] == "20.1"

    def test_a_mixed_stretch_is_taken_whole_and_offered_a_sound_value(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        for index, value in enumerate(["900.0", "-40.0", "905.0", "-41.0", "910.0", "-42.0"]):
            adapter.add_state(self.ENTITY_ID, 900 + index, time.time() - 1170 + index * 5, value)
        self._open(page, adapter)
        expect(page.locator("#bulk-total")).to_have_text("9")
        page.click("#bulk-strategy >> text=One value")
        assert 19 < float(page.input_value("#bulk-value")) < 21

    def test_each_end_moves_one_reading_at_a_time(self, page: Any, adapter: FakeAdapter) -> None:
        self._open(page, adapter)
        page.get_by_role("button", name="From 1 reading earlier").click()
        page.get_by_role("button", name="To 10 readings later").click()
        expect(page.locator("#bulk-total")).to_have_text("14")
        page.get_by_role("button", name="From 10 readings later").click()
        page.get_by_role("button", name="From 10 readings later").click()
        expect(page.locator("#bulk-total")).to_have_text("1")
        expect(page.get_by_role("button", name="From 1 reading later")).to_be_disabled()

    AXIS = """() => {
        const x = Chart.getChart(document.getElementById('chart')).scales.x;
        return [x.min, x.max];
    }"""

    def test_pushing_an_end_moves_the_selection_and_not_the_axis(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        self._open(page, adapter)
        expect(page.locator("#bulk-span")).to_have_text(" · 2 min")
        before = page.evaluate(self.AXIS)
        wide = page.evaluate("() => document.getElementById('selection-overlay').offsetWidth")
        page.get_by_role("button", name="To 1 reading later").click()
        expect(page.locator("#bulk-total")).to_have_text("4")
        page.get_by_role("button", name="From 1 reading earlier").click()
        expect(page.locator("#bulk-total")).to_have_text("5")
        assert page.evaluate(self.AXIS) == before
        grown = page.evaluate("() => document.getElementById('selection-overlay').offsetWidth")
        assert grown > wide

    def test_an_end_pushed_off_the_graph_brings_the_view_along(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        self._open(page, adapter)
        _, shown_to = page.evaluate(self.AXIS)
        last = page.evaluate(
            "() => { const d = Chart.getChart(document.getElementById('chart'))"
            ".data.datasets[0].data; return d[d.length - 1].x; }"
        )
        assert last > shown_to  # the newest reading starts off the graph
        page.get_by_role("button", name="To 10 readings later").click()
        page.get_by_role("button", name="To 10 readings later").click()
        expect(page.locator("#bulk-total")).to_have_text("20")
        assert page.evaluate(self.AXIS)[1] >= last

    @pytest.mark.parametrize(("width", "inset"), [(1280, 20), (390, 14)])
    def test_a_sensor_opened_in_the_list_keeps_off_the_edge_of_its_block(
        self, page: Any, adapter: FakeAdapter, width: int, inset: int
    ) -> None:
        self._seed(adapter)
        page.set_viewport_size({"width": width, "height": 900})
        _goto(page, f"/entity/{self.ENTITY_ID}?embed=1")
        expect(page.locator("#point-count")).to_contain_text("points plotted")
        gaps = page.evaluate(
            """() => {
                const block = document.querySelector('.workspace-main').getBoundingClientRect();
                const left = (selector) =>
                    document.querySelector(selector).getBoundingClientRect().left - block.left;
                const right = (selector) =>
                    block.right - document.querySelector(selector).getBoundingClientRect().right;
                return [left('h1'), left('#chart'), right('#suspect-list')];
            }"""
        )
        assert all(gap >= inset - 1 for gap in gaps), gaps

    def test_a_single_point_can_be_widened(self, page: Any, adapter: FakeAdapter) -> None:
        self._open(page, adapter)
        page.click("#bulk-panel-close")
        page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('chart'));
                chart.options.onClick({}, [{ datasetIndex: 0, index: 5 }]);
            }"""
        )
        page.click("#p-extend")
        expect(page.locator("#panel")).to_be_hidden()
        expect(page.locator("#bulk-total")).to_have_text("1")

    def test_on_a_phone_the_extras_wait_behind_the_gear(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        page.set_viewport_size({"width": 390, "height": 844})
        self._open(page, adapter)
        expect(page.locator("#sensitivity")).to_be_hidden()
        expect(page.locator("#bulk-note")).to_be_hidden()
        expect(page.locator("#bulk-save")).to_be_in_viewport()
        page.click("#bulk-panel-close")
        page.click("#more-toggle")
        expect(page.locator("#sensitivity")).to_be_visible()


class TestAxisDates:
    TICKS = """() => Chart.getChart(document.getElementById('chart'))
        .scales.x.ticks.map((t) => [].concat(t.label).join(' '))"""

    def _seed(self, adapter: FakeAdapter, days: float) -> None:
        adapter.add_entity("sensor.axis", SensorType.MEASUREMENT)
        now = time.time()
        for index in range(100):
            adapter.add_state(
                "sensor.axis", 900 + index, now - days * 86400 * (1 - index / 100), "1"
            )

    def test_a_long_range_is_labelled_with_days(self, page: Any, adapter: FakeAdapter) -> None:
        self._seed(adapter, 6)
        _goto(page, "/entity/sensor.axis")
        labels = page.evaluate(self.TICKS)
        assert labels and all(re.match(r"\d{1,2} \w{3} \d{4}$", label) for label in labels)

    def test_a_short_range_still_says_which_day(self, page: Any, adapter: FakeAdapter) -> None:
        self._seed(adapter, 0.9)
        _goto(page, "/entity/sensor.axis")
        labels = page.evaluate(self.TICKS)
        assert re.match(r"\d\d:\d\d \d{1,2} \w{3}$", labels[0])


class TestZoom:
    SPAN = """() => { const x = Chart.getChart(document.getElementById('chart')).scales.x;
        return (x.max - x.min) / 1000; }"""
    PINCH = """([from, to]) => {
        const canvas = document.getElementById('chart');
        const box = canvas.getBoundingClientRect();
        const send = (type, id, dx) => canvas.dispatchEvent(new PointerEvent(type, {
            pointerType: 'touch', pointerId: id, isPrimary: id === 1, bubbles: true,
            clientX: box.left + box.width / 2 + dx, clientY: box.top + box.height / 2 }));
        send('pointerdown', 1, -from); send('pointerdown', 2, from);
        send('pointermove', 1, -to); send('pointermove', 2, to);
        send('pointerup', 1, -to); send('pointerup', 2, to);
    }"""

    def _open(self, page: Any, adapter: FakeAdapter) -> float:
        adapter.add_entity("sensor.zoom", SensorType.MEASUREMENT)
        now = time.time()
        for index in range(300):
            ts = now - 6 * 86400 * (1 - index / 300)
            adapter.add_state("sensor.zoom", 2000 + index, ts, "1")
        _goto(page, "/entity/sensor.zoom")
        # The first load must be over, or a zoom's request is mistaken for it under load.
        expect(page.locator("#chart-loading")).to_be_hidden()
        return float(page.evaluate(self.SPAN))

    def test_spreading_two_fingers_zooms_in(self, page: Any, adapter: FakeAdapter) -> None:
        before = self._open(page, adapter)
        with page.expect_request("**/states?*"):
            page.evaluate(self.PINCH, [50, 150])
        expect(page.locator("#range")).to_have_value("zoom")
        expect(page.locator("#chart-loading")).to_be_hidden()
        assert page.evaluate(self.SPAN) < before / 2

    def test_a_trackpad_pinch_zooms(self, page: Any, adapter: FakeAdapter) -> None:
        before = self._open(page, adapter)
        page.hover("#chart")
        page.keyboard.down("Control")
        with page.expect_request("**/states?*"):
            page.mouse.wheel(0, -100)
        page.keyboard.up("Control")
        expect(page.locator("#chart-loading")).to_be_hidden()
        assert page.evaluate(self.SPAN) < before / 2

    def test_choosing_a_range_leaves_the_zoom(self, page: Any, adapter: FakeAdapter) -> None:
        self._open(page, adapter)
        page.evaluate(self.PINCH, [50, 150])
        expect(page.locator("#range")).to_have_value("zoom")
        page.select_option("#range", "604800")
        expect(page.locator("#range option[value=zoom]")).to_have_count(0)


class TestLookAtACounterProblem:
    """The listed jump is in the running total, so that is graphed and marked."""

    def test_the_jump_is_named_and_highlighted(self, page: Any, adapter: FakeAdapter) -> None:
        entity_id = "sensor.jumping_meter"
        hour = (time.time() // 3600 - 20) * 3600
        adapter.add_entity(entity_id, SensorType.COUNTER, unit="Wh")
        adapter.add_statistics_metadata(entity_id, has_sum=True)
        for offset, total in enumerate((10.0, 20.0, 5020.0, 5030.0)):
            start = hour + (offset - 2) * 3600
            adapter.add_hourly_statistics(entity_id, start, sum=total)
            adapter.add_state(entity_id, 900 + offset, start, "1.0")

        _goto(page, f"/entity/{entity_id}?at={int(hour)}")

        expect(page.locator("#totals-text")).to_contain_text("changes by 5,000")
        tallest = page.evaluate(
            """() => {
                const chart = Chart.getChart(document.getElementById('totals-chart'));
                const set = chart.data.datasets[0];
                const top = set.data.reduce((a, b, i) => (b.y > set.data[a].y ? i : a), 0);
                return [set.data[top].y, set.backgroundColor[top] !== set.backgroundColor[0]];
            }"""
        )
        assert tallest == [5000, True]

    def test_an_ordinary_visit_shows_the_readings_only(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        expect(page.locator("#totals")).to_have_count(0)


class TestAdjustTotalForm:
    def test_the_button_needs_a_number_and_the_tick(self, page: Any, adapter: FakeAdapter) -> None:
        entity_id = "sensor.meter_to_adjust"
        hour = (time.time() // 3600 - 20) * 3600
        adapter.add_entity(entity_id, SensorType.COUNTER, unit="Wh")
        adapter.add_statistics_metadata(entity_id, has_sum=True)
        for offset, total in enumerate((10.0, 5010.0)):
            start = hour + (offset - 1) * 3600
            adapter.add_hourly_statistics(entity_id, start, sum=total)
            adapter.add_state(entity_id, 950 + offset, start, "1.0")

        _goto(page, f"/entity/{entity_id}?at={int(hour)}")
        button = page.locator("#adjust-save")
        expect(button).to_be_disabled()
        page.fill("#adjust-value", "27,5")
        expect(button).to_be_disabled()
        page.check("#adjust-ack")
        expect(button).to_be_enabled()


class TestOverviewKeepsCertainFaultsFirst:
    def test_unusual_problems_wait_behind_a_button(self, page: Any, adapter: FakeAdapter) -> None:
        now = time.time() // 3600 * 3600
        adapter.add_entity("sensor.humidity", SensorType.MEASUREMENT)
        adapter.add_statistics_metadata("sensor.humidity")
        adapter.add_state("sensor.humidity", 800, now - 40 * 3600, "50")
        for back in range(40, 0, -1):
            adapter.add_hourly_statistics(
                "sensor.humidity",
                now - back * 3600,
                mean=50.0,
                min=-5.0 if back == 9 else 49.0,
                max=51.0,
            )
        adapter.traits["sensor.humidity"] = SensorTraits("humidity", "%")

        _goto(page, "/")
        expect(page.locator("#problem-list li")).to_have_count(1)
        expect(page.locator("#problem-list li").first).to_contain_text("sensor.humidity")
        expect(page.locator("#problem-list a.entity-link")).to_have_count(1)

    def test_close_returns_to_the_overview(self, page: Any) -> None:
        _goto(page, f"/entity/{ENTITY}")
        page.click("#close-entity")
        page.wait_for_url(re.compile(r"/$"))
        expect(page.locator("#problems-card")).to_be_visible()


class TestReadableColours:
    """Text keeps at least WCAG AA contrast, light and dark, listed and opened."""

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    def test_text_contrast_meets_aa(self, live_server: str, scheme: str) -> None:
        with sync_playwright() as playwright:
            browser = getattr(playwright, BROWSER).launch()
            context = browser.new_context(
                color_scheme=scheme, viewport={"width": 1100, "height": 900}
            )
            page = context.new_page()
            page.goto(live_server + "/", wait_until="networkidle")
            assert page.evaluate(CONTRAST_JS) == []
            page.locator(f"#entity-rows a[href*='{ENTITY}']").click()
            expect(page.frame_locator("tr.detail iframe").locator("h1")).to_be_visible()
            assert page.evaluate(CONTRAST_JS) == []
            assert page.frames[-1].evaluate(CONTRAST_JS) == []
            context.close()
            browser.close()


class TestEditingInsideTheOverview:
    """Every change made from a sensor opened under its row reaches the data,
    reports back to the overview and leaves the reader where they were."""

    HUMIDITY = "sensor.humidity_e2e"

    def _humidity(self, adapter: FakeAdapter) -> float:
        """A humidity sensor with one impossible reading, which is also listed."""
        now = time.time() // 3600 * 3600
        adapter.add_entity(self.HUMIDITY, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(self.HUMIDITY)
        adapter.traits[self.HUMIDITY] = SensorTraits("humidity", "%")
        for back in range(40, 0, -1):
            adapter.add_hourly_statistics(
                self.HUMIDITY,
                now - back * 3600,
                mean=50.0,
                min=-8.0 if back == 9 else 49.0,
                max=51.0,
            )
        for index in range(40):
            ts = now - 20 * 3600 + index * 1800
            adapter.add_state(self.HUMIDITY, 7000 + index, ts, "50.0")
        bad_ts = now - 9 * 3600 + 600
        adapter.add_state(self.HUMIDITY, 7100, bad_ts, "-8.0")
        return now

    def _open_from_the_list(self, page: Any) -> Any:
        page.set_viewport_size({"width": 1280, "height": 520})  # short: the page scrolls
        _goto(page, "/")
        expect(page.locator("#problem-list li")).to_have_count(1)
        page.locator("#problem-list a.entity-link").click()
        frame = page.frame_locator("#problem-list iframe")
        expect(frame.locator("#point-count")).to_contain_text("points plotted")
        return frame

    def _click_point(self, page: Any, match: str) -> None:
        found = page.frames[-1].evaluate(
            """(match) => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const index = chart.data.datasets[0].data.findIndex((p) => eval(match));
                if (index < 0) return false;
                chart.options.onClick(null, [{ datasetIndex: 0, index }], chart);
                return true;
            }""",
            match,
        )
        assert found, f"no point matching {match}"

    def _stored(self, adapter: FakeAdapter, state_id: int) -> str:
        return adapter.states[state_id][2]

    def test_correct_then_restore_a_point_and_the_lists_follow(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        self._humidity(adapter)
        frame = self._open_from_the_list(page)
        page.mouse.wheel(0, 200)
        page.wait_for_timeout(300)
        before = page.evaluate("() => window.scrollY")
        assert before > 0

        self._click_point(page, "p.value === -8")
        frame.locator("#p-new").fill("50,5")
        frame.locator("#p-save").click()
        expect(page.locator("#toast")).to_contain_text("Correction saved")
        assert self._stored(adapter, 7100) == "50.5"
        expect(frame.locator("#point-count")).to_contain_text("1 corrected")
        # Reading the new data did not send the reader back to the top.
        assert page.evaluate("() => window.scrollY") > 0

        self._click_point(page, "p.corrected")
        frame.locator("#p-restore").click()
        expect(page.locator("#toast")).to_contain_text("restored")
        assert self._stored(adapter, 7100) == "-8.0"

        # Closing hands the news to the overview, which lists again.
        with page.expect_request("**/api/problems*"):
            page.locator("#problem-list [data-close]").click()
        expect(page.locator("#problem-list .detail")).to_have_count(0)

    def test_closing_a_sensor_after_a_correction_keeps_its_row_in_view(
        self, page: Any, adapter: FakeAdapter
    ) -> None:
        # The lists reload when a sensor that was changed is closed. Wiping them to a
        # single "Loading…" row first collapsed the page, so the row that had been open
        # (far down the table) ended up off the screen and the reader at the top.
        self._humidity(adapter)
        for index in range(40):
            adapter.add_entity(f"sensor.filler_{index:02d}")
        page.set_viewport_size({"width": 1280, "height": 600})
        _goto(page, "/")
        row = page.locator("#entity-rows tr", has_text=self.HUMIDITY)
        expect(row).to_have_count(1)
        row.locator("a").first.click()
        frame = page.frame_locator("#entity-rows iframe")
        expect(frame.locator("#point-count")).to_contain_text("points plotted")
        self._click_point(page, "p.value === -8")
        frame.locator("#p-new").fill("50,5")
        frame.locator("#p-save").click()
        expect(page.locator("#toast")).to_contain_text("Correction saved")

        with page.expect_request("**/api/entities?*"):
            page.locator("#entity-rows [data-close]").click()
        reopened = page.locator("#entity-rows tr", has_text=self.HUMIDITY)
        expect(reopened).to_have_count(1)
        page.wait_for_timeout(300)
        box = reopened.bounding_box()
        assert box is not None
        assert 0 <= box["y"] <= 600 - box["height"], box

    def test_correct_a_range_from_the_open_sensor(self, page: Any, adapter: FakeAdapter) -> None:
        now = time.time() // 3600 * 3600
        entity = "sensor.range_e2e"
        adapter.add_entity(entity, SensorType.MEASUREMENT)
        adapter.add_statistics_metadata(entity, mean_type=1, has_sum=False)
        base = now - 7200
        for i in range(12):
            adapter.add_state(entity, 800 + i, base + i * 300, "-999.0" if 4 <= i <= 7 else "20.0")
        page.set_viewport_size({"width": 1280, "height": 900})
        _goto(page, "/")
        page.locator(f"#entity-rows a[href*='{entity}']").click()
        frame = page.frame_locator("tr.detail iframe")
        expect(frame.locator("#point-count")).to_contain_text("points plotted")

        frame.locator("#bulk-toggle").click()
        frame.locator("#chart").scroll_into_view_if_needed()
        coords = page.frames[-1].evaluate(
            """([a, b]) => {
                const chart = Chart.getChart(document.getElementById('chart'));
                const rect = document.getElementById('chart').getBoundingClientRect();
                return { x1: rect.left + chart.scales.x.getPixelForValue(a * 1000),
                         x2: rect.left + chart.scales.x.getPixelForValue(b * 1000),
                         y: rect.top + rect.height / 2 };
            }""",
            [base + 3.5 * 300, base + 7.5 * 300],
        )
        box = page.locator("tr.detail iframe").bounding_box()
        assert box is not None
        page.mouse.move(box["x"] + coords["x1"], box["y"] + coords["y"])
        page.mouse.down()
        page.mouse.move(box["x"] + coords["x2"], box["y"] + coords["y"], steps=8)
        page.mouse.up()
        expect(frame.locator("#bulk-panel")).to_be_visible()

        frame.locator("#bulk-strategy >> text=One value").click()
        frame.locator("#bulk-value").fill("21")
        frame.locator("#bulk-save").click()
        expect(page.locator("#toast")).to_contain_text("Corrected 4 readings")
        for i in (4, 5, 6, 7):
            assert float(self._stored(adapter, 800 + i)) == 21.0
        for i in (0, 1, 2, 3, 8, 9, 10, 11):
            assert self._stored(adapter, 800 + i) == "20.0"

    def test_adjust_a_total_from_the_open_sensor(self, adapter: FakeAdapter, tmp_path: Any) -> None:
        from hr_config import AppConfig, DatabaseConfig
        from hr_web import create_app
        from test_web import ShiftingHomeAssistant

        entity = "sensor.meter_e2e"
        hour = (time.time() // 3600 - 20) * 3600
        adapter.add_entity(entity, SensorType.COUNTER, unit="Wh")
        adapter.add_statistics_metadata(entity, has_sum=True)
        for offset, total in enumerate((10.0, 20.0, 5020.0, 5030.0)):
            start = hour + (offset - 2) * 3600
            adapter.add_hourly_statistics(entity, start, sum=total)
            adapter.add_state(entity, 900 + offset, start, "1.0")
        config = AppConfig(
            db_type="mariadb",
            database=DatabaseConfig(host="x", port=1, name="x", user="x", password=""),
            sqlite=None,
            log_level="INFO",
            state_dir=str(tmp_path),
            port=1,
            time_format="24",
        )
        home_assistant = ShiftingHomeAssistant(adapter)
        application = create_app(config, adapter=adapter, ha_client=home_assistant)
        application.extensions["hr_state"].update(onboarding_complete=True)
        server = make_server("127.0.0.1", 0, application, handler_class=_QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = getattr(playwright, BROWSER).launch()
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                base = f"http://127.0.0.1:{server.server_port}"
                page.goto(f"{base}/#open={entity}&at={int(hour)}", wait_until="networkidle")
                frame = page.frame_locator("tr.detail iframe")
                expect(frame.locator("#totals-text")).to_contain_text("changes by 5,000")

                frame.locator("#adjust-value").fill("30")
                frame.locator("#adjust-ack").check()
                frame.locator("#adjust-save").click()
                expect(page.locator("#toast")).to_contain_text("adjust", ignore_case=True)
                sums = [r.sum for r in sorted(adapter.hourly_rows, key=lambda r: r.start_ts)]
                assert sums == [10.0, 20.0, 50.0, 60.0]
                assert [call[0] for call in home_assistant.calls] == [entity]
                assert not errors
                browser.close()
        finally:
            server.shutdown()
