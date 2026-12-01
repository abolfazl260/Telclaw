"""Persistence and Back Office controls for active flight reports."""
import asyncio

import pytest
from aiohttp import web

import backoffice_settings
import backoffice_web
import config
from backoffice_operations import BackofficeOperations
from reports import active_flights_settings
from storage import database


@pytest.fixture
def active_report_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_NAME", str(tmp_path / "active-flight-backoffice.sqlite3"))
    database.initialize_db()
    active_flights_settings.initialize()
    return tmp_path / "active-flight-backoffice.sqlite3"


def test_defaults_register_all_destinations_and_persist_admin_changes(active_report_db):
    defaults = active_flights_settings.get_settings()

    assert defaults["auto_enabled"] is False
    assert defaults["destinations"]["CA"]["channel"] == "@canada_cargo"
    assert defaults["destinations"]["DE"]["channel"] == "@German_Advertio_transfer"
    assert defaults["destinations"]["RU"]["channel"] == "@cargo_advertio_ru"
    assert defaults["destinations"]["IT"]["name"] == "Italy"
    assert defaults["destinations"]["IT"]["channel"] == "@italy_cargo_advertio"
    assert defaults["all_countries"]["name"] == "All countries"
    assert defaults["all_countries"]["channel"] == "@Advertio_cargo"
    assert defaults["all_countries"]["enabled"] is True
    assert all(item["enabled"] for item in defaults["destinations"].values())

    updated = active_flights_settings.save_settings(
        auto_enabled=True,
        destinations={
            "CA": {"enabled": False, "channel": "@new_canada_channel"},
            "DE": {"enabled": True, "channel": "-1001234567890"},
            "RU": {"enabled": False, "channel": "@cargo_advertio_ru"},
            "IT": {"enabled": True, "channel": "@italy_cargo_advertio"},
        },
        all_countries={"enabled": True, "channel": "@Advertio_cargo"},
        admin_id=77,
    )
    assert updated["auto_enabled"] is True
    assert updated["destinations"]["CA"]["enabled"] is False
    assert updated["destinations"]["CA"]["channel"] == "@new_canada_channel"
    assert updated["destinations"]["DE"]["channel"] == "-1001234567890"

    # Reading settings from a fresh SQLite connection returns the saved values.
    reopened = active_flights_settings.get_settings()
    assert reopened["auto_enabled"] is True
    assert reopened["destinations"]["CA"]["channel"] == "@new_canada_channel"
    assert reopened["destinations"]["RU"]["enabled"] is False
    assert reopened["destinations"]["IT"]["channel"] == "@italy_cargo_advertio"
    assert reopened["all_countries"]["enabled"] is True
    assert reopened["all_countries"]["channel"] == "@Advertio_cargo"


@pytest.mark.parametrize(
    "channel",
    ["https://t.me/canada_cargo", "canada_cargo", "@bad name", "@x", ""],
)
def test_invalid_channel_is_rejected_without_partially_saving_settings(active_report_db, channel):
    with pytest.raises(ValueError, match="Invalid Telegram channel"):
        active_flights_settings.save_settings(
            auto_enabled=True,
            destinations={"CA": {"enabled": True, "channel": channel}},
        )

    assert active_flights_settings.get_settings()["auto_enabled"] is False


def test_publish_result_metadata_is_persisted_per_destination(active_report_db):
    report = {
        "all_countries": {
            "active_count": 22,
            "advertio_published_count": 18,
        },
        "destinations": {
            "CA": {
                "active_count": 12,
                "advertio_published_count": 146,
            },
            "DE": {
                "active_count": 4,
                "advertio_published_count": None,
            },
        }
    }
    result = {
        "destinations": {
            "ALL": {
                "status": "sent", "sent": 5, "failed": 0,
                "groups": [{"destination_country": "US", "origin_country": "IR",
                            "sent": 5, "failed": 0}],
            },
            "CA": {
                "status": "sent", "sent": 3, "failed": 0,
                "groups": [{"origin_country": "IR", "sent": 3, "failed": 0}],
            },
            "DE": {
                "status": "partial", "sent": 1, "failed": 1,
                "groups": [{"origin_country": "TR", "sent": 1, "failed": 1,
                           "error": "Telegram rejected target"}],
            },
        }
    }

    active_flights_settings.record_publish_results(report, result, admin_id=55)
    settings = active_flights_settings.get_settings()
    canada = settings["destinations"]["CA"]
    germany = settings["destinations"]["DE"]
    all_countries = settings["all_countries"]

    assert all_countries["latest_status"] == "sent"
    assert all_countries["latest_active_count"] == 22
    assert all_countries["latest_advertio_count"] == 18
    assert all_countries["latest_messages_sent"] == 5
    assert all_countries["latest_success_at"]
    assert canada["latest_status"] == "sent"
    assert canada["latest_active_count"] == 12
    assert canada["latest_advertio_count"] == 146
    assert canada["latest_messages_sent"] == 3
    assert canada["latest_attempt_at"]
    assert canada["latest_success_at"]
    assert germany["latest_status"] == "partial"
    assert germany["latest_advertio_count"] is None
    assert germany["latest_messages_sent"] == 1
    assert "Telegram rejected target" in germany["latest_error"]
    assert germany["latest_success_at"]


class FakeMonitor:
    token = "test-active-flight-bot-token"

    async def _api(self, method, payload):
        return {"ok": True, "result": {"message_id": 1}}


@pytest.mark.asyncio
async def test_manual_all_publishes_enabled_destinations_even_when_auto_is_disabled(
    active_report_db, monkeypatch
):
    from monitoring import telegram_monitor
    from reports import active_flights, active_flights_publisher

    settings = active_flights_settings.get_settings()
    active_flights_settings.save_settings(
        auto_enabled=False,
        destinations={
            country: {
                "enabled": country != "DE",
                "channel": item["channel"],
            }
            for country, item in settings["destinations"].items()
        },
        all_countries={"enabled": True, "channel": "@Advertio_cargo"},
    )
    monitor = FakeMonitor()
    built = []
    sent = []

    monkeypatch.setattr(telegram_monitor, "get_telegram_monitor", lambda: monitor)

    def fake_builder(countries):
        built.append(tuple(countries))
        return {
            "generated_at": "2026-12-01T10:00:00+03:30",
            "destinations": {
                country: {
                    "destination_country": country,
                    "active_count": 0,
                    "advertio_published_count": 0,
                    "origin_groups": [],
                }
                for country in countries
            },
        }

    async def fake_publish(actual_monitor, channels, *, report):
        sent.append((actual_monitor, dict(channels), report))
        return {
            "sent": 0,
            "failed": 0,
            "destinations": {
                country: {
                    "channel": channel, "status": "skipped",
                    "messages_total": 0, "sent": 0, "failed": 0,
                    "groups": [], "reason": "no_active_advertisements",
                }
                for country, channel in channels.items()
            },
        }

    monkeypatch.setattr(active_flights, "build_active_flight_reports", fake_builder)
    monkeypatch.setattr(active_flights_publisher, "publish_active_flight_reports", fake_publish)
    monkeypatch.setattr("backoffice_operations.database.record_system_activity", lambda *a, **k: None)

    operations = BackofficeOperations()
    operations.start_active_flight_report_publish(requested_by=99)
    await operations._tasks["active_flight_reports"]

    state = operations.state("active_flight_reports")
    assert state["status"] == "completed"
    assert built == [("CA", "RU", "IT", "ALL")]
    assert sent[0][0] is monitor
    assert sent[0][1] == {
        "CA": "@canada_cargo",
        "RU": "@cargo_advertio_ru",
        "IT": "@italy_cargo_advertio",
        "ALL": "@Advertio_cargo",
    }
    assert state["result"]["manual"] is True
    assert active_flights_settings.get_settings()["destinations"]["CA"]["latest_status"] == "skipped"


@pytest.mark.asyncio
async def test_one_destination_manual_action_can_publish_even_when_destination_is_disabled(
    active_report_db, monkeypatch
):
    from monitoring import telegram_monitor
    from reports import active_flights, active_flights_publisher

    current = active_flights_settings.get_settings()
    active_flights_settings.save_settings(
        auto_enabled=False,
        destinations={
            country: {
                "enabled": country != "IT",
                "channel": item["channel"],
            }
            for country, item in current["destinations"].items()
        },
    )
    selected = []
    monkeypatch.setattr(telegram_monitor, "get_telegram_monitor", lambda: FakeMonitor())
    monkeypatch.setattr(
        active_flights, "build_active_flight_reports",
        lambda countries: {
            "destinations": {
                country: {
                    "destination_country": country,
                    "active_count": 0,
                    "advertio_published_count": 0,
                    "origin_groups": [],
                }
                for country in countries
            }
        },
    )

    async def fake_publish(_monitor, channels, *, report):
        selected.append(dict(channels))
        return {
            "sent": 0, "failed": 0,
            "destinations": {
                country: {
                    "status": "skipped", "sent": 0, "failed": 0, "groups": []
                }
                for country in channels
            },
        }

    monkeypatch.setattr(active_flights_publisher, "publish_active_flight_reports", fake_publish)
    monkeypatch.setattr("backoffice_operations.database.record_system_activity", lambda *a, **k: None)

    operations = BackofficeOperations()
    operations.start_active_flight_report_publish(destination="IT", requested_by=99)
    await operations._tasks["active_flight_reports"]

    assert selected == [{"IT": "@italy_cargo_advertio"}]
    assert operations.state("active_flight_reports")["status"] == "completed"


@pytest.mark.asyncio
async def test_duplicate_manual_operation_is_rejected_while_one_is_running(
    active_report_db, monkeypatch
):
    from monitoring import telegram_monitor
    from reports import active_flights, active_flights_publisher

    gate = asyncio.Event()
    monkeypatch.setattr(telegram_monitor, "get_telegram_monitor", lambda: FakeMonitor())

    async def blocked_publish(_monitor, _channels, *, report):
        await gate.wait()
        return {"sent": 0, "failed": 0, "destinations": {}}

    monkeypatch.setattr(
        active_flights, "build_active_flight_reports",
        lambda countries: {"destinations": {}},
    )
    monkeypatch.setattr(active_flights_publisher, "publish_active_flight_reports", blocked_publish)
    monkeypatch.setattr("backoffice_operations.database.record_system_activity", lambda *a, **k: None)

    operations = BackofficeOperations()
    operations.start_active_flight_report_publish(requested_by=10)
    with pytest.raises(RuntimeError, match="already running"):
        operations.start_active_flight_report_publish(requested_by=10)

    gate.set()
    await operations._tasks["active_flight_reports"]


@pytest.mark.asyncio
async def test_settings_page_shows_destination_configuration_and_manual_actions(
    active_report_db, monkeypatch
):
    monkeypatch.setattr(backoffice_settings, "rows", lambda: [])
    monkeypatch.setattr(backoffice_web, "render_ai_provider_status", lambda *_args: "")

    class FakeOperations:
        def state(self, name):
            assert name == "active_flight_reports"
            return {
                "name": name, "status": "idle", "started_at": None,
                "finished_at": None, "result": None, "error": None,
                "requested_by": None, "params": {},
            }

    class Request(dict):
        query = {}
        app = {"operations": FakeOperations()}

    response = await backoffice_web.settings_page(Request({
        "session": {"csrf": "csrf-token", "admin_id": 99},
        "csp_nonce": "nonce",
    }))

    assert response.status == 200
    assert "Active Flight Reports" in response.text
    assert 'name="auto_enabled"' in response.text
    assert 'name="CA_channel"' in response.text
    assert 'name="DE_enabled"' in response.text
    assert 'name="RU_channel"' in response.text
    assert 'name="IT_enabled"' in response.text
    assert 'name="IT_channel"' in response.text
    assert 'name="ALL_enabled"' in response.text
    assert 'name="ALL_channel"' in response.text
    assert 'value="ALL"' in response.text
    assert 'value="all"' in response.text
    assert 'value="CA"' in response.text
    assert "Last successful publish:" in response.text
    assert "Advertio published count:" in response.text


def test_backoffice_registers_report_settings_and_manual_publishing_routes(active_report_db):
    app = backoffice_web.create_app()
    paths = {route.resource.canonical for route in app.router.routes()}
    assert "/settings/active-flight-reports/save" in paths
    assert "/settings/active-flight-reports/publish" in paths
    for handler in app.on_cleanup:
        # Cleanup is async and the test creates no active tasks.
        pass



@pytest.mark.asyncio
async def test_settings_post_persists_values_and_redirects(active_report_db):
    class Request(dict):
        async def post(self):
            return {
                "auto_enabled": "1",
                "CA_enabled": "1",
                "CA_channel": "@canada_cargo",
                "DE_channel": "@german_report",
                "RU_enabled": "1",
                "RU_channel": "@russia_report",
                "IT_enabled": "1",
                "IT_channel": "@italy_cargo_advertio",
                "ALL_enabled": "1",
                "ALL_channel": "@Advertio_cargo",
            }

    request = Request(session={"admin_id": 321})
    with pytest.raises(web.HTTPSeeOther) as redirect:
        await backoffice_web.save_active_flight_report_settings(request)

    assert redirect.value.location == "/settings?notice=flight_reports_saved"
    settings = active_flights_settings.get_settings()
    assert settings["auto_enabled"] is True
    assert settings["destinations"]["CA"]["enabled"] is True
    assert settings["destinations"]["DE"]["enabled"] is False
    assert settings["destinations"]["RU"]["channel"] == "@russia_report"
    assert settings["destinations"]["IT"]["enabled"] is True
    assert settings["destinations"]["IT"]["channel"] == "@italy_cargo_advertio"
    assert settings["all_countries"]["enabled"] is True
    assert settings["all_countries"]["channel"] == "@Advertio_cargo"


@pytest.mark.asyncio
async def test_manual_publish_action_passes_selected_destination_to_operations():
    calls = []

    class FakeOperations:
        def start_active_flight_report_publish(self, destination=None, requested_by=None):
            calls.append((destination, requested_by))
            return {"status": "queued"}

    class Request(dict):
        app = {"operations": FakeOperations()}

        async def post(self):
            return {"destination": "CA"}

    request = Request(session={"admin_id": 456})
    with pytest.raises(web.HTTPSeeOther) as redirect:
        await backoffice_web.publish_active_flight_report_action(request)

    assert redirect.value.location == "/settings?notice=flight_report_started"
    assert calls == [("CA", 456)]


@pytest.mark.asyncio
async def test_manual_all_countries_action_targets_global_channel():
    calls = []

    class FakeOperations:
        def start_active_flight_report_publish(self, destination=None, requested_by=None):
            calls.append((destination, requested_by))

    class Request(dict):
        app = {"operations": FakeOperations()}

        async def post(self):
            return {"destination": "ALL"}

    request = Request(session={"admin_id": 321})
    with pytest.raises(web.HTTPSeeOther):
        await backoffice_web.publish_active_flight_report_action(request)

    assert calls == [("ALL", 321)]


@pytest.mark.asyncio
async def test_manual_publish_all_action_uses_enabled_destination_selection():
    calls = []

    class FakeOperations:
        def start_active_flight_report_publish(self, destination=None, requested_by=None):
            calls.append((destination, requested_by))

    class Request(dict):
        app = {"operations": FakeOperations()}

        async def post(self):
            return {"destination": "all"}

    request = Request(session={"admin_id": 789})
    with pytest.raises(web.HTTPSeeOther):
        await backoffice_web.publish_active_flight_report_action(request)

    assert calls == [(None, 789)]


@pytest.mark.asyncio
async def test_manual_publish_uses_the_same_scheduler_pipeline_lock(active_report_db, monkeypatch):
    from types import SimpleNamespace
    from monitoring import telegram_monitor
    from reports import active_flights, active_flights_publisher

    class SharedScheduler:
        def __init__(self):
            self._pipeline_lock = asyncio.Lock()

    scheduler = SharedScheduler()
    console = SimpleNamespace(crawler=SimpleNamespace(scheduler=scheduler))
    operations = BackofficeOperations(console_ui=console)
    lock = scheduler._pipeline_lock
    assert operations.pipeline_lock is lock

    monkeypatch.setattr(telegram_monitor, "get_telegram_monitor", lambda: FakeMonitor())
    monkeypatch.setattr(
        active_flights,
        "build_active_flight_reports",
        lambda countries: {
            "generated_at": "2026-12-01T10:00:00+03:30",
            "destinations": {
                country: {
                    "destination_country": country,
                    "active_count": 0,
                    "advertio_published_count": 0,
                    "origin_groups": [],
                }
                for country in countries
            },
        },
    )

    async def publish(_monitor, _channels, *, report):
        assert lock.locked()
        return {
            "sent": 0,
            "failed": 0,
            "destinations": {
                "CA": {"status": "skipped", "sent": 0, "failed": 0, "groups": []}
            },
        }

    monkeypatch.setattr(active_flights_publisher, "publish_active_flight_reports", publish)
    monkeypatch.setattr(active_flights_settings, "record_publish_results", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(active_flights_settings, "record_publish_failure", lambda *_args, **_kwargs: None)

    operations.start_active_flight_report_publish(destination="CA", requested_by=44)
    await operations._tasks["active_flight_reports"]

    assert operations.state("active_flight_reports")["status"] == "completed"
    assert not lock.locked()
