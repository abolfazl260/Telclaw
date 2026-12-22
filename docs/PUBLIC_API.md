# Public API — Text Message Ingestion

## Endpoint

The unauthenticated endpoint accepts text-only messages:

`POST /api/v1/messages`

It is registered on the existing Back Office HTTP server. The Back Office server must be enabled for the endpoint to be available.

No API key, bearer token, cookie, or CSRF token is required.

## Request

Send JSON with these fields:

```json
{
  "channel_username": "partner_feed_alpha",
  "message_id": 84021,
  "date": "2026-12-22T10:30:00+00:00",
  "text": "Cargo from Tehran to Toronto. Capacity available."
}
```

- `channel_username`: required non-empty string, maximum 128 characters.
- `message_id`: required positive integer. Boolean values are rejected.
- `date`: required ISO-8601 datetime with an explicit timezone.
- `text`: required non-empty string, maximum 100,000 characters.
- Request Content-Type must be `application/json`.
- The existing HTTP application request-body limit is 2 MiB.

The pair `channel_username + message_id` must be stable and unique for the producer namespace. Do not reuse a pair already used by a Telegram channel.

## Responses

New message (HTTP 201):

```json
{"success": true, "created": true, "duplicate": false}
```

Duplicate message (HTTP 200):

```json
{"success": true, "created": false, "duplicate": true}
```

Invalid request (HTTP 400), unsupported content type (HTTP 415), or storage failure (HTTP 500) returns:

```json
{"success": false, "error": "A short error description"}
```

## Processing

The endpoint only persists the message through `MessageService.save_external_message`. It does not run classification, extraction, or Advertio delivery inside the HTTP request. The inserted row receives the existing pending queue defaults and is picked up by the normal workers.

## Exposure note

This endpoint intentionally has no authentication. Anyone who can reach the endpoint can submit messages. Deploy it only where the network exposure is acceptable; a firewall, private network, or reverse-proxy access policy can restrict who can reach it without adding application-level API authentication.
