"""Pure Rich Message HTML formatter for destination-specific active flight reports."""
from __future__ import annotations

import html
from datetime import date, datetime
from typing import Iterable

from monitoring.transfer_live import (
    COUNTRY_NAMES,
    TEHRAN_TZ,
    _country_flag,
    _jalali,
)


MAX_RICH_MESSAGE_LENGTH = 30000
MAX_RICH_MESSAGE_ROWS = 100  # Conservative: table cells count toward Rich Message block limits.
PERSIAN_MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)


class ActiveFlightReportFormatError(ValueError):
    """Raised when a report cannot be rendered without losing an ad."""


def _today(value: date | datetime | None) -> date:
    if value is None:
        return datetime.now(TEHRAN_TZ).date()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("The report time must include a timezone")
        return value.astimezone(TEHRAN_TZ).date()
    if isinstance(value, date):
        return value
    raise TypeError("today must be a date, an aware datetime, or None")


def resolve_report_date(value: date | datetime | None = None) -> date:
    """Resolve one Tehran calendar date for a complete report publication."""
    return _today(value)


def _country_code(value: object, *, field: str) -> str:
    code = str(value or "").strip().upper()
    if len(code) != 2 or not code.isascii() or not code.isalpha() or code in {"XX", "ZZ"}:
        raise ActiveFlightReportFormatError(f"Invalid {field} country code: {value!r}")
    return code


def _country_label(code: str) -> str:
    name = COUNTRY_NAMES.get(code, code)
    return f"{html.escape(name)} {_country_flag(code)}"


def _country_route_label(code: str) -> str:
    """Render a route country with its flag before its English name."""
    name = COUNTRY_NAMES.get(code, code)
    return f"{_country_flag(code)} {html.escape(name)}"


def _text(value: object, *, fallback: str | None = None) -> str | None:
    if value is None:
        return fallback
    result = str(value).strip()
    if not result:
        return fallback
    return html.escape(result)


def _flight_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _date_labels(value: date) -> tuple[str, str]:
    _, jalali_month, jalali_day = (
        int(part) for part in _jalali(value).split("/")
    )
    jalali_label = f"{jalali_day} {PERSIAN_MONTHS[jalali_month - 1]}"
    gregorian_label = f"{value.day} {value.strftime('%b')}"
    return jalali_label, gregorian_label


def _remaining_label(departure: date, today: date) -> str:
    days = (departure - today).days
    if days < 0:
        return "تاریخ گذشته"
    if days == 0:
        return "امروز"
    if days == 1:
        return "فردا"
    return f"{days} روز باقی‌مانده"


def _ad_entry(advertisement: dict, today: date) -> tuple[str, date | None]:
    """Render one advertisement as origin, destination and a three-line date cell."""
    origin_city = _text(advertisement.get("origin_city"), fallback="نامشخص")
    destination_city = _text(advertisement.get("destination_city"), fallback="نامشخص")

    departure = _flight_date(advertisement.get("departure_date"))
    if departure is None:
        date_cell = "—"
    else:
        jalali, gregorian = _date_labels(departure)
        remaining = _remaining_label(departure, today)
        date_cell = f"{jalali}<br/>{remaining}<br/>{gregorian}"

    return (
        "<tr>"
        f"<td>{origin_city}</td>"
        f"<td>{destination_city}</td>"
        f'<td align="center">{date_cell}</td>'
        "</tr>"
    ), departure


def _sort_advertisements(advertisements: Iterable[dict]) -> list[dict]:
    indexed = list(enumerate(advertisements))

    def key(item):
        original_index, advertisement = item
        departure = _flight_date(advertisement.get("departure_date"))
        row_id = advertisement.get("message_row_id")
        try:
            stable_id = int(row_id)
        except (TypeError, ValueError, OverflowError):
            stable_id = original_index
        return (departure is None, departure or date.max, stable_id, original_index)

    return [advertisement for _, advertisement in sorted(indexed, key=key)]


def _message_length(value: str) -> int:
    # Count the complete HTML source conservatively. Telegram Rich Messages
    # allow 32,768 characters and 500 blocks; this formatter keeps a 30,000
    # UTF-16-unit ceiling and a separate table-row ceiling below those limits.
    return len(value.encode("utf-16-le")) // 2


def _destination_header(
    origin: str | None,
    destination: str,
    route_active_count: int | None = None,
    advertio_published_total_count: int | None = None,
) -> str:
    """Render a plain-text-sized route title without a heading element."""
    if origin:
        route = f"{_country_route_label(origin)} به {_country_route_label(destination)}"
    else:
        return f"آگهی های فعال به {_country_route_label(destination)}"
    return f"آگهی های فعال مسیر {route}"


def _contact_footer() -> str:
    """Render the standard contact section."""
    return (
        "<blockquote>"
        "<p><b>ℹ️ راه‌های ارتباط و پیگیری</b></p>"
        '<p>🌐 <a href="https://advertio.net"><b>Advertio.net</b></a> · وب‌سایت</p>'
        '<p>✈️ <a href="https://t.me/advertio_bot"><b>@advertio_bot</b></a> · ربات تلگرام</p>'
        '<p>🎧 <a href="https://t.me/advertio_support">@advertio_support</a> <b>پشتیبانی</b></p>'
        "</blockquote>"
    )


def _part_header(part_label: str | None = None) -> str:
    """Render only the pagination marker; route countries are already in the title."""
    if not part_label:
        return ""
    return html.escape(part_label)


def _compose_message(
    destination_header: str,
    origin_header: str,
    statistics: str,
    entries: list[str],
) -> str:
    table_header = (
        "<tr>"
        "<th>مبدأ</th>"
        "<th>مقصد</th>"
        '<th align="center">تاریخ</th>'
        "</tr>"
    )
    table = (
        "<table bordered striped>"
        + table_header
        + "".join(entries)
        + "</table>"
    )
    return destination_header + origin_header + statistics + table + _contact_footer()


def _statistics_table(origin: str, count: int, published_total: int | None) -> str:
    published = (
        str(published_total)
        if published_total is not None
        else "اطلاعات در دسترس نیست"
    )
    return (
        "<table bordered>"
        "<tr>"
        f'<th align="center">آگهی‌های {_country_flag(origin)}</th>'
        '<th align="center">✈️ آگهی‌های Advertio</th>'
        "</tr><tr>"
        f'<td align="center"><b>{count}</b></td>'
        f'<td align="center"><b>{html.escape(published)}</b></td>'
        "</tr></table>"
    )

def _split_origin_group(
    destination_header: str,
    origin_header: str,
    statistics: str,
    advertisements: list[dict],
    today: date,
    max_length: int,
) -> list[str]:
    entries = [_ad_entry(advertisement, today)[0] for advertisement in advertisements]
    if not entries:
        return []

    digits = len(str(len(entries)))
    reserve_label = _part_header(f"بخش {'9' * digits} از {'9' * digits}")
    chunks: list[list[str]] = []
    current: list[str] = []
    for entry in entries:
        proposed = current + [entry]
        candidate = _compose_message(destination_header, reserve_label, statistics, proposed)
        if current and (
            _message_length(candidate) > max_length
            or len(proposed) > MAX_RICH_MESSAGE_ROWS
        ):
            chunks.append(current)
            current = [entry]
            single = _compose_message(destination_header, reserve_label, statistics, current)
            if _message_length(single) > max_length:
                raise ActiveFlightReportFormatError(
                    "A single advertisement exceeds the Telegram message limit"
                )
        else:
            current = proposed
            if len(current) == 1 and _message_length(candidate) > max_length:
                raise ActiveFlightReportFormatError(
                    "A single advertisement exceeds the Telegram message limit"
                )
    if current:
        chunks.append(current)

    messages = []
    total_parts = len(chunks)
    for part_number, chunk in enumerate(chunks, 1):
        part_label = f"بخش {part_number} از {total_parts}" if total_parts > 1 else None
        message = _compose_message(
            destination_header,
            _part_header(part_label),
            statistics,
            chunk,
        )
        if _message_length(message) > max_length or len(chunk) > MAX_RICH_MESSAGE_ROWS:
            raise ActiveFlightReportFormatError(
                "Formatted message exceeds the configured Telegram limit"
            )
        messages.append(message)
    return messages


def format_destination_report(
    destination_report: dict,
    *,
    today: date | datetime | None = None,
    max_length: int = MAX_RICH_MESSAGE_LENGTH,
) -> list[str]:
    """Format each origin group as its own route report."""
    if not isinstance(destination_report, dict):
        raise TypeError("destination_report must be a dictionary")
    if isinstance(max_length, bool) or not isinstance(max_length, int):
        raise TypeError("max_length must be an integer")
    if not 1 <= max_length <= MAX_RICH_MESSAGE_LENGTH:
        raise ValueError(
            f"max_length must be between 1 and {MAX_RICH_MESSAGE_LENGTH}"
        )

    destination = _country_code(
        destination_report.get("destination_country"), field="destination"
    )
    active_count = destination_report.get("active_count")
    if isinstance(active_count, bool) or not isinstance(active_count, int) or active_count < 0:
        raise ActiveFlightReportFormatError("active_count must be a non-negative integer")

    published_total_count = destination_report.get("advertio_published_total_count")
    if published_total_count is not None and (
        isinstance(published_total_count, bool)
        or not isinstance(published_total_count, int)
        or published_total_count < 0
    ):
        raise ActiveFlightReportFormatError(
            "advertio_published_total_count must be a non-negative integer or None"
        )

    groups = destination_report.get("origin_groups")
    if not isinstance(groups, list):
        raise ActiveFlightReportFormatError("origin_groups must be a list")

    total_ads = 0
    for group in groups:
        if not isinstance(group, dict):
            raise ActiveFlightReportFormatError("Each origin group must be a dictionary")
        advertisements = group.get("advertisements")
        if not isinstance(advertisements, list):
            raise ActiveFlightReportFormatError("Each origin group must have an ad list")
        count = group.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count != len(advertisements):
            raise ActiveFlightReportFormatError(
                "Origin group count must match its advertisement list"
            )
        if any(not isinstance(ad, dict) for ad in advertisements):
            raise ActiveFlightReportFormatError("Each advertisement must be a dictionary")
        if advertisements:
            _country_code(group.get("origin_country"), field="origin")
            total_ads += count

    if total_ads != active_count:
        raise ActiveFlightReportFormatError(
            "active_count must match the sum of origin-group counts"
        )
    if active_count == 0:
        return []

    # Resolve the report date once so every origin group uses the same Tehran
    # calendar day, even if formatting crosses local midnight.
    current_day = resolve_report_date(today)
    messages = []
    for group in groups:
        if group.get("advertisements"):
            messages.extend(
                format_origin_group_report(
                    destination_report,
                    group,
                    today=current_day,
                    max_length=max_length,
                )
            )
    return messages


def format_origin_group_report(
    destination_report: dict,
    origin_group: dict,
    *,
    today: date | datetime | None = None,
    max_length: int = MAX_RICH_MESSAGE_LENGTH,
) -> list[str]:
    """Format one origin group with route-specific and global statistics."""
    if not isinstance(destination_report, dict):
        raise TypeError("destination_report must be a dictionary")
    if not isinstance(origin_group, dict):
        raise ActiveFlightReportFormatError("origin_group must be a dictionary")
    if isinstance(max_length, bool) or not isinstance(max_length, int):
        raise TypeError("max_length must be an integer")
    if not 1 <= max_length <= MAX_RICH_MESSAGE_LENGTH:
        raise ValueError(
            f"max_length must be between 1 and {MAX_RICH_MESSAGE_LENGTH}"
        )

    destination = _country_code(
        destination_report.get("destination_country"), field="destination"
    )
    groups = destination_report.get("origin_groups")
    if not isinstance(groups, list) or not any(
        candidate is origin_group or candidate == origin_group for candidate in groups
    ):
        raise ActiveFlightReportFormatError(
            "origin_group must belong to destination_report"
        )

    origin = _country_code(origin_group.get("origin_country"), field="origin")
    advertisements = origin_group.get("advertisements")
    if not isinstance(advertisements, list):
        raise ActiveFlightReportFormatError("Each origin group must have an ad list")
    if any(not isinstance(ad, dict) for ad in advertisements):
        raise ActiveFlightReportFormatError("Each advertisement must be a dictionary")
    count = origin_group.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count != len(advertisements):
        raise ActiveFlightReportFormatError(
            "Origin group count must match its advertisement list"
        )
    if not advertisements:
        return []

    published_total = destination_report.get("advertio_published_total_count")
    if published_total is not None and (
        isinstance(published_total, bool)
        or not isinstance(published_total, int)
        or published_total < 0
    ):
        raise ActiveFlightReportFormatError(
            "advertio_published_total_count must be a non-negative integer or None"
        )

    current_day = _today(today)
    route = (
        f"مسیر: {_country_route_label(origin)} به {_country_route_label(destination)}"
    )
    header = f'<h2 align="center"><b>{route}</b></h2>'
    statistics = _statistics_table(origin, count, published_total)
    return _split_origin_group(
        header,
        "",
        statistics,
        _sort_advertisements(advertisements),
        current_day,
        max_length,
    )


def format_active_flight_reports(
    report: dict,
    *,
    today: date | datetime | None = None,
    max_length: int = MAX_RICH_MESSAGE_LENGTH,
) -> dict[str, list[str]]:
    """Format every destination in a report-builder result; empty groups vanish."""
    if not isinstance(report, dict) or not isinstance(report.get("destinations"), dict):
        raise TypeError("report must contain a destinations dictionary")
    formatted = {}
    for destination, destination_report in report["destinations"].items():
        if not isinstance(destination_report, dict):
            raise TypeError("each destination report must be a dictionary")
        if str(destination).strip().upper() != str(
            destination_report.get("destination_country", "")
        ).strip().upper():
            raise ActiveFlightReportFormatError(
                "Destination key does not match destination_country"
            )
        messages = format_destination_report(
            destination_report, today=today, max_length=max_length
        )
        if messages:
            formatted[str(destination).strip().upper()] = messages
    return formatted
