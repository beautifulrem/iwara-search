"""Shared E2E fixtures: a seeded app server per module and hermetic (offline) browsing."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator

import pytest

pytest.importorskip("playwright")

import uvicorn
from playwright.sync_api import BrowserContext, Page, Route

from search_iwara.config import get_settings
from search_iwara.storage import CrawlStore
from search_iwara.web import create_app
from tests.factories import SAMPLE_MOVIES, make_detail, seed


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def app_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    db = tmp_path_factory.mktemp("e2e") / "e2e.sqlite3"
    store = CrawlStore.open(db)
    extra = tuple(
        make_detail(1000 + i, title=f"extra clip {i}", author=(11, "Author Eleven"), tags=[(31, "Tag Alpha")])
        for i in range(50)
    )
    seed(store, SAMPLE_MOVIES + extra)
    store.close()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(get_settings(db_path=db)), port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="module")
def empty_app_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    db = tmp_path_factory.mktemp("e2e_empty") / "empty.sqlite3"
    CrawlStore.open(db).close()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(get_settings(db_path=db)), port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("empty server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="module")
def taxonomy_app_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    db = tmp_path_factory.mktemp("e2e_taxonomy") / "taxonomy.sqlite3"
    store = CrawlStore.open(db)
    seed(
        store,
        (
            make_detail(
                900,
                title="taxonomy wrap regression clip",
                author=(91, "CreatorWithAnUnbrokenLongIdentifierNameForNarrowViewports"),
                origins=[(92, "OriginSeriesUnbrokenLongIdentifierWithoutSpaces2026")],
                characters=[(93, "CharacterLongUnbrokenNameWithoutSpacesOrHyphens")],
                tags=[
                    (94, "SuperLongUnbrokenTaxonomyTagNameWithoutAnySpacesOrHyphens2026"),
                    (95, "Cafe\u0301Re\u0301sume\u0301CombiningMarkTag\u0308\u0301WithoutSpaces"),
                    (96, "猫"),
                    (97, "i"),
                ],
                views=1500,
                favorites=250,
                comment="Taxonomy wrap regression test",
            ),
        ),
    )
    store.close()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(get_settings(db_path=db)), port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("taxonomy server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="module")
def ambiguous_authors_app_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    db = tmp_path_factory.mktemp("e2e_ambiguous_authors") / "ambiguous_authors.sqlite3"
    store = CrawlStore.open(db)
    seed(
        store,
        (
            make_detail(
                910,
                title="ambiguous english clip one",
                author=(81, "Author Alpha"),
                tags=[(31, "Tag Alpha")],
                views=1200,
                favorites=200,
            ),
            make_detail(
                911,
                title="ambiguous english clip two",
                author=(82, "Author Beta"),
                tags=[(31, "Tag Alpha")],
                views=900,
                favorites=150,
            ),
            make_detail(
                912,
                title="中文歧义作者作品一",
                author=(83, "星野爱"),
                tags=[(32, "Tag Beta")],
                views=1100,
                favorites=180,
            ),
            make_detail(
                913,
                title="中文歧义作者作品二",
                author=(84, "星野梦"),
                tags=[(32, "Tag Beta")],
                views=800,
                favorites=120,
            ),
        ),
    )
    store.close()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(get_settings(db_path=db)), port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("ambiguous authors server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


def hermetic(target: BrowserContext | Page, app_url: str) -> None:
    """Serve only the app under test: every other request (e.g. the fixture thumbnails on
    oreno3d.com) gets an immediate 404, so results never depend on the network."""

    def route(request_route: Route) -> None:
        if request_route.request.url.startswith(app_url):
            request_route.continue_()
        else:
            request_route.fulfill(status=404, body="")

    target.route("**/*", route)


@pytest.fixture(autouse=True)
def _hermetic_page(request: pytest.FixtureRequest, app_url: str) -> None:
    if "page" in request.fixturenames:
        hermetic(request.getfixturevalue("page"), app_url)


def wait_ready(page: Page) -> None:
    """Wait for app.js to finish wiring the page (``html.js-ready``); plain load without JS."""

    if page.evaluate("() => document.documentElement.classList.contains('js')"):
        page.wait_for_selector("html.js-ready", state="attached")
    else:
        page.wait_for_load_state("load")
