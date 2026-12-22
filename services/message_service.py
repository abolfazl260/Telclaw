"""Application service for message persistence use-cases."""

from storage.message_repository import MessageRepository


class MessageService:
    """Own the application-facing message persistence contract."""

    def __init__(self, repository=None):
        self.repository = repository or MessageRepository()

    def save_collected_message(self, **message):
        return self.repository.insert(**message)

    def save_external_message(
        self, *, channel_username, message_id, date_str, text,
        sender_id=None, sender_username=None, has_media=False,
        media_type=None, media_path=None, media_paths=None,
    ):
        """Persist an external message in the existing crawler schema.

        External producers use the same channel/message identity pair as the
        Telegram collector. Contact metadata and optional locally downloaded
        media are stored in existing messages columns; raw text is preserved
        for normal reprocessing. The database unique constraint provides
        idempotency for (channel_username, message_id).
        """
        message_fields = {
            "channel_username": channel_username,
            "message_id": message_id,
            "text": text,
            "raw_text": text,
            "cleaned_text": None,
            "date_str": date_str,
            "sender_id": sender_id,
            "sender_username": sender_username,
        }
        if has_media:
            message_fields.update(
                has_media=True,
                media_type=media_type or "photo",
                media_path=media_path,
                media_paths=media_paths,
            )
        return self.repository.insert(**message_fields)

    def initialize(self):
        self.repository.initialize()
