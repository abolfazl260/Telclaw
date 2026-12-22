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
        sender_id=None, sender_username=None,
    ):
        """Persist a text-only external message in the existing crawler schema.

        External producers supply the same channel/message identity pair used by
        the Telegram collector. Optional contact metadata is stored in the
        existing sender_id/sender_username columns. The original text is retained
        in raw_text for normal reprocessing. The repository/database unique
        constraint provides idempotency for the (channel_username, message_id)
        pair and returns False for duplicates.

        Input validation belongs to the transport/API boundary. This method is
        deliberately a small persistence adapter and does not start processing.
        """
        return self.repository.insert(
            channel_username=channel_username,
            message_id=message_id,
            text=text,
            raw_text=text,
            cleaned_text=None,
            date_str=date_str,
            sender_id=sender_id,
            sender_username=sender_username,
        )

    def initialize(self):
        self.repository.initialize()
