"""Safe, bounded download of externally supplied photo URLs for Public API messages."""

import ipaddress
import logging
import re
import socket
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests

import config

logger = logging.getLogger(__name__)
MAX_EXTERNAL_MEDIA_ITEMS = 10
MAX_EXTERNAL_MEDIA_SIZE = min(config.ADVERTIO_MEDIA_MAX_SIZE, 8 * 1024 * 1024)
DOWNLOAD_TIMEOUT = (5, 30)
_CHUNK_SIZE = 64 * 1024


class ExternalMediaError(ValueError):
    """An external image URL could not be safely downloaded and stored."""


def _validate_public_https_url(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise ExternalMediaError("Each media URL must be a valid HTTPS URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ExternalMediaError("Media URL is malformed") from exc
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ExternalMediaError("Only HTTPS media URLs are accepted")
    if parsed.username or parsed.password or port not in (None, 443):
        raise ExternalMediaError("Media URL authority is not allowed")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ExternalMediaError("Private media hosts are not allowed")
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ExternalMediaError("Media host could not be resolved") from exc
    if not addresses:
        raise ExternalMediaError("Media host has no public address")
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise ExternalMediaError("Private or reserved media addresses are not allowed")
    return value


def _image_extension(header):
    if header.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "webp"
    raise ExternalMediaError("Downloaded file is not a supported image")


def _safe_channel_name(channel_username):
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(channel_username or "external"))
    return value[:128] or "external"


def download_external_photos(channel_username, message_id, media_items):
    """Download photo URLs to MEDIA_DIR and return ordered local paths.

    Redirects are disabled to prevent a validated public URL from redirecting to
    an internal address. Files are written atomically and removed on any failure.
    """
    if not isinstance(media_items, list) or len(media_items) > MAX_EXTERNAL_MEDIA_ITEMS:
        raise ExternalMediaError(f"media must contain at most {MAX_EXTERNAL_MEDIA_ITEMS} photos")

    media_dir = Path(config.MEDIA_DIR) / _safe_channel_name(channel_username)
    media_dir.mkdir(parents=True, exist_ok=True)
    saved_paths = []

    try:
        for index, item in enumerate(media_items):
            if not isinstance(item, dict) or item.get("type", "photo") != "photo":
                raise ExternalMediaError("Only photo media items are supported")
            url = _validate_public_https_url(item.get("url"))
            response = requests.get(
                url,
                stream=True,
                timeout=DOWNLOAD_TIMEOUT,
                allow_redirects=False,
                headers={"Accept": "image/*"},
            )
            try:
                if response.status_code != 200:
                    raise ExternalMediaError(f"Media host returned HTTP {response.status_code}")
                content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if not content_type.startswith("image/"):
                    raise ExternalMediaError("Media URL did not return an image content type")
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        declared_size = int(content_length)
                    except ValueError as exc:
                        raise ExternalMediaError("Media host returned an invalid content length") from exc
                    if declared_size > MAX_EXTERNAL_MEDIA_SIZE:
                        raise ExternalMediaError("Photo exceeds the 8 MB media limit")

                temp_path = media_dir / f".{message_id}_{uuid.uuid4().hex}.part"
                total = 0
                first_chunk = b""
                try:
                    with temp_path.open("wb") as output:
                        for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > MAX_EXTERNAL_MEDIA_SIZE:
                                raise ExternalMediaError("Photo exceeds the 8 MB media limit")
                            if len(first_chunk) < 16:
                                first_chunk += chunk[:16 - len(first_chunk)]
                            output.write(chunk)
                    extension = _image_extension(first_chunk)
                    target = media_dir / f"api_{message_id}_{uuid.uuid4().hex}_{index}.{extension}"
                    temp_path.replace(target)
                    saved_paths.append(str(target))
                except Exception:
                    temp_path.unlink(missing_ok=True)
                    raise
            finally:
                response.close()
        return saved_paths
    except Exception:
        cleanup_external_photos(saved_paths)
        raise


def cleanup_external_photos(paths):
    for value in paths or []:
        try:
            Path(value).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove uncommitted external media file: %s", value)
