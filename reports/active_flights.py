"""Read-only data builder for destination-specific active flight reports.

The active cohort is intentionally delegated to monitoring.transfer_live so
this report cannot drift from the existing /transferlive definition.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime
import re
import sqlite3

import config
from monitoring.transfer_live import TEHRAN_TZ, active_transferlive_cohort
from storage import database


DEFAULT_DESTINATIONS = ("CA", "DE", "RU", "IT")

_ADVERTISEMENT_FIELDS = (
    "sender_username",
    "title",
    "description",
    "origin_city",
    "origin_province",
    "origin_country",
    "destination_city",
    "destination_province",
    "destination_country",
    "departure_date",
    "departure_time",
    "arrival_date",
    "arrival_time",
    "airline",
    "flight_number",
    "transport_type",
    "cargo_type",
    "weight",
    "weight_unit",
    "quantity",
    "volume",
    "volume_unit",
    "price",
    "currency",
)


def _normalize_destinations(destinations):
    if destinations is None:
        destinations = DEFAULT_DESTINATIONS
    elif isinstance(destinations, str):
        destinations = (destinations,)

    normalized = []
    for value in destinations:
        country = str(value or "").strip().upper()
        if country == "ALL":
            if country not in normalized:
                normalized.append(country)
            continue
        if not re.fullmatch(r"[A-Z]{2}", country) or country in {"XX", "ZZ"}:
            raise ValueError(f"Invalid destination country code: {value!r}")
        if country not in normalized:
            normalized.append(country)
    return tuple(normalized)


def _table_columns(conn, table_name):
    return {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }


def _advertio_published_counts(conn, destinations):
    """Count known-public cargo leads from the same source as cargo_publication.

    An API submission is not a publication. Only a locally accepted 'sent'
    delivery whose matching Advertio identity has remote_status='Active' is
    counted. The stored remote status is the last status observed at ingest;
    this function deliberately does not make live Advertio requests.
    """
    if not destinations:
        return {}

    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    required_tables = {"advertio_cargo_deliveries", "advertio_listing_identity", "transferlist"}
    if not required_tables.issubset(tables):
        return {country: None for country in destinations}

    required_columns = {
        "advertio_cargo_deliveries": {"processed_message_id", "status", "lead_id"},
        "advertio_listing_identity": {
            "host", "category", "local_id", "lead_id", "remote_status",
        },
        "transferlist": {"processed_message_id", "origin_country", "destination_country"},
    }
    for table, required in required_columns.items():
        if not required.issubset(_table_columns(conn, table)):
            return {country: None for country in destinations}

    placeholders = ",".join("?" for _ in destinations)
    host = str(config.ADVERTIO_BASE_URL or "").rstrip("/")
    try:
        rows = conn.execute(
            f"""SELECT country, COUNT(*) AS published_count
                  FROM (
                    SELECT DISTINCT d.processed_message_id,
                           UPPER(TRIM(t.origin_country)) AS country
                      FROM advertio_cargo_deliveries AS d
                      JOIN advertio_listing_identity AS i
                        ON i.host=? AND i.category='cargo'
                       AND i.local_id=d.processed_message_id
                       AND i.lead_id=d.lead_id
                      JOIN transferlist AS t
                        ON t.processed_message_id=d.processed_message_id
                     WHERE d.status='sent'
                       AND LOWER(TRIM(COALESCE(i.remote_status,'')))='active'
                    UNION
                    SELECT DISTINCT d.processed_message_id,
                           UPPER(TRIM(t.destination_country)) AS country
                      FROM advertio_cargo_deliveries AS d
                      JOIN advertio_listing_identity AS i
                        ON i.host=? AND i.category='cargo'
                       AND i.local_id=d.processed_message_id
                       AND i.lead_id=d.lead_id
                      JOIN transferlist AS t
                        ON t.processed_message_id=d.processed_message_id
                     WHERE d.status='sent'
                       AND LOWER(TRIM(COALESCE(i.remote_status,'')))='active'
                  ) AS published
                 WHERE country IN ({placeholders})
                 GROUP BY country""",
            (host, host, *destinations),
        ).fetchall()
    except sqlite3.OperationalError:
        # Keep a missing/incompatible optional Advertio schema distinguishable
        # from a valid schema that currently has zero published records.
        return {country: None for country in destinations}

    counts = {country: 0 for country in destinations}
    counts.update({row["country"]: int(row["published_count"] or 0) for row in rows})
    return counts


def _advertio_published_total_count(conn):
    """Count distinct cargo listings currently known as Active on Advertio."""
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    required_tables = {"advertio_cargo_deliveries", "advertio_listing_identity", "transferlist"}
    if not required_tables.issubset(tables):
        return None

    required_columns = {
        "advertio_cargo_deliveries": {"processed_message_id", "status", "lead_id"},
        "advertio_listing_identity": {
            "host", "category", "local_id", "lead_id", "remote_status",
        },
        "transferlist": {"processed_message_id", "destination_country"},
    }
    for table, required in required_columns.items():
        if not required.issubset(_table_columns(conn, table)):
            return None

    host = str(config.ADVERTIO_BASE_URL or "").rstrip("/")
    try:
        row = conn.execute(
            """SELECT COUNT(DISTINCT d.processed_message_id) AS published_count
                 FROM advertio_cargo_deliveries AS d
                 JOIN advertio_listing_identity AS i
                   ON i.host=? AND i.category='cargo'
                  AND i.local_id=d.processed_message_id
                  AND i.lead_id=d.lead_id
                 JOIN transferlist AS t
                   ON t.processed_message_id=d.processed_message_id
                WHERE d.status='sent'
                  AND LOWER(TRIM(COALESCE(i.remote_status,'')))='active'
                  AND UPPER(TRIM(COALESCE(t.destination_country,''))) GLOB '[A-Z][A-Z]'
                  AND UPPER(TRIM(COALESCE(t.destination_country,''))) NOT IN ('XX','ZZ')""",
            (host,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row["published_count"] or 0)


def _advertisement(row):
    advertisement = {"message_row_id": int(row["message_row_id"])}
    for field in _ADVERTISEMENT_FIELDS:
        value = row[field]
        if isinstance(value, str):
            value = value.strip() or None
        advertisement[field] = value

    advertisement["origin_country"] = str(
        advertisement["origin_country"] or ""
    ).upper()
    advertisement["destination_country"] = str(
        advertisement["destination_country"] or ""
    ).upper()
    return advertisement


def build_active_flight_reports(destination_countries=None):
    """Build read-only reports for each requested destination country.

    The active source set is exactly the deduplicated cohort used by
    /transferlive. Advertio publication counts are based on confirmed
    Active outcomes recorded for sent cargo deliveries, not active source ads
    or successful API attempts.
    """
    destinations = _normalize_destinations(destination_countries)
    generated_at = datetime.now(TEHRAN_TZ).isoformat(timespec="seconds")
    if not destinations:
        return {"generated_at": generated_at, "destinations": {}}

    include_all_countries = "ALL" in destinations
    requested_countries = tuple(
        country for country in destinations if country != "ALL"
    )
    if include_all_countries:
        country_filter = (
            "UPPER(TRIM(t.destination_country)) GLOB '[A-Z][A-Z]' "
            "AND UPPER(TRIM(t.destination_country)) NOT IN ('XX','ZZ')"
        )
        country_params = ()
    elif requested_countries:
        placeholders = ",".join("?" for _ in requested_countries)
        country_filter = (
            f"UPPER(TRIM(t.destination_country)) IN ({placeholders})"
        )
        country_params = requested_countries
    else:
        return {"generated_at": generated_at, "destinations": {}}

    with closing(database.get_connection()) as conn:
        active_transferlive_cohort(conn, materialize=True)
        rows = conn.execute(
            f"""SELECT m.id AS message_row_id, m.sender_username,
                       t.title, t.description,
                       t.origin_city, t.origin_province, t.origin_country,
                       t.destination_city, t.destination_province, t.destination_country,
                       t.departure_date, t.departure_time, t.arrival_date, t.arrival_time,
                       t.airline, t.flight_number, t.transport_type, t.cargo_type,
                       t.weight, t.weight_unit, t.quantity, t.volume, t.volume_unit,
                       t.price, t.currency
                  FROM live_transfer_ids AS live
                  JOIN messages AS m ON m.id=live.message_row_id
                  JOIN transferlist AS t ON t.processed_message_id=m.id
                 WHERE {country_filter}
                 ORDER BY UPPER(TRIM(t.destination_country)),
                          date(substr(t.departure_date,1,10)),
                          UPPER(TRIM(t.origin_country)), m.id""",
            country_params,
        ).fetchall()
        if include_all_countries:
            discovered = {
                str(row["destination_country"] or "").strip().upper()
                for row in rows
            }
            destinations = tuple(sorted(set(requested_countries) | discovered))
        else:
            destinations = requested_countries
        published_counts = _advertio_published_counts(conn, destinations)
        # One global Advertio count is reused in every destination report.
        all_published_count = _advertio_published_total_count(conn)

    grouped = {country: defaultdict(list) for country in destinations}
    for row in rows:
        destination = str(row["destination_country"] or "").strip().upper()
        origin = str(row["origin_country"] or "").strip().upper()
        if destination in grouped and origin:
            grouped[destination][origin].append(_advertisement(row))

    reports = {}
    for destination in destinations:
        origin_groups = [
            {
                "origin_country": origin,
                "count": len(advertisements),
                "advertisements": advertisements,
            }
            for origin, advertisements in sorted(grouped[destination].items())
        ]
        active_count = sum(group["count"] for group in origin_groups)
        reports[destination] = {
            "destination_country": destination,
            "active_count": active_count,
            "advertio_published_count": published_counts[destination],
            "advertio_published_total_count": all_published_count,
            "origin_groups": origin_groups,
        }

    result = {
        "generated_at": generated_at,
        "destinations": reports,
        "advertio_published_total_count": all_published_count,
    }
    if include_all_countries:
        result["all_countries"] = {
            "active_count": sum(
                item["active_count"] for item in reports.values()
            ),
            "advertio_published_count": all_published_count,
            "destination_count": len(reports),
        }
    return result
