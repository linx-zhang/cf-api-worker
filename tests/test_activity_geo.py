"""地理上下文：``x-cf-*`` 头必须是百分号编码，解码后才是地名。

``entry.py`` 把 ``request.cf`` 的值 ``encodeURIComponent`` 成 ASCII 再塞进头里，
原因是 HTTP 头是字节串、ASGI 适配层按 latin-1 解码——直接写 UTF-8 地名会变成
``PÃ³voa de Varzim`` 这种双编码 mojibake（线上真出现过）。
这一组用例锁住的正是「编码进、解码出」这条契约。
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import quote

from api.routers.activity import _network_context


def _request(headers: dict[str, str]) -> SimpleNamespace:
    lowered = {key.lower(): value for key, value in headers.items()}
    return SimpleNamespace(headers=lowered)


def _geo(city: str | None, region: str | None = None, country: str = "CN"):
    headers = {"cf-connecting-ip": "1.2.3.4"}
    if country:
        headers["x-cf-country"] = quote(country, safe="")
    if region:
        headers["x-cf-region"] = quote(region, safe="")
    if city:
        headers["x-cf-city"] = quote(city, safe="")
    return _network_context(_request(headers))


def test_percent_encoded_city_round_trips_to_text():
    context = _geo("深圳市", "广东", "CN")
    assert context["city"] == "深圳市"
    assert context["region"] == "广东"
    assert context["country"] == "CN"
    assert context["ip"] == "1.2.3.4"


def test_non_ascii_diacritics_survive():
    # 线上 103.156.26.150 曾经落库成 "Dhangaá¸\x8dhiÌ\x87Ì\x84"
    context = _geo("Dhangadhi", "Sudurpashchim Pradesh", "NP")
    assert context["city"] == "Dhangadhi"


def test_plain_ascii_is_unchanged():
    context = _geo("Singapore", "Central", "SG")
    assert context == {
        "ip": "1.2.3.4",
        "country": "SG",
        "region": "Central",
        "city": "Singapore",
        "colo": None,
        "asn": None,
        "as_organization": None,
        "timezone": None,
    }


def test_network_fields_are_read_from_their_headers():
    context = _network_context(
        _request(
            {
                "cf-connecting-ip": "9.9.9.9",
                "x-cf-colo": "hkg",
                "x-cf-asn": "4134",
                "x-cf-as-organization": quote("China Telecom Backbone", safe=""),
                "x-cf-timezone": quote("Asia/Shanghai", safe=""),
            }
        )
    )
    assert context["colo"] == "HKG"
    assert context["asn"] == "4134"
    assert context["as_organization"] == "China Telecom Backbone"
    assert context["timezone"] == "Asia/Shanghai"


def test_non_numeric_asn_is_dropped():
    context = _network_context(_request({"x-cf-asn": "none"}))
    assert context["asn"] is None


def test_missing_headers_become_none():
    context = _network_context(_request({"cf-ipcountry": "XX"}))
    assert context["country"] is None
    assert context["region"] is None
    assert context["city"] is None


def test_blank_headers_become_none():
    context = _network_context(
        _request({"x-cf-region": "   ", "x-cf-city": "%20", "cf-ipcountry": "JP"})
    )
    assert context["country"] == "JP"
    assert context["region"] is None
    assert context["city"] is None