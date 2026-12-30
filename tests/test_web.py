from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from search_iwara.config import Settings, get_settings
from search_iwara.storage import CrawlStore, SearchStore
from search_iwara.web import create_app
from tests.factories import seed

INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.IGNORECASE)
STYLE_ATTR = re.compile(r"\sstyle\s*=", re.IGNORECASE)
EVENT_ATTR = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)


MARK = re.compile(r"</?mark>")


def assert_html(response, status: int = 200) -> str:  # type: ignore[no-untyped-def]
    """Response HTML with search-term highlighting removed, for plain text assertions."""

    assert response.status_code == status, response.text[:500]
    assert response.headers["content-type"].startswith("text/html")
    return MARK.sub("", str(response.text))


# --- search page ------------------------------------------------------------------------------


def test_index_lists_movies_with_sidebar(client: TestClient) -> None:
    html = assert_html(client.get("/"))
    for title in ("sunrise yelan mix", "sunset yelan dance", "キヴォトス"):
        assert title in html
    assert "Author Eleven" in html  # sidebar ranking + card author
    assert 'href="/categories"' in html
    assert "/?author_any=11" in html  # author names link to searches


@pytest.mark.parametrize(
    ("params", "present", "absent"),
    [
        ({"q": "yelan"}, ["sunrise yelan mix", "sunset yelan dance"], ["キヴォトス"]),
        ({"q": "我慢"}, ["キヴォトス"], ["sunrise yelan mix"]),
        ({"q": "Origin Prime"}, ["sunrise yelan mix"], ["キヴォトス"]),  # names are searchable
        (
            {"origin_any": "41", "character_any": "51", "min_views": "1000"},
            ["sunrise yelan mix"],
            ["sunset yelan dance"],
        ),
        ({"q": "yelan", "tag_not": "32"}, ["sunrise yelan mix", "sunset yelan dance"], ["キヴォトス"]),
        ({"sort": "hot"}, ["sunrise yelan mix"], []),
        # Date filters now apply with every sort, including the default "latest".
        ({"published_from": "2026-04-12"}, ["キヴォトス"], ["sunrise yelan mix"]),
        ({"published_to": "2026-04-11", "sort": "hot_desc"}, ["sunrise yelan mix"], ["キヴォトス"]),
        ({"min_favorites": "300", "sort": "favorites_desc"}, ["sunrise yelan mix"], ["sunset yelan dance"]),
    ],
)
def test_search_filters(
    client: TestClient, params: dict[str, str], present: list[str], absent: list[str]
) -> None:
    html = assert_html(client.get("/", params=params))
    for text in present:
        assert text in html
    for text in absent:
        assert text not in html


def test_active_filters_are_rendered_with_remove_links(client: TestClient) -> None:
    html = assert_html(client.get("/", params={"q": "yelan", "tag_not": "31", "min_views": "10"}))
    assert "Tag Alpha" in html  # resolved chip label
    assert 'name="tag_not" value="31"' in html  # filter form keeps state
    assert 'href="/?q=yelan&amp;min_views=10"' in html  # removing the tag chip keeps the rest


def test_hostile_or_malformed_input_never_errors(client: TestClient) -> None:
    for params in (
        {"min_views": "99999999999999999999"},
        {"max_favorites": "-5"},
        {"published_from": "2026-99-99"},
        {"sort": "drop table"},
        {"title_mode": "regex"},
        {"tag_any": "1,x,,2"},
        {"q": "\"unbalanced' OR 1=1 --"},
        {"q": "%_\\"},
        {"page": "999"},
    ):
        assert client.get("/", params=params).status_code == 200, params


@pytest.mark.parametrize(
    "params",
    [
        {"q": "x" * 201},
        {"page": "abc"},
        {"page": "0"},
        {"page": "99999999999999999999"},
        {"tag_all": ",".join(["1"] * 200)},
    ],
)
def test_structural_limits_return_html_422(client: TestClient, params: dict[str, str]) -> None:
    html = assert_html(client.get("/", params=params), 422)
    assert "422" in html


def test_empty_database_shows_onboarding(store: CrawlStore, settings: Settings) -> None:
    with TestClient(create_app(settings)) as empty:
        html = assert_html(empty.get("/"))
    assert "sync latest" in html


def test_head_requests(client: TestClient) -> None:
    for path in ("/", "/movies/200", "/authors", "/healthz"):
        response = client.head(path)
        assert response.status_code == 200, path
        assert response.content == b""


# --- detail & rankings ------------------------------------------------------------------------


def test_detail_page(client: TestClient) -> None:
    html = assert_html(client.get("/movies/200"))
    assert "Test comment" in html
    assert "https://www.iwara.tv/video/200" in html
    assert "/?origin_any=41" in html
    assert "/?character_any=51" in html
    assert "sunset yelan dance" in html  # related video
    assert 'property="og:image"' in html


def test_detail_never_renders_unsafe_urls(seeded: CrawlStore, settings: Settings) -> None:
    seeded.conn.execute(
        "UPDATE movies SET external_video_url = 'javascript:alert(1)//iwara', "
        "thumbnail_url = 'javascript:alert(2)' WHERE source_site_id = 200"
    )
    with TestClient(create_app(settings)) as client:
        html = assert_html(client.get("/movies/200"))
        listing = assert_html(client.get("/"))
    assert "javascript:" not in html
    assert "javascript:" not in listing


def test_missing_and_invalid_movies(client: TestClient) -> None:
    html = assert_html(client.get("/movies/999999"), 404)
    assert "404" in html
    assert_html(client.get("/movies/abc"), 422)
    assert_html(client.get("/nope"), 404)
    assert client.get("/nope", headers={"accept": "application/json"}).json() == {"detail": "Not Found"}


@pytest.mark.parametrize("kind", ["authors", "characters", "tags", "origins", "categories"])
def test_ranking_pages(client: TestClient, kind: str) -> None:
    html = assert_html(client.get(f"/{kind}"))
    assert any(name in html for name in ("Author Eleven", "Character One", "Tag Alpha", "Origin Prime"))
    assert_html(client.get(f"/{kind}", params={"page": "50"}))  # clamped to the last page
    assert_html(client.get(f"/{kind}", params={"page": "0"}), 422)


def test_author_ranking_shows_carousel(client: TestClient) -> None:
    html = assert_html(client.get("/authors"))
    assert "sunrise yelan mix" in html
    assert "/?author_any=11" in html


# --- API --------------------------------------------------------------------------------------


def test_autocomplete_api(client: TestClient) -> None:
    assert client.get("/api/authors", params={"query": "eleven"}).json() == [
        {"id": 11, "name": "Author Eleven"}
    ]
    assert client.get("/api/tags", params={"query": "alpha"}).json() == [{"id": 31, "name": "Tag Alpha"}]
    assert client.get("/api/origins", params={"query": "prime"}).json() == [
        {"id": 41, "name": "Origin Prime"}
    ]
    assert client.get("/api/characters", params={"query": "one"}).json() == [
        {"id": 51, "name": "Character One"}
    ]
    assert len(client.get("/api/tags", params={"limit": 1}).json()) == 1
    response = client.get("/api/tags", params={"query": "x" * 101})
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/json"
    assert client.get("/api/unknown").status_code == 404
    assert client.get("/api/tags").headers["cache-control"] == "public, max-age=60"


# --- i18n & SEO -------------------------------------------------------------------------------


def test_language_selection(client: TestClient) -> None:
    ja = client.get("/", params={"lang": "ja"})
    assert '<html lang="ja"' in assert_html(ja)
    assert "ui_lang=ja" in ja.headers["set-cookie"]
    assert '<html lang="ja"' in client.get("/").text  # cookie remembered
    client.cookies.clear()
    assert '<html lang="en"' in client.get("/", headers={"accept-language": "en-US,en;q=0.9"}).text
    assert '<html lang="zh-Hans"' in client.get("/", headers={"accept-language": "fr"}).text
    assert client.get("/").headers["vary"].startswith("Cookie, Accept-Language")


def test_seo_metadata(client: TestClient) -> None:
    html = assert_html(client.get("/", params={"q": "yelan", "lang": "en"}))
    # Each language version is canonical to itself and pinned with ?lang=; the bare URL
    # negotiates the language and is the x-default.
    assert '<link rel="canonical" href="http://testserver/?q=yelan&amp;lang=en"' in html
    assert 'hreflang="en" href="http://testserver/?q=yelan&amp;lang=en"' in html
    assert 'hreflang="zh-Hans" href="http://testserver/?q=yelan&amp;lang=zh-Hans"' in html
    assert 'hreflang="x-default" href="http://testserver/?q=yelan"' in html
    pinned = client.get("/", params={"q": "yelan", "lang": "zh-Hans"}).text
    assert '<link rel="canonical" href="http://testserver/?q=yelan&amp;lang=zh-Hans"' in pinned
    client.cookies.clear()  # the ?lang= requests above set the language cookie
    for accept in ("zh-CN", "en-US", "ja"):
        negotiated = client.get("/", params={"q": "yelan"}, headers={"accept-language": accept}).text
        # The negotiating URL is the x-default and canonical to itself, whatever it rendered.
        assert '<link rel="canonical" href="http://testserver/?q=yelan"' in negotiated
        assert 'hreflang="x-default" href="http://testserver/?q=yelan"' in negotiated
    assert 'hreflang="ja"' in html
    assert 'hreflang="x-default"' in html
    assert '<meta name="robots" content="noindex,nofollow"' in html
    assert '<meta name="description"' in html
    title = html.split("<title>")[1].split("</title>")[0]
    assert "yelan" in title


# --- security, caching, ops -------------------------------------------------------------------


def test_security_headers_and_csp_compliance(client: TestClient) -> None:
    for path in ("/", "/movies/200", "/authors", "/nope"):
        response = client.get(path)
        csp = response.headers["content-security-policy"]
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["x-robots-tag"] == "noindex, nofollow"
        html = response.text
        assert not INLINE_SCRIPT.search(html), path
        assert not STYLE_ATTR.search(html), path
        assert not EVENT_ATTR.search(html), path
        assert "googleapis" not in html


def test_compression_and_static_caching(client: TestClient) -> None:
    page = client.get("/", headers={"accept-encoding": "gzip"})
    assert page.headers["content-encoding"] == "gzip"
    versioned = re.search(r"/static/([\w./-]+\.css)\?v=(\w+)", page.text)
    assert versioned is not None
    asset = client.get(f"/static/{versioned.group(1)}?v={versioned.group(2)}")
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get(f"/static/{versioned.group(1)}").headers["cache-control"] == "public, max-age=3600"
    assert client.get("/favicon.ico", follow_redirects=False).headers["location"] == "/static/favicon.svg"
    assert client.get("/static/favicon.svg").status_code == 200


def test_health_and_metrics(seeded: CrawlStore, db_path: Path) -> None:
    settings = get_settings(db_path=db_path, metrics_token="s3cret-token-0123456789")
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").json()["status"] == "ok"
        client.get("/")
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"authorization": "Bearer wrong"}).status_code == 401
        metrics = client.get("/metrics", headers={"authorization": "Bearer s3cret-token-0123456789"}).text
        assert "search_iwara_movies 3.0" in metrics
        assert 'search_iwara_http_requests_total{method="GET",route="/",status="200"}' in metrics
        assert "search_iwara_last_sync_success_timestamp_seconds" in metrics

        writer = sqlite3.connect(db_path)
        writer.execute("PRAGMA user_version = 99")
        writer.close()
        assert client.get("/readyz").status_code == 503


def test_metrics_without_token_are_loopback_only(client: TestClient) -> None:
    assert client.get("/metrics").status_code == 404  # TestClient's peer is not loopback
    local = TestClient(client.app, client=("127.0.0.1", 50000))
    assert local.get("/metrics").status_code == 200


def test_robots_and_indexing(client: TestClient, seeded: CrawlStore, db_path: Path) -> None:
    assert client.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"
    open_settings = get_settings(db_path=db_path, allow_indexing=True, metrics_enabled=False)
    with TestClient(create_app(open_settings)) as public:
        assert "Disallow: /api/" in public.get("/robots.txt").text
        response = public.get("/")
        assert "x-robots-tag" not in response.headers
        assert '<meta name="robots" content="index,follow"' in response.text
        assert public.get("/metrics").status_code == 404


def test_unexpected_errors_render_500_page(
    seeded: CrawlStore, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(SearchStore, "get_movie", boom)
    with TestClient(create_app(settings), raise_server_exceptions=False) as failing:
        html = assert_html(failing.get("/movies/200"), 500)
    assert "kaboom" not in html  # no internals leaked
    assert "500" in html


def test_app_creates_database_on_first_start(tmp_path: Path) -> None:
    settings = get_settings(db_path=tmp_path / "fresh" / "new.sqlite3")
    with TestClient(create_app(settings)) as fresh:
        assert fresh.get("/readyz").status_code == 200
        assert_html(fresh.get("/"))
    seed_store = CrawlStore.open(settings.db_path)
    seed(seed_store)
    seed_store.close()


# --- round-3 regressions ----------------------------------------------------------------------


def test_unicode_digit_parameters_do_not_crash(client: TestClient) -> None:
    for params in ({"tag_any": "²"}, {"min_views": "²"}, {"author_not": "٣,1"}, {"max_favorites": "１"}):
        assert client.get("/", params=params).status_code == 200, params


def test_html_pages_support_conditional_requests(client: TestClient) -> None:
    for path in ("/", "/movies/200", "/authors"):
        first = client.get(path)
        etag = first.headers["etag"]
        assert etag.startswith('W/"')
        assert first.headers["cache-control"] == "no-cache"
        again = client.get(path, headers={"if-none-match": etag})
        assert again.status_code == 304
        assert again.content == b""
    assert client.get("/", params={"lang": "ja"}).headers["etag"] != client.get("/").headers["etag"]


def test_api_docs_are_opt_in(client: TestClient, seeded: CrawlStore, db_path: Path) -> None:
    assert client.get("/api/docs").status_code == 404
    assert client.get("/api/openapi.json").status_code == 404
    with TestClient(create_app(get_settings(db_path=db_path, api_docs_enabled=True))) as docs:
        page = docs.get("/api/docs")
        assert page.status_code == 200
        assert "cdn.jsdelivr.net" in page.headers["content-security-policy"]
        assert "cdn.jsdelivr.net" not in docs.get("/").headers["content-security-policy"]
        assert docs.get("/api/openapi.json").json()["info"]["title"] == "Search Iwara"


def test_sitemaps_when_indexing_is_allowed(client: TestClient, seeded: CrawlStore, db_path: Path) -> None:
    assert client.get("/sitemap.xml").status_code == 404
    with TestClient(create_app(get_settings(db_path=db_path, allow_indexing=True))) as public:
        assert "Sitemap: http://testserver/sitemap.xml" in public.get("/robots.txt").text
        index = public.get("/sitemap.xml")
        assert index.headers["content-type"].startswith("application/xml")
        assert "http://testserver/sitemap-movies-1.xml" in index.text
        pages_xml = public.get("/sitemap-pages.xml").text
        assert "http://testserver/authors" in pages_xml
        movies_xml = public.get("/sitemap-movies-1.xml").text
        assert "http://testserver/movies/200" in movies_xml
        assert "<lastmod>" in movies_xml
        assert public.get("/sitemap-movies-2.xml").status_code == 404


def test_structured_access_log(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO", logger="search_iwara.access"):
        client.get("/healthz")
    record = next(r for r in caplog.records if r.name == "search_iwara.access")
    assert record.__dict__["status"] == 200
    assert record.__dict__["route"] == "/healthz"
    assert record.__dict__["method"] == "GET"
    assert record.__dict__["duration_ms"] >= 0


def test_worker_threads_are_bounded(seeded: CrawlStore, db_path: Path) -> None:
    from anyio import to_thread

    with TestClient(create_app(get_settings(db_path=db_path, web_threads=5))) as bounded:
        assert bounded.get("/healthz").status_code == 200
        assert bounded.portal is not None
        tokens = bounded.portal.call(lambda: to_thread.current_default_thread_limiter().total_tokens)
    assert tokens == 5


def test_metrics_can_be_disabled(seeded: CrawlStore, db_path: Path) -> None:
    settings = get_settings(db_path=db_path, metrics_enabled=False)
    with TestClient(create_app(settings), client=("127.0.0.1", 1)) as local:
        assert local.get("/metrics").status_code == 404


def test_stable_pagination_with_equal_counts(store: CrawlStore, settings: Settings) -> None:
    from tests.factories import make_detail

    seed(
        store,
        tuple(
            make_detail(i, title=f"same {i}", views=5, favorites=5, published_at="2026-01-01 00:00")
            for i in range(1, 81)
        ),
    )
    with TestClient(create_app(settings)) as client:
        seen: list[str] = []
        for page in (1, 2, 3):
            html = client.get("/", params={"sort": "favorites_desc", "page": page}).text
            seen += re.findall(r'href="(?:http://testserver)?/movies/(\d+)"', html)
    unique = list(dict.fromkeys(seen))
    assert sorted(map(int, unique)) == list(range(1, 81))


# --- round-4 regressions ----------------------------------------------------------------------


def test_304_repeats_vary(client: TestClient) -> None:
    etag = client.get("/authors").headers["etag"]
    response = client.get("/authors", headers={"if-none-match": etag})
    assert response.status_code == 304
    assert response.headers["vary"] == "Cookie, Accept-Language, Accept-Encoding"
    full = client.get("/authors", headers={"accept-encoding": "gzip"})
    assert full.headers["vary"] == response.headers["vary"]


def test_sidebar_is_fresh_as_soon_as_the_etag_changes(client: TestClient, seeded: CrawlStore) -> None:
    from tests.factories import make_detail

    before = client.get("/")
    assert "Brand New Author" not in before.text
    seed(seeded, (make_detail(900, title="fresh upload", author=(99, "Brand New Author"), views=10**7),))
    run = seeded.start_run("latest")
    seeded.finish_run(run, status="success", counters={})
    after = client.get("/", headers={"if-none-match": before.headers["etag"]})
    assert after.status_code == 200  # new data version -> new validator
    assert "Brand New Author" in after.text  # and the cached sidebar is not stale


def test_sync_interval_gauge(seeded: CrawlStore, db_path: Path) -> None:
    settings = get_settings(db_path=db_path, sync_hours=4)
    with TestClient(create_app(settings), client=("127.0.0.1", 1)) as local:
        assert "search_iwara_sync_interval_seconds 14400.0" in local.get("/metrics").text
    assert get_settings(sync_interval_seconds=900, sync_hours=4).expected_sync_interval == 900
    assert get_settings().expected_sync_interval is None


def test_third_party_text_gets_lang_when_reliable(client: TestClient) -> None:
    english = client.get("/", params={"lang": "en"}).text
    assert re.search(r'<a href="[^"]*/movies/202"[^>]* lang="ja"', english)  # kana title
    assert not re.search(r'/movies/200"[^>]* lang=', english)  # Latin title: no attribute
    japanese = client.get("/", params={"lang": "ja"}).text
    assert not re.search(r'/movies/202"[^>]* lang="ja"', japanese)  # same as page language
    detail = client.get("/movies/202", params={"lang": "en"}).text
    assert '<h1 class="detail__title" lang="ja">' in detail


# --- design evolution regressions -------------------------------------------------------------


def test_autocomplete_opt_in_counts(client: TestClient) -> None:
    assert client.get("/api/authors", params={"query": "eleven"}).json() == [
        {"id": 11, "name": "Author Eleven"}
    ]
    assert client.get("/api/authors", params={"query": "eleven", "counts": "1"}).json() == [
        {"id": 11, "name": "Author Eleven", "count": 2}
    ]
    top_with_counts = client.get("/api/tags", params={"counts": "true"}).json()
    assert top_with_counts[0]["count"] >= 1


def test_nojs_entity_text_fallback_resolution(client: TestClient) -> None:
    by_name = assert_html(client.get("/", params={"q_author_any": "Author Eleven"}))
    assert "sunrise yelan mix" in by_name
    assert "キヴォトス" not in by_name
    assert 'href="http://testserver/?author_any=11"' in by_name  # canonicalized to resolved ID

    by_id_text = assert_html(client.get("/", params={"q_tag_all": "32"}))
    assert "キヴォトス" in by_id_text
    assert "sunrise yelan mix" not in by_id_text

    unmatched_pos = assert_html(client.get("/", params={"q_tag_all": "NonexistentTagXYZ"}))
    assert "sunrise yelan mix" not in unmatched_pos
    assert "NonexistentTagXYZ" in unmatched_pos

    unmatched_neg = assert_html(client.get("/", params={"q_author_not": "GhostAuthor"}))
    assert "sunrise yelan mix" in unmatched_neg
    assert "GhostAuthor" in unmatched_neg


def test_boolean_chips_title_mode_and_range_bounds(client: TestClient) -> None:
    html = assert_html(
        client.get(
            "/",
            params={
                "q": "sunrise キヴォトス",
                "title_mode": "any",
                "tag_all": "31",
                "author_not": "12",
                "min_views": "500",
                "max_views": "2000",
                "max_favorites": "400",
                "lang": "en",
            },
        )
    )
    assert "Match any" in html
    assert "500 – 2,000" in html
    assert "≤ 400" in html
    assert "…" not in html.split('class="active-filters"')[1].split("</div>")[0]


def test_facet_workbench_mutual_exclusion_and_toggles(client: TestClient) -> None:
    # Tag 31 active in tag_all: "+" toggles off (with wb-op--req teal class), "-" switches to tag_not
    tag_inc = client.get("/", params={"tag_all": "31"}).text
    assert 'class="wb-op wb-op--inc wb-op--req is-active" href="/"' in tag_inc
    assert 'href="/?tag_not=31"' in tag_inc

    # Tag 31 active in tag_not: "+" switches to tag_all and strips tag_not, "-" toggles off
    tag_exc = client.get("/", params={"tag_not": "31"}).text
    assert 'href="/?tag_all=31"' in tag_exc
    assert 'class="wb-op wb-op--exc is-active" href="/"' in tag_exc

    # Author 11 active in author_any and author_not respectively
    author_inc = client.get("/", params={"author_any": "11"}).text
    assert 'href="/?author_not=11"' in author_inc
    author_exc = client.get("/", params={"author_not": "11"}).text
    assert 'href="/?author_any=11"' in author_exc


def test_detail_preserves_validated_referer_and_archival_missing_state(
    seeded: CrawlStore, settings: Settings
) -> None:
    seeded.conn.execute("UPDATE movies SET status = 'missing' WHERE source_site_id = 201")
    with TestClient(create_app(settings)) as local_client:
        with_ref = assert_html(
            local_client.get(
                "/movies/200",
                headers={"referer": "http://testserver/?q=yelan&tag_not=32&page=2"},
            )
        )
        assert 'href="/?q=yelan&amp;tag_not=32&amp;page=2"' in with_ref
        assert 'data-server-context="1"' in with_ref
        # Detail taxonomy + and - chips preserve active search context (stripping page=2)
        assert 'href="/?q=yelan&amp;tag_not=32&amp;tag_all=31" data-tax-op="inc"' in with_ref
        assert 'href="/?q=yelan&amp;tag_not=32%2C31" data-tax-op="exc"' in with_ref

        # Cross-origin or invalid Referer falls back safely to "/"
        cross_ref = assert_html(
            local_client.get("/movies/200", headers={"referer": "https://evil.example/?q=spoof"})
        )
        assert 'data-server-context="1"' not in cross_ref
        bad_ref = assert_html(
            local_client.get("/movies/200", headers={"referer": "http://testserver/?page=0"})
        )
        assert 'href="/" data-back-search data-server-context="1"' in bad_ref

        # Missing archival movie demotes CTAs and shows archival slate without play button
        missing_html = assert_html(local_client.get("/movies/201", params={"lang": "en"}))
        assert "Removed from source" in missing_html
        assert "Check original Iwara URL" in missing_html
        assert "detail__play" not in missing_html


def test_nojs_blank_params_redirect_to_canonical_url(client: TestClient) -> None:
    redir = client.get(
        "/",
        params={"q_author_any": "Author Eleven", "q": "", "min_views": "", "tag_all": ""},
        follow_redirects=False,
    )
    assert redir.status_code == 303
    assert redir.headers["location"] == "/?author_any=11"

    fast_q = client.get("/", params={"q_author_any": "Author Eleven"}, follow_redirects=False)
    assert fast_q.status_code == 303
    assert fast_q.headers["location"] == "/?author_any=11"

    root_redir = client.get("/", params={"q": "", "min_views": ""}, follow_redirects=False)
    assert root_redir.status_code == 303
    assert root_redir.headers["location"] == "/"


def test_filter_groups_serialize_entity_ids_not_repr(client: TestClient) -> None:
    html = assert_html(client.get("/", params={"tag_all": "31,32", "author_any": "11"}))
    assert "EntityLink" not in html
    assert 'name="tag_all" value="31,32" data-combo-value' in html
    assert 'name="author_any" value="11" data-combo-value' in html


def test_conditional_304_preserves_lang_cookie_and_never_skips_303_redirects(
    client: TestClient,
) -> None:
    first_en = client.get("/?lang=en")
    assert first_en.status_code == 200
    etag_en = first_en.headers["etag"]

    client.get("/?lang=ja")
    assert client.cookies.get("ui_lang") == "ja"

    # Navigating back to cached /?lang=en with If-None-Match returns 304 AND updates ui_lang cookie
    cached_en = client.get("/?lang=en", headers={"If-None-Match": etag_en})
    assert cached_en.status_code == 304
    assert "ui_lang=en" in cached_en.headers.get("set-cookie", "")

    # Blank params, pending q_* params, and inverted ranges redirect with 303 even with If-None-Match: *
    blank = client.get("/?q=", headers={"If-None-Match": "*"}, follow_redirects=False)
    assert blank.status_code == 303
    assert blank.headers["location"] == "/"

    swapped = client.get(
        "/?min_views=500&max_views=100&published_from=2026-05-01&published_to=2026-01-01",
        headers={"If-None-Match": "*"},
        follow_redirects=False,
    )
    assert swapped.status_code == 303
    assert swapped.headers["location"] == (
        "/?published_from=2026-01-01&published_to=2026-05-01&min_views=100&max_views=500"
    )


def test_readyz_missing_db_returns_503_and_head_supported_on_ops_and_api(
    client: TestClient, seeded: CrawlStore, db_path: Path, tmp_path: Path
) -> None:
    for route, expected in (
        ("/robots.txt", 200),
        ("/favicon.ico", 301),
        ("/readyz", 200),
        ("/healthz", 200),
        ("/api/tags?query=alpha", 200),
    ):
        assert client.head(route, follow_redirects=False).status_code == expected

    with TestClient(create_app(get_settings(db_path=db_path)), client=("127.0.0.1", 1)) as local:
        assert local.head("/metrics").status_code == 200

    # Delete the underlying SQLite file after startup to simulate missing/unmounted volume
    gone_db = tmp_path / "vanished.sqlite3"
    app = create_app(get_settings(db_path=gone_db))
    with TestClient(app) as temp_client:
        temp_client.app.state.search_iwara.pool.close()  # type: ignore[union-attr]
        gone_db.unlink()
        ready = temp_client.get("/readyz")
        assert ready.status_code == 503
        assert ready.json()["status"] == "unavailable"


def test_dynamic_workbench_unmatched_chips_directory_search_and_pending_detail(
    client: TestClient, seeded: CrawlStore
) -> None:
    from search_iwara.models import MovieListItem

    # 1. Dynamic workbench preserves q/filter context on row primary link and shows filtered note
    filtered_html = assert_html(client.get("/?lang=en&q=yelan"))
    assert "Counts reflect current search results" in filtered_html
    assert re.search(
        r'class="wb-row__link" href="/\?q=yelan&amp;(?:character_any|tag_all|author_any|origin_any)=',
        filtered_html,
    )

    # 2. Removing one unmatched q_* chip preserves sibling q_* params and marks unmatched badge
    multi_unmatched = assert_html(
        client.get("/?lang=en&q_author_any=GhostAuthor&q_tag_all=GhostTagA,GhostTagB")
    )
    assert "filter-chip--unmatched" in multi_unmatched
    assert "Unmatched" in multi_unmatched
    assert 'href="/?q_author_any=GhostAuthor&amp;q_tag_all=GhostTagB"' in multi_unmatched
    assert 'href="/?q_tag_all=GhostTagA%2C+GhostTagB"' in multi_unmatched

    # 3. Directory search (?q=), multi-sort (?sort=), and blank/default redirect canonicalization
    assert client.get("/tags?q=&sort=popularity", follow_redirects=False).headers["location"] == "/tags"
    tags_sorted = assert_html(client.get("/tags?lang=en&q=beta&sort=movies"))
    assert "Tag Beta" in tags_sorted
    assert "Tag Alpha" not in tags_sorted
    assert "Ranked by indexed video count" in tags_sorted

    empty_dir_search = assert_html(client.get("/characters?lang=en&q=NoSuchCharacter999"))
    assert "No matching entries" in empty_dir_search

    # 4. Listing-only unfetched movie shows 'Metadata pending' instead of 'Available'
    with seeded.transaction():
        seeded.upsert_movie_list_item(
            MovieListItem(
                source_site_id=999,
                oreno3d_url="https://oreno3d.com/movies/999",
                title="Listing Only Entry",
                author_name="Pending Creator",
                thumbnail_url=None,
                view_count=12,
                favorite_count=1,
            )
        )
    pending_detail = assert_html(client.get("/movies/999?lang=en"))
    assert "Metadata pending" in pending_detail
    assert "tax-chip is-static" in pending_detail
    assert "Referer" in client.get("/movies/999").headers["vary"]

    # 5. CJK prose / fullwidth punctuation without spaces after https:// URLs is never swallowed
    from search_iwara.web.formatting import linkify_comment

    linked = str(
        linkify_comment(
            "お借りしたもの https://example.jp/credits/tree。にて。配布：https://bowlroll.net/file/12密码0401"
        )
    )
    assert 'href="https://example.jp/credits/tree"' in linked
    assert 'href="https://bowlroll.net/file/12"' in linked
    assert "。にて。" in linked

    # 6. /movies/{id} returns 404 (never 304) on If-None-Match: * for non-existent or suppressed movies,
    #    and same-second suppression immediately invalidates index ETag via data_revision.
    assert client.get("/movies/9999999", headers={"If-None-Match": "*"}).status_code == 404
    detail_etag = client.get("/movies/999").headers["etag"]
    index_etag = client.get("/").headers["etag"]
    seeded.suppress_movies([999])
    assert client.get("/movies/999", headers={"If-None-Match": detail_etag}).status_code == 404
    assert client.get("/", headers={"If-None-Match": index_etag}).status_code == 200

    # 7. HEAD matches GET on canonical 303 redirects
    assert client.head("/?q=", follow_redirects=False).status_code == 303
    assert client.head("/tags?sort=popularity", follow_redirects=False).status_code == 303


def test_combobox_error_markup_and_i18n_attributes(client: TestClient) -> None:
    for lang, expected_err, expected_retry in (
        ("en", "Couldn&#39;t load suggestions", "Retry"),
        ("ja", "候補を読み込めませんでした", "再試行"),
        ("zh-Hans", "无法加载建议", "重试"),
    ):
        html = assert_html(client.get("/", params={"lang": lang}))
        assert f'data-i18n-error="{expected_err}"' in html
        assert f'data-i18n-retry="{expected_retry}"' in html
        assert "data-combo-retry" in html


def test_detail_taxonomy_uses_active_check_and_x_icons_and_label_attrs(client: TestClient) -> None:
    html = assert_html(
        client.get(
            "/movies/200",
            params={"lang": "en"},
            headers={"referer": "http://testserver/?author_any=11&tag_all=31&origin_not=41"},
        )
    )
    # Active include toggles (author 11, tag 31) render #i-check and remove-filter label
    assert re.search(
        r'class="tax-chip__op tax-chip__op--inc is-active"[^>]*data-tax-kind="authors"[^>]*data-tax-id="11"'
        r'[^>]*data-label-inactive="Include Author Eleven"[^>]*data-label-active="Remove filter Author Eleven"'
        r'[^>]*aria-label="Remove filter Author Eleven"[^>]*>.*?#i-check.*?</a>',
        html,
    )
    assert re.search(
        r'class="tax-chip__op tax-chip__op--inc tax-chip__op--req is-active"[^>]*data-tax-kind="tags"[^>]*data-tax-id="31"'
        r'[^>]*data-label-inactive="Require tag Tag Alpha"[^>]*data-label-active="Remove filter Tag Alpha"'
        r'[^>]*aria-label="Remove filter Tag Alpha"[^>]*>.*?#i-check.*?</a>',
        html,
    )
    # Active exclude toggle (origin 41) renders #i-x and remove-filter label
    assert re.search(
        r'class="tax-chip__op tax-chip__op--exc is-active"[^>]*data-tax-kind="origins"[^>]*data-tax-id="41"'
        r'[^>]*data-label-inactive="Exclude Origin Prime"[^>]*data-label-active="Remove filter Origin Prime"'
        r'[^>]*aria-label="Remove filter Origin Prime"[^>]*>.*?#i-x.*?</a>',
        html,
    )
    # Inactive character toggle renders #i-plus and #i-minus
    assert re.search(
        r'class="tax-chip__op tax-chip__op--inc"[^>]*data-tax-kind="characters"[^>]*data-tax-id="51"[^>]*>.*?#i-plus.*?</a>',
        html,
    )
    assert re.search(
        r'class="tax-chip__op tax-chip__op--exc"[^>]*data-tax-kind="characters"[^>]*data-tax-id="51"[^>]*>.*?#i-minus.*?</a>',
        html,
    )


def test_filter_sheet_defaults_and_title_mode_gating(client: TestClient) -> None:
    # Fresh search: author and tag groups open by default; character, origin, metrics collapsed; title_mode hidden
    fresh = assert_html(client.get("/", params={"lang": "en"}))
    assert "data-keyword-mode hidden" in fresh
    assert 'data-fgroup="entity" data-fgroup-key="author" open' in fresh
    assert 'data-fgroup="entity" data-fgroup-key="tag" open' in fresh
    assert 'data-fgroup="entity" data-fgroup-key="character">' in fresh
    assert 'data-fgroup="entity" data-fgroup-key="origin">' in fresh
    assert 'data-fgroup="metrics">' in fresh

    # When an active filter exists in another group, only the active group starts open
    with_char = assert_html(client.get("/", params={"character_any": "51", "lang": "en"}))
    assert 'data-fgroup="entity" data-fgroup-key="character" open' in with_char
    assert 'data-fgroup="entity" data-fgroup-key="author">' in with_char
    assert 'data-fgroup="entity" data-fgroup-key="tag">' in with_char

    # title_mode=any with 0 or 1 token produces no active OR chip and omits title_mode from canonical URL
    for params in ({"title_mode": "any", "lang": "en"}, {"q": "yelan", "title_mode": "any", "lang": "en"}):
        html = assert_html(client.get("/", params=params))
        assert "active-filters" not in html
        assert "title_mode" not in html.split('rel="canonical"')[1].split(">")[0]
        assert "data-keyword-mode hidden" in html

    # title_mode=any with >= 2 tokens renders visible keyword mode and active OR chip
    multi = assert_html(client.get("/", params={"q": "sunrise yelan", "title_mode": "any", "lang": "en"}))
    assert 'class="sheet__keyword" data-keyword-mode>' in multi
    assert "active-filters" in multi
    assert "Match any" in multi
    assert "title_mode=any" in multi.split('rel="canonical"')[1].split(">")[0]


def test_empty_state_one_click_keyword_relaxation_and_contextual_tips(client: TestClient) -> None:
    import html as html_lib
    from urllib.parse import parse_qs, urlsplit

    def empty_state_block(page_html: str) -> str:
        match = re.search(
            r'<div class="empty-state">.*?</div>\s*</section>',
            page_html,
            re.DOTALL,
        )
        assert match is not None
        return match.group(0)

    # 1. Multi-token strict zero-result search with active filters + sort:
    #    offers one-click title_mode=any primary CTA preserving active filters & sort,
    #    demotes "Clear all filters" to secondary, and renders all contextual tips.
    multi_strict = assert_html(
        client.get(
            "/",
            params={"lang": "en", "q": "sunrise dance", "author_any": "11", "sort": "hot_desc"},
        )
    )
    multi_empty = empty_state_block(multi_strict)
    assert "No matching videos" in multi_empty
    assert "Shorter keywords match more easily" in multi_empty
    assert "Switch keyword matching to “any” in the filters." in multi_empty
    assert "Remove exclusions or widen the date and popularity ranges." in multi_empty

    match_any = re.search(
        r'<a class="btn btn--primary" href="([^"]+)">Match any keyword</a>',
        multi_empty,
    )
    assert match_any is not None
    relax_href = html_lib.unescape(match_any.group(1))
    parsed = urlsplit(relax_href)
    assert parsed.path == "/"
    assert parse_qs(parsed.query) == {
        "q": ["sunrise dance"],
        "title_mode": ["any"],
        "author_any": ["11"],
        "sort": ["hot_desc"],
    }

    assert re.search(
        r'<a class="btn btn--secondary" href="[^"]+">Clear all filters</a>',
        multi_empty,
    )

    # Following relax_title_mode_href returns matching videos while preserving filters & sort.
    relaxed = assert_html(client.get(relax_href))
    assert "sunrise yelan mix" in relaxed
    assert "sunset yelan dance" in relaxed
    assert "Author Eleven" in relaxed
    assert "No matching videos" not in relaxed

    # 2. Single-token zero-result search without active filters:
    #    hides tip_any, tip_filters, match_any, and Clear all filters inside .empty-state.
    single_plain = empty_state_block(
        assert_html(client.get("/", params={"lang": "en", "q": "nonexistenttoken"}))
    )
    assert "No matching videos" in single_plain
    assert "Shorter keywords match more easily" in single_plain
    assert "Switch keyword matching to “any” in the filters." not in single_plain
    assert "Remove exclusions or widen the date and popularity ranges." not in single_plain
    assert "Match any keyword" not in single_plain
    assert "Clear all filters" not in single_plain

    # 3. Single-token zero-result search with active filters:
    #    shows tip_filters and keeps Clear all filters as btn--primary, while hiding tip_any & match_any.
    single_filtered = empty_state_block(
        assert_html(client.get("/", params={"lang": "en", "q": "nonexistenttoken", "author_any": "11"}))
    )
    assert "No matching videos" in single_filtered
    assert "Shorter keywords match more easily" in single_filtered
    assert "Switch keyword matching to “any” in the filters." not in single_filtered
    assert "Remove exclusions or widen the date and popularity ranges." in single_filtered
    assert "Match any keyword" not in single_filtered
    assert re.search(
        r'<a class="btn btn--primary" href="[^"]+">Clear all filters</a>',
        single_filtered,
    )

    # 4. Already-relaxed title_mode=any multi-token zero-result search:
    #    hides tip_any and match_any, keeps tip_filters and primary Clear all filters.
    already_any = empty_state_block(
        assert_html(client.get("/", params={"lang": "en", "q": "nomatch1 nomatch2", "title_mode": "any"}))
    )
    assert "No matching videos" in already_any
    assert "Shorter keywords match more easily" in already_any
    assert "Switch keyword matching to “any” in the filters." not in already_any
    assert "Remove exclusions or widen the date and popularity ranges." in already_any
    assert "Match any keyword" not in already_any
    assert re.search(
        r'<a class="btn btn--primary" href="[^"]+">Clear all filters</a>',
        already_any,
    )

    # 5. Localized match_any labels render across all supported languages.
    for lang, expected_label in (
        ("en", "Match any keyword"),
        ("zh-Hans", "匹配任一关键词"),
        ("ja", "いずれかのキーワードで検索"),
    ):
        localized = empty_state_block(
            assert_html(client.get("/", params={"lang": lang, "q": "sunrise dance"}))
        )
        assert f">{expected_label}</a>" in localized
