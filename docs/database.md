# Host-side SQLite iMessage Database (`./db.sh`)

`imessage-box` includes a host-side, queryable SQLite database (with FTS5 full-text search) synced from the VM's BlueBubbles REST API. It runs entirely on the Linux host using Python 3 stdlib only, reuses `box.conf` and `state/secrets/bluebubbles-password` from `lib/common.sh`, and never modifies the macOS VM or guest `chat.db`.

## Default Location and Permissions

- **Database path:** `state/db/imessage.sqlite3` (override via `DB_PATH` in `box.conf` / environment, or `./db.sh --db /path/to/file.sqlite3 ...`).
- **Permissions:** `state/db/` is created with mode `0700` and the SQLite file (plus WAL/SHM and sync lockfile) with mode `0600`.
- **Secret handling:** The BlueBubbles password is read directly from `state/secrets/bluebubbles-password`, never passed on the command line, never written into SQLite, and redacted from error messages.
- **Read-only queries:** All query subcommands (`stats`, `chats`, `messages`, `thread`, `search`, `attachments`, `contacts`, `sql`) and the local HTTP server (`serve`) open SQLite in URI `mode=ro` with `PRAGMA query_only = ON`.

## Sync Behavior

```sh
./db.sh sync          # first run backfills all history; later runs sync incrementally
./db.sh sync --full   # force a complete backfill / reconciliation
./db.sh sync --json   # machine-readable summary
```

1. **First run (`full`):** Fetches `/api/v1/server/info`, contacts (`/api/v1/contact`, non-fatal if Contacts permission is unavailable), paginated handles (`/api/v1/handle/query`), paginated chats with participants (`/api/v1/chat/query`), and all paginated messages with chats, handles, attachments, and `attributedBody` (`/api/v1/message/query`).
2. **Subsequent runs (`incremental`):**
   - Refreshes server metadata, contacts, handles, and chats.
   - Fetches new messages via both `message.ROWID > last_message_rowid` (immune to clock skew) and `after = last_message_date_created_ms - overlap` (default 60 s).
   - Fetches updated messages (read receipts, delivery receipts, edits, retractions/unsends) where `dateRead`, `dateDelivered`, `dateEdited`, or `dateRetracted` is at or after the update watermark (converted to Apple Cocoa epoch nanoseconds).
   - Deduplicates by message `guid`, upserts attachments, updates `messages_fts`, and records each run in `sync_runs`.
3. **Concurrency:** Uses an advisory flock (`<db>.sync.lock`) so overlapping timer and manual runs do not collide, and SQLite WAL mode so readers never block writers.

## Schema Reference (`schema_version = 1`)

### Core Tables

| Table | Primary Key | Purpose |
|---|---|---|
| `sync_state` | `key` | Watermarks (`last_message_rowid`, `last_message_date_created_ms`, `last_update_watermark_ms`), last sync time, BlueBubbles/macOS version, detected iMessage account |
| `sync_runs` | `id` | Audit log of each sync run (`mode`, `status`, row counts, timestamps, error) |
| `contacts` | `id` | Synced macOS Contacts entries (`first_name`, `last_name`, `nickname`, `display_name`, `birthday`, `source_type`) |
| `contact_addresses` | `(contact_id, kind, address)` | Normalized phone/email lookup (`address_norm`) linking handles to human-readable contact names |
| `handles` | `handle_key` (`service:address`) | iMessage/SMS handles (`original_rowid`, `address`, `address_norm`, `service`, `country`) |
| `chats` | `guid` | 1:1 and group chats (`chat_identifier`, `service`, `style`, `is_group`, `display_name`, `group_id`, `is_archived`, `is_filtered`, `last_message_*`) |
| `chat_participants` | `(chat_guid, handle_key)` | Many-to-many membership between chats and handles |
| `messages` | `guid` | All messages: `original_rowid`, `chat_guid`, `handle_key`, `sender_address`, `is_from_me`, `direction` (`inbound`/`outbound`), `text`, `subject`, `effective_text` (falls back to `attributedBody`), timestamps in Unix ms + UTC ISO-8601 (`date_created_*`, `date_delivered_ms`, `date_read_ms`, `date_edited_ms`, `date_retracted_ms`, `date_played_ms`), boolean flags (`is_delivered`, `is_read`, `is_edited`, `is_retracted`, `is_archived`, `is_spam`, `is_system_message`, `is_service_message`, `is_audio_message`, `has_attachments`), tapback/reply links (`associated_message_guid`, `associated_message_type`, `reply_to_guid`, `thread_originator_guid`), and `raw_json` |
| `attachments` | `guid` | Attachment metadata (`message_guid`, `uti`, `mime_type`, `transfer_name`, `total_bytes`, `transfer_state`, `is_outgoing`, `hide_attachment`, `is_sticker`, `has_live_photo`) |
| `messages_fts` | FTS5 virtual table | Full-text index over `(sender_name, chat_name, subject, body)` using `unicode61 remove_diacritics 2` |

### Convenience Views

- `v_contact_lookup`: maps each normalized phone/email (`address_norm`) to its best display name.
- `v_chats`: adds `resolved_name` (explicit group name, else joined participant contact names, else `chat_identifier`), `message_count`, `unread_count` (inbound unread non-reaction messages), and `attachment_count`.
- `v_messages`: adds `sender_name` (`Me` for outbound, else resolved contact name or address), `chat_name`, and `attachment_count`.

## CLI Query Examples

```sh
# Overview and sync health (human-readable or structured JSON for scripts/agents)
./db.sh stats
./db.sh stats --json

# Recent chats, or only chats with unread messages
./db.sh chats --limit 20
./db.sh chats --unread --json

# Read the last 30 messages in a conversation (by contact name, chat display name, or GUID)
./db.sh thread "Alice" --limit 30 --no-reactions

# Filter messages by direction, sender, time window, or attachments
./db.sh messages --direction inbound --since 24h --unread
./db.sh messages --sender "+15551234567" --since 2026-12-01 --has-attachments --json

# Full-text search (SQLite FTS5; punctuation-safe by default, or --raw-fts for FTS5 syntax)
./db.sh search "flight confirmation"
./db.sh search '"project alpha" deploy' --chat "Project Alpha" --no-reactions
./db.sh search 'deploy NEAR/5 prod' --raw-fts --json

# Structured output: `stats --json` includes `counts`, `last_sync`
# (`at_ms`, `at_iso`, `mode`, `total_syncs`, `last_run_status`), `fts`
# (`rows`, `message_rows`, `up_to_date`), `sync_state`, and `recent_runs`.
# `search --json` returns an array of hit objects with `guid`, `snippet`, `rank`,
# message metadata, and timestamps.

# Attachments and contacts
./db.sh attachments --mime image/ --limit 20
./db.sh contacts --search "Alice"

# Arbitrary read-only SQL (opened with mode=ro and PRAGMA query_only=ON)
./db.sh sql "SELECT chat_name, COUNT(*) AS n FROM v_messages GROUP BY chat_guid ORDER BY n DESC LIMIT 10"
```

## Optional Local Read-Only HTTP API

Bind a lightweight read-only JSON server on `127.0.0.1:1235` (configurable via `DB_HTTP_HOST` / `DB_HTTP_PORT` or flags; restricted to loopback addresses and loopback `Host` headers) for local tools and agents:

```sh
./db.sh serve --host 127.0.0.1 --port 1235
```

Endpoints (all `GET` only; `POST`/`PUT`/`DELETE` return `405`):

- `GET /health`
- `GET /api/stats` (same structured payload as `./db.sh stats --json`)
- `GET /api/chats?search=&unread=&groups_only=&dm_only=&limit=&offset=`
- `GET /api/chats/<url-encoded-guid>/messages?since=&until=&limit=&offset=&order=asc|desc`
- `GET /api/messages?chat=&sender=&direction=&since=&until=&unread=&has_attachments=&limit=&offset=&order=`
- `GET /api/search?q=<query>&chat=&sender=&direction=&since=&until=&no_reactions=1&raw_fts=0&limit=`
- `GET /api/attachments?chat=&mime=&limit=&offset=`
- `GET /api/contacts?search=&limit=&offset=`

## Running as a systemd Timer / Service

Preview the unit files rendered for your checkout and `box.conf`:

```sh
./db.sh render-systemd --sync-interval 2min --with-http
```

To install and enable periodic sync on the host (review the rendered output first):

```sh
# 1. Run an initial backfill interactively
./db.sh sync

# 2. Write the sync service and timer
. ./lib/common.sh
render_db_sync_service | sudo tee "/etc/systemd/system/${VM_NAME}-db-sync.service" >/dev/null
render_db_sync_timer   | sudo tee "/etc/systemd/system/${VM_NAME}-db-sync.timer" >/dev/null
sudo chmod 644 "/etc/systemd/system/${VM_NAME}-db-sync.service" "/etc/systemd/system/${VM_NAME}-db-sync.timer"

# 3. (Optional) Write the read-only local HTTP API service (127.0.0.1:1235)
render_db_http_service | sudo tee "/etc/systemd/system/${VM_NAME}-db-http.service" >/dev/null
sudo chmod 644 "/etc/systemd/system/${VM_NAME}-db-http.service"

# 4. Reload systemd and enable
sudo systemctl daemon-reload
sudo systemctl enable --now "${VM_NAME}-db-sync.timer"
# Optional HTTP API:
# sudo systemctl enable --now "${VM_NAME}-db-http.service"

# 5. Check status and logs
systemctl status "${VM_NAME}-db-sync.timer" "${VM_NAME}-db-sync.service"
journalctl -u "${VM_NAME}-db-sync.service" -n 20
```

Running `./uninstall.sh` disables and removes these units automatically.
