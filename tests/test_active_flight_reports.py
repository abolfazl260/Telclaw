"""Tests for the read-only active flight report data builder."""
from datetime import datetime, timedelta, timezone

import pytest

import config
from delivery.advertio_cargo import AdvertioCargoService
from reports.active_flights import build_active_flight_reports
from storage import database
from monitoring.transfer_live import TEHRAN_TZ


@pytest.fixture
def flight_report_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_NAME", str(tmp_path / "active-flights.sqlite3"))
    database.initialize_db()
    AdvertioCargoService._ensure_tables()
    return config.ADVERTIO_BASE_URL.rstrip("/")


def _add_flight(
    message_id,
    *,
    origin="IR",
    destination="CA",
    departure_days=5,
    sender_id=None,
    ai_status="processed",
    ai_category="transferlist",
):
    now = datetime.now(timezone.utc)
    departure = (
        datetime.now(TEHRAN_TZ).date() + timedelta(days=departure_days)
    ).isoformat()
    with database.get_connection() as conn:
        cursor = conn.execute(
            """INSERT INTO messages(
                   channel_username, message_id, text, date, sender_id,
                   sender_username, processing_status, ai_status, ai_category
               ) VALUES('flight-report-test', ?, ?, ?, ?, ?, 'processed', ?, ?)""",
            (
                message_id, f"Flight listing {message_id}", now.isoformat(),
                sender_id, f"sender_{sender_id}" if sender_id is not None else None,
                ai_status, ai_category,
            ),
        )
        row_id = int(cursor.lastrowid)
        conn.execute(
            """INSERT INTO transferlist(
                   processed_message_id, title, description,
                   origin_city, origin_country, destination_city, destination_country,
                   departure_date, departure_time, airline, flight_number,
                   weight, weight_unit, quantity, price, currency
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id, f"Listing {message_id}", "Flight description",
                "Origin City", origin, "Destination City", destination,
                departure, "10:30", "Example Air", "EA100",
                12.5, "kg", 1, 25, "EUR",
            ),
        )
        conn.commit()
        return row_id


def _record_advertio_publication(row_id, host, *, delivery_status="sent",
                                  remote_status="Active", lead_id=None):
    lead_id = lead_id or f"lead-{row_id}"
    now = datetime.now(timezone.utc).isoformat()
    with database.get_connection() as conn:
        conn.execute(
            """INSERT INTO advertio_cargo_deliveries(
                   processed_message_id, status, lead_id, updated_at
               ) VALUES(?, ?, ?, ?)""",
            (row_id, delivery_status, lead_id, now),
        )
        conn.execute(
            """INSERT INTO advertio_listing_identity(
                   host, source_name, external_id, category, local_id,
                   lead_id, remote_status
               ) VALUES(?, ?, ?, 'cargo', ?, ?, ?)""",
            (host, f"source-{row_id}", str(row_id), row_id, lead_id, remote_status),
        )
        conn.commit()


def test_reports_reuse_transferlive_cohort_and_group_by_origin(flight_report_db):
    _add_flight(1, origin="IR", destination="CA", departure_days=2, sender_id=100)
    # Same sender, route and departure date is a repost, not a second active trip.
    _add_flight(2, origin="IR", destination="CA", departure_days=2, sender_id=100)
    _add_flight(3, origin="TR", destination="CA", departure_days=4, sender_id=200)
    _add_flight(4, origin="DE", destination="RU", departure_days=6, sender_id=300)
    _add_flight(8, origin="IR", destination="IT", departure_days=5, sender_id=800)
    _add_flight(5, origin="IR", destination="CA", departure_days=-1, sender_id=400)
    _add_flight(6, origin="??", destination="CA", departure_days=3, sender_id=500)
    _add_flight(7, origin="IR", destination="CA", departure_days=3,
                sender_id=600, ai_status="failed")

    report = build_active_flight_reports()

    canada = report["destinations"]["CA"]
    assert canada["active_count"] == 2
    assert [(group["origin_country"], group["count"])
            for group in canada["origin_groups"]] == [("IR", 1), ("TR", 1)]
    assert sum(group["count"] for group in canada["origin_groups"]) == canada["active_count"]
    assert [ad["message_row_id"] for group in canada["origin_groups"]
            for ad in group["advertisements"]] == [1, 3]
    assert report["destinations"]["DE"]["active_count"] == 0
    assert report["destinations"]["RU"]["active_count"] == 1
    assert report["destinations"]["IT"]["active_count"] == 1
    assert report["advertio_published_total_count"] == 0
    assert {
        item["advertio_published_total_count"]
        for item in report["destinations"].values()
    } == {0}
    assert report["generated_at"].endswith("+03:30")


def test_advertio_count_uses_sent_active_records_and_either_route_country(flight_report_db):
    host = flight_report_db
    active_destination = _add_flight(11, origin="DE", destination="CA", sender_id=110)
    active_origin = _add_flight(12, origin="CA", destination="RU", sender_id=120)
    pending_review = _add_flight(13, origin="IR", destination="CA", sender_id=130)
    same_country = _add_flight(14, origin="CA", destination="CA", sender_id=140)
    duplicate_delivery = _add_flight(15, origin="IR", destination="CA", sender_id=150)
    wrong_country = _add_flight(16, origin="DE", destination="RU", sender_id=160)
    italy_destination = _add_flight(17, origin="IR", destination="IT", sender_id=170)

    _record_advertio_publication(active_destination, host)
    _record_advertio_publication(active_origin, host)
    _record_advertio_publication(
        pending_review, host, remote_status="PendingReview"
    )
    _record_advertio_publication(same_country, host)
    _record_advertio_publication(
        duplicate_delivery, host, delivery_status="already_existed"
    )
    _record_advertio_publication(wrong_country, host)
    _record_advertio_publication(italy_destination, host)

    report = build_active_flight_reports()
    assert report["destinations"]["CA"]["advertio_published_count"] == 3
    assert report["destinations"]["RU"]["advertio_published_count"] == 2
    assert report["destinations"]["DE"]["advertio_published_count"] == 2
    assert report["destinations"]["IT"]["advertio_published_count"] == 1
    assert report["advertio_published_total_count"] == 5
    assert {
        item["advertio_published_total_count"]
        for item in report["destinations"].values()
    } == {5}


def test_all_country_scope_discovers_destinations_not_in_fixed_channel_list(flight_report_db):
    united_states = _add_flight(31, origin="IR", destination="US", sender_id=310)
    japan = _add_flight(32, origin="CA", destination="JP", sender_id=320)
    _record_advertio_publication(united_states, flight_report_db)

    report = build_active_flight_reports("ALL")

    assert set(report["destinations"]) == {"JP", "US"}
    assert report["destinations"]["US"]["active_count"] == 1
    assert report["destinations"]["JP"]["active_count"] == 1
    assert report["all_countries"]["active_count"] == 2
    assert report["all_countries"]["advertio_published_count"] == 1
    assert report["advertio_published_total_count"] == 1
    assert {
        item["advertio_published_total_count"]
        for item in report["destinations"].values()
    } == {1}
    assert report["all_countries"]["destination_count"] == 2


def test_custom_destinations_are_normalized_and_validated(flight_report_db):
    _add_flight(21, origin="IR", destination="CA", sender_id=210)
    _add_flight(22, origin="IR", destination="IT", sender_id=220)

    report = build_active_flight_reports([" ca ", "CA", "RU", "IT"])
    assert list(report["destinations"]) == ["CA", "RU", "IT"]
    assert report["destinations"]["CA"]["active_count"] == 1
    assert report["destinations"]["RU"]["active_count"] == 0
    assert report["destinations"]["IT"]["active_count"] == 1

    with pytest.raises(ValueError, match="Invalid destination country code"):
        build_active_flight_reports(["Canada"])
