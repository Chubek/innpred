import ctypes
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from innpred.config import load
from innpred.engine import changed_enough, predict
from innpred.runtime import atomic_json
from innpred.scrape import collect, records


def html(name, typ, lat, lon, price=None, links=""):
    obj = {"@context": "https://schema.org", "@type": typ, "name": name,
           "geo": {"latitude": lat, "longitude": lon}}
    if price:
        obj["offers"] = {"price": price, "priceCurrency": "USD"}
    return '<script type="application/ld+json">' + json.dumps(obj) + "</script>" + links


def test_scrape_filters_type_radius_and_domain():
    base = "https://www.booking.com/hotel/us/own.html"
    links = ''.join(f'<a href="{path}">x</a>' for path in (
        "/hotel/us/near.html", "/hotel/us/far.html", "/hotel/us/hostel.html",
        "https://evil.example/hotel/us/evil.html", "/hotel/us/near.html"))
    pages = {base: html("own", "Hotel", 40, -73, links=links),
             "https://www.booking.com/hotel/us/near.html": html("near", "Hotel", 40.01, -73, 150),
             "https://www.booking.com/hotel/us/far.html": html("far", "Hotel", 42, -73, 120),
             "https://www.booking.com/hotel/us/hostel.html": html("other", "Hostel", 40.01, -73, 20)}
    conf = SimpleNamespace(url=base, radius_km=5, max_pages=10, request_delay_seconds=0)
    result = collect(conf, fetch=lambda url: pages[url])
    assert result["candidate_count"] == 3
    assert [p["name"] for p in result["properties"]] == ["near"]
    assert result["properties"][0]["offers"][0]["price"] == 150


def test_missing_json_ld():
    assert records("<p>hello</p>") == ([], [])


def test_baseline_and_thresholds():
    config = SimpleNamespace(guests=3, nights=2, empty_rooms_trigger=2,
                             occupied_rooms_trigger=1, reservations_trigger=1)
    prev = {"reservations": 1, "occupied_rooms": 2, "empty_rooms": 3}
    assert changed_enough(prev, {**prev, "occupied_rooms": 1}, config)
    assert not changed_enough(prev, {**prev, "empty_rooms": 4}, config)
    snapshot = {"properties": [{"offers": [{"price": 100, "currency": "USD"},
                                               {"price": 200, "currency": "USD"}]}]}
    result = predict(snapshot, prev, config, today=date(2026, 1, 2))
    assert result["status"] == "ok"
    assert len(result["trace"]) == 2
    assert result["trace"][0]["price"] == result["trace"][1]["price"]
    assert predict({"properties": []}, prev, config)["status"] == "insufficient_data"


def test_profile_and_atomic_json(tmp_path):
    path = tmp_path / "profile.toml"
    path.write_text('[source]\nurl="https://www.booking.com/hotel/us/a.html"\n')
    config = load(path, once=True)
    assert config.output_file == tmp_path / "forecast.json"
    assert config.once
    atomic_json(config.output_file, {"ok": True})
    assert json.loads(config.output_file.read_text()) == {"ok": True}
    path.write_text('[source]\nurl="https://example.com/a"\n')
    with pytest.raises(ValueError):
        load(path)


def test_c_abi_if_built():
    so = Path("build/libinnpred.so")
    if not so.exists():
        pytest.skip("make c-api not run")
    lib = ctypes.CDLL(str(so.resolve()))
    lib.innpred_price_trace.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_size_t,
                                        ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                                        ctypes.c_uint, ctypes.c_uint, ctypes.c_size_t,
                                        ctypes.POINTER(ctypes.c_double)]
    prices = (ctypes.c_double * 2)(100, 200)
    out = (ctypes.c_double * 2)()
    assert lib.innpred_price_trace(prices, 2, 2, 3, 1, 3, 4, 2, out) == 0
    assert list(out) == [176.05, 176.05]
    assert lib.innpred_price_trace(prices, 2, 2, 3, 1, 3, 7, 2, out) == -1
