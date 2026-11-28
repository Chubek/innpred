"""Optional Playwright transport and browser redirect policy."""
from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest

import innpred.browser as browser_module
import innpred.sources as sources_module
from innpred.browser import BrowserFetch
from innpred.config import load
from innpred.http import FetchError, FetchResult, PublicHTTP

from conftest import write_profile


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        user_agent="InnPRED-test/1.0",
        timeout_seconds=2.0,
        browser_wait_until="domcontentloaded",
        respect_robots=False,
        request_delay_seconds=0.0,
        retry_attempts=0,
        max_requests=10,
    )


class _FakeResponse:
    def __init__(self, body: str, status: int = 200):
        self._body = body
        self.status = status

    def text(self) -> str:
        return self._body


class _FakePage:
    def __init__(self, body: str, effective: str):
        self._body = body
        self._response_handler: Any = None
        self.url = effective

    def on(self, event: str, handler: Any) -> None:
        if event == "response":
            self._response_handler = handler

    def goto(self, url: str, *, wait_until: str, timeout: int) -> _FakeResponse:
        response = _FakeResponse(self._body)
        if self._response_handler is not None:
            self._response_handler(response)
        return response

    def content(self) -> str:
        return self._body

    def close(self) -> None:
        return None


class _FakeContext:
    def __init__(self, body: str, effective: str):
        self._body = body
        self._effective = effective

    def new_page(self) -> _FakePage:
        return _FakePage(self._body, self._effective)

    def close(self) -> None:
        return None


class _FakeBrowser:
    def __init__(self, body: str, effective: str):
        self._body = body
        self._effective = effective

    def new_context(self, **kwargs: object) -> _FakeContext:
        return _FakeContext(self._body, self._effective)

    def close(self) -> None:
        return None


class _FakeChromium:
    def __init__(self, body: str, effective: str):
        self._body = body
        self._effective = effective

    def launch(self, **kwargs: object) -> _FakeBrowser:
        return _FakeBrowser(self._body, self._effective)


class _FakePlaywright:
    def __init__(self, body: str, effective: str):
        self.chromium = _FakeChromium(body, effective)

    def stop(self) -> None:
        return None


class _FakeManager:
    def __init__(self, body: str, effective: str):
        self._body = body
        self._effective = effective

    def start(self) -> _FakePlaywright:
        return _FakePlaywright(self._body, self._effective)


def _factory(body: str, effective: str):
    return lambda: _FakeManager(body, effective)


def test_browser_fetch_returns_rendered_html_and_effective_url():
    body = '<html><script type="application/ld+json">{"@type":"Hotel"}</script></html>'
    effective = "https://www.booking.com/hotel/us/near.html"
    with BrowserFetch(_config(), playwright_factory=_factory(body, effective)) as fetch:
        result = fetch("https://www.booking.com/hotel/us/own.html")
    assert isinstance(result, FetchResult)
    assert "Hotel" in result.text
    assert result.url == effective


def test_browser_fetch_stops_on_waf_challenge_response():
    challenge = (
        "<html><head><script>window.awsWafCookieDomainList=['booking.com'];</script>"
        '<script src="https://www.booking.com/__challenge_x/challenge.js"></script></head>'
        '<body><div id="challenge-container"></div></body></html>'
    )
    with BrowserFetch(_config(), playwright_factory=_factory(challenge, "https://www.booking.com/hotel/us/own.html")) as fetch:
        with pytest.raises(FetchError, match="access challenge"):
            fetch("https://www.booking.com/hotel/us/own.html")


def test_browser_fetch_reads_robots_as_raw_text(monkeypatch: pytest.MonkeyPatch):
    class FakeURLResponse:
        def __init__(self) -> None:
            self._body = b"User-agent: *\nAllow: /\nCrawl-delay: 0\n"

        def __enter__(self) -> "FakeURLResponse":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def geturl(self) -> str:
            return "https://www.booking.com/robots.txt"

        def read(self, limit: int) -> bytes:
            return self._body[:limit]

    monkeypatch.setattr(browser_module.urllib.request, "urlopen",
                        lambda request, timeout=None: FakeURLResponse())
    with BrowserFetch(_config(), playwright_factory=_factory("<html></html>", "https://www.booking.com/")) as fetch:
        result = fetch("https://www.booking.com/robots.txt")
    assert result.text.startswith("User-agent: *")
    assert result.url == "https://www.booking.com/robots.txt"


def test_browser_fetch_missing_playwright_is_actionable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(FetchError, match="requires Playwright"):
        with BrowserFetch(_config()):
            pass


def test_public_http_accepts_fetch_result_effective_url():
    html = "<html>ok</html>"
    effective = "https://www.booking.com/hotel/us/near.html"
    client = PublicHTTP(_config(), lambda url: FetchResult(html, effective))
    text, final = client.get("https://www.booking.com/hotel/us/own.html")
    assert text == html
    assert final == effective


def test_sources_selects_browser_transport_when_configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    profile = write_profile(
        tmp_path / "browser.toml",
        source={
            "provider": "booking_page",
            "url": "https://www.booking.com/hotel/us/own.html",
            "search_url_template": (
                "https://www.booking.com/searchresults.html?ss=Test&checkin={checkin}"
                "&checkout={checkout}&group_adults={guests}&offset={offset}"
            ),
            "search_pages": 1,
            "property_type": "Hotel",
            "latitude": 40.73,
            "longitude": -73.99,
            "currency": "USD",
            "fetch_mode": "browser",
            "respect_robots": True,
        },
        forecast={"guests": 2, "nights": 1, "start_date": "2030-06-14"},
    )
    config = load(profile)

    class FakeBrowserTransport:
        def __init__(self, supplied: object) -> None:
            self.supplied = supplied

        def __enter__(self) -> "FakeBrowserTransport":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def __call__(self, url: str) -> FetchResult:
            raise AssertionError(f"transport should not be used by this test: {url}")

    monkeypatch.setattr(sources_module, "BrowserFetch", FakeBrowserTransport)
    with sources_module._http_client(config, None) as client:
        assert isinstance(client.fetch, FakeBrowserTransport)
        assert client.fetch.supplied is config
