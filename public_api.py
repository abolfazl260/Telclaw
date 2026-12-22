"""Unauthenticated text and photo ingestion endpoint for trusted producers.

This endpoint intentionally has no authentication layer. Deploy it behind an
appropriate network boundary or reverse-proxy policy when exposure is a concern.
"""

import asyncio
import logging
import re
from datetime import datetime

from aiohttp import web

import config
from collection.external_media_downloader import (
    ExternalMediaError,
    cleanup_external_photos,
    download_external_photos,
)
from services.message_service import MessageService

logger = logging.getLogger(__name__)

MAX_TEXT_LENGTH = 100_000
MAX_CHANNEL_LENGTH = 128
MAX_DATE_LENGTH = 64
MAX_SENDER_USERNAME_LENGTH = 32
SENDER_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
MAX_MEDIA_ITEMS = 10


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
            raise ValueError("sender_id must be a positive integer")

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

    media = payload.get("media")
    if media is not None:
        if not isinstance(media, list) or len(media) > MAX_MEDIA_ITEMS:
            raise ValueError(f"media must be a list containing at most {MAX_MEDIA_ITEMS} photos")
        for item in media:
            if not isinstance(item, dict) or item.get("type", "photo") != "photo":
                raise ValueError("Each media item must be a photo object")
            url = item.get("url")
            if not isinstance(url, str) or not url.strip() or len(url) > 4096:
                raise ValueError("Each photo must contain a valid URL")
        if not media:
            media = None

    return {
        "channel_username": channel_username,
        "message_id": message_id,
        "date_str": parsed_date.isoformat(),
        "text": message_text,
        "sender_id": sender_id,
        "sender_username": sender_username,
        "media": media,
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

    media_items = message.pop("media")
    downloaded_paths = []
    try:
        if media_items:
            downloaded_paths = await asyncio.to_thread(
                download_external_photos,
                message["channel_username"],
                message["message_id"],
                media_items,
            )
            message.update(
                has_media=True,
                media_type="photo",
                media_path=downloaded_paths[0],
                media_paths=downloaded_paths,
            )

        created = MessageService().save_external_message(**message)
        if not created and downloaded_paths:
            cleanup_external_photos(downloaded_paths)
    except ExternalMediaError as exc:
        cleanup_external_photos(downloaded_paths)
        logger.warning(
            "Public API media download rejected for channel=%s message=%s: %s",
            message["channel_username"], message["message_id"], str(exc),
        )
        return web.json_response(
            {"success": False, "error": "One or more photos could not be downloaded or validated"},
            status=400,
        )
    except Exception:
        cleanup_external_photos(downloaded_paths)
        logger.exception("Public API message persistence or media download failed")
        return web.json_response(
            {"success": False, "error": "Message could not be saved"},
            status=500,
        )

    return web.json_response(
        {
            "success": True,
            "created": bool(created),
            "duplicate": not bool(created),
            "media_count": len(downloaded_paths) if created else 0,
        },
        status=201 if created else 200,
    )


def install(app):
    """Register the public endpoint on the existing aiohttp application."""
    app.router.add_post("/api/v1/messages", create_message)
