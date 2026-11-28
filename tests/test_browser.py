"""Deterministic browser transport tests; no network or Playwright required."""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

import innpred.browser as browser_module
from innpred.browser import BrowserFetch
from innpred.http import (AuthorizationError, BudgetExhaustedError, ChallengeError, FetchError,
                          PolicyError, PublicHTTP, TransientTransportError)


URL = "https://www.booking.com/hotel/us/own.html"
HTML = '<html><script type="application/ld+json">{}</script></html>'


def config(**values):
    defaults = dict(user_agent="InnPRED-test/1.0", timeout_seconds=2.0,
                    browser_timeout_seconds=1.0, browser_max_requests=30,
                    browser_wait_until="domcontentloaded", respect_robots=False,
                    request_delay_seconds=0.0, retry_attempts=0, max_requests=10,
                    authorization_confirmed=True, live_evidence_level="synthetic_only")
    defaults.update(values)
    return SimpleNamespace(**defaults)


class FakeRequest:
    def __init__(self, url=URL, resource_type="document", navigation=True, method="GET"):
        self.url, self.resource_type, self.navigation, self.method = url, resource_type, navigation, method

    def is_navigation_request(self):
        return self.navigation


class FakeRoute:
    def __init__(self):
        self.action = None

    def abort(self):
        self.action = "abort"

    def continue_(self):
        self.action = "continue"


class FakeResponse:
    def __init__(self, request, status=200, body=HTML, headers=None):
        self.request, self.status, self.body = request, status, body
        self.headers = headers or {"content-type": "text/html"}

    def text(self):
        return self.body

    def all_headers(self):
        return self.headers


class FakePage:
    def __init__(self, **options):
        self.options = options
        self.closed = False
        self.url = URL
        self.routes = []
        self.timeout = None

    def route(self, pattern, callback):
        self.handler = callback

    def on(self, event, callback):
        self.response_handler = callback

    def request(self, request):
        route = FakeRoute()
        self.handler(route, request)
        self.routes.append((request, route.action))
        return route.action

    def goto(self, url, *, wait_until, timeout):
        self.url = url
        self.timeout = timeout
        request = FakeRequest(url)
        assert self.request(request) == "continue"
        response = FakeResponse(request, self.options.get("status", 200),
                                self.options.get("body", HTML), self.options.get("headers"))
        self.response_handler(response)
        for item in self.options.get("requests", []):
            self.request(item)
        if self.options.get("redirect"):
            self.request(FakeRequest(self.options["redirect"]))
            raise RuntimeError("navigation aborted")
        if self.options.get("error"):
            raise self.options["error"]
        self.url = self.options.get("effective", url)
        return response

    def content(self):
        return self.options.get("body", HTML)

    def wait_for_selector(self, selector, *, state, timeout):
        self.selector, self.readiness_timeout = selector, timeout
        if self.options.get("readiness_error"):
            raise self.options["readiness_error"]

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page):
        self.page, self.closed = page, False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, context):
        self.context, self.closed = context, False

    def new_context(self, **kwargs):
        self.kwargs = kwargs
        return self.context

    def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self, browser):
        self.browser, self.closed = browser, False
        self.chromium = self

    def launch(self, **kwargs):
        return self.browser

    def stop(self):
        self.closed = True


class FakeManager:
    def __init__(self, playwright):
        self.playwright = playwright

    def start(self):
        return self.playwright


def fixture(**options):
    page = FakePage(**options)
    context = FakeContext(page)
    browser = FakeBrowser(context)
    playwright = FakePlaywright(browser)
    return page, context, browser, playwright, lambda: FakeManager(playwright)


def test_browser_requires_attestation_before_navigation():
    page, _, _, _, factory = fixture()
    with BrowserFetch(config(authorization_confirmed=False), factory) as fetch:
        with pytest.raises(AuthorizationError, match="source.authorization_confirmed") as caught:
            fetch(URL)
        assert caught.value.code == "authorization_required"
        assert fetch.network_attempts == 0 and page.routes == []


@pytest.mark.parametrize("level", ["synthetic_only", "authorized_capture", "live_verified"])
def test_browser_evidence_declaration(level):
    _, _, _, _, factory = fixture()
    with BrowserFetch(config(live_evidence_level=level), factory) as fetch:
        assert fetch(URL).live_evidence_level == level


def test_rendered_result_metadata_readiness_and_cleanup():
    page, context, browser, playwright, factory = fixture()
    with BrowserFetch(config(), factory) as fetch:
        result = fetch(URL)
        assert fetch.readiness == "recognized"
        assert fetch.network_attempts == 1
        assert page.closed
    assert result.text == HTML and result.url == URL and result.status == 200
    assert result.headers["content-type"] == "text/html"
    assert result.size == len(HTML.encode()) and result.retrieved_at.endswith("+00:00")
    assert 0 < page.timeout <= 1000 and 0 < page.readiness_timeout <= 1000
    assert context.closed and browser.closed and playwright.closed
    assert browser.kwargs["service_workers"] == "block"


def test_redirect_is_not_sent_and_status_is_returned():
    target = "https://evil.example/steal"
    page, _, _, _, factory = fixture(status=302, headers={"location": target}, redirect=target)
    with BrowserFetch(config(), factory) as fetch:
        response = fetch(URL)
        assert response.status == 302 and response.headers["location"] == target
        assert fetch.network_attempts == 2
        assert page.routes[-1][1] == "abort"


def test_public_http_enforces_redirect_before_following():
    target = "https://evil.example/steal"
    page, _, _, _, factory = fixture(status=302, headers={"location": target}, redirect=target)
    with BrowserFetch(config(), factory) as fetch:
        client = PublicHTTP(config(), fetch)
        with pytest.raises(PolicyError):
            client.get(URL)
        assert client.request_count == 1 and page.routes[-1][1] == "abort"


def test_subresources_blocked_and_attempts_limited():
    requests = [FakeRequest("https://cdn.example/x.js", "script", False),
                FakeRequest("https://cdn.example/a.png", "image", False)]
    page, _, _, _, factory = fixture(requests=requests)
    with BrowserFetch(config(browser_max_requests=2), factory) as fetch:
        with pytest.raises(BudgetExhaustedError):
            fetch(URL)
        assert fetch.network_attempts == 3 and fetch.blocked_resources == 1
        assert all(action == "abort" for _, action in page.routes[1:])
        assert page.closed


def test_challenge_resources_and_unexpected_navigation_are_stopped():
    challenge = FakeRequest("https://www.booking.com/__challenge_x/challenge.js", "script", False)
    page, _, _, _, factory = fixture(requests=[challenge])
    with BrowserFetch(config(), factory) as fetch, pytest.raises(ChallengeError):
        fetch(URL)
    assert page.routes[-1][1] == "abort"
    page, _, _, _, factory = fixture(requests=[FakeRequest("https://evil.example/")])
    with BrowserFetch(config(), factory) as fetch, pytest.raises(PolicyError):
        fetch(URL)
    assert page.routes[-1][1] == "abort"


def test_http_status_challenge_and_navigation_errors():
    page, _, _, _, factory = fixture(status=503, body="down", headers={"retry-after": "1"})
    with BrowserFetch(config(), factory) as fetch:
        result = fetch(URL)
        assert result.status == 503 and result.headers["retry-after"] == "1"
    _, _, _, _, factory = fixture(body="<title>Just a moment</title>")
    with BrowserFetch(config(), factory) as fetch, pytest.raises(ChallengeError):
        fetch(URL)
    page, _, _, _, factory = fixture(error=RuntimeError("offline"))
    with BrowserFetch(config(), factory) as fetch, pytest.raises(TransientTransportError):
        fetch(URL)
    assert page.closed


def test_timeout_is_observable_not_success_claim():
    class FakeTimeoutError(Exception):
        pass
    _, _, _, _, factory = fixture(readiness_error=FakeTimeoutError())
    with BrowserFetch(config(), factory) as fetch:
        assert fetch(URL).text == HTML
        assert fetch.readiness == "timeout"


def test_cancellation_and_start_failure_cleanup():
    page, context, browser, playwright, factory = fixture(error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        with BrowserFetch(config(), factory) as fetch:
            fetch(URL)
    assert all(item.closed for item in (page, context, browser, playwright))
    page, context, browser, playwright, factory = fixture()
    def fail(**kwargs):
        raise RuntimeError("start error")
    browser.new_context = fail
    with pytest.raises(FetchError, match="could not start"):
        with BrowserFetch(config(), factory):
            pass
    assert browser.closed and playwright.closed


def test_rejects_unsafe_initial_and_unverified_effective_url():
    _, _, _, _, factory = fixture(effective="https://evil.example/")
    with BrowserFetch(config(), factory) as fetch:
        with pytest.raises(PolicyError):
            fetch("https://evil.example/")
        with pytest.raises(PolicyError):
            fetch(URL)
        with pytest.raises(PolicyError):
            fetch("https://www.booking.com/login")


def test_robots_raw_status_and_no_redirect(monkeypatch):
    class Headers(dict):
        pass

    class Response:
        status = 302
        headers = Headers(location="https://evil.example/robots.txt")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def geturl(self):
            return "https://www.booking.com/robots.txt"
        def read(self, limit):
            return b""

    class Opener:
        def open(self, request, timeout):
            assert timeout <= 2.0
            return Response()

    monkeypatch.setattr(browser_module, "build_opener", lambda handler: Opener())
    result = BrowserFetch(config())("https://www.booking.com/robots.txt")
    assert result.status == 302 and result.headers["location"] == "https://evil.example/robots.txt"
    assert result.url == "https://www.booking.com/robots.txt"


def test_unexpected_readiness_failure_cleans_up():
    page, _, _, _, factory = fixture(readiness_error=RuntimeError("disconnected"))
    with BrowserFetch(config(), factory) as fetch, pytest.raises(TransientTransportError):
        fetch(URL)
    assert page.closed


def test_source_transport_selection(tmp_path, monkeypatch):
    import innpred.sources as sources
    from innpred.config import load
    from conftest import write_profile
    profile = write_profile(tmp_path / "browser.toml", source={
        "provider": "booking_page", "url": URL,
        "search_url_template": "https://www.booking.com/searchresults.html?checkin={checkin}&checkout={checkout}&group_adults={guests}",
        "fetch_mode": "browser", "respect_robots": True,
    }, forecast={"guests": 2, "nights": 1, "start_date": "2030-06-14"})
    supplied = load(profile)
    class Transport:
        def __init__(self, cfg):
            self.config = cfg
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def __call__(self, url):
            raise AssertionError("unexpected request")
    monkeypatch.setattr(sources, "BrowserFetch", Transport)
    with sources._http_client(supplied, None) as client:
        assert isinstance(client.fetch, Transport) and client.fetch.config is supplied


def test_missing_playwright_is_actionable(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(FetchError, match="requires Playwright"):
        with BrowserFetch(config()):
            pass


@pytest.mark.skipif(os.environ.get("INNPRED_AUTHORIZED_BROWSER_TEST") != "1",
                    reason="requires independently authorized public Booking.com access")
def test_authorized_real_browser_navigation():
    # Explicit opt-in plus an operator-supplied authorized URL; never enabled in CI.
    url = os.environ.get("INNPRED_AUTHORIZED_BROWSER_URL")
    if not url:
        pytest.skip("set INNPRED_AUTHORIZED_BROWSER_URL to an authorized URL")
    cfg = config(respect_robots=True, max_requests=3)
    with BrowserFetch(cfg) as fetch:
        client = PublicHTTP(cfg, fetch)
        text, effective = client.get(url)
        assert isinstance(text, str) and effective.startswith("https://")
