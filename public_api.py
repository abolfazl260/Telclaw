"""Unauthenticated text-ingestion endpoint for trusted external producers.

This endpoint intentionally has no authentication layer. Deploy it behind an
appropriate network boundary or reverse-proxy policy when exposure is a concern.
"""

import logging
import re
from datetime import datetime

from aiohttp import web

from services.message_service import MessageService

logger = logging.getLogger(__name__)

MAX_TEXT_LENGTH = 100_000
MAX_CHANNEL_LENGTH = 128
MAX_DATE_LENGTH = 64
MAX_SENDER_USERNAME_LENGTH = 32
SENDER_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def _validate_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")

    channel_username = payload.get("channel_username")
    if not isinstance(channel_username, str) or not channel_username.strip():
        raise ValueError("channel_username must be a non-empty string")
    channel_username = channel_username.strip()
    if len(channel_username) > MAX_CHANNEL_LENGTH:
        raise ValueError(f"channel_username must be at most {MAX_CHANNEL_LENGTH} characters")

    message_id = payload.get("message_id")
    if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
        raise ValueError("message_id must be a positive integer")

    date_value = payload.get("date")
    if not isinstance(date_value, str) or not date_value.strip() or len(date_value) > MAX_DATE_LENGTH:
        raise ValueError("date must be an ISO-8601 datetime with timezone")
    try:
        parsed_date = datetime.fromisoformat(date_value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("date must be a valid ISO-8601 datetime with timezone") from exc
    if parsed_date.tzinfo is None or parsed_date.utcoffset() is None:
        raise ValueError("date must include a timezone offset")

    message_text = payload.get("text")
    if not isinstance(message_text, str) or not message_text.strip():
        raise ValueError("text must be a non-empty string")
    if len(message_text) > MAX_TEXT_LENGTH:
        raise ValueError(f"text must be at most {MAX_TEXT_LENGTH} characters")

    sender_id = payload.get("sender_id")
    if sender_id is not None:
        if isinstance(sender_id, bool) or not isinstance(sender_id, int) or sender_id <= 0:
            raise ValueError("sender_id must be a positive integer when provided")

    sender_username = payload.get("sender_username")
    if sender_username is not None:
        if not isinstance(sender_username, str):
            raise ValueError("sender_username must be a string when provided")
        sender_username = sender_username.strip().lstrip("@")
        if not sender_username:
            sender_username = None
        elif (len(sender_username) > MAX_SENDER_USERNAME_LENGTH
              or not SENDER_USERNAME_RE.fullmatch(sender_username)):
            raise ValueError("sender_username must be a valid Telegram username (5-32 letters, digits, or underscores)")

    return {
        "channel_username": channel_username,
        "message_id": message_id,
        "date_str": parsed_date.isoformat(),
        "text": message_text,
        "sender_id": sender_id,
        "sender_username": sender_username,
    }


async def create_message(request):
    if not request.content_type or request.content_type.lower() != "application/json":
        return web.json_response(
            {"success": False, "error": "Content-Type must be application/json"},
            status=415,
        )

    try:
        payload = await request.json()
        message = _validate_payload(payload)
    except (ValueError, TypeError):
        return web.json_response(
            {"success": False, "error": "Invalid JSON request or message fields"},
            status=400,
        )

    try:
        created = MessageService().save_external_message(**message)
    except Exception:
        logger.exception("Public API message persistence failed")
        return web.json_response(
            {"success": False, "error": "Message could not be saved"},
            status=500,
        )

    return web.json_response(
        {"success": True, "created": bool(created), "duplicate": not bool(created)},
        status=201 if created else 200,
    )


def install(app):
    """Register the public endpoint on the existing aiohttp application."""
    app.router.add_post("/api/v1/messages", create_message)
