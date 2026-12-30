"""Retake the screenshots in screenshots/ from seeded demo data.

Builds a throwaway SQLite recorder (Home Assistant's own schema, the demo history from
dev/seed_recorder.py), runs the app against it with onboarding marked complete, drives a
real browser and writes the images. Nothing touches a live database.

    .venv-check/bin/python dev/screenshots.py [--out screenshots]

Needs .venv-ha-schema (for the schema) and Playwright's Chromium in .venv-check. The
onboarding picture is not produced here; it needs the wizard and is kept as it is.

The pictures depend on the seeded history and on the page layout, so retake them whenever
either changes and look at every image before committing.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENTITY = "sensor.living_room_temperature"
PHONE_CROP = {"x": 0, "y": 0, "width": 390, "height": 630}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_recorder(db: Path) -> None:
    schema_python = REPO / ".venv-ha-schema/bin/python"
    check_python = REPO / ".venv-check/bin/python"
    subprocess.run(
        [str(schema_python), "dev/build_schema.py", "--dsn", f"sqlite:///{db}"],
        cwd=REPO,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        [str(check_python), "dev/seed_recorder.py", "--sqlite-path", str(db)],
        cwd=REPO,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    # The audit table normally appears during onboarding, which is skipped here.
    sys.path.insert(0, str(REPO / "app"))
    from hr_config import SQLiteConfig
    from hr_sqlite import SQLiteAdapter

    adapter = SQLiteAdapter(SQLiteConfig(path=str(db)))
    adapter.ensure_audit_table()
    adapter.close()


def _start_app(work: Path, db: Path, port: int) -> subprocess.Popen[bytes]:
    state = work / "state"
    state.mkdir()
    (state / "history_repair_state.json").write_text(json.dumps({"onboarding_complete": True}))
    env = {
        **os.environ,
        "HR_DB_TYPE": "sqlite",
        "HR_DB_PATH": str(db),
        "HR_STATE_DIR": str(state),
        "HR_PORT": str(port),
        "HR_LOG_LEVEL": "warning",
    }
    proc = subprocess.Popen(
        [str(REPO / ".venv-check/bin/python"), "app/history_repair.py"],
        cwd=REPO,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1)
            return proc
        except OSError:
            time.sleep(0.5)
    proc.terminate()
    raise SystemExit("The app did not start.")


def _ready(page) -> None:
    page.wait_for_function(
        "document.querySelector('#problem-list') && "
        "!document.querySelector('#problems-summary').textContent.includes('Scanning')"
    )
    page.wait_for_selector("#entity-rows tr")
    page.wait_for_timeout(600)


def _open_sensor(page):
    page.locator("#entity-rows tr", has_text=ENTITY).locator("a").first.click()
    frame = page.frame_locator("tr.detail iframe, li.detail iframe")
    frame.locator("#chart-loading").wait_for(state="hidden", timeout=30000)
    frame.locator("#suspect-list li, #suspect-list tr, #suspect-list button").first.wait_for(
        timeout=30000
    )
    page.wait_for_timeout(800)
    return frame


def _select_first_suspect(page, frame) -> None:
    frame.locator("#suspect-list").locator("a, button").first.click()
    frame.locator("#panel").wait_for(state="visible")
    frame.locator("#p-new").fill("21.3")
    if not frame.locator("#p-note").is_visible():
        frame.locator("#p-form summary").click()
    frame.locator("#p-note").fill("WiFi dropout")
    page.wait_for_timeout(500)


def _scroll_panel_to_top(page, frame) -> None:
    frame.locator("#panel").scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    top = frame.locator("#panel").bounding_box()["y"]
    page.evaluate(f"window.scrollBy(0, {top - 66})")
    page.wait_for_timeout(400)


def _desktop(browser, base: str, out: Path, scheme: str) -> None:
    ctx = browser.new_context(viewport={"width": 1100, "height": 900}, color_scheme=scheme)
    page = ctx.new_page()
    page.goto(base + "/")
    _ready(page)
    page.set_viewport_size({"width": 1100, "height": 1049})
    page.wait_for_timeout(400)
    page.screenshot(path=out / f"overview-desktop-{scheme}.png")

    page.set_viewport_size({"width": 1100, "height": 1117})
    frame = _open_sensor(page)
    page.evaluate(
        "window.scrollTo(0, document.querySelector('#entities-card, .card:last-of-type')"
        ".offsetTop - 14)"
    )
    page.wait_for_timeout(500)
    page.mouse.move(5, 5)
    page.wait_for_timeout(300)
    page.screenshot(path=out / f"sensor-desktop-{scheme}.png")

    _select_first_suspect(page, frame)
    page.set_viewport_size({"width": 1100, "height": 690})
    _scroll_panel_to_top(page, frame)
    page.screenshot(path=out / f"correct-desktop-{scheme}.png")
    ctx.close()


def _phone(browser, base: str, out: Path, scheme: str) -> None:
    ctx = browser.new_context(
        viewport={"width": 390, "height": 844},
        device_scale_factor=2,
        color_scheme=scheme,
        is_mobile=True,
        has_touch=True,
    )
    page = ctx.new_page()
    page.goto(base + "/")
    _ready(page)
    page.screenshot(path=out / f"overview-phone-{scheme}.png", full_page=True)
    frame = _open_sensor(page)
    _select_first_suspect(page, frame)
    page.set_viewport_size({"width": 390, "height": 760})
    _scroll_panel_to_top(page, frame)
    page.screenshot(path=out / f"correct-phone-{scheme}.png", clip=PHONE_CROP)
    ctx.close()


def _audit(browser, base: str, out: Path) -> None:
    # One saved correction, so the audit page has a row to show.
    ctx = browser.new_context(viewport={"width": 1100, "height": 900})
    page = ctx.new_page()
    page.goto(base + "/")
    _ready(page)
    frame = _open_sensor(page)
    _select_first_suspect(page, frame)
    frame.locator("#p-save").click()
    page.wait_for_timeout(1500)
    ctx.close()
    for scheme in ("light", "dark"):
        ctx = browser.new_context(viewport={"width": 1100, "height": 497}, color_scheme=scheme)
        page = ctx.new_page()
        page.goto(base + "/audit")
        page.wait_for_selector("table tbody tr")
        page.wait_for_timeout(600)
        page.screenshot(path=out / f"audit-desktop-{scheme}.png")
        ctx.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="screenshots", help="folder for the images")
    args = parser.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="hr-shots-") as tmp:
        work = Path(tmp)
        db = work / "ha_test_shots.db"
        _build_recorder(db)
        port = _free_port()
        proc = _start_app(work, db, port)
        try:
            base = f"http://127.0.0.1:{port}"
            with sync_playwright() as p:
                browser = p.chromium.launch()
                for scheme in ("light", "dark"):
                    _desktop(browser, base, out, scheme)
                    _phone(browser, base, out, scheme)
                _audit(browser, base, out)
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    print(f"Wrote the screenshots to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
