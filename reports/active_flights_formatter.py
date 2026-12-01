"""Pure Rich Message HTML formatter for destination-specific active flight reports."""
from __future__ import annotations

import html
import math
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


def _country_code(value: object, *, field: str) -> str:
    code = str(value or "").strip().upper()
    if len(code) != 2 or not code.isascii() or not code.isalpha() or code in {"XX", "ZZ"}:
        raise ActiveFlightReportFormatError(f"Invalid {field} country code: {value!r}")
    return code


def _country_label(code: str) -> str:
    name = COUNTRY_NAMES.get(code, code)
    return f"{html.escape(name)} {_country_flag(code)}"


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
    jalali_year, jalali_month, jalali_day = (
        int(part) for part in _jalali(value).split("/")
    )
    jalali_label = (
        f"{jalali_day} {PERSIAN_MONTHS[jalali_month - 1]} {jalali_year}"
    )
    gregorian_label = f"{value.day} {value.strftime('%B')} {value.year}"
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


def _positive_number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _number_label(value: float) -> str:
    return format(value, ".12g")


def _ad_entry(index: int, advertisement: dict, today: date) -> tuple[str, date | None]:
    """Render one advertisement as a single native Rich Message table row."""
    origin_city = _text(advertisement.get("origin_city"), fallback="نامشخص")
    destination_city = _text(advertisement.get("destination_city"), fallback="نامشخص")
    route = f"<b>{index}. {origin_city} ← {destination_city}</b>"

    departure = _flight_date(advertisement.get("departure_date"))
    if departure is None:
        flight_date = "—"
        remaining = "—"
    else:
        jalali, gregorian = _date_labels(departure)
        flight_date = f"{jalali} | {gregorian}"
        remaining = _remaining_label(departure, today)

    details = []
    weight = _positive_number(advertisement.get("weight"))
    if weight is not None:
        unit = _text(advertisement.get("weight_unit"))
        suffix = f" {unit}" if unit else ""
        details.append(f"ظرفیت: {_number_label(weight)}{suffix}")

    quantity = _positive_number(advertisement.get("quantity"))
    if quantity is not None:
        details.append(f"تعداد: {_number_label(quantity)}")

    volume = _positive_number(advertisement.get("volume"))
    if volume is not None:
        unit = _text(advertisement.get("volume_unit"), fallback="m³")
        details.append(f"حجم: {_number_label(volume)} {unit}")

    price = _positive_number(advertisement.get("price"))
    if price is not None:
        currency = _text(advertisement.get("currency"))
        suffix = f" {currency}" if currency else ""
        details.append(f"قیمت: {_number_label(price)}{suffix}")

    details_text = " | ".join(details) if details else "—"
    return (
        "<tr>"
        f"<td>{route}</td>"
        f"<td align=\"center\">{flight_date}</td>"
        f"<td align=\"center\">{remaining}</td>"
        f"<td>{details_text}</td>"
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
    origin: str,
    destination: str,
    active_count: int,
    published_count: int | None,
) -> str:
    published = (
        "اطلاعات در دسترس نیست"
        if published_count is None
        else f"{published_count:,}"
    )
    return (
        "<h1>✈️ گزارش آگهی‌های فعال پرواز</h1>"
        f"<h2><b>مسیر: {_country_label(origin)} به {_country_label(destination)}</b></h2>"
        f"<p>فهرست آگهی‌های فعال این مسیر شامل <b>{active_count:,} آگهی</b> ثبت‌شده در سامانه است.</p>"
        "<p>برای اطلاعات بیشتر و ارتباط با آگهی‌دهنده، به وب‌سایت "
        '<a href="https://advertio.net">Advertio.net</a> یا ربات '
        '<a href="https://t.me/advertio_bot">@advertio_bot</a> مراجعه کنید. '
        'پشتیبانی: <a href="https://t.me/advertio_support">@advertio_support</a></p>'
        "<h3>📊 نمای کلی مسیر</h3>"
        "<ul>"
        f"<li>مجموع آگهی‌های فعال: <b>{active_count:,}</b></li>"
        f"<li>آگهی‌های منتشرشده در Advertio: <b>{published}</b></li>"
        "</ul><hr/>"
    )


def _origin_header(origin: str, count: int, part_label: str | None = None) -> str:
    label = f"📍 <b>مبدأ: {_country_label(origin)}</b>"
    if part_label:
        label += f" | {html.escape(part_label)}"
    return (
        f"<h3>{label}</h3>"
        f"<p>تعداد آگهی از این مبدأ: <b>{count:,}</b></p>"
    )


def _compose_message(
    destination_header: str,
    origin_header: str,
    entries: list[str],
) -> str:
    table_header = (
        "<tr>"
        "<th>مسیر</th>"
        "<th align=\"center\">تاریخ پرواز</th>"
        "<th align=\"center\">زمان باقی‌مانده</th>"
        "<th>جزئیات</th>"
        "</tr>"
    )
    table = (
        "<table bordered striped>"
        "<caption>فهرست آگهی‌های فعال</caption>"
        + table_header
        + "".join(entries)
        + "</table>"
    )
    return destination_header + origin_header + table


def _split_origin_group(
    destination_header: str,
    origin: str,
    advertisements: list[dict],
    today: date,
    max_length: int,
) -> list[str]:
    count = len(advertisements)
    entries = [
        _ad_entry(index, advertisement, today)[0]
        for index, advertisement in enumerate(advertisements, 1)
    ]
    if not entries:
        return []

    # Reserve room for the largest possible page marker before packing. This
    # lets the final page labels be added without ever splitting an ad entry.
    digits = len(str(count))
    maximum_page = "9" * digits
    reserve_label = f"بخش {maximum_page} از {maximum_page}"
    reserved_header = _origin_header(origin, count, reserve_label)

    chunks: list[list[str]] = []
    current: list[str] = []
    for entry in entries:
        proposed = current + [entry]
        candidate = _compose_message(destination_header, reserved_header, proposed)
        if current and (
            _message_length(candidate) > max_length
            or len(proposed) > MAX_RICH_MESSAGE_ROWS
        ):
            chunks.append(current)
            current = [entry]
            single = _compose_message(destination_header, reserved_header, current)
            if (
                _message_length(single) > max_length
                or len(current) > MAX_RICH_MESSAGE_ROWS
            ):
                raise ActiveFlightReportFormatError(
                    "A single advertisement exceeds the Telegram message limit"
                )
        else:
            current = proposed
            if len(current) == 1 and (
                _message_length(candidate) > max_length
                or len(current) > MAX_RICH_MESSAGE_ROWS
            ):
                raise ActiveFlightReportFormatError(
                    "A single advertisement exceeds the Telegram message limit"
                )
    if current:
        chunks.append(current)

    total_parts = len(chunks)
    messages = []
    for part_number, chunk in enumerate(chunks, 1):
        part_label = (
            f"بخش {part_number} از {total_parts}"
            if total_parts > 1 else None
        )
        message = _compose_message(
            destination_header,
            _origin_header(origin, count, part_label),
            chunk,
        )
        if (
            _message_length(message) > max_length
            or len(chunk) > MAX_RICH_MESSAGE_ROWS
        ):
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
    """Format one destination's report into Telegram Rich Message HTML strings.

    Each origin group is a separate message. Every message (including split
    parts) repeats the introduction, route statistics and origin count.
    Empty destinations produce no message. The function performs no I/O.
    """
    if not isinstance(destination_report, dict):
        raise TypeError("destination_report must be a dictionary")
    if isinstance(max_length, bool) or not isinstance(max_length, int):
        raise TypeError("max_length must be an integer")
    if not 1 <= max_length <= MAX_RICH_MESSAGE_LENGTH:
        raise ValueError(
            f"max_length must be between 1 and {MAX_RICH_MESSAGE_LENGTH}"
        )

    destination = _country_code(
        destination_report.get("destination_country"),
        field="destination",
    )
    active_count = destination_report.get("active_count")
    if isinstance(active_count, bool) or not isinstance(active_count, int) or active_count < 0:
        raise ActiveFlightReportFormatError("active_count must be a non-negative integer")

    published_count = destination_report.get("advertio_published_count")
    if published_count is not None and (
        isinstance(published_count, bool)
        or not isinstance(published_count, int)
        or published_count < 0
    ):
        raise ActiveFlightReportFormatError(
            "advertio_published_count must be a non-negative integer or None"
        )

    groups = destination_report.get("origin_groups")
    if not isinstance(groups, list):
        raise ActiveFlightReportFormatError("origin_groups must be a list")

    normalized_groups = []
    total_ads = 0
    for group in groups:
        if not isinstance(group, dict):
            raise ActiveFlightReportFormatError("Each origin group must be a dictionary")
        origin = _country_code(group.get("origin_country"), field="origin")
        advertisements = group.get("advertisements")
        if not isinstance(advertisements, list):
            raise ActiveFlightReportFormatError("Each origin group must have an ad list")
        if not advertisements:
            continue
        if any(not isinstance(advertisement, dict) for advertisement in advertisements):
            raise ActiveFlightReportFormatError("Each advertisement must be a dictionary")
        count = group.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count != len(advertisements):
            raise ActiveFlightReportFormatError(
                "Origin group count must match its advertisement list"
            )
        total_ads += count
        normalized_groups.append((origin, _sort_advertisements(advertisements)))

    if total_ads != active_count:
        raise ActiveFlightReportFormatError(
            "active_count must match the sum of origin-group counts"
        )
    if active_count == 0:
        return []

    current_day = _today(today)
    messages: list[str] = []
    for origin, advertisements in normalized_groups:
        header = _destination_header(
            origin, destination, active_count, published_count
        )
        messages.extend(
            _split_origin_group(
                header, origin, advertisements, current_day, max_length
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
    """Format one origin group as a Rich Message table while retaining destination-wide statistics.

    This lets the publisher isolate a malformed origin group without losing
    valid groups for the same destination.
    """
    if not isinstance(destination_report, dict):
        raise TypeError("destination_report must be a dictionary")
    if isinstance(max_length, bool) or not isinstance(max_length, int):
        raise TypeError("max_length must be an integer")
    if not 1 <= max_length <= MAX_RICH_MESSAGE_LENGTH:
        raise ValueError(
            f"max_length must be between 1 and {MAX_RICH_MESSAGE_LENGTH}"
        )

    destination = _country_code(
        destination_report.get("destination_country"),
        field="destination",
    )
    active_count = destination_report.get("active_count")
    if isinstance(active_count, bool) or not isinstance(active_count, int) or active_count < 0:
        raise ActiveFlightReportFormatError("active_count must be a non-negative integer")

    published_count = destination_report.get("advertio_published_count")
    if published_count is not None and (
        isinstance(published_count, bool)
        or not isinstance(published_count, int)
        or published_count < 0
    ):
        raise ActiveFlightReportFormatError(
            "advertio_published_count must be a non-negative integer or None"
        )

    groups = destination_report.get("origin_groups")
    if not isinstance(groups, list) or not any(
        candidate is origin_group or candidate == origin_group
        for candidate in groups
    ):
        raise ActiveFlightReportFormatError(
            "origin_group must belong to destination_report"
        )
    if not isinstance(origin_group, dict):
        raise ActiveFlightReportFormatError("origin_group must be a dictionary")

    origin = _country_code(origin_group.get("origin_country"), field="origin")
    advertisements = origin_group.get("advertisements")
    if not isinstance(advertisements, list):
        raise ActiveFlightReportFormatError("Each origin group must have an ad list")
    if any(not isinstance(advertisement, dict) for advertisement in advertisements):
        raise ActiveFlightReportFormatError("Each advertisement must be a dictionary")
    count = origin_group.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count != len(advertisements):
        raise ActiveFlightReportFormatError(
            "Origin group count must match its advertisement list"
        )
    if not advertisements:
        return []

    current_day = _today(today)
    header = _destination_header(
        origin, destination, active_count, published_count
    )
    return _split_origin_group(
        header, origin, _sort_advertisements(advertisements), current_day, max_length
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
