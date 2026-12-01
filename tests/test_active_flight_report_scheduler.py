import asyncio
from datetime import date

import pytest

from reports import active_flights, active_flights_publisher, active_flights_settings
from services import scheduler_service as scheduler_module
from services.scheduler_service import SchedulerService


class FakeMonitor:
    token = "test-active-flight-bot-token"

    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.errors = []

    async def report(self, stage, stats):
        self.events.append(f"report:{stage}")

    async def broadcast_transfer_live(self):
        self.events.append("transfer-live")

    async def error(self, *args):
        self.errors.append(args)


class FakeStageControl:
    def is_skip_requested(self, stage):
        return False

    def consume_skip(self, stage):
        return None


@pytest.mark.asyncio
async def test_active_flight_auto_report_is_skipped_when_global_setting_is_off(monkeypatch):
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor()
    monkeypatch.setattr(active_flights_settings, "get_settings", lambda: {"auto_enabled": False})

    def unexpected(*args, **kwargs):
        raise AssertionError("report builder must not run while auto publishing is disabled")

    monkeypatch.setattr(active_flights, "build_active_flight_reports", unexpected)
    result = await scheduler._publish_active_flight_reports()

    assert result == {"status": "disabled", "sent": 0, "failed": 0}


@pytest.mark.asyncio
async def test_active_flight_auto_report_uses_enabled_destinations_and_records_result(monkeypatch):
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor()
    report = {"generated_at": "2026-12-01T10:00:00+03:30", "destinations": {"CA": {"active_count": 2}}}
    result = {"sent": 1, "failed": 0, "destinations": {"CA": {"status": "sent", "sent": 1, "groups": []}}}
    calls = []

    monkeypatch.setattr(active_flights_settings, "get_settings", lambda: {"auto_enabled": True})
    monkeypatch.setattr(active_flights_settings, "enabled_destination_channels", lambda: {"CA": "@canada_cargo"})
    monkeypatch.setattr(active_flights, "build_active_flight_reports", lambda countries: (calls.append(("build", tuple(countries))) or report))

    async def publish(monitor, channels, *, report):
        assert scheduler._pipeline_lock.locked()
        calls.append(("publish", dict(channels), monitor))
        return result

    monkeypatch.setattr(active_flights_publisher, "publish_active_flight_reports", publish)
    recorded = []
    monkeypatch.setattr(active_flights_settings, "record_publish_results", lambda actual_report, actual_result: recorded.append((actual_report, actual_result)))

    actual = await scheduler._publish_active_flight_reports()

    assert actual is result
    assert calls[0] == ("build", ("CA",))
    assert calls[1] == ("publish", {"CA": "@canada_cargo"}, scheduler.monitor)
    assert recorded == [(report, result)]


@pytest.mark.asyncio
async def test_active_flight_auto_report_includes_all_countries_channel(monkeypatch):
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor()
    settings = {
        "auto_enabled": True,
        "all_countries": {
            "enabled": True,
            "channel": "@Advertio_cargo",
        },
    }
    monkeypatch.setattr(active_flights_settings, "get_settings", lambda: settings)
    monkeypatch.setattr(
        active_flights_settings,
        "enabled_destination_channels",
        lambda: {"CA": "@canada_cargo"},
    )
    built = []
    report = {
        "destinations": {
            "CA": {
                "destination_country": "CA",
                "active_count": 1,
                "advertio_published_count": 0,
                "origin_groups": [],
            },
        },
        "all_countries": {
            "active_count": 5,
            "advertio_published_count": 2,
            "destination_count": 5,
        },
    }
    monkeypatch.setattr(
        active_flights,
        "build_active_flight_reports",
        lambda countries: (built.append(tuple(countries)) or report),
    )

    async def publish(_monitor, channels, *, report):
        assert channels == {
            "CA": "@canada_cargo",
            "ALL": "@Advertio_cargo",
        }
        return {
            "sent": 1,
            "failed": 0,
            "destinations": {
                "CA": {"status": "sent", "sent": 1, "groups": []},
                "ALL": {"status": "sent", "sent": 1, "groups": []},
            },
        }

    monkeypatch.setattr(active_flights_publisher, "publish_active_flight_reports", publish)
    recorded = []
    monkeypatch.setattr(
        active_flights_settings,
        "record_publish_results",
        lambda actual_report, actual_result: recorded.append((actual_report, actual_result)),
    )

    result = await scheduler._publish_active_flight_reports()

    assert built == [("CA", "ALL")]
    assert result["sent"] == 1
    assert recorded == [(report, result)]


@pytest.mark.asyncio
async def test_active_flight_auto_report_failure_is_persisted_and_does_not_escape(monkeypatch):
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor()
    failures = []

    monkeypatch.setattr(active_flights_settings, "get_settings", lambda: {"auto_enabled": True})
    monkeypatch.setattr(active_flights_settings, "enabled_destination_channels", lambda: {"DE": "@German_Advertio_transfer"})

    def fail_build(countries):
        raise RuntimeError("simulated report failure")

    monkeypatch.setattr(active_flights, "build_active_flight_reports", fail_build)
    monkeypatch.setattr(active_flights_settings, "record_publish_failure", lambda countries, error: failures.append((tuple(countries), error)))

    result = await scheduler._publish_active_flight_reports()

    assert result["status"] == "failed"
    assert failures == [(("DE",), "RuntimeError: simulated report failure")]
    assert scheduler.monitor.errors
    assert "simulated report failure" in scheduler.monitor.errors[0][2]


async def _cancel_after_cycle(monkeypatch):
    async def cancel_sleep(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler_module.asyncio, "sleep", cancel_sleep)


@pytest.mark.asyncio
async def test_full_cycle_publishes_active_flight_report_immediately_after_transfer_live(monkeypatch):
    events = []
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor(events)
    scheduler.stage_control = FakeStageControl()

    class CrawlJob:
        async def run_channel(self, *args, **kwargs):
            return {"status": "completed", "saved": 1}

    scheduler.crawl_job = CrawlJob()

    async def post_pipeline(*args, **kwargs):
        events.append("post-crawl-pipeline")
        return {}, {}, {}

    async def publish_active_reports():
        events.append("active-flight-report")

    scheduler._run_post_crawl_pipeline = post_pipeline
    scheduler._publish_active_flight_reports = publish_active_reports
    await _cancel_after_cycle(monkeypatch)

    with pytest.raises(asyncio.CancelledError):
        await scheduler._run_cycle(
            object(), ["source"], 60, date(2026, 12, 1), date(2026, 12, 1),
            "all", channel_interval_minutes=0,
        )

    assert events.index("post-crawl-pipeline") < events.index("transfer-live")
    assert events.index("active-flight-report") == events.index("transfer-live") + 1


@pytest.mark.asyncio
async def test_single_channel_stopped_crawl_does_not_publish_full_cycle_reports(monkeypatch):
    events = []
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor(events)
    scheduler.stage_control = FakeStageControl()

    class CrawlJob:
        async def run_channel(self, *args, **kwargs):
            return {"status": "stopped", "stopped": True}

    scheduler.crawl_job = CrawlJob()

    async def post_pipeline(*args, **kwargs):
        events.append("post-crawl-pipeline")

    async def publish_active_reports():
        events.append("active-flight-report")

    scheduler._run_post_crawl_pipeline = post_pipeline
    scheduler._publish_active_flight_reports = publish_active_reports
    await _cancel_after_cycle(monkeypatch)

    with pytest.raises(asyncio.CancelledError):
        await scheduler._run_cycle(
            object(), ["only-source"], 60, date(2026, 12, 1), date(2026, 12, 1),
            "all", channel_interval_minutes=0,
        )

    assert "post-crawl-pipeline" not in events
    assert "transfer-live" not in events
    assert "active-flight-report" not in events


@pytest.mark.asyncio
async def test_active_flight_auto_report_holds_the_shared_pipeline_lock(monkeypatch):
    scheduler = SchedulerService.__new__(SchedulerService)
    scheduler.monitor = FakeMonitor()
    scheduler._pipeline_lock = asyncio.Lock()
    lock = scheduler._pipeline_lock
    monkeypatch.setattr(active_flights_settings, "get_settings", lambda: {"auto_enabled": True})
    monkeypatch.setattr(
        active_flights_settings,
        "enabled_destination_channels",
        lambda: {"CA": "@canada_cargo"},
    )
    monkeypatch.setattr(
        active_flights,
        "build_active_flight_reports",
        lambda countries: {
            "destinations": {
                "CA": {
                    "destination_country": "CA",
                    "active_count": 0,
                    "advertio_published_count": 0,
                    "origin_groups": [],
                }
            }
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
    monkeypatch.setattr(active_flights_settings, "record_publish_results", lambda *_args: None)

    await scheduler._publish_active_flight_reports()

    assert not lock.locked()
