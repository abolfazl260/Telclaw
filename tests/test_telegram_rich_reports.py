import pytest

from monitoring.telegram_monitor import TelegramMonitor


@pytest.mark.asyncio
async def test_operational_report_is_sent_as_rtl_telegram_rich_message(monkeypatch):
    monitor = TelegramMonitor()
    monitor.enabled = True

    persisted = []
    calls = []
    monkeypatch.setattr(
        "monitoring.telegram_monitor.database.record_system_activity",
        lambda *args: persisted.append(args),
    )
    monkeypatch.setattr(
        "monitoring.telegram_monitor.database.get_monitor_subscribers",
        lambda: [{"chat_id": 123}, {"chat_id": 456}],
    )
    monitor._is_admin_chat = lambda chat_id: int(chat_id) == 123

    async def fake_api(method, payload):
        calls.append((method, payload))

    monitor._api = fake_api

    await monitor.report(
        "crawl",
        {"channel": "@sample<script>", "saved": 12, "status": "completed"},
    )

    assert len(persisted) == 1
    assert len(calls) == 1
    method, payload = calls[0]
    assert method == "sendRichMessage"
    assert payload["chat_id"] == 123
    assert "parse_mode" not in payload
    rich = payload["rich_message"]
    assert rich["is_rtl"] is True
    assert rich["skip_entity_detection"] is False
    assert "<h1>" in rich["html"]
    assert "<table bordered striped compact>" in rich["html"]
    assert "<th>شاخص</th><th>مقدار</th>" in rich["html"]
    assert "<td>کانال</td>" in rich["html"]
    assert "@sample&lt;script&gt;" in rich["html"]
    assert "<b>12</b>" in rich["html"]
    assert "<b>تکمیل شد</b>" in rich["html"]
