"""End-to-end integration tests for active-flight report publication.

These tests use the real SQLite report builder, formatter, publisher and scheduler
entry point. Only the Telegram Bot API is replaced with an in-memory fake.
"""
import asyncio
from datetime import datetime, timedelta

import pytest

import config
from delivery.advertio_cargo import AdvertioCargoService
from monitoring.transfer_live import TEHRAN_TZ
from reports import active_flights_settings
from services.scheduler_service import SchedulerService
from storage import database


class FakeTelegramBot:
    token = "integration-test-token"

    def __init__(self, *, fail_channel=None):
        self.calls = []
        self.fail_channel = fail_channel

    async def _api(self, method, payload):
        self.calls.append((method, dict(payload)))
        if payload["chat_id"] == self.fail_channel:
            raise RuntimeError("simulated Telegram destination failure")
        return {"ok": True, "result": {"message_id": len(self.calls)}}

    async def error(self, *args):
        raise AssertionError(f"Unexpected scheduler-level error alert: {args!r}")


@pytest.fixture
def active_flight_integration_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_NAME", str(tmp_path / "active-flight-integration.sqlite3"))
    database.initialize_db()
    AdvertioCargoService._ensure_tables()
    active_flights_settings.initialize()
    return tmp_path / "active-flight-integration.sqlite3"


def _insert_active_flight(message_id, *, destination, origin="IR"):
    departure = (datetime.now(TEHRAN_TZ).date() + timedelta(days=4)).isoformat()
    created_at = datetime.now(TEHRAN_TZ).isoformat(timespec="seconds")
    with database.get_connection() as conn:
        cursor = conn.execute(
            """INSERT INTO messages(
                   channel_username, message_id, text, date, sender_id,
                   sender_username, processing_status, ai_status, ai_category
               ) VALUES(?, ?, ?, ?, ?, ?, 'processed', 'processed', 'transferlist')""",
            (
                "active-flight-integration",
                message_id,
                f"Cargo flight listing {message_id}",
                created_at,
                8000 + message_id,
                f"integration_sender_{message_id}",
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
                row_id,
                f"Cargo listing {message_id}",
                "Integration test cargo listing",
                "Tehran",
                origin,
                {
                    "CA": "Toronto",
                    "DE": "Berlin",
                    "RU": "Moscow",
                    "IT": "Rome",
                    "US": "New York",
                }[destination],
                destination,
                departure,
                "10:30",
                "Integration Air",
                f"IA{message_id}",
                25,
                "kg",
                1,
                50,
                "EUR",
            ),
        )
        conn.commit()
        return row_id


def _enable_all_destinations():
    defaults = active_flights_settings.DEFAULT_DESTINATION_CHANNELS
    active_flights_settings.save_settings(
        auto_enabled=True,
        destinations={
            country: {"enabled": True, "channel": channel}
            for country, channel in defaults.items()
        },
        all_countries={"enabled": True, "channel": "@Advertio_cargo"},
        admin_id=9001,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail_channel", "expected_sent", "expected_failed"),
    [
        (None, 9, 0),
        ("@German_Advertio_transfer", 8, 1),
    ],
)
async def test_real_report_builder_to_scheduler_publisher_and_sqlite_state(
    active_flight_integration_db,
    monkeypatch,
    fail_channel,
    expected_sent,
    expected_failed,
):
    # Use real DB-backed cohort selection, Rich Message formatting, Bot API
    # payload construction and per-destination state persistence. No network is used.
    _insert_active_flight(1, destination="CA")
    _insert_active_flight(2, destination="DE")
    _insert_active_flight(3, destination="RU")
    _insert_active_flight(4, destination="IT")
    _insert_active_flight(5, destination="US")
    _enable_all_destinations()

    bot = FakeTelegramBot(fail_channel=fail_channel)
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = bot
    scheduler._pipeline_lock = asyncio.Lock()

    result = await scheduler._publish_active_flight_reports()

    assert result["sent"] == expected_sent
    assert result["failed"] == expected_failed
    assert len(bot.calls) == 9
    assert all(method == "sendRichMessage" for method, _ in bot.calls)
    assert all(set(payload) == {"chat_id", "rich_message"} for _, payload in bot.calls)
    assert all(payload["rich_message"]["is_rtl"] is True for _, payload in bot.calls)
    assert all(
        payload["rich_message"]["skip_entity_detection"] is False
        for _, payload in bot.calls
    )
    assert all(
        "<table bordered striped>" in payload["rich_message"]["html"]
        for _, payload in bot.calls
    )
    assert all(
        "<th>مبدأ</th>" in payload["rich_message"]["html"]
        and "<th>مقصد</th>" in payload["rich_message"]["html"]
        and '<th align="center">تاریخ</th>' in payload["rich_message"]["html"]
        and "<blockquote>" in payload["rich_message"]["html"]
        and "<p><b>ℹ️ راه‌های ارتباط و پیگیری</b></p>" in payload["rich_message"]["html"]
        and '<a href="https://t.me/advertio_support">@advertio_support</a> <b>پشتیبانی</b>' in payload["rich_message"]["html"]
        and "نمای کلی مسیر" not in payload["rich_message"]["html"]
        and "<table bordered>" in payload["rich_message"]["html"]
        and '<th align="center">آگهی‌های 🇮🇷</th>' in payload["rich_message"]["html"]
        and '<th align="center">✈️ آگهی‌های Advertio</th>' in payload["rich_message"]["html"]
        and '<td align="center"><b>1</b></td><td align="center"><b>0</b></td>' in payload["rich_message"]["html"]
        and "فهرست آگهی‌های فعال این مسیر شامل" not in payload["rich_message"]["html"]
        for _, payload in bot.calls
    )

    destinations = result["destinations"]
    assert destinations["CA"]["sent"] == 1
    assert destinations["RU"]["sent"] == 1
    assert destinations["IT"]["sent"] == 1
    assert destinations["ALL"]["sent"] == 5
    assert destinations["ALL"]["status"] == "sent"
    assert destinations["CA"]["status"] == "sent"
    assert destinations["RU"]["status"] == "sent"
    assert destinations["IT"]["status"] == "sent"
    assert destinations["DE"]["failed"] == (1 if fail_channel else 0)
    assert destinations["DE"]["status"] == ("failed" if fail_channel else "sent")

    by_channel = {
        payload["chat_id"]: payload["rich_message"]["html"]
        for _, payload in bot.calls
    }
    assert "Canada" in by_channel["@canada_cargo"]
    assert "Germany" in by_channel["@German_Advertio_transfer"]
    assert "Russia" in by_channel["@cargo_advertio_ru"]
    assert "Italy" in by_channel["@italy_cargo_advertio"]
    assert "Rome" in by_channel["@italy_cargo_advertio"]
    global_html = "\n".join(
        payload["rich_message"]["html"]
        for _, payload in bot.calls
        if payload["chat_id"] == "@Advertio_cargo"
    )
    assert "Canada" in global_html
    assert "Germany" in global_html
    assert "Russia" in global_html
    assert "Italy" in global_html
    assert "United States" in global_html
    assert "New York" in global_html
    assert "Tehran" in by_channel["@canada_cargo"]
    assert "Tehran" in by_channel["@German_Advertio_transfer"]
    assert "Tehran" in by_channel["@cargo_advertio_ru"]

    all_settings = active_flights_settings.get_settings()
    persisted = all_settings["destinations"]
    global_state = all_settings["all_countries"]
    assert global_state["latest_status"] == "sent"
    assert global_state["latest_active_count"] == 5
    assert global_state["latest_advertio_count"] == 0
    assert global_state["latest_messages_sent"] == 5
    assert global_state["latest_success_at"]
    for country in ("CA", "RU", "IT"):
        item = persisted[country]
        assert item["latest_status"] == "sent"
        assert item["latest_active_count"] == 1
        assert item["latest_messages_sent"] == 1
        assert item["latest_attempt_at"]
        assert item["latest_success_at"]
        assert not item["latest_error"]

    germany = persisted["DE"]
    assert germany["latest_status"] == ("failed" if fail_channel else "sent")
    assert germany["latest_active_count"] == 1
    assert germany["latest_attempt_at"]
    if fail_channel:
        assert germany["latest_messages_sent"] == 0
        assert "simulated Telegram destination failure" in germany["latest_error"]
        assert germany["latest_success_at"] is None
    else:
        assert germany["latest_messages_sent"] == 1
        assert germany["latest_success_at"]
        assert not germany["latest_error"]
