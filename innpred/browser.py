"""Optional Playwright transport for authorized, JavaScript-rendered public pages.

This is an alternative to the stdlib urllib transport. It is not a WAF/CAPTCHA
solver: challenge responses, challenge URLs and sign-in redirects are rejected.
Robots checks and request/rate-limit budgets remain enforced by PublicHTTP.
"""
from __future__ import annotations

import urllib.request
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from .config import Config
from .http import FetchError, FetchResult, booking_url, is_challenge, is_challenge_url

_PLAYWRIGHT_HINT = (
    "embedded browser transport requires Playwright: "
    "pip install -e '.[browser]' && playwright install chromium"
)


class BrowserFetch:
    """Callable transport returning FetchResult(text, effective_url)."""

    def __init__(self, config: Config, playwright_factory: Callable[[], Any] | None = None):
        self.config = config
        self._factory = playwright_factory
        self._manager: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None

    def __enter__(self) -> "BrowserFetch":
        factory = self._factory
        if factory is None:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise FetchError(_PLAYWRIGHT_HINT) from exc
            factory = sync_playwright
        try:
            self._manager = factory()
            self._playwright = self._manager.start()
            self._browser = self._playwright.chromium.launch(headless=True)
            self._context = self._browser.new_context(
                user_agent=self.config.user_agent,
                locale="en-US",
                viewport={"width": 1280, "height": 800},
            )
        except Exception as exc:
            self.close()
            raise FetchError(f"embedded browser could not start ({_PLAYWRIGHT_HINT}): {exc}") from exc
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        for resource in (self._context, self._browser, self._playwright):
            if resource is None:
                continue
            try:
                resource.close() if hasattr(resource, "close") else resource.stop()
            except Exception:
                pass
        self._context = self._browser = self._playwright = self._manager = None

    def _robots(self, url: str) -> FetchResult:
        """Read robots.txt as raw text; robots parsing must not see browser HTML."""
        request = Request(url, headers={"User-Agent": self.config.user_agent, "Accept-Encoding": "identity"})
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                final = response.geturl()
                booking_url(final)
                text = response.read(512_001).decode("utf-8", "replace")
        except HTTPError as exc:
            raise FetchError(f"robots.txt HTTP {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise FetchError(f"robots.txt unavailable: {exc}") from exc
        if is_challenge(text) or is_challenge_url(final):
            raise FetchError("access challenge; further requests stopped")
        return FetchResult(text=text, url=final)

    def __call__(self, url: str) -> FetchResult:
        if urlsplit(url).path.rstrip("/").casefold() == "/robots.txt":
            return self._robots(url)
        if self._context is None:
            raise FetchError("embedded browser is not started")
        page = self._context.new_page()
        challenged: list[str] = []

        def inspect(response: Any) -> None:
            request = getattr(response, "request", None)
            if getattr(request, "resource_type", "document") != "document":
                return
            try:
                body = response.text()
            except Exception:
                return
            if is_challenge(body):
                challenged.append("challenge response")

        try:
            if hasattr(page, "on"):
                page.on("response", inspect)
            response = page.goto(
                url,
                wait_until=self.config.browser_wait_until,
                timeout=int(self.config.timeout_seconds * 1000),
            )
            if response is None:
                raise FetchError("browser navigation produced no response")
            if response.status >= 400:
                raise FetchError(f"browser navigation HTTP {response.status}")
            content = page.content()
            effective = page.url
            if (challenged or is_challenge(content) or is_challenge_url(effective)
                    or is_challenge_url(url)):
                raise FetchError("access challenge; further requests stopped")
            return FetchResult(text=content, url=effective)
        except FetchError:
            raise
        except Exception as exc:
            raise FetchError(f"browser fetch failed: {exc}") from exc
        finally:
            try:
                page.close()
            except Exception:
                pass
