import sys
import threading
import time

import pytest

from atsfill.core import browser
from atsfill.core.browser import OutOfTime, Overlaid


@pytest.mark.skipif(sys.platform != "win32", reason="Windows locale names")
def test_windows_locale_uses_the_language_tag(monkeypatch):
    monkeypatch.setattr(browser.locale, "getlocale", lambda: ("English_United States", "1252"))
    tag = browser.machine_locale()
    assert tag and "-" in tag and " " not in tag


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX locale names")
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("de_DE", "de-DE"),
        ("zh_Hant_HK", "zh-Hant-HK"),
        ("es_419", "es-419"),
        ("C", None),
        ("POSIX", None),
        (None, None),
        ("English_United States", None),
        ("en_UK", None),
    ],
)
def test_machine_locale_only_passes_supported_tags(monkeypatch, name, expected):
    monkeypatch.setattr(browser.locale, "getlocale", lambda: (name, "UTF-8"))
    assert browser.machine_locale() == expected


@pytest.fixture(scope="module")
def page(server, tmp_path_factory):
    with browser.open_page(tmp_path_factory.mktemp("data"), seconds=600) as page:
        page.goto(f"{server}/overlaid.html")
        yield page


def test_click_reaches_a_free_target(page):
    browser.click(page.locator("#free"))


def test_click_reports_what_covers_the_target(page):
    with pytest.raises(Overlaid, match=r'div\.banner\.sheet "Saving your answers"'):
        browser.click(page.locator("#overlaid"))


def test_click_waits_out_a_cover_that_goes_within_the_grace_period(page):
    page.locator("#free").evaluate(
        """(el, ms) => { const r = el.getBoundingClientRect();
        const cover = document.createElement("div");
        cover.style.cssText = `position: fixed; left: ${r.left}px; top: ${r.top}px;
          width: ${r.width}px; height: ${r.height}px; z-index: 99`;
        document.body.append(cover);
        setTimeout(() => cover.remove(), ms); }""",
        browser.OVERLAY_GRACE_MS // 3,
    )
    browser.click(page.locator("#free"))


def test_click_reaches_a_target_in_a_shadow_root(page):
    browser.click(page.locator("#shadowed"))


def test_click_reaches_a_label_whose_box_centre_is_beside_its_text(page):
    browser.click(page.locator("#wrapped"))


def test_click_reaches_a_target_in_a_cross_origin_frame(page):
    browser.click(page.frame_locator("#open-frame").locator("#inner"))


def test_click_reports_what_covers_a_cross_origin_frame(page):
    with pytest.raises(Overlaid, match=r"div#frame-overlay"):
        browser.click(page.frame_locator("#overlaid-frame").locator("#inner"))


def test_a_second_command_waits_on_the_lock(tmp_path):
    held, release = threading.Event(), threading.Event()

    def hold():
        with browser.lock(tmp_path, time.monotonic() + 10):
            held.set()
            release.wait()

    threading.Thread(target=hold).start()
    held.wait()
    try:
        with pytest.raises(OutOfTime), browser.lock(tmp_path, time.monotonic() + 0.3):
            pass
    finally:
        release.set()
    with browser.lock(tmp_path, time.monotonic() + 1):
        pass
