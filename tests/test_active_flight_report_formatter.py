"""Formatting and chunking regressions for active flight reports."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from reports.active_flights_formatter import (
    ActiveFlightReportFormatError,
    format_active_flight_reports,
    format_destination_report,
)


def _ad(row_id, **overrides):
    data = {
        "message_row_id": row_id,
        "origin_city": "Tehran",
        "destination_city": "Toronto",
        "departure_date": "2026-12-06",
        "weight": 30,
        "weight_unit": "kg",
        "quantity": None,
        "volume": None,
        "volume_unit": None,
        "price": None,
        "currency": None,
    }
    data.update(overrides)
    return data


def _destination(*, ads=None, origin="IR", active_count=None, published=146, published_total=700):
    ads = list(ads or [])
    count = len(ads) if active_count is None else active_count
    groups = []
    if ads:
        groups.append({
            "origin_country": origin,
            "count": len(ads),
            "advertisements": ads,
        })
    return {
        "destination_country": "CA",
        "active_count": count,
        "advertio_published_count": published,
        "advertio_published_total_count": published_total,
        "origin_groups": groups,
    }


def test_formats_jalali_gregorian_dates_and_remaining_days():
    report = _destination(ads=[_ad(1)])
    message = format_destination_report(report, today=date(2026, 11, 29))[0]

    assert '<td align="center">15 آذر<br/>7 روز باقی‌مانده<br/>6 Dec</td>' in message
    assert "1405" not in message and "2026" not in message
    assert "7 روز باقی‌مانده" in message
    assert "🇨🇦 Canada" in message
    assert "🇮🇷 Iran" in message
    assert '<h2 align="center"><b>مسیر: 🇮🇷 Iran به 🇨🇦 Canada</b></h2>' in message
    assert "گزارش آگهی‌های فعال پرواز" not in message
    assert "<h1>" not in message
    assert "<table bordered striped>" in message
    assert "<th>مبدأ</th>" in message
    assert "<th>مقصد</th>" in message
    assert '<th align="center">تاریخ</th>' in message
    assert "زمان مانده" not in message
    assert "<td>Tehran</td><td>Toronto</td>" in message
    assert "<th>جزئیات</th>" not in message
    assert "ظرفیت: 30 kg" not in message
    assert "<blockquote>" in message
    assert "<p><b>ℹ️ راه‌های ارتباط و پیگیری</b></p>" in message
    assert '<p>🌐 <a href="https://advertio.net"><b>Advertio.net</b></a> · وب‌سایت</p>' in message
    assert '<p>✈️ <a href="https://t.me/advertio_bot"><b>@advertio_bot</b></a> · ربات تلگرام</p>' in message
    assert '<p>🎧 <a href="https://t.me/advertio_support">@advertio_support</a> <b>پشتیبانی</b></p>' in message
    assert "<h3>ℹ️ راه‌های ارتباط و پیگیری</h3>" not in message
    assert "برای مشاهده آگهی‌ها و ارتباط با آگهی‌دهنده:" not in message
    assert "نمای کلی مسیر" not in message
    assert "<table bordered>" in message
    assert "فهرست آگهی‌های فعال این مسیر شامل" not in message
    assert '<th align="center">آگهی‌های 🇮🇷</th>' in message
    assert '<th align="center">✈️ آگهی‌های Advertio</th>' in message
    assert '<td align="center"><b>1</b></td><td align="center"><b>700</b></td>' in message
    assert "Advertio.net ↗" not in message
    assert "ربات تلگرام ↗" not in message
    assert "<ul>" not in message


def test_date_cell_shows_jalali_relative_and_short_gregorian_on_separate_lines():
    message = format_destination_report(
        _destination(ads=[_ad(1, departure_date="2026-12-02")]),
        today=date(2026, 12, 2),
    )[0]

    assert '<td align="center">11 آذر<br/>امروز<br/>2 Dec</td>' in message
    assert "زمان مانده" not in message
    assert "1. Tehran" not in message


@pytest.mark.parametrize(
    ("departure", "today", "expected"),
    [
        ("2026-12-01", date(2026, 12, 1), "امروز"),
        ("2026-12-02", date(2026, 12, 1), "فردا"),
        ("2026-11-30", date(2026, 12, 1), "تاریخ گذشته"),
    ],
)
def test_remaining_days_never_show_negative_values(departure, today, expected):
    message = format_destination_report(
        _destination(ads=[_ad(1, departure_date=departure)]),
        today=today,
    )[0]
    assert expected in message
    assert "-1 روز" not in message


def test_timezone_aware_now_is_converted_to_tehran_calendar_date():
    now = datetime(2026, 11, 30, 21, 0, tzinfo=ZoneInfo("UTC"))
    message = format_destination_report(
        _destination(ads=[_ad(1, departure_date="2026-12-01")]),
        today=now,
    )[0]
    assert "امروز" in message


def test_naive_datetime_is_rejected_for_remaining_day_calculation():
    with pytest.raises(ValueError, match="timezone"):
        format_destination_report(
            _destination(ads=[_ad(1)]),
            today=datetime(2026, 12, 1, 0, 0),
        )


def test_optional_fields_are_omitted_when_missing_or_invalid():
    advertisement = _ad(
        1,
        departure_date=None,
        weight=None,
        quantity=0,
        volume="not-a-number",
        price=-10,
    )
    message = format_destination_report(_destination(ads=[advertisement]))[0]

    assert "📅" not in message
    assert "⏳" not in message
    assert "ظرفیت" not in message
    # The origin header still reports its group total; only the per-ad quantity field is absent.
    assert "🔢 تعداد:" not in message
    assert "حجم" not in message
    assert "قیمت" not in message


def test_optional_cargo_details_are_excluded_from_the_flight_table():
    advertisement = _ad(
        1,
        weight=30,
        weight_unit="kg",
        quantity=2,
        volume=1.5,
        volume_unit="m³",
        price=25,
        currency="EUR",
    )
    message = format_destination_report(_destination(ads=[advertisement]))[0]
    assert "<th>جزئیات</th>" not in message
    assert "ظرفیت: 30 kg" not in message
    assert "تعداد: 2" not in message
    assert "حجم: 1.5 m³" not in message
    assert "قیمت: 25 EUR" not in message


def test_dynamic_html_is_escaped_and_no_ad_links_are_added():
    advertisement = _ad(
        1,
        origin_city='Tehran <script>alert("x")</script>',
        destination_city="Toronto & Vancouver",
        weight=1,
        weight_unit="kg & <unit>",
    )
    message = format_destination_report(_destination(ads=[advertisement]))[0]

    assert "<script>" not in message
    assert "&lt;script&gt;" in message
    assert "Toronto &amp; Vancouver" in message
    assert "<blockquote>" in message
    assert 'href="https://advertio.net"' in message
    assert 'href="https://t.me/advertio_bot"' in message
    assert 'href="https://t.me/advertio_support"' in message
    # Per-advertisement cargo details are intentionally omitted from the table.
    assert "kg &amp; &lt;unit&gt;" not in message
    assert 'href="https://advertio.net"' in message
    assert "t.me/flight-report-test" not in message
    assert "message_row_id" not in message


def test_ads_are_sorted_by_departure_date_before_formatting():
    advertisements = [
        _ad(1, origin_city="Late trip", departure_date="2026-12-10"),
        _ad(2, origin_city="Early trip", departure_date="2026-12-03"),
        _ad(3, origin_city="Mid trip", departure_date="2026-12-06"),
    ]
    message = format_destination_report(_destination(ads=advertisements))[0]
    assert message.index("Early trip") < message.index("Mid trip") < message.index("Late trip")


def test_unknown_advertio_publication_count_is_shown_as_unavailable_in_table():
    report = _destination(ads=[_ad(1)], published=None, published_total=None)
    message = format_destination_report(report)[0]
    assert "اطلاعات در دسترس نیست" in message


def test_empty_destinations_and_empty_origin_groups_generate_no_messages():
    assert format_destination_report(_destination(ads=[])) == []
    assert format_active_flight_reports({
        "destinations": {
            "CA": _destination(ads=[]),
            "DE": {
                "destination_country": "DE",
                "active_count": 0,
                "advertio_published_count": 0,
                "origin_groups": [],
            },
        }
    }) == {}


def test_inconsistent_group_and_destination_totals_are_rejected():
    with pytest.raises(ActiveFlightReportFormatError, match="Origin group count"):
        format_destination_report({
            **_destination(ads=[_ad(1)]),
            "origin_groups": [{
                "origin_country": "IR",
                "count": 2,
                "advertisements": [_ad(1)],
            }],
        })

    with pytest.raises(ActiveFlightReportFormatError, match="active_count"):
        format_destination_report(_destination(ads=[_ad(1)], active_count=2))


def test_long_groups_are_split_without_splitting_entries_or_losing_statistics():
    advertisements = [
        _ad(i, origin_city=f"Tehran {i} " + ("A" * 90))
        for i in range(1, 55)
    ]
    report = _destination(ads=advertisements)
    messages = format_destination_report(report, today=date(2026, 11, 29), max_length=1700)

    assert len(messages) > 1
    assert all(
        len(message.encode("utf-16-le")) // 2 <= 1700
        for message in messages
    )
    assert all('<h2 align="center"><b>مسیر: 🇮🇷 Iran به 🇨🇦 Canada</b></h2>' in message for message in messages)
    assert all("گزارش آگهی‌های فعال پرواز" not in message for message in messages)
    assert all("700" in message for message in messages)
    assert all('<th align="center">آگهی‌های 🇮🇷</th>' in message for message in messages)
    assert all('<td align="center"><b>54</b></td><td align="center"><b>700</b></td>' in message for message in messages)
    assert all("مبدأ: Iran" not in message for message in messages)
    assert all("<th>مقصد</th>" in message for message in messages)
    assert all('<th align="center">تاریخ</th>' in message for message in messages)
    assert all("زمان مانده" not in message for message in messages)
    assert all("تعداد آگهی از این مبدأ" not in message for message in messages)
    assert all('<td align="center"><b>54</b></td><td align="center"><b>700</b></td>' in message for message in messages)
    assert all("بخش " in message for message in messages)
    combined = "\n".join(messages)
    for index in range(1, 55):
        assert combined.count(f"<td>Tehran {index} ") == 1
    assert "Tehran 1 " in combined and "Tehran 54 " in combined
    assert ". Tehran " not in combined
    assert not combined.endswith("━━━━━━━━━━━━━━")


def test_single_ad_that_cannot_fit_is_rejected_not_truncated():
    advertisement = _ad(1, origin_city="T" * 1200, destination_city="D" * 1200)
    with pytest.raises(ActiveFlightReportFormatError, match="single advertisement"):
        format_destination_report(
            _destination(ads=[advertisement]),
            max_length=1000,
        )


def test_each_group_gets_route_count_and_shared_global_advertio_total():
    report = _destination(ads=[_ad(1)], origin="IR")
    report["origin_groups"].append({
        "origin_country": "TR",
        "count": 1,
        "advertisements": [_ad(2, origin_city="Istanbul")],
    })
    report["active_count"] = 2

    messages = format_destination_report(report)
    assert len(messages) == 2
    assert '<th align="center">آگهی‌های 🇮🇷</th>' in messages[0]
    assert '<th align="center">آگهی‌های 🇹🇷</th>' in messages[1]
    assert all('<th align="center">✈️ آگهی‌های Advertio</th>' in message for message in messages)
    assert all('<td align="center"><b>1</b></td><td align="center"><b>700</b></td>' in message for message in messages)
    assert '<h2 align="center"><b>مسیر: 🇮🇷 Iran به 🇨🇦 Canada</b></h2>' in messages[0]
    assert '<h2 align="center"><b>مسیر: 🇹🇷 Turkey به 🇨🇦 Canada</b></h2>' in messages[1]
    assert all("مبدأ:" not in message for message in messages)
    assert all("نمای کلی مسیر" not in message for message in messages)
    assert all("Advertio.net" in message and "@advertio_support" in message for message in messages)



def test_destination_report_resolves_tehran_report_date_only_once(monkeypatch):
    from reports import active_flights_formatter as formatter

    report = _destination(ads=[_ad(1)], origin="IR")
    report["origin_groups"].append({
        "origin_country": "TR",
        "count": 1,
        "advertisements": [_ad(2, origin_city="Istanbul")],
    })
    report["active_count"] = 2
    calls = []

    def changing_report_day(_value):
        calls.append(len(calls))
        # If the formatter resolves the date per origin, the second group
        # would observe a different calendar date.
        return date(2026, 12, 1) if len(calls) == 1 else date(2026, 12, 2)

    monkeypatch.setattr(formatter, "_today", changing_report_day)

    messages = formatter.format_destination_report(report)

    assert len(messages) == 2
    assert calls == [0]
