# Public API — Database Readiness and Phase 1 Audit

## Decision

The current `messages` table already supports the agreed text-only external-message contract. No schema migration is required for this phase.

The implementation deliberately does **not** add `source_type` or `external_id`, does not relax the existing Telegram identity columns, and does not rebuild `messages` or its dependent tables. An external producer supplies the same identity tuple used by the crawler:

```json
{
  "channel_username": "partner_feed_alpha",
  "message_id": 84021,
  "date": "2026-12-22T10:30:00+00:00",
  "text": "Cargo from Tehran to Toronto. Capacity available."
}
```

The API transport will map `date` to the storage service's `date_str` argument.

## Phase 1 — Current Architecture Findings

### Message schema and identity

`storage/database.py` creates `messages` with:

- `id INTEGER PRIMARY KEY AUTOINCREMENT` as the internal row identity;
- `channel_username TEXT NOT NULL`;
- `message_id INTEGER NOT NULL`;
- `date TEXT NOT NULL`;
- `UNIQUE(channel_username, message_id)`.

The database already uses `INSERT OR IGNORE` in `insert_message()`. It returns `True` when a row is inserted and `False` when the unique identity already exists. A duplicate submission therefore does not overwrite the original message.

The category tables reference `messages.id` through `processed_message_id`; this internal primary key must remain stable. It is not interchangeable with the producer-supplied `message_id`.

### Queue compatibility

The existing processing queue selects rows with:

```sql
collection_status = 'collected'
AND processing_status = 'pending'
```

The current insert defaults already produce those values. Classification and extraction continue to identify queue rows using the existing `(channel_username, message_id)` pair, while category persistence uses `messages.id`.

### Telegram-only metadata

The agreed external payload does not contain Telegram sender, chat, media, or public-link metadata. These fields are nullable or have safe defaults in the existing schema. External text ingestion stores the supplied text in both `text` and `raw_text`, leaves `cleaned_text` unset, and does not invent a sender ID, Telegram channel ID, media path, or `t.me` link.

The processing duplicate detector only performs sender-based fuzzy duplicate checks when `sender_id` exists. With no external sender identity, it skips that fuzzy deletion rather than guessing that unrelated messages are duplicates.

The repository already has an analogous text-only ingestion path for administrator-forwarded submissions (`monitoring/admin_forward_ingest.py`), which stores pending messages without fabricating an original sender ID or public source-message URL.

### Identity namespace requirement

The existing unique key is global across all rows. Therefore the producer must supply a stable `channel_username` namespace and a `message_id` unique within that namespace. If an external producer reuses the exact same `channel_username` and `message_id` as a Telegram-crawled message, the database correctly treats it as a duplicate. The API documentation and request validation must make this identity contract explicit.

### Date and input validation

SQLite stores `date` as text and does not enforce an ISO-8601 format. The API layer (Phase 3) must validate:

- non-empty `channel_username`;
- positive integer `message_id` (booleans must not be accepted as integers);
- valid date/time input and a consistent timezone policy;
- non-empty text and an explicit maximum length.

These are transport-boundary validations, not database migrations.

## Phase 2 — Implemented Storage Contract

`services/message_service.py` now exposes:

```python
MessageService.save_external_message(
    channel_username=..., message_id=..., date_str=..., text=...
)
```

It delegates to the existing repository/database insert path and explicitly preserves the original text in `raw_text`. It does not initialize or execute the processing pipeline, send to Advertio, or create a second queue. The boolean result reports whether the row was newly inserted.

No database schema change was made. In particular:

- no `source_type` column;
- no `external_id` column;
- no synthetic Telegram identifiers;
- no nullable-column migration;
- no changes to primary keys, unique constraints, category foreign keys, or existing Telegram rows.

## Verification Added

`tests/test_external_message_storage.py` covers:

1. persistence of all four external fields;
2. preservation of raw source text and safe absence of Telegram-only metadata;
3. idempotent duplicate handling without overwriting the original row;
4. reuse of the same numeric message ID across distinct channel namespaces;
5. visibility in the existing processing-pending query;
6. absence of schema additions/rebuilds and preservation of `messages.id`, the unique identity index, and category foreign-key linkage.

## Out of Scope for These Phases

- HTTP endpoint, API key authentication, request-size limits, and HTTP response contract;
- worker wake-up or immediate scheduling;
- changing processing/classification/extraction code;
- Advertio identity or delivery changes;
- media ingestion.

Those belong to later Public API phases and must be implemented without bypassing the existing pipeline or delivery validation.
