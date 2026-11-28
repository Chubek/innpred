"""Bounded public Booking.com HTTP transport; no access-control workarounds."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import Config

HOSTS = {"booking.com", "www.booking.com"}
_REDIRECTS = {301, 302, 303, 307, 308}
_TRANSIENT = {429, 500, 502, 503, 504}
_ACCESS_DENIED = {401, 403, 407, 451}
_CHALLENGE = re.compile(
    r"<title[^>]*>\s*(?:access denied|just a moment|captcha|security check)\b|"
    r"<form\b[^>]*(?:captcha|challenge-form)|"
    r"\bAwsWafIntegration\b|\bawsWafCookieDomainList\b|\breportChallengeError\b|"
    r"\bchallenge-container\b|/__challenge_[^\"']*challenge\.js|"
    r"verify that you(?:'|&#39;|’)?re not a robot|"
    r"verify that you are not a robot|"
    r"javascript is disabled[^<]*(?:verify|robot|challenge)",
    re.I,
)
_LOGIN_PATHS = {"/login", "/signin", "/sign-in", "/account/sign-in"}


def is_challenge(text: str) -> bool:
    """Return True for a known access-challenge or CAPTCHA response body."""
    return bool(_CHALLENGE.search(text))


def is_challenge_url(url: str) -> bool:
    """Detect common WAF challenge addresses without trying to solve them."""
    parts = urlsplit(url)
    path, query = parts.path.casefold(), parts.query.casefold()
    return "__challenge_" in path or "challenge.js" in path or "chal_t=" in query


@dataclass(frozen=True)
class FetchResult:
    """Transport result with an optional effective URL after browser redirects."""
    text: str
    url: str | None = None


Fetch = Callable[[str], str | bytes | FetchResult]


class FetchError(ValueError):
    """An unavailable, forbidden or over-budget public request."""


def booking_url(url: str) -> str:
    """Validate an HTTPS Booking.com URL without credentials or fragments."""
    if not isinstance(url, str) or any(ord(c) <= 32 or c == "\\" for c in url):
        raise FetchError("invalid Booking.com URL")
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in HOSTS or parts.port not in (None, 443)
            or parts.username is not None or parts.password is not None):
        raise FetchError("expected a public HTTPS booking.com URL")
    path = parts.path or "/"
    if (re.search(r"%(?:2f|5c)", path, re.I) or any(segment in {".", ".."} for segment in unquote(path).split("/"))):
        raise FetchError("noncanonical URL path")
    return urlunsplit(("https", parts.hostname, path, parts.query, ""))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # The client checks scope and robots before following any redirect.


def _robots_text(value: str) -> str:
    """Normalize URI octets while preserving percent-encoded reserved characters."""
    def replace(match: re.Match[str]) -> str:
        char = chr(int(match[0][1:], 16))
        if char.isascii() and (char.isalnum() or char in "-._~"):
            return char
        return match[0].upper()
    return re.sub(r"%[a-fA-F0-9]{2}", replace, quote(value, safe="!$&'()*+,;=:/?@[]%"))


class _Robots:
    """Collect rules in the most specific matching user-agent group(s)."""

    def __init__(self, text: str, user_agent: str):
        groups: list[tuple[list[str], list[tuple[str, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[str, str]] = []
        recognized = False
        for line in text.removeprefix("\ufeff").splitlines():
            name, sep, value = line.split("#", 1)[0].partition(":")
            name, value = name.strip().lower(), value.strip()
            if not sep:
                continue
            if name == "user-agent" and value:
                recognized = True
                if rules:
                    groups.append((agents, rules))
                    agents, rules = [], []
                agents.append(value.lower())
            elif name in ("allow", "disallow", "crawl-delay") and agents:
                rules.append((name, value))
            elif name == "sitemap" and value:
                recognized = True
        if agents:
            groups.append((agents, rules))
        if (not recognized and any(line.split("#", 1)[0].strip() for line in text.splitlines())) or "\ufffd" in text:
            raise FetchError("invalid robots.txt")
        token = user_agent.split()[0].split("/", 1)[0].lower()
        self.delay = 0.0
        self.rules: list[tuple[int, bool, tuple[str, ...], bool]] = []
        best = -1
        for names, entries in groups:
            score = max((0 if agent == "*" else len(agent) for agent in names
                         if agent == "*" or agent == token), default=-1)
            if score < 0 or score < best:
                continue
            if score > best:
                self.delay = 0.0
                self.rules.clear()
                best = score
            for kind, value in entries:
                if kind == "crawl-delay":
                    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                        self.delay = max(self.delay, float(value))
                    else:
                        raise FetchError("invalid robots.txt crawl-delay")
                elif value:
                    if not value.startswith("/") or len(value) > 2048:
                        raise FetchError("invalid robots.txt path rule")
                    end = value.endswith("$")
                    pattern = _robots_text(value[:-1] if end else value)
                    # Count URL octets excluding the wildcard and end-anchor operators.
                    length = len(re.sub(r"%[0-9A-F]{2}", "x", pattern.replace("*", "")))
                    self.rules.append((length, kind == "allow", tuple(re.split(r"\*+", pattern)), end))
        self.rules.sort(reverse=True)

    def permits(self, url: str) -> bool:
        parts = urlsplit(url)
        path = _robots_text(parts.path + ("?" + parts.query if parts.query else ""))
        for _, allow, pieces, anchored in self.rules:
            prefix, *rest = pieces
            if not path.startswith(prefix):
                continue
            if not rest:
                if not anchored or path == prefix:
                    return allow
                continue
            position, end = len(prefix), len(path)
            if anchored:
                suffix = rest.pop()
                if not path.endswith(suffix):
                    continue
                end -= len(suffix)
                if end < position:
                    continue
            for piece in rest:
                index = path.find(piece, position, end)
                if index == -1:
                    break
                position = index + len(piece)
            else:
                return allow
        return True


def _retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        if value.isdecimal():
            return float(value)
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
    except (OverflowError, TypeError, ValueError):
        return 0.0


class PublicHTTP:
    """Enforce a request budget including robots, redirects and retries.

    An injected fetch(url) substitutes only the transport, not the policy.
    """

    def __init__(self, config: Config, fetch: Fetch | None = None, *, used: int = 0, wait_until: float = 0.0):
        self.config = config
        self.fetch = fetch
        self.request_count = used
        self.fetched_urls: list[str] = []
        self.wait_until = wait_until
        self.blocked = False
        self.robots: dict[str, _Robots | None] = {}
        self.opener = build_opener(_NoRedirect()) if fetch is None else None

    def _transport(self, url: str, limit: int) -> tuple[str, str | None]:
        if self.fetch is not None:
            result = self.fetch(url)
            effective: str | None = None
            if isinstance(result, FetchResult):
                text, effective = result.text, result.url
                if effective is not None and not isinstance(effective, str):
                    raise FetchError("invalid effective URL")
            elif isinstance(result, bytes):
                text = result.decode("utf-8", "replace")
            elif isinstance(result, str):
                text = result
            else:
                raise FetchError("invalid fetch result")
            if not isinstance(text, str) or len(text.encode("utf-8")) > limit:
                raise FetchError("invalid or oversized response")
            return text, effective
        request = Request(url, headers={"User-Agent": self.config.user_agent, "Accept-Encoding": "identity"})
        with self.opener.open(request, timeout=self.config.timeout_seconds) as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise FetchError("response too large")
            charset = "utf-8" if limit == 512_000 else response.headers.get_content_charset("utf-8")
            try:
                return data.decode(charset, "replace"), None
            except LookupError as exc:
                raise FetchError("unknown response encoding") from exc

    def _request(self, url: str, *, interval: float, limit: int) -> tuple[str | None, str | None, str | None]:
        for attempt in range(self.config.retry_attempts + 1):
            if self.blocked:
                raise FetchError("public access denied; further requests stopped")
            if self.request_count >= self.config.max_requests:
                raise FetchError("request budget exhausted")
            wait = self.wait_until - time.monotonic()
            if wait > 60:
                raise FetchError("request cooldown exceeds 60 seconds; requests deferred")
            if wait > 0:
                time.sleep(wait)
            self.request_count += 1
            self.fetched_urls.append(url)
            self.wait_until = time.monotonic() + interval
            try:
                text, effective = self._transport(url, limit)
                if is_challenge(text):
                    self.blocked = True
                    raise FetchError("access challenge; further requests stopped")
                if effective and is_challenge_url(effective):
                    self.blocked = True
                    raise FetchError("access challenge; further requests stopped")
                return text, None, effective
            except HTTPError as exc:
                code, headers = exc.code, exc.headers or {}
                exc.close()
                location = headers.get("Location")
                if code in _REDIRECTS and location:
                    return None, location, None
                if code in _ACCESS_DENIED:
                    self.blocked = True
                if code in _TRANSIENT:
                    self.wait_until = max(self.wait_until, time.monotonic() + _retry_after(headers.get("Retry-After")))
                if code not in _TRANSIENT or attempt == self.config.retry_attempts:
                    if code == 429:
                        self.blocked = True
                    raise FetchError(f"HTTP {code}") from exc
            except FetchError as exc:
                if "access challenge" in str(exc).lower() or "outside allowed" in str(exc).lower():
                    self.blocked = True
                raise
            except (OSError, HTTPException) as exc:
                if attempt == self.config.retry_attempts:
                    raise FetchError(f"network request failed: {exc}") from exc
            self.wait_until = max(self.wait_until, time.monotonic() + min(8, 2 ** attempt))
        raise FetchError("request retries exhausted")

    def _rules(self, url: str) -> _Robots | None:
        if not self.config.respect_robots:
            return None
        host = urlsplit(url).netloc
        if host not in self.robots:
            robots_url = f"https://{host}/robots.txt"
            try:
                for _ in range(5):
                    text, location, _ = self._request(robots_url, interval=self.config.request_delay_seconds, limit=512_000)
                    if location is None:
                        rules = _Robots(text, self.config.user_agent)
                        # Crawl-delay also applies between the robots fetch and the first page.
                        if rules.delay > 60:
                            raise FetchError("robots.txt crawl-delay exceeds 60 seconds")
                        self.wait_until = max(self.wait_until, time.monotonic() + rules.delay)
                        self.robots[host] = rules
                        break
                    robots_url = booking_url(urljoin(robots_url, location))
                else:
                    raise FetchError("too many robots.txt redirects")
            except (OSError, ValueError) as exc:
                self.robots[host] = None
                raise FetchError(f"robots.txt unavailable or invalid: {exc}") from exc
        rules = self.robots[host]
        if rules is None:
            raise FetchError("robots.txt not verified; public request denied")
        return rules

    def get(self, url: str) -> tuple[str, str]:
        """Return HTML and its effective URL, checking every redirect hop."""
        url = booking_url(url)
        for _ in range(5):
            if urlsplit(url).path.rstrip("/").casefold() in _LOGIN_PATHS:
                self.blocked = True
                raise FetchError("sign-in required; public requests stopped")
            rules = self._rules(url)
            if rules and not rules.permits(url):
                raise FetchError("URL disallowed by robots.txt")
            delay = max(self.config.request_delay_seconds, rules.delay if rules else 0)
            text, location, effective = self._request(url, interval=delay, limit=4_000_000)
            if location is None:
                if effective is not None:
                    try:
                        effective = booking_url(effective)
                    except FetchError as exc:
                        self.blocked = True
                        raise FetchError("browser redirect outside allowed Booking.com hosts") from exc
                    if urlsplit(effective).path.rstrip("/").casefold() in _LOGIN_PATHS:
                        self.blocked = True
                        raise FetchError("sign-in required; public requests stopped")
                return text, effective or url
            url = booking_url(urljoin(url, location))
        raise FetchError("too many redirects")