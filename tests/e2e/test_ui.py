"""Browser end-to-end and accessibility tests (Playwright + axe-core).

Run with ``make e2e`` (installs the ``e2e`` dependency group and Chromium).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("playwright")
pytest.importorskip("axe_playwright_python")

from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Browser, ConsoleMessage, Page, expect

from tests.e2e.conftest import hermetic, wait_ready

pytestmark = pytest.mark.e2e

DESKTOP = {"width": 1440, "height": 900}
MOBILE = {"width": 390, "height": 844}
AXE_PAGES = [
    "/",
    "/?q=yelan&tag_not=32&min_views=10",
    "/movies/200",
    "/authors",
    "/tags",
    "/categories",
    "/missing-page",
]


@pytest.fixture
def console_errors(page: Page, app_url: str) -> list[str]:
    errors: list[str] = []

    def record(message: ConsoleMessage) -> None:
        source = message.location.get("url", "") if message.location else ""
        if message.type == "error" and source.startswith(app_url) and "404" not in message.text:
            errors.append(message.text)

    page.on("console", record)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    return errors


def open_page(browser: Browser, app_url: str, path: str, *, viewport: dict[str, int], scheme: str) -> Page:
    context = browser.new_context(viewport=viewport, color_scheme=scheme)  # type: ignore[arg-type]
    hermetic(context, app_url)
    page = context.new_page()
    page.goto(app_url + path)
    wait_ready(page)
    return page


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("viewport", [DESKTOP, MOBILE], ids=["desktop", "mobile"])
@pytest.mark.parametrize("path", AXE_PAGES)
def test_axe_has_no_violations(
    browser: Browser, app_url: str, path: str, viewport: dict[str, int], scheme: str
) -> None:
    page = open_page(browser, app_url, path, viewport=viewport, scheme=scheme)
    page.set_default_timeout(90_000)  # axe on a loaded CI runner can be slow; never flaky
    results = Axe().run(
        page, options={"runOnly": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]}
    )
    assert results.violations_count == 0, results.generate_report()
    page.context.close()


def test_filter_dialog_is_accessible_and_scanned_by_axe(browser: Browser, app_url: str) -> None:
    page = open_page(browser, app_url, "/", viewport=MOBILE, scheme="dark")
    trigger = page.locator('[data-dialog-open="filters"]')
    trigger.click()
    dialog = page.locator("dialog#filters")
    expect(dialog).to_be_visible()
    expect(trigger).to_have_attribute("aria-expanded", "true")
    results = Axe().run(page)
    assert results.violations_count == 0, results.generate_report()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(trigger).to_have_attribute("aria-expanded", "false")
    expect(trigger).to_be_focused()
    page.context.close()


def goto(page: Page, url: str) -> None:
    page.goto(url)
    wait_ready(page)


def test_autocomplete_is_keyboard_operable(page: Page, app_url: str, console_errors: list[str]) -> None:
    goto(page, app_url + "/")
    page.locator('[data-dialog-open="filters"]').first.click()
    group = page.locator("dialog#filters details").filter(has=page.locator("[role=combobox]")).first
    combo = group.locator("[role=combobox]").first
    if not combo.is_visible():
        group.locator("summary").click()
    combo.scroll_into_view_if_needed()
    combo.focus()
    combo.type("Author", delay=20)
    listbox_id = combo.get_attribute("aria-controls")
    expect(page.locator(f"#{listbox_id} [role=option]").first).to_be_visible()
    expect(combo).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("ArrowDown")
    assert combo.get_attribute("aria-activedescendant")
    page.keyboard.press("Enter")
    page.wait_for_timeout(300)
    assert page.url.rstrip("/") == app_url  # Enter selected, it did not submit the form
    chip = page.locator("dialog#filters .chip").first
    expect(chip).to_contain_text("Author")
    page.keyboard.press("Escape")
    assert console_errors == []


def test_mobile_drawer_is_not_hidden_behind_header(browser: Browser, app_url: str) -> None:
    page = open_page(browser, app_url, "/", viewport=MOBILE, scheme="light")
    page.locator('[data-dialog-open="drawer"]').click()
    drawer = page.locator("dialog#drawer")
    expect(drawer).to_be_visible()
    page.wait_for_function(
        "() => document.getElementById('drawer').getAnimations({subtree: true})"
        ".every(a => a.playState !== 'running')"
    )
    first_link = drawer.locator("a").first
    expect(first_link).to_be_in_viewport()
    header_box = page.locator("header").first.bounding_box()
    link_box = first_link.bounding_box()
    assert header_box is not None
    assert link_box is not None
    top_element = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y)?.closest('dialog')?.id",
        [link_box["x"] + 5, link_box["y"] + link_box["height"] / 2],
    )
    assert top_element == "drawer"  # the drawer, not the sticky header, is on top
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    page.context.close()


def test_theme_toggle_cycles_and_persists(page: Page, app_url: str) -> None:
    goto(page, app_url + "/")
    toggle = page.locator("[data-theme-toggle]").first
    html = page.locator("html")
    seen = []
    for _ in range(3):
        toggle.click()
        seen.append(html.get_attribute("data-theme-pref"))
    assert seen == ["dark", "light", "system"]
    toggle.click()
    page.reload()
    expect(html).to_have_attribute("data-theme", "dark")


def test_slash_focuses_search_and_sort_menu_navigates(page: Page, app_url: str) -> None:
    goto(page, app_url + "/")
    page.keyboard.press("/")
    expect(page.locator("#site-search")).to_be_focused()
    page.keyboard.press("Escape")
    page.locator("#sort-select").select_option("views_asc")
    page.wait_for_url("**sort=views_asc**")
    expect(page.locator("#sort-select")).to_have_value("views_asc")


def test_active_filter_chip_removes_filter(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?q=yelan&tag_not=32")
    page.locator(".active-filters a", has_text="Tag Beta").click()
    page.wait_for_url(lambda url: "tag_not" not in url)
    assert "q=yelan" in page.url


def test_pagination_and_detail_navigation(page: Page, app_url: str, console_errors: list[str]) -> None:
    goto(page, app_url + "/?page=2")
    expect(page.locator('[aria-current="page"]').filter(has_text="2").first).to_be_visible()
    page.locator("main article .card__title a").nth(1).click()
    page.wait_for_url("**/movies/**")
    expect(page.locator("h1")).to_be_visible()
    assert console_errors == []


def test_works_without_javascript(browser: Browser, app_url: str) -> None:
    context = browser.new_context(java_script_enabled=False)
    hermetic(context, app_url)
    page = context.new_page()
    page.goto(app_url + "/?q=yelan")
    expect(page.get_by_text("sunrise yelan mix")).to_be_visible()
    page.goto(app_url + "/movies/200")
    expect(page.locator("h1")).to_contain_text("sunrise yelan mix")
    context.close()


def test_screenshots_for_review(browser: Browser, app_url: str, tmp_path: Path) -> None:
    """Not an assertion: leaves screenshots under test-results/ for visual review in CI."""

    out = Path("test-results/screens")
    out.mkdir(parents=True, exist_ok=True)
    for name, path in (("home", "/"), ("detail", "/movies/200"), ("authors", "/authors")):
        for vp_name, viewport in (("desktop", DESKTOP), ("mobile", MOBILE)):
            for scheme in ("light", "dark"):
                page = open_page(browser, app_url, path, viewport=viewport, scheme=scheme)
                page.screenshot(path=str(out / f"{name}-{vp_name}-{scheme}.png"), full_page=True)
                page.context.close()


def test_filters_work_without_javascript(browser: Browser, app_url: str) -> None:
    context = browser.new_context(java_script_enabled=False)
    hermetic(context, app_url)
    page = context.new_page()
    page.goto(app_url + "/")
    field = page.locator("#filter-published_from")
    if not field.is_visible():
        page.locator("details", has=field).locator("summary").click()
    expect(field).to_be_visible()
    field.fill("2026-04-12")
    field.press("Enter")
    page.wait_for_url("**published_from=2026-04-12**")
    expect(page.get_by_text("キヴォトス").first).to_be_visible()
    expect(page.get_by_text("sunrise yelan mix")).to_have_count(0)

    # Entity name filtering also works without JavaScript and redirects to clean resolved URL
    page.goto(app_url + "/")
    author_field = page.locator("#f-author_any")
    if not author_field.is_visible():
        page.locator("details", has=author_field).locator("summary").click()
    expect(author_field).to_be_visible()
    author_field.fill("Author Twelve")
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url(f"{app_url}/?author_any=12")
    assert page.url == f"{app_url}/?author_any=12"
    expect(page.get_by_text("キヴォトス").first).to_be_visible()
    expect(page.get_by_text("sunrise yelan mix")).to_have_count(0)

    # Second sequential No-JS submit preserves existing author_any=12 hidden input
    date_field = page.locator("#filter-published_from")
    if not date_field.is_visible():
        page.locator("details", has=date_field).locator("summary").click()
    date_field.fill("2026-04-12")
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url("**published_from=2026-04-12**")
    assert "author_any=12" in page.url
    assert "EntityLink" not in page.url
    context.close()


def test_js_filter_form_emits_clean_url_and_resolves_typed_entity(page: Page, app_url: str) -> None:
    goto(page, app_url + "/")
    page.locator('[data-dialog-open="filters"]').first.click()
    group = page.locator("dialog#filters details").filter(has=page.locator("#f-author_any")).first
    combo = page.locator("#f-author_any")
    if not combo.is_visible():
        group.locator("summary").click()
    combo.fill("Author Eleven")
    listbox_id = combo.get_attribute("aria-controls")
    expect(page.locator(f"#{listbox_id} [role=option]").first).to_be_visible()
    # Submit directly without ArrowDown/Enter: JS auto-resolves exact match and strips empty params
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url(f"{app_url}/?author_any=11")
    assert page.url == f"{app_url}/?author_any=11"


def test_keyboard_tab_budget_and_mobile_fold_budget(browser: Browser, app_url: str) -> None:
    desktop = open_page(browser, app_url, "/", viewport=DESKTOP, scheme="dark")
    desktop.locator("#site-search").focus()
    toolbar_tabs = 0
    card_tabs = 0
    for step in range(1, 15):
        desktop.keyboard.press("Tab")
        where = desktop.evaluate(
            """() => {
                const el = document.activeElement;
                if (!el) return "";
                if (el.closest(".toolbar")) return "toolbar";
                if (el.closest(".card")) return "card";
                return el.tagName;
            }"""
        )
        if where == "toolbar" and not toolbar_tabs:
            toolbar_tabs = step
        if where == "card" and not card_tabs:
            card_tabs = step
            break
    assert 1 <= toolbar_tabs <= 6, f"Expected toolbar within 6 Tabs, got {toolbar_tabs}"
    assert 1 <= card_tabs <= 12, f"Expected first card within 12 Tabs, got {card_tabs}"
    desktop.context.close()

    mobile = open_page(browser, app_url, "/", viewport=MOBILE, scheme="dark")
    header_box = mobile.locator(".site-header").bounding_box()
    first_card_box = mobile.locator("main .card").first.bounding_box()
    assert header_box is not None
    assert header_box["height"] <= 58, header_box
    assert first_card_box is not None
    assert first_card_box["y"] <= 185, first_card_box
    mobile.context.close()


def test_detail_back_search_and_taxonomy_preserve_query_context(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?q=yelan&min_views=500")
    page.locator("main .card__title a").first.click()
    page.wait_for_url("**/movies/**")
    back = page.locator("[data-back-search]")
    expect(back).to_be_visible()
    exc_op = page.locator('.tax-chip__op--exc[data-tax-kind="tags"]').first
    expect(exc_op).to_be_visible()
    exc_op.click()
    page.wait_for_url("**tag_not=**")
    assert "q=yelan" in page.url
    assert "min_views=500" in page.url

    # Navigating to an independent directory (/authors) clears stale sessionStorage search context
    goto(page, app_url + "/authors")
    page.locator(".author-row .card__title a").first.click()
    page.wait_for_url("**/movies/**")
    expect(page.locator("[data-back-search]")).to_have_attribute("href", "/")
    author_inc = page.locator('.tax-chip__op--inc[data-tax-kind="authors"]').first
    inc_href = author_inc.get_attribute("href")
    assert inc_href is not None
    assert "q=" not in inc_href


def test_filter_sheet_single_keyword_sync_and_unclipped_combobox(page: Page, app_url: str) -> None:
    goto(page, app_url + "/")
    # Fill header search without submitting yet, then open filter sheet (single keyword authority)
    page.locator("#site-search").fill("yelan")
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("#filter-q")).to_have_count(0)

    # Bottom combobox (#f-tag_not) opens upward (.is-dropup) without jump-scrolling .sheet__body
    tag_group = page.locator("dialog#filters details").filter(has=page.locator("#f-tag_not")).first
    if not page.locator("#f-tag_not").is_visible():
        tag_group.locator("summary").click()
    body_el = page.locator("dialog#filters .sheet__body")
    combo = page.locator("#f-tag_not")
    combo.scroll_into_view_if_needed()
    scroll_before = body_el.evaluate("el => el.scrollTop")
    combo.click()
    popup = page.locator("dialog#filters .combo").filter(has=combo).locator(".combo__popup")
    expect(popup).to_be_visible()
    expect(popup).to_have_class(re.compile(r"\bis-dropup\b"))
    scroll_after = body_el.evaluate("el => el.scrollTop")
    assert abs(scroll_after - scroll_before) <= 1, (scroll_before, scroll_after)
    combo_box = combo.bounding_box()
    popup_box = popup.bounding_box()
    body_box = body_el.bounding_box()
    foot_box = page.locator("dialog#filters .sheet__foot").bounding_box()
    assert combo_box is not None
    assert popup_box is not None
    assert body_box is not None
    assert foot_box is not None
    assert popup_box["y"] >= body_box["y"] - 1, (popup_box, body_box)
    assert popup_box["y"] + popup_box["height"] <= combo_box["y"] + 1, (combo_box, popup_box)
    assert popup_box["y"] + popup_box["height"] <= foot_box["y"] + 1, (popup_box, foot_box)

    metrics_badge = page.locator('dialog#filters details[data-fgroup="metrics"] [data-fgroup-badge]')
    expect(metrics_badge).to_be_hidden()
    preset = page.locator('dialog#filters .preset-chip[data-preset-field="min_views"]')
    preset.click()
    assert page.url.rstrip("/") == app_url  # toggled in-place, did not discard form state
    expect(preset).to_have_attribute("aria-current", "true")
    expect(page.locator("#filter-min_views")).to_have_value("1000")
    expect(metrics_badge).to_be_visible()
    expect(metrics_badge).to_have_text("1")
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url("**min_views=1000**")
    assert "q=yelan" in page.url


def _assert_all_targets(page: Page, min_px: float, scope: str = "body") -> None:
    violations = page.evaluate(
        """({ minPx, scope }) => {
            const root = document.querySelector(scope) || document.body;
            const sel = 'a[href]:not([tabindex="-1"]), button, input:not([type="hidden"]), select, summary';
            const bad = [];
            for (const el of root.querySelectorAll(sel)) {
                if (el.closest('[hidden], dialog:not([open]), details:not([open]) > :not(summary), .sr-only')) continue;
                const st = getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                const r = el.getBoundingClientRect();
                if (r.width === 0 && r.height === 0) continue;
                if (r.width < minPx || r.height < minPx) {
                    bad.push({
                        tag: el.tagName,
                        cls: el.className,
                        text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 24),
                        w: Math.round(r.width * 10) / 10,
                        h: Math.round(r.height * 10) / 10,
                    });
                }
            }
            return bad;
        }""",
        {"minPx": min_px, "scope": scope},
    )
    assert violations == [], violations


def test_mobile_detail_and_ranking_layout_and_coarse_targets(browser: Browser, app_url: str) -> None:
    context = browser.new_context(viewport=MOBILE, color_scheme="dark", has_touch=True, is_mobile=True)
    hermetic(context, app_url)
    page = context.new_page()

    # Home: coarse targets >= 44x44px, brand mark visible, clear-all on-screen, zero horizontal page overflow
    page.goto(app_url + "/?q=yelan&tag_all=31&tag_not=32&author_any=11&min_views=10")
    wait_ready(page)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    header_box = page.locator(".site-header").bounding_box()
    brand_box = page.locator(".site-header .brand").bounding_box()
    first_card_box = page.locator("main .card").first.bounding_box()
    clear_box = page.locator(".active-filters__clear").bounding_box()
    assert header_box is not None
    assert header_box["height"] <= 58
    assert brand_box is not None
    assert brand_box["width"] >= 43.5
    assert first_card_box is not None
    assert first_card_box["y"] <= 250
    assert clear_box is not None
    assert clear_box["x"] + clear_box["width"] <= 390, clear_box
    expect(page.locator(".search__scope")).to_be_hidden()
    expect(page.locator(".toolbar .segmented")).to_be_hidden()
    expect(page.locator("#sort-select option")).to_have_count(8)

    # Verify short card tags (MMD, 60fps, etc.) and +N badges are never crushed or sliced on 390px/360px
    tag_clips = page.evaluate(
        """() => {
            const out = [];
            for (const el of document.querySelectorAll('.card__tags .tag__text, .card__tags .tag--more')) {
                if (el.offsetParent === null) continue;
                const txt = el.textContent.trim();
                if ((txt.length <= 6 || txt.startsWith('+')) && el.scrollWidth > el.clientWidth + 1) {
                    out.push({ txt, clientW: el.clientWidth, scrollW: el.scrollWidth });
                }
            }
            return out;
        }"""
    )
    assert tag_clips == [], tag_clips

    visible_text_w = page.locator("#site-search").evaluate(
        """el => {
            const st = getComputedStyle(el);
            return el.getBoundingClientRect().width - parseFloat(st.paddingLeft) - parseFloat(st.paddingRight);
        }"""
    )
    assert visible_text_w >= 165, visible_text_w
    _assert_all_targets(page, 43.5)

    # Even on 360px narrow mobile in English with 4 active chips, zero docScrollWidth overflow
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(app_url + "/?lang=en&q=yelan&tag_all=31&tag_not=32&author_any=11&min_views=10")
    wait_ready(page)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    sort_box = page.locator("#sort-select").bounding_box()
    ft_metrics = page.locator(".toolbar .filter-trigger").evaluate(
        """el => {
            const r = el.getBoundingClientRect();
            return { right: r.right, clientW: el.clientWidth, scrollW: el.scrollWidth };
        }"""
    )
    assert sort_box is not None
    assert sort_box["width"] >= 180, sort_box
    assert ft_metrics["scrollW"] <= ft_metrics["clientW"] + 1, ft_metrics
    assert ft_metrics["right"] <= 360, ft_metrics
    page.set_viewport_size(MOBILE)
    page.goto(app_url + "/?q=yelan&tag_all=31&min_views=10")
    wait_ready(page)

    # Mobile filter sheet: upward (.is-dropup) unclipped bottom combobox popup without jump-scroll + >= 44x44px
    page.locator(".toolbar .filter-trigger").click()
    expect(page.locator("dialog#filters")).to_be_visible()
    tag_group = page.locator("dialog#filters details").filter(has=page.locator("#f-tag_not")).first
    if not page.locator("#f-tag_not").is_visible():
        tag_group.locator("summary").click()
    m_body = page.locator("dialog#filters .sheet__body")
    m_combo = page.locator("#f-tag_not")
    m_combo.scroll_into_view_if_needed()
    m_scroll_before = m_body.evaluate("el => el.scrollTop")
    m_combo.click()
    popup = page.locator("dialog#filters .combo").filter(has=m_combo).locator(".combo__popup")
    expect(popup).to_be_visible()
    m_scroll_after = m_body.evaluate("el => el.scrollTop")
    assert abs(m_scroll_after - m_scroll_before) <= 1, (m_scroll_before, m_scroll_after)
    m_combo_box = m_combo.bounding_box()
    m_popup_box = popup.bounding_box()
    m_body_box = m_body.bounding_box()
    m_foot_box = page.locator("dialog#filters .sheet__foot").bounding_box()
    assert m_combo_box is not None
    assert m_popup_box is not None
    assert m_body_box is not None
    assert m_foot_box is not None
    assert m_popup_box["y"] >= m_body_box["y"] - 1, (m_popup_box, m_body_box)
    assert m_popup_box["y"] + m_popup_box["height"] <= m_foot_box["y"] + 1, (m_popup_box, m_foot_box)
    is_dropup = popup.evaluate("el => el.classList.contains('is-dropup')")
    if is_dropup:
        assert m_popup_box["y"] + m_popup_box["height"] <= m_combo_box["y"] + 1, (m_combo_box, m_popup_box)
    else:
        assert m_popup_box["y"] >= m_combo_box["y"] + m_combo_box["height"] - 1, (m_combo_box, m_popup_box)
    _assert_all_targets(page, 43.5, "dialog#filters")
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")

    # Mobile navigation drawer: language + theme controls accessible, >= 44x44px, and unclipped in Japanese
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(app_url + "/?lang=ja")
    wait_ready(page)
    page.locator(".site-header__menu").click()
    expect(page.locator("dialog#drawer")).to_be_visible()
    expect(page.locator("dialog#drawer .drawer__lang").first).to_be_visible()
    expect(page.locator("dialog#drawer .drawer__theme")).to_be_visible()
    drawer_w = page.locator("dialog#drawer").evaluate(
        "el => ({ clientW: el.clientWidth, scrollW: el.scrollWidth })"
    )
    assert drawer_w["scrollW"] <= drawer_w["clientW"] + 1, drawer_w
    _assert_all_targets(page, 43.5, "dialog#drawer")
    page.keyboard.press("Escape")
    page.set_viewport_size(MOBILE)

    # Detail: h1 title and primary Watch CTA appear ABOVE author comment on mobile; zero horizontal overflow
    page.goto(app_url + "/movies/200")
    wait_ready(page)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(page.locator("[data-back-search]")).to_be_hidden()
    h1_box = page.locator("h1.detail__title").bounding_box()
    cta_box = page.locator(".detail__actions .btn").first.bounding_box()
    comment_box = page.locator(".detail__comment").bounding_box()
    assert h1_box is not None
    assert cta_box is not None
    assert comment_box is not None
    assert h1_box["y"] < cta_box["y"] < comment_box["y"]
    headings = page.locator("main :is(h1, h2, h3)").evaluate_all("els => els.map(e => e.tagName)")
    assert headings[0] == "H1"
    _assert_all_targets(page, 43.5)

    # Rankings (/tags & /authors): 2-row compact mobile layout & zero horizontal overflow on /authors
    page.goto(app_url + "/authors")
    wait_ready(page)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.goto(app_url + "/tags")
    wait_ready(page)
    table_box = page.locator(".rank-table").bounding_box()
    row = page.locator(".rank-row").first
    badge_box = row.locator(".rank-badge").bounding_box()
    works_box = row.locator(".rank-row__works").bounding_box()
    fav_box = row.locator(".rank-row__fav").bounding_box()
    views_box = row.locator(".rank-row__views").bounding_box()
    expect(row.locator(".rank-row__unit")).to_be_visible()
    assert table_box is not None
    assert badge_box is not None
    assert works_box is not None
    assert fav_box is not None
    assert views_box is not None
    assert works_box["x"] > badge_box["x"] + badge_box["width"]
    assert views_box["x"] + views_box["width"] <= table_box["x"] + table_box["width"]
    _assert_all_targets(page, 43.5)
    context.close()

    # Coarse tablet (>= 64rem): site-nav links, sidebar workbench operators (>=4px gap) & more links >= 44x44px
    tablet = browser.new_context(viewport={"width": 1060, "height": 800}, color_scheme="dark", has_touch=True)
    hermetic(tablet, app_url)
    t_page = tablet.new_page()
    t_page.goto(app_url + "/")
    wait_ready(t_page)
    _assert_all_targets(t_page, 43.5)
    op_gap = t_page.locator(".wb-row__ops").first.evaluate(
        """el => {
            const [a, b] = el.querySelectorAll('.wb-op');
            return b.getBoundingClientRect().left - a.getBoundingClientRect().right;
        }"""
    )
    assert op_gap >= 3.5, op_gap
    tablet.close()

    # Fine desktop: all interactive controls >= 24x24px; /tags, /categories, and /authors hide duplicate dir-tabs & never overflow
    fine_page = open_page(browser, app_url, "/", viewport=DESKTOP, scheme="dark")
    _assert_all_targets(fine_page, 23.5)
    fine_page.goto(app_url + "/authors")
    wait_ready(fine_page)
    assert fine_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    author_cta = fine_page.locator(".author-row__head .btn").first.bounding_box()
    assert author_cta is not None
    assert author_cta["x"] + author_cta["width"] <= 1440, author_cta
    fine_page.goto(app_url + "/categories")
    wait_ready(fine_page)
    expect(fine_page.locator(".dir-tabs")).to_be_hidden()
    fine_page.goto(app_url + "/tags")
    wait_ready(fine_page)
    expect(fine_page.locator(".dir-tabs")).to_be_hidden()
    head_box = fine_page.locator(".page-head").bounding_box()
    toolbar_box = fine_page.locator(".dir-toolbar").bounding_box()
    assert head_box is not None
    assert toolbar_box is not None
    assert abs((head_box["y"] + head_box["height"]) - (toolbar_box["y"] + toolbar_box["height"])) <= 24
    _assert_all_targets(fine_page, 23.5)
    fine_page.context.close()

    # No-JS mobile exposes top-of-page directory navigation in a compact 2-row header (<= 104px)
    nojs = browser.new_context(viewport={"width": 360, "height": 800}, java_script_enabled=False)
    hermetic(nojs, app_url)
    nojs_page = nojs.new_page()
    nojs_page.goto(app_url + "/")
    expect(nojs_page.locator(".site-nav a").first).to_be_visible()
    nojs_header = nojs_page.locator(".site-header").bounding_box()
    assert nojs_header is not None
    assert nojs_header["height"] <= 104, nojs_header
    nojs.close()


def test_filter_sheet_preserves_existing_entities_without_422(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?tag_all=31,32&author_any=11")
    # Also seed 8 selected chips in DOM to ensure >= 7 entities never exceed IdList max_length=240
    page.evaluate(
        """() => {
            const combo = document.querySelector('#f-tag_not')?.closest('[data-combobox]');
            const chips = combo?.querySelector('[data-combo-chips]');
            const hidden = combo?.querySelector('[data-combo-value]');
            if (!chips || !hidden) return;
            const ids = ['101', '102', '103', '104', '105', '106', '107', '108'];
            hidden.value = ids.join(',');
        }"""
    )
    page.locator('[data-dialog-open="filters"]').first.click()
    preset = page.locator('dialog#filters .preset-chip[data-preset-field="min_views"]')
    preset.click()
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url("**min_views=1000**")
    assert "EntityLink" not in page.url
    assert "author_any=11" in page.url
    assert "tag_all=31%2C32" in page.url
    expect(page.locator(".error-page")).to_have_count(0)


def test_empty_db_mobile_onboarding_axe_and_untruncated_command(browser: Browser, empty_app_url: str) -> None:
    for scheme in ("light", "dark"):
        page = open_page(browser, empty_app_url, "/?lang=en", viewport=MOBILE, scheme=scheme)
        cmd_metrics = page.locator("#sync-command").evaluate(
            "el => ({ clientW: el.clientWidth, scrollW: el.scrollWidth })"
        )
        assert cmd_metrics["scrollW"] <= cmd_metrics["clientW"] + 1, cmd_metrics
        results = Axe().run(
            page,
            options={"runOnly": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]},
        )
        assert results.violations_count == 0, results.generate_report()
        page.context.close()


def test_combobox_error_state_retry_and_empty_distinction(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?lang=en")
    page.locator('[data-dialog-open="filters"]').first.click()
    combo = page.locator("#f-author_any")
    expect(combo).to_be_visible()
    container = page.locator("dialog#filters .combo").filter(has=combo)
    error_box = container.locator(".combo__error")
    retry_btn = container.locator("[data-combo-retry]")
    message = container.locator(".combo__message")
    listbox_id = combo.get_attribute("aria-controls")
    assert listbox_id is not None

    # 1. HTTP 500 shows inline error + retry button (never "No matches") and announces error
    fail_mode = {"state": "500"}

    def intercept(route) -> None:  # type: ignore[no-untyped-def]
        if fail_mode["state"] == "500":
            route.fulfill(status=500, body="Internal Server Error")
        elif fail_mode["state"] == "abort":
            route.abort("failed")
        else:
            route.continue_()

    page.route("**/api/authors**", intercept)
    combo.focus()
    combo.fill("Author")
    expect(error_box).to_be_visible()
    expect(error_box).to_contain_text("Couldn't load suggestions")
    expect(retry_btn).to_be_visible()
    expect(message).to_be_hidden()
    expect(page.locator("#live-region")).to_contain_text("Couldn't load suggestions")

    # 2. Clicking Retry recovers without closing the popup
    fail_mode["state"] = "ok"
    retry_btn.click()
    expect(error_box).to_be_hidden()
    expect(page.locator(f"#{listbox_id} [role=option]").first).to_be_visible()
    expect(combo).to_have_attribute("aria-expanded", "true")

    # 3. Network error enters error state, and pressing Enter retries and recovers
    fail_mode["state"] = "abort"
    combo.fill("Eleven")
    expect(error_box).to_be_visible()
    expect(retry_btn).to_be_visible()
    fail_mode["state"] = "ok"
    combo.press("Enter")
    expect(error_box).to_be_hidden()
    expect(page.locator(f"#{listbox_id} [role=option]").first).to_be_visible()

    # 4. Genuine zero-hit 200 [] shows "No matches" and hides retry button
    combo.fill("NoSuchAuthorXYZ999")
    expect(message).to_be_visible()
    expect(message).to_contain_text("No matches")
    expect(error_box).to_be_hidden()
    page.unroute("**/api/authors**", intercept)


def test_detail_multihop_taxonomy_icon_sync_and_mobile_375_visibility(browser: Browser, app_url: str) -> None:
    # Multi-hop navigation from filtered search -> /movies/200 -> related /movies/201
    context = browser.new_context(viewport=DESKTOP, color_scheme="light")
    hermetic(context, app_url)
    page = context.new_page()
    goto(page, app_url + "/?lang=en&q=yelan&author_any=11&tag_all=31&origin_not=42")
    page.locator('main .card__title a[href$="/movies/200"]').first.click()
    page.wait_for_url("**/movies/200")
    wait_ready(page)

    # Hop to related movie /movies/201 (which shares author 11, tag 31, and has origin 42 excluded)
    page.locator('.related .card__title a[href$="/movies/201"]').first.click()
    page.wait_for_url("**/movies/201")
    wait_ready(page)

    author_inc = page.locator('.tax-chip__op--inc[data-tax-kind="authors"][data-tax-id="11"]')
    tag_inc = page.locator('.tax-chip__op--inc[data-tax-kind="tags"][data-tax-id="31"]')
    expect(author_inc).to_have_class(re.compile(r"\bis-active\b"))
    expect(author_inc).to_have_attribute("aria-label", "Remove filter Author Eleven")
    expect(author_inc).to_have_attribute("title", "Remove filter Author Eleven")
    assert "#i-check" in (author_inc.locator("use").get_attribute("href") or "")

    expect(tag_inc).to_have_class(re.compile(r"\bis-active\b"))
    expect(tag_inc).to_have_attribute("aria-label", "Remove filter Tag Alpha")
    assert "#i-check" in (tag_inc.locator("use").get_attribute("href") or "")
    context.close()

    # Mobile 375px without search context: taxonomy +/- buttons remain visible, >= 44px, zero overflow, axe clean
    m_ctx = browser.new_context(
        viewport={"width": 375, "height": 812}, color_scheme="dark", has_touch=True, is_mobile=True
    )
    hermetic(m_ctx, app_url)
    m_page = m_ctx.new_page()
    goto(m_page, app_url + "/movies/200?lang=en")
    expect(m_page.locator("[data-back-search]")).to_be_hidden()
    inc_btn = m_page.locator('.tax-chip__op--inc[data-tax-kind="tags"]').first
    exc_btn = m_page.locator('.tax-chip__op--exc[data-tax-kind="tags"]').first
    expect(inc_btn).to_be_visible()
    expect(exc_btn).to_be_visible()
    assert m_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _assert_all_targets(m_page, 43.5)
    results = Axe().run(
        m_page, options={"runOnly": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]}
    )
    assert results.violations_count == 0, results.generate_report()
    exc_btn.click()
    m_page.wait_for_url("**tag_not=**")
    m_ctx.close()


def test_filter_sheet_defaults_keyword_mode_clear_and_cancel_restore(page: Page, app_url: str) -> None:
    # 1. Fresh search: primary groups (author, tag) open by default, keyword mode hidden
    goto(page, app_url + "/?lang=en")
    page.locator('[data-dialog-open="filters"]').first.click()
    dialog = page.locator("dialog#filters")
    expect(dialog).to_be_visible()
    expect(page.locator("#f-author_any")).to_be_visible()
    expect(page.locator("#f-tag_all")).to_be_visible()
    expect(page.locator("#f-character_any")).to_be_hidden()
    expect(page.locator("#f-origin_any")).to_be_hidden()
    expect(page.locator("[data-keyword-mode]")).to_be_hidden()

    # 2. Editing draft filters and cancelling via Escape, close button, and backdrop restores committed state
    page.locator('dialog#filters .preset-chip[data-preset-field="min_views"]').click()
    expect(page.locator("#filter-min_views")).to_have_value("1000")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("#filter-min_views")).to_have_value("")
    expect(page.locator('dialog#filters details[data-fgroup="metrics"] [data-fgroup-badge]')).to_be_hidden()

    # Backdrop click restore
    page.locator('dialog#filters .preset-chip[data-preset-field="min_views"]').click()
    expect(page.locator("#filter-min_views")).to_have_value("1000")
    dialog.evaluate("el => el.dispatchEvent(new MouseEvent('click', { bubbles: true }))")
    expect(dialog).to_be_hidden()
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("#filter-min_views")).to_have_value("")

    # Close button restore
    page.locator('dialog#filters .preset-chip[data-preset-field="min_views"]').click()
    page.locator("dialog#filters [data-dialog-close]").click()
    expect(dialog).to_be_hidden()
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("#filter-min_views")).to_have_value("")
    page.keyboard.press("Escape")

    # 3. Dynamic keyword mode visibility when typing >= 2 tokens in #site-search
    page.locator("#site-search").fill("sunrise yelan")
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("[data-keyword-mode]")).to_be_visible()
    page.keyboard.press("Escape")

    # 4. In-place Clear all filters on a filtered page preserves q & sort, keeps dialog open, and submits clean URL
    goto(
        page, app_url + "/?lang=en&q=sunrise+yelan&title_mode=any&author_any=11&min_views=1000&sort=hot_desc"
    )
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(dialog).to_be_visible()
    expect(page.locator("[data-keyword-mode]")).to_be_visible()
    expect(page.locator("dialog#filters .chip")).to_have_count(1)
    expect(page.locator("#filter-min_views")).to_have_value("1000")

    page.locator("dialog#filters [data-filter-clear]").click()
    expect(dialog).to_be_visible()  # stayed open, no full-page navigation
    expect(page.locator("dialog#filters .chip")).to_have_count(0)
    expect(page.locator("#filter-min_views")).to_have_value("")
    expect(page.locator('dialog#filters input[name="title_mode"][value="all"]')).to_be_checked()
    expect(page.locator("dialog#filters [data-fgroup-badge]")).to_have_count(5)
    for idx in range(5):
        expect(page.locator("dialog#filters [data-fgroup-badge]").nth(idx)).to_be_hidden()
    expect(page.locator('dialog#filters .preset-chip[aria-current="true"]')).to_have_count(0)

    # Dismissing after clear restores committed state
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("dialog#filters .chip")).to_have_count(1)
    expect(page.locator("#filter-min_views")).to_have_value("1000")
    expect(page.locator('dialog#filters input[name="title_mode"][value="any"]')).to_be_checked()

    # Clearing again and submitting navigates to cleared URL preserving q and sort
    page.locator("dialog#filters [data-filter-clear]").click()
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url(
        lambda url: "author_any" not in url and "min_views" not in url and "title_mode" not in url
    )
    assert "q=sunrise+yelan" in page.url
    assert "sort=hot_desc" in page.url


@pytest.mark.parametrize("lang", ["en", "zh-Hans", "ja"])
@pytest.mark.parametrize("width", [320, 360])
def test_narrow_taxonomy_rows_and_chip_wrapping_multilingual(
    browser: Browser, taxonomy_app_url: str, lang: str, width: int
) -> None:
    expected_names = {
        "CreatorWithAnUnbrokenLongIdentifierNameForNarrowViewports",
        "OriginSeriesUnbrokenLongIdentifierWithoutSpaces2026",
        "CharacterLongUnbrokenNameWithoutSpacesOrHyphens",
        "SuperLongUnbrokenTaxonomyTagNameWithoutAnySpacesOrHyphens2026",
        "Cafe\u0301Re\u0301sume\u0301CombiningMarkTag\u0308\u0301WithoutSpaces",
        "猫",
        "i",
    }

    context = browser.new_context(viewport={"width": width, "height": 800}, has_touch=True)
    hermetic(context, taxonomy_app_url)
    page = context.new_page()

    # Search -> detail -> back flow preserves filters and sort while exposing .tax-chip__op on mobile
    page.goto(f"{taxonomy_app_url}/?lang={lang}&q=taxonomy&sort=views_asc&min_views=100")
    wait_ready(page)
    page.locator("main .card__title a").first.click()
    page.wait_for_url("**/movies/900**")
    wait_ready(page)

    expect(page.locator(".taxonomy.has-search-context")).to_be_visible()
    tax_overflow = page.locator(".taxonomy").evaluate(
        "el => ({ clientW: el.clientWidth, scrollW: el.scrollWidth, right: el.getBoundingClientRect().right })"
    )
    assert tax_overflow["scrollW"] <= tax_overflow["clientW"] + 1, tax_overflow
    assert tax_overflow["right"] <= width + 0.5, tax_overflow
    if width >= 360:
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # Stacked rows: <dt> sits cleanly above <dd> with zero overlap
    row_overlaps = page.evaluate(
        """() => {
            const bad = [];
            for (const row of document.querySelectorAll('.taxonomy__row')) {
                const dt = row.querySelector('dt')?.getBoundingClientRect();
                const dd = row.querySelector('dd')?.getBoundingClientRect();
                if (!dt || !dd) continue;
                if (dt.bottom > dd.top + 0.5) {
                    bad.push({ label: row.querySelector('dt')?.textContent?.trim(), dtBottom: dt.bottom, ddTop: dd.top });
                }
            }
            return bad;
        }"""
    )
    assert row_overlaps == [], row_overlaps

    # Chips: zero horizontal clipping, intact copyable textContent, intact aria-label, >= 44px touch targets
    chip_report = page.evaluate(
        """() => {
            const names = [];
            const clipped = [];
            const smallOps = [];
            const smallNames = [];
            const missingLabels = [];
            for (const chip of document.querySelectorAll('.tax-chip')) {
                const nameEl = chip.querySelector('.tax-chip__name');
                if (!nameEl) continue;
                const text = nameEl.textContent ?? '';
                names.push(text);
                if (nameEl.scrollWidth > nameEl.clientWidth + 1) {
                    clipped.push({ text, clientW: nameEl.clientWidth, scrollW: nameEl.scrollWidth });
                }
                const nr = nameEl.getBoundingClientRect();
                if (!chip.classList.contains('is-static') && (nr.width < 43.5 || nr.height < 43.5)) {
                    smallNames.push({ text, w: nr.width, h: nr.height });
                }
                const ops = chip.querySelectorAll('.tax-chip__op');
                if (!chip.classList.contains('is-static') && ops.length !== 2) {
                    throw new Error('Expected both taxonomy operations for ' + text);
                }
                for (const op of ops) {
                    const r = op.getBoundingClientRect();
                    if (r.width < 43.5 || r.height < 43.5) {
                        smallOps.push({ text, op: op.dataset.taxOp, w: r.width, h: r.height });
                    }
                    const aria = op.getAttribute('aria-label') || '';
                    if (!aria || !aria.includes(text)) {
                        missingLabels.push({ text, op: op.dataset.taxOp, aria });
                    }
                }
            }
            return { names, clipped, smallOps, smallNames, missingLabels };
        }"""
    )
    assert set(chip_report["names"]) == expected_names
    assert chip_report["clipped"] == [], chip_report["clipped"]
    assert chip_report["smallOps"] == [], chip_report["smallOps"]
    assert chip_report["smallNames"] == [], chip_report["smallNames"]
    assert chip_report["missingLabels"] == [], chip_report["missingLabels"]

    back = page.locator("[data-back-search]")
    expect(back).to_be_visible()
    back.click()
    page.wait_for_url("**q=taxonomy**")
    assert "sort=views_asc" in page.url
    assert "min_views=100" in page.url
    context.close()


def test_desktop_taxonomy_label_column_does_not_overlap_chips(
    browser: Browser, taxonomy_app_url: str
) -> None:
    page = open_page(browser, taxonomy_app_url, "/movies/900?lang=en", viewport=DESKTOP, scheme="light")
    short_link = page.locator("a.tax-chip__name").filter(has_text=re.compile("^i$"))
    expect(short_link).to_be_visible()
    bounds = short_link.bounding_box()
    assert bounds is not None
    assert min(bounds["width"], bounds["height"]) >= 24, bounds
    overlaps = page.evaluate(
        """() => {
            const bad = [];
            for (const row of document.querySelectorAll('.taxonomy__row')) {
                const dt = row.querySelector('dt')?.getBoundingClientRect();
                const dd = row.querySelector('dd')?.getBoundingClientRect();
                if (!dt || !dd) continue;
                const range = document.createRange();
                range.selectNodeContents(row.querySelector('dt'));
                const right = Math.max(dt.right, range.getBoundingClientRect().right);
                if (right > dd.left + 0.5) {
                    bad.push({ label: row.querySelector('dt')?.textContent?.trim(), right, ddLeft: dd.left });
                }
            }
            return bad;
        }"""
    )
    assert overlaps == [], overlaps
    clipped = page.evaluate(
        """() => Array.from(document.querySelectorAll('.tax-chip__name'))
            .filter(el => el.scrollWidth > el.clientWidth + 1)
            .map(el => ({ text: el.textContent, clientW: el.clientWidth, scrollW: el.scrollWidth }))"""
    )
    assert clipped == [], clipped
    page.context.close()


def test_sheet_matches_server_whitespace_and_preserves_any(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?lang=en")
    page.locator("#site-search").fill("sunrise\u0085yelan")
    page.locator('[data-dialog-open="filters"]').first.click()
    expect(page.locator("[data-keyword-mode]")).to_be_visible()
    page.locator('input[name="title_mode"][value="any"]').check()
    page.locator('dialog#filters button[type="submit"]').click()
    page.wait_for_url("**title_mode=any**")
    wait_ready(page)
    expect(page.locator("main article").first).to_be_visible()


def test_combobox_retyping_immediately_invalidates_suggestions(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?lang=en")
    page.locator('[data-dialog-open="filters"]').first.click()
    combo = page.locator("#f-author_any")
    combo.fill("Eleven")
    expect(page.locator('dialog#filters [role="option"]').first).to_be_visible()
    combo.press("ArrowDown")
    expect(combo).to_have_attribute("aria-activedescendant", re.compile(".+"))
    # Dispatch synchronously so this always runs within the debounce window.
    combo.evaluate("""el => {
        el.value = 'NoSuchAuthor';
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
    }""")
    expect(page.locator("dialog#filters .chip")).to_have_count(0)
    expect(combo).to_have_value("NoSuchAuthor")
    expect(page.locator("dialog#filters .combo__message:visible")).to_have_text("No matches")
    assert combo.get_attribute("aria-activedescendant") is None


def test_filter_sheet_cancel_after_history_back(page: Page, app_url: str) -> None:
    goto(page, app_url + "/?lang=en&min_views=123")
    previous_url = page.url
    opener = page.locator('[data-dialog-open="filters"]').first
    dialog = page.locator("dialog#filters")
    minimum = page.locator("#filter-min_views")
    opener.click()
    minimum.fill("456")
    dialog.locator('button[type="submit"]').click()
    page.wait_for_url("**min_views=456**")
    wait_ready(page)

    # Restoring a cached page need not fire another load event.
    page.evaluate("history.back()")
    expect(page).to_have_url(previous_url)
    wait_ready(page)
    # A cached page can restore its open dialog, while a reload starts with it closed.
    if not dialog.is_visible():
        opener.click()
    minimum.fill("789")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    opener.click()
    expect(minimum).to_have_value("123")


def _assert_not_busy(page: Page) -> None:
    expect(page.locator("html")).not_to_have_class(re.compile(r"\bis-navigating\b"))
    opacity = page.locator(".nav-progress").evaluate("el => getComputedStyle(el).opacity")
    assert opacity == "0", opacity
    expect(page.locator('dialog#filters button[type="submit"]')).not_to_have_attribute("aria-busy", "true")


@pytest.mark.parametrize(
    ("lang", "prefix", "expected_ids", "missing_query"),
    [
        ("en", "Author", {"81", "82"}, "NoSuchAuthorXYZ"),
        ("zh-Hans", "星野", {"83", "84"}, "不存在的作者XYZ"),
    ],
)
def test_filter_submit_disambiguation_dismiss_and_retry_keyboard_busy_state(
    browser: Browser,
    ambiguous_authors_app_url: str,
    lang: str,
    prefix: str,
    expected_ids: set[str],
    missing_query: str,
) -> None:
    page = open_page(browser, ambiguous_authors_app_url, f"/?lang={lang}", viewport=DESKTOP, scheme="light")
    try:
        initial_url = page.url
        opener = page.locator('[data-dialog-open="filters"]').first
        dialog = page.locator("dialog#filters")
        combo = page.locator("#f-author_any")
        submit_btn = dialog.locator('button[type="submit"]')

        # 1. Blocked submit for ambiguous prefix keeps busy indicators clear
        opener.click()
        expect(dialog).to_be_visible()
        combo.focus()
        combo.fill(prefix)
        listbox_id = combo.get_attribute("aria-controls")
        assert listbox_id is not None
        options = page.locator(f"#{listbox_id} [role=option]")
        expect(options).to_have_count(2)

        # Move focus to submit button and press Enter to trigger form submit while ambiguous text is pending
        submit_btn.focus()
        page.keyboard.press("Enter")
        expect(dialog).to_be_visible()
        expect(combo).to_be_focused()
        expect(combo).to_have_attribute("aria-expanded", "true")
        assert page.url == initial_url
        _assert_not_busy(page)

        # Dismiss via keyboard Escape (collapse popup -> clear input -> close dialog)
        page.keyboard.press("Escape")
        expect(combo).to_have_attribute("aria-expanded", "false")
        page.keyboard.press("Escape")
        expect(combo).to_have_value("")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        _assert_not_busy(page)

        # 2. Dialog close via restoreCommitted clears any in-flight busy state on the form
        opener.click()
        expect(dialog).to_be_visible()
        page.evaluate(
            """() => {
                document.documentElement.classList.add('is-navigating');
                const btn = document.querySelector('dialog#filters button[type="submit"]');
                if (btn) btn.setAttribute('aria-busy', 'true');
            }"""
        )
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        _assert_not_busy(page)

        # Canceled submit on a data-busy-form also leaves busy state clear
        busy_after_canceled_submit = page.evaluate(
            """() => {
                const form = document.querySelector('form[data-busy-form]');
                if (!form) return null;
                const cancel = (event) => event.preventDefault();
                form.addEventListener('submit', cancel, { capture: true, once: true });
                form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                return {
                    navigating: document.documentElement.classList.contains('is-navigating'),
                    busyButtons: form.querySelectorAll('button[type="submit"][aria-busy="true"]').length,
                };
            }"""
        )
        assert busy_after_canceled_submit == {"navigating": False, "busyButtons": 0}, (
            busy_after_canceled_submit
        )

        # 3. Empty combobox flow via keyboard stays free of busy state
        opener.click()
        expect(dialog).to_be_visible()
        combo.focus()
        combo.fill(missing_query)
        empty_msg = page.locator("dialog#filters .combo").filter(has=combo).locator(".combo__message")
        expect(empty_msg).to_be_visible()
        _assert_not_busy(page)
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        _assert_not_busy(page)

        # 4. Reopen, disambiguate with ArrowDown + Enter, and submit succeeds normally
        opener.click()
        expect(dialog).to_be_visible()
        combo.focus()
        combo.fill(prefix)
        expect(options).to_have_count(2)
        page.keyboard.press("ArrowDown")
        assert combo.get_attribute("aria-activedescendant")
        page.keyboard.press("Enter")
        expect(dialog.locator(".chip")).to_have_count(1)
        submit_btn.focus()
        page.keyboard.press("Enter")
        page.wait_for_url(re.compile(r".*author_any=\d+.*"))
        wait_ready(page)
        match = re.search(r"author_any=(\d+)", page.url)
        assert match is not None, page.url
        assert match.group(1) in expected_ids, page.url
        _assert_not_busy(page)
    finally:
        page.context.close()
