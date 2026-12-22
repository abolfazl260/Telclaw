"""External message persistence against the existing Telegram-shaped schema."""

from contextlib import closing

import pytest

import config
from services.message_service import MessageService
from storage import database
from storage.message_repository import MessageRepository


@pytest.fixture
def external_message_service(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_NAME", str(tmp_path / "external-messages.sqlite3"))
    monkeypatch.setattr(config, "QUEUE_PROCESSING_TIMEOUT_SECONDS", 3600)
    database.initialize_db()
    return MessageService()


def _read_message(channel_username, message_id):
    with closing(database.get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM messages WHERE channel_username=? AND message_id=?",
            (channel_username, message_id),
        ).fetchone()
    return dict(row) if row else None


def test_external_message_uses_existing_message_contract(external_message_service):
    payload = {
        "channel_username": "partner_feed_alpha",
        "message_id": 84021,
        "date_str": "2026-12-22T10:30:00+00:00",
        "text": "Cargo from Tehran to Toronto. Capacity available.",
    }

    assert external_message_service.save_external_message(**payload) is True
    row = _read_message(payload["channel_username"], payload["message_id"])

    assert row is not None
    assert row["id"] > 0
    assert row["channel_username"] == payload["channel_username"]
    assert row["message_id"] == payload["message_id"]
    assert row["date"] == payload["date_str"]
    assert row["text"] == payload["text"]
    assert row["raw_text"] == payload["text"]
    assert row["cleaned_text"] is None

    # No Telegram identity, author, media, or public-message URL is fabricated.
    assert row["channel_id"] is None
    assert row["sender_id"] is None
    assert row["sender_username"] is None
    assert row["sender_type"] is None
    assert row["message_link"] is None
    assert row["has_media"] == 0
    assert row["media_path"] is None
    assert row["media_paths"] is None

    # The existing queue defaults make the record eligible for normal processing.
    assert row["collection_status"] == "collected"
    assert row["processing_status"] == "pending"
    assert row["classification_status"] == "waiting"
    assert row["ai_status"] == "waiting"


def test_external_message_duplicate_is_idempotent_and_does_not_overwrite(
    external_message_service,
):
    original = {
        "channel_username": "partner_feed_alpha",
        "message_id": 84022,
        "date_str": "2026-12-22T10:30:00+00:00",
        "text": "Original message body",
    }
    duplicate = {**original, "text": "Changed body must not replace the original"}

    assert external_message_service.save_external_message(**original) is True
    assert external_message_service.save_external_message(**duplicate) is False

    row = _read_message(original["channel_username"], original["message_id"])
    assert row["text"] == "Original message body"
    assert row["raw_text"] == "Original message body"


def test_same_message_id_is_allowed_for_different_channel_namespaces(
    external_message_service,
):
    common = {
        "message_id": 84023,
        "date_str": "2026-12-22T10:30:00+00:00",
        "text": "Same numeric ID, distinct source channels",
    }

    assert external_message_service.save_external_message(
        channel_username="partner_feed_alpha", **common
    ) is True
    assert external_message_service.save_external_message(
        channel_username="partner_feed_beta", **common
    ) is True

    with closing(database.get_connection()) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE message_id=?",
            (common["message_id"],),
        ).fetchone()[0]
    assert count == 2


def test_external_message_is_visible_to_existing_processing_queue(
    external_message_service,
):
    assert external_message_service.save_external_message(
        channel_username="partner_feed_queue",
        message_id=84024,
        date_str="2026-12-22T10:30:00+00:00",
        text="A message waiting for the existing worker",
    ) is True

    pending = MessageRepository().get_processing_pending(
        limit=10, channel_username="partner_feed_queue"
    )
    assert len(pending) == 1
    assert pending[0]["message_id"] == 84024
    assert pending[0]["raw_text"] == "A message waiting for the existing worker"


def test_external_ingestion_requires_no_schema_migration_or_identity_rebuild(
    external_message_service,
):
    assert external_message_service.save_external_message(
        channel_username="partner_feed_schema",
        message_id=84025,
        date_str="2026-12-22T10:30:00+00:00",
        text="Schema compatibility probe",
    ) is True

    with closing(database.get_connection()) as conn:
        columns = {
            row["name"]: row for row in conn.execute("PRAGMA table_info(messages)")
        }
        assert columns["id"]["pk"] == 1
        assert "source_type" not in columns
        assert "external_id" not in columns

        unique_indexes = []
        for index in conn.execute("PRAGMA index_list(messages)"):
            if index["unique"]:
                index_columns = [
                    row["name"]
                    for row in conn.execute(f"PRAGMA index_info('{index['name']}')")
                ]
                unique_indexes.append(index_columns)
        assert ["channel_username", "message_id"] in unique_indexes

        category_foreign_keys = [
            dict(row) for row in conn.execute("PRAGMA foreign_key_list(transferlist)")
        ]
        assert any(
            fk["table"] == "messages"
            and fk["from"] == "processed_message_id"
            and fk["to"] == "id"
            for fk in category_foreign_keys
        )

        row = conn.execute(
            "SELECT id FROM messages WHERE channel_username=? AND message_id=?",
            ("partner_feed_schema", 84025),
        ).fetchone()
        assert row is not None
        internal_message_id = row["id"]

    # Category tables continue to reference the stable internal messages.id.
    database.save_category_record(internal_message_id, "transferlist", {})
    with closing(database.get_connection()) as conn:
        category_row = conn.execute(
            "SELECT processed_message_id FROM transferlist WHERE processed_message_id=?",
            (internal_message_id,),
        ).fetchone()
    assert category_row["processed_message_id"] == internal_message_id
