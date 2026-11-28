"""Offline regression tests for transport policy and response equivalence."""
from datetime import datetime, timezone, timedelta
from email.message import Message
from email.utils import format_datetime
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from innpred.http import (
    AuthorizationError, BudgetExhaustedError, ChallengeError, FetchResult, InvalidResponseError,
    PermanentHTTPError, PolicyError, PublicHTTP, RateLimitError,
    TransientTransportError, booking_url,
)

URL = "https://www.booking.com/hotel/us/example.html"


def config(**kwargs):
    values = dict(user_agent="innpred-test/1", timeout_seconds=1, respect_robots=False,
                  request_delay_seconds=0, retry_attempts=0, max_requests=10,
                  authorization_confirmed=True, live_evidence_level="synthetic_only")
    values.update(kwargs)
    return SimpleNamespace(**values)


def test_attestation_is_required_before_any_request():
    calls = []
    client = PublicHTTP(config(authorization_confirmed=False, respect_robots=True),
                        lambda url: calls.append(url) or "ok")
    with pytest.raises(AuthorizationError, match="source.authorization_confirmed") as caught:
        client.get(URL)
    assert caught.value.code == "authorization_required"
    assert calls == [] and client.request_count == 0 and client.last_result is None


@pytest.mark.parametrize("level", ["synthetic_only", "authorized_capture", "live_verified"])
def test_evidence_is_the_configured_declaration_not_the_transport_claim(level):
    client = PublicHTTP(config(live_evidence_level=level),
                        lambda url: FetchResult("ok", live_evidence_level="live_verified"))
    assert client.get(URL) == ("ok", URL)
    assert client.last_result.live_evidence_level == level
    assert client.live_evidence_level == level and client.authorization_confirmed


def test_success_metadata_and_legacy_fetch():
    client = PublicHTTP(config(), lambda url: FetchResult("ok", url, headers={"Content-Type": "text/html"}))
    assert client.get(URL) == ("ok", URL)
    assert client.last_result.status == 200
    assert client.last_result.headers["Content-Type"] == "text/html"
    assert client.last_result.size == 2
    assert datetime.fromisoformat(client.last_result.retrieved_at).tzinfo is not None
    assert PublicHTTP(config(), lambda url: b"ok").get(URL) == ("ok", URL)


@pytest.mark.parametrize("status,error,blocked", [
    (401, PolicyError, True), (403, PolicyError, True), (407, PolicyError, True),
    (451, PolicyError, True), (404, PermanentHTTPError, False),
    (429, RateLimitError, True), (503, TransientTransportError, False),
])
def test_status_equivalence_for_injected_and_urllib(status, error, blocked):
    injected = PublicHTTP(config(), lambda url: FetchResult("", url, status=status))
    urllib = PublicHTTP(config())
    headers = Message()
    def fail(request, timeout):
        raise HTTPError(request.full_url, status, "error", headers, BytesIO(b""))
    urllib.opener = SimpleNamespace(open=fail)
    for client in (injected, urllib):
        with pytest.raises(error) as caught:
            client.get(URL)
        assert caught.value.status == status
        assert client.blocked is blocked
        assert client.last_result.status == status


def test_retry_is_bounded_and_charged_to_budget(monkeypatch):
    monkeypatch.setattr("innpred.http.time.sleep", lambda seconds: None)
    results = iter([FetchResult("", status=503), FetchResult("ok")])
    client = PublicHTTP(config(retry_attempts=3), lambda url: next(results))
    assert client.get(URL) == ("ok", URL)
    assert client.request_count == 2
    client = PublicHTTP(config(retry_attempts=3, max_requests=1), lambda url: FetchResult("", status=503))
    with pytest.raises(BudgetExhaustedError):
        client.get(URL)
    assert client.request_count == 1


def test_retry_after_defers_without_sleeping(monkeypatch):
    monkeypatch.setattr("innpred.http.time.sleep", lambda seconds: pytest.fail("unexpected sleep"))
    client = PublicHTTP(config(retry_attempts=2), lambda url: FetchResult("", status=429, headers={"retry-after": "120"}))
    with pytest.raises(RateLimitError, match="deferred"):
        client.get(URL)
    assert client.request_count == 1
    assert client.wait_until > 0
    with pytest.raises(RateLimitError, match="deferred"):
        client.get(URL)
    assert client.request_count == 1
    date = format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)
    client = PublicHTTP(config(retry_attempts=1), lambda url: FetchResult("", status=503, headers={"Retry-After": date}))
    with pytest.raises(RateLimitError, match="deferred"):
        client.get(URL)


def test_network_errors_and_timeouts_retry(monkeypatch):
    monkeypatch.setattr("innpred.http.time.sleep", lambda seconds: None)
    for exception in (TimeoutError("timeout"), URLError("refused"), ConnectionResetError("reset")):
        def fail(url):
            raise exception
        client = PublicHTTP(config(retry_attempts=1), fail)
        with pytest.raises(TransientTransportError):
            client.get(URL)
        assert client.request_count == 2


def test_redirect_validation_and_history():
    target = "https://www.booking.com/hotel/us/other.html"
    def fetch(url):
        return FetchResult("", status=302, headers={"Location": target}) if url == URL else FetchResult("ok")
    client = PublicHTTP(config(), fetch)
    assert client.get(URL) == ("ok", target)
    assert client.last_result.redirects == (URL,)
    assert client.request_count == 2
    seen = []
    def unsafe(url):
        seen.append(url)
        return FetchResult("", status=302, headers={"location": "https://evil.example/"})
    client = PublicHTTP(config(), unsafe)
    with pytest.raises(PolicyError):
        client.get(URL)
    assert seen == [URL]
    assert client.blocked


def test_robots_cache_expiry_and_custom_limits(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("innpred.http.time.monotonic", lambda: now[0])
    calls = []
    def fetch(url):
        calls.append(url)
        return "User-agent: *\nAllow: /\n" if url.endswith("robots.txt") else "ok"
    client = PublicHTTP(config(respect_robots=True, robots_cache_seconds=5, robots_max_bytes=100), fetch)
    client.get(URL)
    now[0] += 4
    client.get(URL)
    now[0] += 2
    client.get(URL)
    assert sum(url.endswith("robots.txt") for url in calls) == 2
    client = PublicHTTP(config(respect_robots=True, robots_max_bytes=3), fetch)
    with pytest.raises(PolicyError, match="robots.txt"):
        client.get(URL)


def test_browser_reported_redirects_are_validated():
    result = FetchResult("ok", URL, redirects=("https://evil.example/path",))
    client = PublicHTTP(config(), lambda url: result)
    with pytest.raises(PolicyError):
        client.get(URL)
    assert client.blocked


def test_challenge_and_signin_stop_cycle():
    client = PublicHTTP(config(), lambda url: "<title>Just a moment</title>")
    with pytest.raises(ChallengeError):
        client.get(URL)
    with pytest.raises(PolicyError):
        client.get(URL)
    assert client.request_count == 1
    client = PublicHTTP(config(), lambda url: FetchResult("", status=302, headers={"location": "/login"}))
    with pytest.raises(PolicyError, match="sign-in"):
        client.get(URL)
    assert client.blocked


@pytest.mark.parametrize("result", [
    FetchResult("ok", status=302), FetchResult("ok", status=700),
    FetchResult("ok", headers={"Content-Type": "image/png"}),
    FetchResult("x" * 4_000_001), FetchResult("ok", size=4_000_001),
    object(),
])
def test_invalid_responses(result):
    with pytest.raises(InvalidResponseError):
        PublicHTTP(config(), lambda url: result).get(URL)


@pytest.mark.parametrize("url", [
    "http://www.booking.com/", "https://user@booking.com/", "https://evil.com/",
    "https://www.booking.com:bad/", "https://www.booking.com:444/", "https://[bad/",
    "https://www.booking.com/a/%2e%2e/b", "https://www.booking.com/a%2fb",
    "https://www.booking.com/a%zz", "https://www.booking.com/\\evil",
])
def test_invalid_urls(url):
    with pytest.raises(ValueError):
        booking_url(url)


def test_robots_denial_and_redirect_are_policy_checked():
    seen = []
    def fetch(url):
        seen.append(url)
        if url.endswith("robots.txt"):
            return "User-agent: *\nDisallow: /hotel/\n"
        raise AssertionError("blocked page must not be requested")
    client = PublicHTTP(config(respect_robots=True), fetch)
    with pytest.raises(PolicyError, match="disallowed"):
        client.get(URL)
    assert seen == ["https://www.booking.com/robots.txt"]
