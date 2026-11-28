"""Bounded public Booking.com HTTP transport; no access-control workarounds."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from collections.abc import Mapping
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import Config
from .refresh import RobotsPolicy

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
    """One response; metadata is optional for legacy injected transports.

    Redirects are previously visited document URLs, not a property identity.
    """
    text: str
    url: str | None = None
    status: int = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    redirects: tuple[str, ...] = ()
    retrieved_at: str | None = None
    size: int | None = None
    # Operator-declared evidence level, not independently verified by transport.
    live_evidence_level: str = "synthetic_only"


Fetch = Callable[[str], str | bytes | FetchResult]


class FetchError(ValueError):
    """A structured acquisition failure (also a ValueError for compatibility)."""
    code = "fetch_error"

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class TransientTransportError(FetchError):
    code = "transient_transport"


class PermanentHTTPError(FetchError):
    code = "permanent_http"


class PolicyError(FetchError):
    code = "policy_denied"


class AuthorizationError(PolicyError):
    """The operator has not attested to independent authorization."""
    code = "authorization_required"


def require_authorization(config: Config) -> None:
    """Fail closed even for injected transports; robots permission is separate."""
    if getattr(config, "authorization_confirmed", False) is not True:
        raise AuthorizationError("source.authorization_confirmed attestation is required before public document requests")


class RateLimitError(FetchError):
    code = "rate_limited"


class ChallengeError(FetchError):
    code = "challenge"


class InvalidResponseError(FetchError):
    code = "invalid_response"


class BudgetExhaustedError(FetchError):
    code = "budget_exhausted"


class ParsingError(FetchError):
    code = "parsing_failure"


def booking_url(url: str) -> str:
    """Validate an HTTPS Booking.com URL without credentials or fragments."""
    if not isinstance(url, str) or any(ord(c) <= 32 or c == "\\" for c in url):
        raise PolicyError("invalid Booking.com URL")
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname not in HOSTS or parts.port not in (None, 443)
                or parts.username is not None or parts.password is not None):
            raise PolicyError("expected a public HTTPS booking.com URL")
    except ValueError as exc:
        if isinstance(exc, FetchError):
            raise
        raise PolicyError("invalid Booking.com URL") from exc
    path = parts.path or "/"
    if (re.search(r"%(?![0-9a-fA-F]{2})", path + parts.query)
            or re.search(r"%(?:00|0[ad])", path + parts.query, re.I)
            or re.search(r"%(?:2f|5c)", path, re.I)
            or any(segment in {".", ".."} for segment in unquote(path).split("/"))):
        raise PolicyError("noncanonical URL path")
    return urlunsplit(("https", parts.hostname, path, parts.query, ""))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # The client checks scope and robots before following any redirect.


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((value for key, value in headers.items() if key.lower() == name.lower()), None)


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
        self.authorization_confirmed = getattr(config, "authorization_confirmed", False) is True
        self.live_evidence_level = getattr(config, "live_evidence_level", "synthetic_only")
        self.fetch = fetch
        self.request_count = used
        self.fetched_urls: list[str] = []
        self.wait_until = wait_until
        self.blocked = False
        self._deferred_error: RateLimitError | None = None
        self.robots: dict[str, _Robots | None] = {}
        self._robots_expiry: dict[str, float] = {}
        self.opener = build_opener(_NoRedirect()) if fetch is None else None
        self.last_result: FetchResult | None = None
        self._redirects: list[str] = []

    def _transport(self, url: str, limit: int, *, robots: bool = False) -> FetchResult:
        if self.fetch is not None:
            result = self.fetch(url)
            if isinstance(result, bytes):
                result = FetchResult(result.decode("utf-8", "replace"), size=len(result))
            elif isinstance(result, str):
                result = FetchResult(result)
            if not isinstance(result, FetchResult):
                raise InvalidResponseError("invalid fetch result")
            if (not isinstance(result.text, str) or (result.url is not None and not isinstance(result.url, str))
                    or type(result.status) is not int or not 100 <= result.status <= 599
                    or not isinstance(result.headers, Mapping)
                    or any(not isinstance(k, str) or not isinstance(v, str) for k, v in result.headers.items())
                    or not isinstance(result.redirects, (tuple, list))
                    or any(not isinstance(item, str) for item in result.redirects)
                    or (result.size is not None and (type(result.size) is not int or result.size < 0))):
                raise InvalidResponseError("invalid fetch result metadata")
            size = len(result.text.encode("utf-8"))
            if size > limit or (result.size is not None and result.size > limit):
                raise InvalidResponseError("response too large")
            return replace(result, url=result.url or url, size=result.size if result.size is not None else size,
                           retrieved_at=result.retrieved_at or datetime.now(timezone.utc).isoformat())
        request = Request(url, headers={"User-Agent": self.config.user_agent, "Accept-Encoding": "identity"})
        try:
            timeout = min(self.config.timeout_seconds, getattr(self.config, "robots_timeout_seconds", 10)) if robots else self.config.timeout_seconds
            response = self.opener.open(request, timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise InvalidResponseError("response too large")
            headers = dict(response.headers.items()) if response.headers else {}
            charset = "utf-8" if robots else response.headers.get_content_charset("utf-8")
            try:
                text = data.decode(charset, "replace")
            except LookupError as exc:
                raise InvalidResponseError("unknown response encoding") from exc
            return FetchResult(text=text, url=response.geturl() or url, status=response.status,
                               headers=headers, size=len(data), retrieved_at=datetime.now(timezone.utc).isoformat())

    def _request(self, url: str, *, interval: float, limit: int, robots: bool = False) -> tuple[str | None, str | None, str | None]:
        for attempt in range(min(self.config.retry_attempts, 8) + 1):
            if self.blocked:
                raise PolicyError("public access denied; further requests stopped")
            if self._deferred_error is not None:
                raise self._deferred_error
            if self.request_count >= self.config.max_requests:
                raise BudgetExhaustedError("request budget exhausted")
            wait = self.wait_until - time.monotonic()
            if wait > 60:
                self._deferred_error = RateLimitError("request cooldown exceeds 60 seconds; requests deferred")
                raise self._deferred_error
            if wait > 0:
                time.sleep(wait)
            self.request_count += 1
            self.fetched_urls.append(url)
            self.wait_until = time.monotonic() + interval
            try:
                result = self._transport(url, limit, robots=robots)
                # The configured level is an operator declaration, not a transport
                # inference; an injected result cannot upgrade it.
                result = replace(result, live_evidence_level=self.live_evidence_level)
                self.last_result = result
                code = result.status
                if is_challenge(result.text) or is_challenge_url(result.url or url):
                    self.blocked = True
                    raise ChallengeError("access challenge; further requests stopped", status=code)
                if code in _ACCESS_DENIED:
                    self.blocked = True
                    raise PolicyError(f"HTTP {code}; public access denied", status=code)
                if code in _REDIRECTS:
                    location = _header(result.headers, "location")
                    if not location:
                        raise InvalidResponseError(f"HTTP {code} redirect missing Location", status=code)
                    return None, location, None
                if code in _TRANSIENT:
                    retry_after = _retry_after(_header(result.headers, "retry-after"))
                    self.wait_until = max(self.wait_until, time.monotonic() + retry_after)
                    if attempt >= min(self.config.retry_attempts, 8):
                        if code == 429:
                            self.blocked = True
                            raise RateLimitError("HTTP 429; further requests stopped", status=code)
                        raise TransientTransportError(f"HTTP {code}", status=code)
                elif not 200 <= code < 300:
                    raise PermanentHTTPError(f"HTTP {code}", status=code)
                else:
                    content_type = _header(result.headers, "content-type")
                    if content_type:
                        media_type = content_type.split(";", 1)[0].strip().lower()
                        allowed = {"text/plain"} if robots else {"text/html", "application/xhtml+xml"}
                        if media_type not in allowed:
                            raise InvalidResponseError(f"unexpected content type: {media_type}")
                    return result.text, None, result.url
            except (PolicyError, ChallengeError):
                self.blocked = True
                raise
            except TransientTransportError:
                if attempt >= min(self.config.retry_attempts, 8):
                    raise
            except FetchError:
                raise
            except (OSError, HTTPException) as exc:
                if attempt >= min(self.config.retry_attempts, 8):
                    raise TransientTransportError(f"network request failed: {exc}") from exc
            self.wait_until = max(self.wait_until, time.monotonic() + min(8, 2 ** attempt))
        raise TransientTransportError("request retries exhausted")

    def _rules(self, url: str) -> _Robots | None:
        if not self.config.respect_robots:
            return None
        host = urlsplit(url).netloc
        if host in self.robots and time.monotonic() >= self._robots_expiry.get(host, 0):
            del self.robots[host]
        if host not in self.robots:
            robots_url = f"https://{host}/robots.txt"
            try:
                max_redirects = min(5, getattr(self.config, "robots_max_redirects", 3))
                limit = min(512_000, getattr(self.config, "robots_max_bytes", 512_000))
                for _ in range(max_redirects + 1):
                    text, location, effective = self._request(robots_url, interval=self.config.request_delay_seconds,
                                                              limit=limit, robots=True)
                    if location is None:
                        if booking_url(effective or robots_url) != robots_url:
                            raise PolicyError("unverified robots.txt redirect")
                        rules = RobotsPolicy(text, self.config.user_agent)
                        # Crawl-delay also applies between the robots fetch and the first page.
                        if rules.delay > 60:
                            raise PolicyError("robots.txt crawl-delay exceeds 60 seconds")
                        self.wait_until = max(self.wait_until, time.monotonic() + rules.delay)
                        self.robots[host] = rules
                        self._robots_expiry[host] = time.monotonic() + min(86400, getattr(self.config, "robots_cache_seconds", 21600))
                        break
                    robots_url = booking_url(urljoin(robots_url, location))
                else:
                    raise PolicyError("too many robots.txt redirects")
            except FetchError as exc:
                self.robots[host] = None
                self._robots_expiry[host] = float("inf")
                if isinstance(exc, (ChallengeError, RateLimitError, BudgetExhaustedError)):
                    raise
                raise PolicyError(f"robots.txt unavailable or invalid: {exc}") from exc
            except (OSError, ValueError) as exc:
                self.robots[host] = None
                self._robots_expiry[host] = float("inf")
                raise PolicyError(f"robots.txt unavailable or invalid: {exc}") from exc
        rules = self.robots[host]
        if rules is None:
            raise PolicyError("robots.txt not verified; public request denied")
        return rules

    def get(self, url: str) -> tuple[str, str]:
        """Return HTML and its effective URL, checking every redirect hop."""
        url = booking_url(url)
        require_authorization(self.config)
        if self.blocked:
            raise PolicyError("public access denied; further requests stopped")
        if self._deferred_error is not None:
            raise self._deferred_error
        self.last_result = None
        self._redirects = []
        for _ in range(5):
            if urlsplit(url).path.rstrip("/").casefold() in _LOGIN_PATHS:
                self.blocked = True
                raise PolicyError("sign-in required; public requests stopped")
            rules = self._rules(url)
            if rules and not rules.permits(url):
                raise PolicyError("URL disallowed by robots.txt")
            delay = max(self.config.request_delay_seconds, rules.delay if rules else 0)
            text, location, effective = self._request(url, interval=delay, limit=4_000_000)
            if location is None:
                if effective is not None:
                    try:
                        effective = booking_url(effective)
                    except FetchError as exc:
                        self.blocked = True
                        raise PolicyError("browser redirect outside allowed Booking.com hosts") from exc
                    if urlsplit(effective).path.rstrip("/").casefold() in _LOGIN_PATHS:
                        self.blocked = True
                        raise PolicyError("sign-in required; public requests stopped")
                    result = self.last_result
                    for hop in tuple(result.redirects if result else ()) + ((effective,) if effective != url else ()):
                        try:
                            hop = booking_url(hop)
                        except FetchError:
                            self.blocked = True
                            raise
                        if urlsplit(hop).path.rstrip("/").casefold() in _LOGIN_PATHS or is_challenge_url(hop):
                            self.blocked = True
                            raise PolicyError("redirect to restricted page; public requests stopped")
                        rules = self._rules(hop)
                        if rules and not rules.permits(hop):
                            raise PolicyError("redirect URL disallowed by robots.txt")
                    self.last_result = result
                if self.last_result:
                    self.last_result = replace(self.last_result, url=effective or url,
                                               redirects=tuple(self._redirects) + tuple(self.last_result.redirects))
                return text, effective or url
            self._redirects.append(url)
            try:
                url = booking_url(urljoin(url, location))
            except FetchError:
                self.blocked = True
                raise
        raise InvalidResponseError("too many redirects")