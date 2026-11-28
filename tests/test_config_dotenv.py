"""TOML profile validation, defaults and dotenv parsing (offline)."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from innpred.config import load
from innpred.util import load_dotenv

from conftest import write_json, write_profile


def _feed(tmp_path: Path) -> Path:
    return write_json(tmp_path / "feed.json", {})


def test_profile_defaults_relative_paths_and_once(tmp_path: Path):
    _feed(tmp_path)
    profile = write_profile(
        tmp_path / "nested" / "profile.toml",
        source={"provider": "file", "provider_file": "../feed.json", "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 2.5, "currency": "usd",
                "max_guests": 4},
        forecast={"guests": 2, "nights": 3, "guest_counts": [1, 2, 3], "start_date": "2030-01-02"},
        paths={"occupancy_file": "state/occupancy.json", "blotter_dir": "blotter"},
        model={"l2": 0.5, "min_training_rows": 4},
    )
    config = load(profile, once=True)
    root = profile.parent
    assert config.profile == profile.resolve()
    assert config.provider == "file"
    assert config.provider_file == (tmp_path / "feed.json").resolve()
    assert config.property_type == "Hotel"
    assert config.radius_km == 2.5
    assert config.currency == "USD"
    assert config.max_guests == 4
    assert config.guests == 2 and config.nights == 3
    assert config.guest_counts == (1, 2, 3)
    assert config.start_date == date(2030, 1, 2)
    assert config.occupancy_file == (root / "state" / "occupancy.json").resolve()
    assert config.output_file == (root / "forecast.json").resolve()
    assert config.audit_file == (root / "audit.json").resolve()
    assert config.model_file == (root / "model.json").resolve()
    assert config.blotter_dir == (root / "blotter").resolve()
    assert config.once is True
    assert config.l2 == 0.5 and config.min_training_rows == 4
    assert config.history_file is None


def test_booking_profile_template_and_bounds(tmp_path: Path):
    profile = write_profile(
        tmp_path / "live.toml",
        source={
            "provider": "booking_page",
            "url": "https://www.booking.com/hotel/us/own.html",
            "search_url_template": (
                "https://www.booking.com/searchresults.html?ss=Somewhere&checkin={checkin}"
                "&checkout={checkout}&group_adults={guests}&offset={offset}"
            ),
            "search_pages": 2,
            "max_pages": 5,
            "max_requests": 10,
            "property_type": "Hotel",
            "latitude": 40.0,
            "longitude": -73.0,
            "respect_robots": True,
        },
        forecast={"guests": 2, "nights": 2},
    )
    config = load(profile)
    assert config.provider == "booking_page"
    assert config.search_pages == 2
    assert config.guest_counts == (2, 2)
    # Public-page scraping may not disable robots enforcement (directive item 34).
    assert config.respect_robots is True

    disabled = write_profile(
        tmp_path / "disabled.toml",
        source={
            "provider": "booking_page",
            "url": "https://www.booking.com/hotel/us/own.html",
            "search_url_template": (
                "https://www.booking.com/searchresults.html?ss=Somewhere&checkin={checkin}"
                "&checkout={checkout}&group_adults={guests}&offset={offset}"
            ),
            "property_type": "Hotel",
            "respect_robots": False,
        },
        forecast={"guests": 2, "nights": 2},
    )
    with pytest.raises(ValueError, match="respect_robots"):
        load(disabled)


@pytest.mark.parametrize(
    "source, forecast, message",
    [
        ({"provider": "file", "property_file": "x"}, None, "provider_file"),
        ({"provider": "file", "provider_file": "missing.json", "property_type": "Hotel"},
         None, "existing regular file"),
        ({"provider": "nope"}, None, "source.provider"),
        ({"provider": "booking_page", "url": "http://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}&group_adults={guests}"},
         None, "HTTPS booking.com"),
        ({"provider": "booking_page", "url": "https://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}"},
         None, "requires {checkin}, {checkout}, and {guests}"),
        ({"provider": "booking_page", "url": "https://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}&group_adults={guests}",
          "search_pages": 2},
         None, "search pagination"),
        ({"provider": "booking_page", "url": "https://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}&group_adults={guests}",
          "max_requests": 1},
         None, "max_requests"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
          "latitude": 40.0}, {"guests": 2}, "provided together"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
          "currency": "US"}, {"guests": 2}, "currency"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel"},
         {"guests": 2, "nights": 2, "guest_counts": [2]}, "exactly forecast.nights"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel"},
         {"guests": 2, "nights": 2, "start_date": "20300102"}, "YYYY-MM-DD"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
          "max_guests": 1}, {"guests": 2}, "max_guests"),
    ],
)
def test_invalid_profiles(tmp_path: Path, source: dict, forecast: dict | None, message: str):
    _feed(tmp_path)
    profile = write_profile(tmp_path / "bad.toml", source=source, forecast=forecast)
    with pytest.raises(ValueError, match=message):
        load(profile)


def test_dotenv_literal_values_and_no_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# leading comment\n"
        "INNPRED_TEST_A=plain\n"
        "INNPRED_TEST_B='quoted value'\n"
        "INNPRED_TEST_C=\"double # kept\" # trailing comment\n"
        "INNPRED_TEST_D=value # comment\n"
        "BAD-LINE=x\n"
        "1INVALID=x\n"
        "INNPRED_TEST_E=with\0null\n"
        "INNPRED_TEST_F='unterminated\n",
        encoding="utf-8",
    )
    for key in ("A", "B", "C", "D", "E", "F"):
        monkeypatch.delenv(f"INNPRED_TEST_{key}", raising=False)
    values = load_dotenv(env_file)
    assert values == {
        "INNPRED_TEST_A": "plain",
        "INNPRED_TEST_B": "quoted value",
        "INNPRED_TEST_C": "double # kept",
        "INNPRED_TEST_D": "value",
    }
    assert all(os.environ[key] == value for key, value in values.items())

    monkeypatch.setenv("INNPRED_TEST_A", "preset")
    env_file.write_text("INNPRED_TEST_A=replacement\nINNPRED_TEST_G=new\n", encoding="utf-8")
    again = load_dotenv(env_file)
    assert again["INNPRED_TEST_A"] == "replacement"
    assert os.environ["INNPRED_TEST_A"] == "preset"
    assert os.environ["INNPRED_TEST_G"] == "new"
    monkeypatch.delenv("INNPRED_TEST_G", raising=False)


def test_dotenv_missing_file_is_empty(tmp_path: Path):
    assert load_dotenv(tmp_path / "absent.env") == {}


def _booking_source(**overrides: object) -> dict:
    source = {
        "provider": "booking_page",
        "url": "https://www.booking.com/hotel/us/own.html",
        "search_url_template": (
            "https://www.booking.com/searchresults.html?ss=Test&checkin={checkin}"
            "&checkout={checkout}&group_adults={guests}&offset={offset}"
        ),
        "search_pages": 2,
        "property_type": "Hotel",
        "latitude": 40.73,
        "longitude": -73.99,
    }
    source.update(overrides)
    return source


def test_browser_transport_and_refresh_floor(tmp_path: Path):
    profile = write_profile(
        tmp_path / "browser.toml",
        source=_booking_source(fetch_mode="browser", browser_wait_until="load"),
        forecast={"guests": 2, "nights": 2},
        schedule={"interval_seconds": 3600, "refresh_interval_seconds": 1800, "poll_seconds": 5},
        paths={"refresh_state_file": "state/refresh.json"},
    )
    config = load(profile)
    assert config.fetch_mode == "browser"
    assert config.browser_wait_until == "load"
    assert config.respect_robots is True
    assert config.interval_seconds == 3600
    assert config.refresh_interval_seconds == 1800
    assert config.refresh_state_file == (tmp_path / "state/refresh.json").resolve()

    plain = write_profile(tmp_path / "plain.toml", source=_booking_source(),
                          forecast={"guests": 2, "nights": 2},
                          schedule={"interval_seconds": 2400})
    assert load(plain).refresh_interval_seconds == 2400


@pytest.mark.parametrize(
    "source, schedule, message",
    [
        (_booking_source(), {"interval_seconds": 60}, "schedule.interval_seconds"),
        (_booking_source(), {"refresh_interval_seconds": 1799}, "schedule.refresh_interval_seconds"),
        (_booking_source(fetch_mode="bogus"), None, "source.fetch_mode"),
        (_booking_source(fetch_mode="browser", browser_wait_until="bogus"), None,
         "source.browser_wait_until"),
        (_booking_source(fetch_mode="browser", respect_robots=False), None, "not a robots bypass"),
    ],
)
def test_browser_and_refresh_validation(tmp_path: Path, source: dict, schedule: dict | None,
                                        message: str):
    profile = write_profile(tmp_path / "bad.toml", source=source,
                            forecast={"guests": 2, "nights": 2}, schedule=schedule)
    with pytest.raises(ValueError, match=message):
        load(profile)
