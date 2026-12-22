"""Tests for active-flight Telegram report publishing."""
from datetime import date

import pytest

from reports import active_flights_publisher as publisher


class FakeMonitor:
    token = "test-bot-token"

    def __init__(self, fail_once=None):
        self.calls = []
        self.fail_once = fail_once
        self.failed = False

    async def _api(self, method, payload):
        self.calls.append((method, payload))
        if self.fail_once and not self.failed and self.fail_once(payload):
            self.failed = True
            raise RuntimeError(f"simulated failure {self.token}")
        return {"ok": True, "result": {"message_id": len(self.calls)}}


def _ad(message_id, origin_city):
    return {
        "message_row_id": message_id,
        "origin_city": origin_city,
        "destination_city": "Toronto",
        "departure_date": "2026-12-06",
        "weight": 20,
        "weight_unit": "kg",
    }


def _group(origin, *ads):
    return {
        "origin_country": origin,
        "count": len(ads),
        "advertisements": list(ads),
    }


def _destination(country, groups, *, active_count=None, published=146, published_total=700):
    count = sum(group["count"] for group in groups) if active_count is None else active_count
    return {
        "destination_country": country,
        "active_count": count,
        "advertio_published_count": published,
        "advertio_published_total_count": published_total,
        "origin_groups": groups,
    }


def _report():
    canada_groups = [
        _group("IR", _ad(1, "Tehran")),
        _group("TR", _ad(2, "Istanbul")),
    ]
    germany_groups = [_group("IR", _ad(3, "Shiraz"))]
    return {
        "destinations": {
            "CA": _destination("CA", canada_groups),
            "DE": _destination("DE", germany_groups, published=28),
            "RU": _destination("RU", []),
        }
    }


@pytest.mark.asyncio
async def test_default_channels_send_native_rtl_rich_messages_with_a_table():
    monitor = FakeMonitor()
    result = await publisher.publish_active_flight_reports(
        monitor,
        report={
            "destinations": {
                "CA": _destination("CA", [_group("IR", _ad(1, "Tehran"))]),
                "DE": _destination("DE", []),
                "RU": _destination("RU", []),
            }
        },
        today=date(2026, 12, 1),
    )

    assert result["sent"] == 1
    assert result["failed"] == 0
    assert [payload["chat_id"] for _, payload in monitor.calls] == [
        "@canada_cargo"
    ]
    method, payload = monitor.calls[0]
    assert method == "sendRichMessage"
    assert set(payload) == {"chat_id", "rich_message"}
    rich = payload["rich_message"]
    assert rich["is_rtl"] is True
    assert rich["skip_entity_detection"] is False
    assert "<table bordered striped>" in rich["html"]
    assert "<th>مبدأ</th>" in rich["html"]
    assert "<th>مقصد</th>" in rich["html"]
    assert '<th align="center">تاریخ</th>' in rich["html"]
    assert "زمان مانده" not in rich["html"]
    assert "<td>Tehran</td><td>Toronto</td>" in rich["html"]
    assert "<th>جزئیات</th>" not in rich["html"]
    assert "<blockquote>" in rich["html"]
    assert "راه ارتباطی با آگهی‌دهندگان در وب‌سایت می‌باشد." in rich["html"]
    assert '<p>🌐 <a href="https://advertio.net">Advertio.net</a> · وب‌سایت</p>' in rich["html"]
    assert '<p>✈️ <a href="https://t.me/advertio_bot">@advertio_bot</a> · ربات تلگرام</p>' in rich["html"]
    assert '<p>🎧 <a href="https://t.me/advertio_support">@advertio_support</a> · پشتیبانی</p>' in rich["html"]
    assert "نمای کلی مسیر" not in rich["html"]
    assert "فهرست آگهی‌های فعال این مسیر شامل" not in rich["html"]
    assert "آگهی های فعال مسیر 🇮🇷 Iran به 🇨🇦 Canada" in rich["html"]
    assert "Advertio.net" in rich["html"]
    assert "<table bordered striped>" in rich["html"]
    assert "ربات تلگرام ↗" not in rich["html"]
    assert "<ul>" not in rich["html"]
    assert result["destinations"]["CA"]["status"] == "sent"
    assert result["destinations"]["DE"]["reason"] == "no_active_advertisements"


@pytest.mark.asyncio
async def test_each_route_has_its_origin_count_and_all_routes_share_advertio_total():
    report = {
        "destinations": {
            "CA": _destination(
                "CA",
                [_group("IR", _ad(1, "Tehran"), _ad(2, "Shiraz"))],
                active_count=2,
                published_total=94,
            ),
            "RU": _destination(
                "RU",
                [_group("TR", _ad(3, "Istanbul"))],
                active_count=1,
                published_total=94,
            ),
        }
    }
    monitor = FakeMonitor()

    result = await publisher.publish_active_flight_reports(
        monitor,
        {"CA": "@canada_cargo", "RU": "@cargo_advertio_ru"},
        report=report,
        today=date(2026, 12, 1),
    )

    assert result["sent"] == 2
    messages = {
        payload["chat_id"]: payload["rich_message"]["html"]
        for _, payload in monitor.calls
    }
    assert "آگهی های فعال مسیر 🇮🇷 Iran به 🇨🇦 Canada" in messages["@canada_cargo"]
    assert "Tehran" in messages["@canada_cargo"] and "Shiraz" in messages["@canada_cargo"]
    assert "آگهی های فعال مسیر 🇹🇷 Turkey به 🇷🇺 Russia" in messages["@cargo_advertio_ru"]
    assert "Istanbul" in messages["@cargo_advertio_ru"]


@pytest.mark.asyncio
async def test_failure_in_one_origin_group_does_not_block_other_groups_or_destinations():
    monitor = FakeMonitor(
        fail_once=lambda payload: (
            payload["chat_id"] == "@canada_cargo"
            and "آگهی های فعال مسیر 🇮🇷 Iran به 🇨🇦 Canada" in payload["rich_message"]["html"]
        )
    )

    result = await publisher.publish_active_flight_reports(
        monitor, report=_report(), today=date(2026, 12, 1)
    )

    assert result["sent"] == 2
    assert result["failed"] == 1
    assert [payload["chat_id"] for _, payload in monitor.calls] == [
        "@canada_cargo",
        "@canada_cargo",
        "@German_Advertio_transfer",
    ]
    assert result["destinations"]["CA"]["status"] == "partial"
    assert result["destinations"]["CA"]["groups"][0]["failed"] == 1
    assert "simulated failure" in result["destinations"]["CA"]["groups"][0]["error"]
    assert result["destinations"]["CA"]["groups"][1]["sent"] == 1
    assert result["destinations"]["DE"]["status"] == "sent"
    assert "test-bot-token" not in str(result)


@pytest.mark.asyncio
async def test_formatting_error_is_isolated_to_its_origin_group():
    report = _report()
    report["destinations"]["CA"]["origin_groups"][0]["count"] = 2
    monitor = FakeMonitor()

    result = await publisher.publish_active_flight_reports(
        monitor, report=report, today=date(2026, 12, 1)
    )

    assert result["sent"] == 2
    assert result["failed"] == 1
    assert [payload["chat_id"] for _, payload in monitor.calls] == [
        "@canada_cargo",
        "@German_Advertio_transfer",
    ]
    assert result["destinations"]["CA"]["groups"][0]["failed"] == 1
    assert result["destinations"]["CA"]["groups"][1]["sent"] == 1
    assert result["destinations"]["DE"]["status"] == "sent"


@pytest.mark.asyncio
async def test_custom_channels_are_normalized_and_only_requested_destinations_are_built(monkeypatch):
    built_for = []

    def fake_builder(destinations):
        built_for.append(tuple(destinations))
        return {
            "destinations": {
                "CA": _destination(
                    "CA", [_group("IR", _ad(1, "Tehran"))]
                )
            }
        }

    monkeypatch.setattr(publisher, "build_active_flight_reports", fake_builder)
    monitor = FakeMonitor()

    result = await publisher.publish_active_flight_reports(
        monitor,
        {" ca ": "@replacement_channel"},
        today=date(2026, 12, 1),
    )

    assert built_for == [("CA",)]
    assert result["sent"] == 1
    assert monitor.calls[0][1]["chat_id"] == "@replacement_channel"


@pytest.mark.asyncio
async def test_all_countries_channel_publishes_each_discovered_destination(monkeypatch):
    report = {
        "destinations": {
            "CA": _destination("CA", [_group("IR", _ad(1, "Tehran"))], published_total=0),
            "US": _destination("US", [_group("TR", _ad(2, "Istanbul"))], published_total=0),
        },
        "all_countries": {
            "active_count": 2,
            "advertio_published_count": 0,
            "destination_count": 2,
        },
    }
    built_for = []

    def fake_builder(countries):
        built_for.append(tuple(countries))
        return report

    monkeypatch.setattr(publisher, "build_active_flight_reports", fake_builder)
    monitor = FakeMonitor()

    result = await publisher.publish_active_flight_reports(
        monitor,
        {"ALL": "@Advertio_cargo"},
        today=date(2026, 12, 1),
    )

    assert built_for == [("ALL",)]
    assert result["sent"] == 2
    assert result["failed"] == 0
    assert result["destinations"]["ALL"]["status"] == "sent"
    assert {
        group["destination_country"]
        for group in result["destinations"]["ALL"]["groups"]
    } == {"CA", "US"}
    assert [payload["chat_id"] for _, payload in monitor.calls] == [
        "@Advertio_cargo", "@Advertio_cargo"
    ]
    combined_html = "\n".join(
        payload["rich_message"]["html"] for _, payload in monitor.calls
    )
    assert "Canada" in combined_html
    assert "United States" in combined_html
    assert "Toronto" in combined_html


@pytest.mark.asyncio
async def test_empty_channel_mapping_does_not_build_or_send(monkeypatch):
    def unexpected_builder(_destinations):
        raise AssertionError("report builder should not run without destinations")

    monkeypatch.setattr(publisher, "build_active_flight_reports", unexpected_builder)
    monitor = FakeMonitor()

    result = await publisher.publish_active_flight_reports(monitor, {})

    assert result == {"sent": 0, "failed": 0, "destinations": {}}
    assert monitor.calls == []


def test_invalid_destination_country_is_rejected():
    with pytest.raises(ValueError, match="Invalid destination country code"):
        publisher._normalize_destination_channels({"Canada": "@canada_cargo"})



@pytest.mark.asyncio
async def test_failed_page_does_not_block_later_pages_or_origin_groups():
    large_group = _group(
        "IR",
        *(_ad(index, f"Tehran-{index:03d}") for index in range(1, 102)),
    )
    following_group = _group("TR", _ad(102, "Istanbul"))
    report = {
        "destinations": {
            "CA": _destination(
                "CA",
                [large_group, following_group],
                active_count=102,
            )
        }
    }
    monitor = FakeMonitor(
        fail_once=lambda payload: (
            payload["chat_id"] == "@canada_cargo"
            and "Tehran-001" in payload["rich_message"]["html"]
        )
    )

    result = await publisher.publish_active_flight_reports(
        monitor,
        {"CA": "@canada_cargo"},
        report=report,
        today=date(2026, 12, 1),
    )

    assert result["sent"] == 2
    assert result["failed"] == 1
    assert len(monitor.calls) == 3

    first, second, third = [
        payload["rich_message"]["html"] for _, payload in monitor.calls
    ]
    assert "بخش 1 از 2" in first
    assert "بخش 2 از 2" in second
    assert "آگهی های فعال مسیر 🇮🇷 Iran به 🇨🇦 Canada" in first
    assert "آگهی های فعال مسیر 🇮🇷 Iran به 🇨🇦 Canada" in second
    assert "آگهی های فعال مسیر 🇹🇷 Turkey به 🇨🇦 Canada" in third
    assert "<h2" not in first + second + third

    combined = "\\n".join((first, second, third))
    for index in range(1, 103):
        city = "Istanbul" if index == 102 else f"Tehran-{index:03d}"
        assert combined.count(f"<td>{city}</td>") == 1

    destination = result["destinations"]["CA"]
    assert destination["status"] == "partial"
    assert destination["messages_total"] == 3
    assert destination["sent"] == 2
    assert destination["failed"] == 1
    assert destination["groups"][0]["messages_total"] == 2
    assert destination["groups"][0]["sent"] == 1
    assert destination["groups"][0]["failed"] == 1
    assert destination["groups"][1]["sent"] == 1


@pytest.mark.asyncio
async def test_destination_key_mismatch_is_rejected_without_sending_to_wrong_channel():
    monitor = FakeMonitor()
    report = {
        "destinations": {
            "CA": _destination(
                "DE",
                [_group("IR", _ad(1, "Tehran"))],
            )
        }
    }

    result = await publisher.publish_active_flight_reports(
        monitor,
        {"CA": "@canada_cargo"},
        report=report,
        today=date(2026, 12, 1),
    )

    assert monitor.calls == []
    assert result["sent"] == 0
    assert result["failed"] == 1
    assert result["destinations"]["CA"]["status"] == "failed"
    assert "destination key does not match" in result["destinations"]["CA"]["errors"][0]


@pytest.mark.asyncio
async def test_publisher_resolves_one_report_date_for_all_origin_groups(monkeypatch):
    calls = []

    def resolve(value):
        calls.append(value)
        return date(2026, 12, 1)

    monkeypatch.setattr(publisher, "resolve_report_date", resolve)
    monitor = FakeMonitor()

    await publisher.publish_active_flight_reports(
        monitor,
        {"CA": "@canada_cargo"},
        report=_report(),
    )

    assert calls == [None]
