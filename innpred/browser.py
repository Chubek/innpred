"""Optional, conservatively bounded Playwright transport for authorized pages.

Redirects are returned unfollowed to PublicHTTP, which checks each target's
robots policy and budget.  By default only the initial document reaches the
network; ``source.browser_allow_scripts = true`` additionally permits bounded
first-party scripts, styles, fonts and same-host data requests so that pages
requiring them can render.  Third-party, media, extra document and challenge
requests remain blocked.  This is a bandwidth/policy restriction, never a
challenge bypass.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .config import Config
from .http import (
    HOSTS, BudgetExhaustedError, ChallengeError, FetchError, FetchResult,
    InvalidResponseError, PolicyError, TransientTransportError, _NoRedirect,
    booking_url, is_challenge, is_challenge_url, require_authorization,
)

_PLAYWRIGHT_HINT = (
    "embedded browser transport requires Playwright: "
    "pip install -e '.[browser]' && playwright install chromium"
)
_REDIRECTS = {301, 302, 303, 307, 308}
_LOGIN_PATHS = {"/login", "/signin", "/sign-in", "/account/sign-in"}
# Subordinate resources that may be needed to render public page metadata.
_RENDER_RESOURCES = frozenset({"script", "stylesheet", "font", "xhr", "fetch"})
# Readiness is evidence that a representation is present, not extraction success.
_READY = (
    'script[type="application/ld+json"], [data-testid="property-card"], '
    '[data-testid="property-details"], [data-testid="availability-table"], '
    '[itemtype*="schema.org"], [data-testid="no-results"]'
)


class BrowserFetch:
    """Callable transport; one allowed document request per invocation.

    ``network_attempts`` and ``blocked_resources`` describe the most recent
    browser navigation, including attempts blocked before transmission.
    """

    def __init__(self, config: Config, playwright_factory: Callable[[], Any] | None = None):
        self.config = config
        self._factory = playwright_factory
        self._manager: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._pages: list[Any] = []
        self.network_attempts = 0
        self.blocked_resources = 0
        self.allowed_subresources = 0
        self._document_url: str | None = None
        self.readiness = "not_started"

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
                service_workers="block",
            )
        except BaseException as exc:
            self.close()
            if not isinstance(exc, Exception):
                raise
            raise FetchError(f"embedded browser could not start ({_PLAYWRIGHT_HINT}): {exc}") from exc
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        pages, self._pages = self._pages, []
        resources = [*pages, self._context, self._browser, self._playwright]
        self._context = self._browser = self._playwright = self._manager = None
        for resource in resources:
            if resource is None:
                continue
            try:
                resource.close() if hasattr(resource, "close") else resource.stop()
            except BaseException:
                # Cleanup must continue even if one resource fails or is cancelled.
                pass

    def _robots(self, url: str) -> FetchResult:
        """Return raw, non-followed robots responses for PublicHTTP policy handling."""
        request = Request(url, headers={"User-Agent": self.config.user_agent, "Accept-Encoding": "identity"})
        try:
            try:
                response = build_opener(_NoRedirect()).open(
                    request, timeout=min(self.config.timeout_seconds,
                                         getattr(self.config, "robots_timeout_seconds", 10.0)))
            except HTTPError as exc:
                response = exc
            with response:
                limit = min(512_000, getattr(self.config, "robots_max_bytes", 512_000))
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise InvalidResponseError("robots.txt response too large")
                final = booking_url(response.geturl() or url)
                if final != booking_url(url):
                    raise PolicyError("unverified robots.txt redirect")
                text = data.decode("utf-8", "replace")
                headers = dict(response.headers.items()) if response.headers else {}
                status = response.status
        except FetchError:
            raise
        except (OSError, URLError) as exc:
            raise TransientTransportError(f"robots.txt unavailable: {exc}") from exc
        if is_challenge(text) or is_challenge_url(final):
            raise ChallengeError("access challenge; further requests stopped", status=status)
        return FetchResult(text=text, url=final, status=status, headers=headers,
                           size=len(data), retrieved_at=datetime.now(timezone.utc).isoformat())

    def __call__(self, url: str) -> FetchResult:
        url = booking_url(url)
        if is_challenge_url(url):
            raise ChallengeError("access challenge; further requests stopped")
        if urlsplit(url).path.rstrip("/").casefold() in _LOGIN_PATHS:
            raise PolicyError("sign-in required; public requests stopped")
        if urlsplit(url).path.rstrip("/").casefold() == "/robots.txt":
            return self._robots(url)
        require_authorization(self.config)
        if self._context is None:
            raise FetchError("embedded browser is not started")
        return self._navigate(url)

    def _allow_subresource(self, request: Any) -> bool:
        """Opt-in first-party rendering resources; never a navigation or challenge."""
        if not getattr(self.config, "browser_allow_scripts", False):
            return False
        if request.resource_type not in _RENDER_RESOURCES or request.method.upper() != "GET":
            return False
        try:
            checked = booking_url(request.url)
        except (FetchError, ValueError):
            return False
        try:
            target, document = urlsplit(checked), urlsplit(self._document_url or "")
        except ValueError:
            return False
        return (target.hostname in HOSTS and target.hostname == document.hostname
                and target.path.rstrip("/").casefold() not in _LOGIN_PATHS
                and not is_challenge_url(checked))

    def _navigate(self, url: str) -> FetchResult:
        self.network_attempts = self.blocked_resources = self.allowed_subresources = 0
        self._document_url = url
        self.readiness = "not_started"
        max_attempts = getattr(self.config, "browser_max_requests", 30)
        timeout = min(self.config.timeout_seconds, getattr(self.config, "browser_timeout_seconds", 15.0))
        deadline = time.monotonic() + timeout
        page = self._context.new_page()
        self._pages.append(page)
        state: dict[str, Any] = {"sent": False, "error": None, "redirect": None}

        def route_request(route: Any, request: Any) -> None:
            self.network_attempts += 1
            if self.network_attempts > max_attempts:
                state["error"] = BudgetExhaustedError("browser request-attempt budget exhausted")
                route.abort()
                return
            if is_challenge_url(request.url):
                state["error"] = ChallengeError("access challenge; further requests stopped")
                route.abort()
                return
            if request.resource_type != "document" or not request.is_navigation_request():
                if self._allow_subresource(request):
                    self.allowed_subresources += 1
                    route.continue_()
                else:
                    self.blocked_resources += 1
                    route.abort()
                return
            # Chromium must not follow any redirect or perform a second navigation.
            if state["sent"] or request.url != url or request.method.upper() != "GET":
                self.blocked_resources += 1
                if state["redirect"] is None:
                    state["error"] = PolicyError("unexpected browser document navigation blocked")
                route.abort()
                return
            state["sent"] = True
            route.continue_()

        def inspect(response: Any) -> None:
            request = response.request
            if is_challenge_url(request.url):
                state["error"] = ChallengeError("access challenge; further requests stopped")
                return
            if request.resource_type != "document" or not request.is_navigation_request():
                return
            if request.url != url:
                return
            status = response.status
            if status in _REDIRECTS:
                state["redirect"] = response
            # Challenge response bodies are examined after goto, not in this event
            # callback: response.text() here can stall Playwright's network loop.

        try:
            page.route("**/*", route_request)
            page.on("response", inspect)
            response = None
            try:
                response = page.goto(url, wait_until=self.config.browser_wait_until,
                                     timeout=max(1, int((deadline - time.monotonic()) * 1000)))
            except Exception as exc:
                if state["error"] is not None:
                    raise state["error"]
                if state["redirect"] is None:
                    raise TransientTransportError(f"browser navigation failed: {exc}") from exc
            if state["error"] is not None:
                raise state["error"]
            response = state["redirect"] or response
            if response is None or not state["sent"]:
                raise InvalidResponseError("browser navigation produced no document response")
            status = response.status
            headers = dict(response.all_headers())
            try:
                response_body = response.text() if status in _REDIRECTS or not 200 <= status < 300 else ""
            except Exception:
                response_body = ""
            if is_challenge(response_body):
                raise ChallengeError("access challenge; further requests stopped", status=status)
            if status in _REDIRECTS:
                location = next((v for k, v in headers.items() if k.lower() == "location"), "")
                if is_challenge_url(location):
                    raise ChallengeError("access challenge; further requests stopped", status=status)
                return FetchResult(text="", url=url, status=status, headers=headers, size=0,
                                   retrieved_at=datetime.now(timezone.utc).isoformat(),
                                   live_evidence_level=getattr(self.config, "live_evidence_level", "synthetic_only"))
            effective = booking_url(page.url)
            if effective != url:
                raise PolicyError("browser navigation escaped the checked document URL")
            if not 200 <= status < 300:
                # Preserve status and headers for PublicHTTP's common classification.
                return FetchResult(text=response_body, url=effective, status=status, headers=headers,
                                   size=len(response_body.encode("utf-8")),
                                   retrieved_at=datetime.now(timezone.utc).isoformat(),
                                   live_evidence_level=getattr(self.config, "live_evidence_level", "synthetic_only"))
            content = page.content()
            if len(content.encode("utf-8")) > 4_000_000:
                raise InvalidResponseError("browser response too large")
            if is_challenge(content):
                raise ChallengeError("access challenge; further requests stopped", status=status)
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining > 0:
                try:
                    page.wait_for_selector(_READY, state="attached", timeout=remaining)
                    self.readiness = "recognized"
                except Exception as exc:
                    # Timeout means unsupported/partial page, not a fabricated result.
                    if "timeout" not in type(exc).__name__.lower():
                        raise TransientTransportError(f"browser readiness failed: {exc}") from exc
                    self.readiness = "timeout"
            else:
                self.readiness = "timeout"
            if state["error"] is not None:
                raise state["error"]
            if booking_url(page.url) != url:
                raise PolicyError("browser navigation escaped the checked document URL")
            content = page.content()
            if len(content.encode("utf-8")) > 4_000_000:
                raise InvalidResponseError("browser response too large")
            if is_challenge(content) or is_challenge_url(page.url):
                raise ChallengeError("access challenge; further requests stopped", status=status)
            return FetchResult(text=content, url=effective, status=status, headers=headers,
                               size=len(content.encode("utf-8")),
                               retrieved_at=datetime.now(timezone.utc).isoformat(),
                               live_evidence_level=getattr(self.config, "live_evidence_level", "synthetic_only"))
        except FetchError:
            raise
        except Exception as exc:
            raise TransientTransportError(f"browser fetch failed: {exc}") from exc
        finally:
            if page in self._pages:
                self._pages.remove(page)
                try:
                    page.close()
                except BaseException:
                    pass
