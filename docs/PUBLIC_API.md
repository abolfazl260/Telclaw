# Public API — Text and Photo Message Ingestion

## Endpoint

`POST /api/v1/messages`

The endpoint accepts text messages and optional photo URLs. It is registered on the existing Back Office HTTP server, which must be enabled.

No API key, bearer token, cookie, or CSRF token is required.

## Request

```json
{
  "channel_username": "partner_feed_alpha",
  "message_id": 84021,
  "date": "2026-12-22T10:30:00+00:00",
  "text": "Cargo from Tehran to Toronto. Capacity available.",
  "sender_id": 123456789,
  "sender_username": "@cargo_user",
  "media": [
    {
      "type": "photo",
      "url": "https://scontent-atl3-1.xx.fbcdn.net/example.jpg"
    }
  ]
}
```

- `channel_username`: required non-empty string, maximum 128 characters.
- `message_id`: required positive integer. Boolean values are rejected. This is the source message ID used for duplicate detection.
- `date`: required ISO-8601 datetime with an explicit timezone.
- `text`: required non-empty string, maximum 100,000 characters.
- `sender_id`: optional positive integer containing the Telegram user ID of the person the recipient should contact. Boolean values are rejected.
- `sender_username`: optional Telegram username of the contact person, with or without a leading `@`. It must contain 5-32 letters, digits, or underscores. The API stores it without the leading `@`.
- `media`: optional array of up to 10 photo objects. Each object has `type: "photo"` (the default when omitted) and a direct HTTPS image `url`.
- Each downloaded photo is limited to 8 MiB. Only JPEG, PNG, GIF, and WebP image content is accepted.
- Media redirects are not followed. URLs resolving to private, loopback, link-local, or reserved IP addresses are rejected.
- Request Content-Type must be `application/json`. The existing HTTP application request-body limit is 2 MiB.

The contact values are saved to the existing `messages.sender_id` and `messages.sender_username` columns. The photo files are downloaded during API ingestion into the configured `TELCLAW_MEDIA_DIR` (default: `media/`), under a sanitized source-channel directory. SQLite stores the ordered local `media_paths` JSON and legacy first-image `media_path` field, plus `has_media=1` and `media_type=photo`. The expiring source URL is not needed after a successful download.

## Media lifecycle

1. The API downloads and validates each image before inserting the message.
2. Files are written atomically to the local media directory.
3. The existing Advertio worker reads the local paths and uploads each file through Advertio's media endpoint.
4. After the Advertio success state is persisted, the existing cleanup removes the local files and clears `media_path` / `media_paths` in SQLite.
5. On retryable or permanent delivery failure, local files and their database paths are retained. This preserves the current retry/review behavior.

A duplicate message does not replace the original record; any newly downloaded duplicate files are removed.

The media directory must be on persistent server storage and included in backups while pending deliveries exist.

## Message identity and responses

The pair `channel_username + message_id` remains the stable and unique message identity for the producer namespace. Do not reuse a pair already used by a Telegram channel.

New message (HTTP 201):

```json
{"success": true, "created": true, "duplicate": false, "media_count": 1}
```

Duplicate message (HTTP 200):

```json
{"success": true, "created": false, "duplicate": true, "media_count": 0}
```

Invalid request or rejected photo (HTTP 400), unsupported content type (HTTP 415), or storage failure (HTTP 500) returns:

```json
{"success": false, "error": "A short error description"}
```

## Processing

The endpoint persists the message through `MessageService.save_external_message`. It does not run classification, extraction, or Advertio delivery inside the HTTP request. The inserted row receives the existing pending queue defaults and is picked up by normal workers. Photo downloading is the only media work performed synchronously during ingestion.

## Exposure note

This endpoint intentionally has no authentication. Anyone who can reach the endpoint can submit messages. Deploy it only where the network exposure is acceptable; a firewall, private network, or reverse-proxy access policy can restrict who can reach it without adding application-level API authentication.
