"""Telegram Bot publisher for destination-specific active flight reports."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping

from reports.active_flights import build_active_flight_reports
from reports.active_flights_formatter import format_origin_group_report, resolve_report_date
from reports.active_flights_settings import DEFAULT_DESTINATION_CHANNELS

logger = logging.getLogger(__name__)


def _normalize_destination_channels(destination_channels):
    if destination_channels is None:
        destination_channels = DEFAULT_DESTINATION_CHANNELS
    if not isinstance(destination_channels, Mapping):
        raise TypeError("destination_channels must be a mapping")

    normalized = {}
    for value, channel in destination_channels.items():
        country = str(value or "").strip().upper()
        if country != "ALL" and (
            not re.fullmatch(r"[A-Z]{2}", country) or country in {"XX", "ZZ"}
        ):
            raise ValueError(f"Invalid destination country code: {value!r}")
        target = str(channel or "").strip()
        if not target:
            continue
        if any(character.isspace() for character in target):
            raise ValueError(f"Invalid Telegram destination for {country}")
        normalized[country] = target
    return normalized


def _safe_error(monitor, error):
    message = str(error)
    token = str(getattr(monitor, "token", "") or "")
    if token:
        message = message.replace(token, "[REDACTED]")
    return message[:500] or error.__class__.__name__


async def publish_active_flight_reports(
    monitor,
    destination_channels=None,
    *,
    report=None,
    today=None,
):
    """Publish one independently formatted message group per origin route."""
    if not callable(getattr(monitor, "_api", None)):
        raise TypeError("monitor must provide the TelegramMonitor _api method")

    channels = _normalize_destination_channels(destination_channels)
    result = {"sent": 0, "failed": 0, "destinations": {}}
    if not channels:
        return result

    if report is None:
        report = await asyncio.to_thread(
            build_active_flight_reports, tuple(channels)
        )
    if not isinstance(report, dict) or not isinstance(report.get("destinations"), dict):
        raise TypeError("report must contain a destinations dictionary")

    # Resolve once for the whole publication so groups share one calendar day.
    report_day = resolve_report_date(today)

    for destination, channel in channels.items():
        destination_result = {
            "channel": channel,
            "status": "skipped",
            "messages_total": 0,
            "sent": 0,
            "failed": 0,
            "groups": [],
        }
        result["destinations"][destination] = destination_result

        if destination == "ALL":
            destination_reports = sorted(report["destinations"].items())
            if not destination_reports:
                destination_result["reason"] = "no_active_advertisements"
                continue
        else:
            destination_report = report["destinations"].get(destination)
            if destination_report is None:
                destination_result["reason"] = "destination_not_in_report"
                continue
            destination_reports = [(destination, destination_report)]

        for report_country, destination_report in destination_reports:
            if not isinstance(destination_report, dict):
                error = f"{report_country}: destination report must be a dictionary"
                destination_result["failed"] += 1
                destination_result.setdefault("errors", []).append(error)
                result["failed"] += 1
                continue

            report_country_code = str(
                destination_report.get("destination_country") or ""
            ).strip().upper()
            if report_country_code != report_country:
                error = (
                    f"{report_country}: destination key does not match "
                    f"destination_country ({report_country_code or 'missing'})"
                )
                destination_result["failed"] += 1
                destination_result.setdefault("errors", []).append(error)
                result["failed"] += 1
                continue

            origin_groups = destination_report.get("origin_groups")
            if not isinstance(origin_groups, list):
                error = f"{report_country}: origin_groups must be a list"
                destination_result["failed"] += 1
                destination_result.setdefault("errors", []).append(error)
                result["failed"] += 1
                continue

            for origin_group in origin_groups:
                origin = (
                    str(origin_group.get("origin_country") or "").strip().upper()
                    if isinstance(origin_group, dict) else "UNKNOWN"
                )
                group_result = {
                    "destination_country": report_country,
                    "origin_country": origin,
                    "messages_total": 0,
                    "sent": 0,
                    "failed": 0,
                }
                destination_result["groups"].append(group_result)

                try:
                    messages = format_origin_group_report(
                        destination_report,
                        origin_group,
                        today=report_day,
                    )
                except Exception as exc:
                    error = _safe_error(monitor, exc)
                    group_result["failed"] += 1
                    group_result["error"] = error
                    destination_result["failed"] += 1
                    destination_result.setdefault("errors", []).append(
                        f"{report_country}/{origin}: {error}"
                    )
                    result["failed"] += 1
                    logger.warning(
                        "[ACTIVE FLIGHT REPORT] formatting failed destination=%s origin=%s: %s",
                        report_country, origin, error,
                    )
                    continue

                group_result["messages_total"] = len(messages)
                destination_result["messages_total"] += len(messages)
                for part, message in enumerate(messages, 1):
                    payload = {
                        "chat_id": channel,
                        "rich_message": {
                            "html": message,
                            "is_rtl": True,
                            "skip_entity_detection": False,
                        },
                    }
                    try:
                        await monitor._api("sendRichMessage", payload)
                    except Exception as exc:
                        error = _safe_error(monitor, exc)
                        group_result["failed"] += 1
                        group_result["error"] = error
                        destination_result["failed"] += 1
                        result["failed"] += 1
                        logger.warning(
                            "[ACTIVE FLIGHT REPORT] send failed destination=%s origin=%s part=%s/%s: %s",
                            report_country, origin, part, len(messages), error,
                        )
                        continue

                    group_result["sent"] += 1
                    destination_result["sent"] += 1
                    result["sent"] += 1

        if destination_result["failed"]:
            destination_result["status"] = (
                "partial" if destination_result["sent"] else "failed"
            )
        elif destination_result["sent"]:
            destination_result["status"] = "sent"
        elif not destination_result["groups"]:
            destination_result["reason"] = "no_active_advertisements"

    return result
