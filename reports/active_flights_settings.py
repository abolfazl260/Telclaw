"""Persistent Back Office settings and last-run state for active flight reports.

The existing runtime_settings key/value table is reused so this feature does not
introduce a second settings store or require a schema migration.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from collections.abc import Mapping

from storage.database import get_connection


DEFAULT_DESTINATION_CHANNELS = {
    "CA": "@canada_cargo",
    "DE": "@German_Advertio_transfer",
    "RU": "@cargo_advertio_ru",
    "IT": "@italy_cargo_advertio",
}
DESTINATION_NAMES = {"CA": "Canada", "DE": "Germany", "RU": "Russia", "IT": "Italy"}
DEFAULT_ALL_COUNTRIES_CHANNEL = "@Advertio_cargo"

AUTO_ENABLED_KEY = "ACTIVE_FLIGHT_REPORT_AUTO_ENABLED"
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _key(country: str, suffix: str) -> str:
    return f"ACTIVE_FLIGHT_REPORT_{country}_{suffix}"


def _parse_bool(value, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"{field} must be true or false")


def _normalize_channel(value, *, country: str) -> str:
    channel = str(value or "").strip()
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{4,31}", channel):
        return channel
    if re.fullmatch(r"-[0-9]{5,20}", channel):
        return channel
    raise ValueError(
        f"Invalid Telegram channel for {country}; use @channel_username or a negative chat ID"
    )


def initialize():
    """Register default destinations and the global opt-in without overwriting edits."""
    import backoffice_settings

    backoffice_settings.initialize()
    defaults = {AUTO_ENABLED_KEY: "false"}
    for country, channel in DEFAULT_DESTINATION_CHANNELS.items():
        defaults[_key(country, "ENABLED")] = "true"
        defaults[_key(country, "CHANNEL")] = channel
    defaults[_key("ALL", "ENABLED")] = "true"
    defaults[_key("ALL", "CHANNEL")] = DEFAULT_ALL_COUNTRIES_CHANNEL

    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    try:
        conn.executemany(
            """INSERT OR IGNORE INTO runtime_settings(key,value,updated_at,updated_by)
               VALUES(?,?,?,NULL)""",
            [(key, value, now) for key, value in defaults.items()],
        )
        conn.commit()
    finally:
        conn.close()


def _stored_values():
    initialize()
    conn = get_connection()
    try:
        return {
            row["key"]: row["value"]
            for row in conn.execute(
                "SELECT key,value FROM runtime_settings WHERE key LIKE 'ACTIVE_FLIGHT_REPORT_%'"
            ).fetchall()
        }
    finally:
        conn.close()


def get_settings():
    values = _stored_values()
    destinations = {}
    for country, default_channel in DEFAULT_DESTINATION_CHANNELS.items():
        destinations[country] = {
            "country": country,
            "name": DESTINATION_NAMES[country],
            "enabled": _parse_bool(
                values.get(_key(country, "ENABLED"), "true"),
                field=f"{country} enabled",
            ),
            "channel": values.get(_key(country, "CHANNEL"), default_channel),
            "latest_status": values.get(_key(country, "LAST_STATUS"), "never"),
            "latest_attempt_at": values.get(_key(country, "LAST_ATTEMPT_AT")),
            "latest_success_at": values.get(_key(country, "LAST_SUCCESS_AT")),
            "latest_active_count": _optional_int(values.get(_key(country, "LAST_ACTIVE_COUNT"))),
            "latest_advertio_count": _optional_int(values.get(_key(country, "LAST_ADVERTIO_COUNT"))),
            "latest_messages_sent": _optional_int(values.get(_key(country, "LAST_MESSAGES_SENT"))),
            "latest_error": values.get(_key(country, "LAST_ERROR")),
        }
    all_countries = {
        "country": "ALL",
        "name": "All countries",
        "enabled": _parse_bool(
            values.get(_key("ALL", "ENABLED"), "true"),
            field="ALL enabled",
        ),
        "channel": values.get(_key("ALL", "CHANNEL"), DEFAULT_ALL_COUNTRIES_CHANNEL),
        "latest_status": values.get(_key("ALL", "LAST_STATUS"), "never"),
        "latest_attempt_at": values.get(_key("ALL", "LAST_ATTEMPT_AT")),
        "latest_success_at": values.get(_key("ALL", "LAST_SUCCESS_AT")),
        "latest_active_count": _optional_int(values.get(_key("ALL", "LAST_ACTIVE_COUNT"))),
        "latest_advertio_count": _optional_int(values.get(_key("ALL", "LAST_ADVERTIO_COUNT"))),
        "latest_messages_sent": _optional_int(values.get(_key("ALL", "LAST_MESSAGES_SENT"))),
        "latest_error": values.get(_key("ALL", "LAST_ERROR")),
    }
    return {
        "auto_enabled": _parse_bool(values.get(AUTO_ENABLED_KEY, "false"), field="auto_enabled"),
        "destinations": destinations,
        "all_countries": all_countries,
    }


def _optional_int(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def save_settings(*, auto_enabled, destinations, all_countries=None, admin_id=None):
    """Validate all values first, then persist the complete form atomically."""
    enabled_auto = _parse_bool(auto_enabled, field="auto_enabled")
    if not isinstance(destinations, Mapping):
        raise TypeError("destinations must be a mapping")

    normalized = {}
    for country, values in destinations.items():
        code = str(country or "").strip().upper()
        if code not in DEFAULT_DESTINATION_CHANNELS:
            raise ValueError(f"Unknown active flight destination: {country!r}")
        if not isinstance(values, Mapping):
            raise TypeError(f"Settings for {code} must be a mapping")
        normalized[code] = {
            "enabled": _parse_bool(values.get("enabled", False), field=f"{code} enabled"),
            "channel": _normalize_channel(values.get("channel"), country=code),
        }

    normalized_all = None
    if all_countries is not None:
        if not isinstance(all_countries, Mapping):
            raise TypeError("all_countries must be a mapping")
        normalized_all = {
            "enabled": _parse_bool(
                all_countries.get("enabled", False), field="ALL enabled"
            ),
            "channel": _normalize_channel(
                all_countries.get("channel"), country="ALL"
            ),
        }

    now = datetime.now(timezone.utc).isoformat()
    updates = [(AUTO_ENABLED_KEY, "true" if enabled_auto else "false")]
    if normalized_all is not None:
        updates.extend([
            (_key("ALL", "ENABLED"), "true" if normalized_all["enabled"] else "false"),
            (_key("ALL", "CHANNEL"), normalized_all["channel"]),
        ])
    for country, values in normalized.items():
        updates.extend([
            (_key(country, "ENABLED"), "true" if values["enabled"] else "false"),
            (_key(country, "CHANNEL"), values["channel"]),
        ])

    initialize()
    conn = get_connection()
    try:
        conn.executemany(
            """INSERT INTO runtime_settings(key,value,updated_at,updated_by)
               VALUES(?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                 value=excluded.value,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",
            [
                (key, value, now, int(admin_id) if admin_id is not None else None)
                for key, value in updates
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return get_settings()


def enabled_destination_channels():
    settings = get_settings()
    return {
        country: item["channel"]
        for country, item in settings["destinations"].items()
        if item["enabled"]
    }


def enabled_all_countries_channel():
    """Return the global all-countries Telegram channel when enabled."""
    item = get_settings().get("all_countries") or {}
    if not item.get("enabled"):
        return None
    channel = str(item.get("channel") or "").strip()
    return channel or None


def record_publish_results(report, result, *, admin_id=None):
    """Persist per-destination attempt state and retain the last successful timestamp."""
    destinations_report = (
        report.get("destinations", {}) if isinstance(report, dict) else {}
    )
    result_destinations = (
        result.get("destinations", {}) if isinstance(result, dict) else {}
    )
    now = datetime.now(timezone.utc).isoformat()
    updates = []

    for country, outcome in result_destinations.items():
        code = str(country or "").strip().upper()
        if (
            code != "ALL" and code not in DEFAULT_DESTINATION_CHANNELS
        ) or not isinstance(outcome, dict):
            continue
        detail = (
            report.get("all_countries", {})
            if code == "ALL" and isinstance(report, dict)
            else destinations_report.get(code, {})
        )
        if not isinstance(detail, dict):
            detail = {}
        sent = max(0, int(outcome.get("sent") or 0))
        errors = []
        for group in outcome.get("groups", []):
            if isinstance(group, dict) and group.get("error"):
                errors.append(str(group["error"]))
        error_text = "\n".join(errors)[:1000] or None
        status = str(outcome.get("status") or "skipped")
        values = {
            "LAST_STATUS": status,
            "LAST_ATTEMPT_AT": now,
            "LAST_ACTIVE_COUNT": detail.get("active_count"),
            "LAST_ADVERTIO_COUNT": detail.get("advertio_published_count"),
            "LAST_MESSAGES_SENT": sent,
            "LAST_ERROR": error_text or "",
        }
        if sent > 0:
            values["LAST_SUCCESS_AT"] = now
        for suffix, value in values.items():
            updates.append((_key(code, suffix), "" if value is None else str(value)))

    _write_runtime_values(updates, admin_id=admin_id)


def record_publish_failure(destination_codes, error, *, admin_id=None):
    now = datetime.now(timezone.utc).isoformat()
    message = str(error)[:1000]
    updates = []
    for value in destination_codes:
        country = str(value or "").strip().upper()
        if country != "ALL" and country not in DEFAULT_DESTINATION_CHANNELS:
            continue
        updates.extend([
            (_key(country, "LAST_STATUS"), "failed"),
            (_key(country, "LAST_ATTEMPT_AT"), now),
            (_key(country, "LAST_ERROR"), message),
        ])
    _write_runtime_values(updates, admin_id=admin_id)


def _write_runtime_values(updates, *, admin_id=None):
    if not updates:
        return
    initialize()
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    try:
        conn.executemany(
            """INSERT INTO runtime_settings(key,value,updated_at,updated_by)
               VALUES(?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                 value=excluded.value,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",
            [
                (key, value, now, int(admin_id) if admin_id is not None else None)
                for key, value in updates
            ],
        )
        conn.commit()
    finally:
        conn.close()
