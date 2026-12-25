#!/usr/bin/env python3
"""Host-side queryable SQLite database for imessage-box (BlueBubbles REST API).

Python 3.8+ stdlib only. Secrets are read exclusively from a file path and are
never printed, logged, stored in SQLite, or included in error messages.
"""
import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse

SCHEMA_VERSION = 1
APPLE_EPOCH_MS = 978307200000  # 2001-01-01T00:00:00Z in Unix ms
DEFAULT_PAGE_SIZE = 250
DEFAULT_OVERLAP_SEC = 60


# ------------------------------------------------------------------ Helpers
def now_ms():
    return int(time.time() * 1000)


def ms_to_iso(ms):
    if ms is None:
        return None
    try:
        val = int(ms)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    dt = datetime.datetime.fromtimestamp(val / 1000.0, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ms_to_apple_ns(ms):
    return (int(ms) - APPLE_EPOCH_MS) * 1_000_000


def parse_time_spec(spec):
    """Parse ISO-8601, relative duration (30m, 24h, 7d, 2w), or Unix timestamp into ms."""
    if spec is None:
        return None
    s = str(spec).strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d+)\s*([smhdwSMHDW])", s)
    if m:
        qty = int(m.group(1))
        unit = m.group(2).lower()
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        return now_ms() - qty * mult * 1000
    if re.fullmatch(r"\d{10,13}", s):
        val = int(s)
        return val if val >= 10**12 else val * 1000
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"invalid time spec {spec!r}; use ISO-8601 (e.g. 2026-12-20) or relative (e.g. 24h, 7d)"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp() * 1000)


def normalize_address(addr):
    if not addr:
        return ""
    s = str(addr).strip()
    if "@" in s:
        return s.lower()
    digits = re.sub(r"\D", "", s)
    if not digits:
        return s.lower()
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if s.startswith("+"):
        return "+" + digits
    return digits


def make_handle_key(address, service=None):
    svc = (service or "").strip() or "unknown"
    addr = (address or "").strip()
    return f"{svc}:{addr}"


def extract_service_from_guid(guid):
    if not guid or ";" not in str(guid):
        return None
    return str(guid).split(";", 1)[0] or None


def extract_effective_text(text, attributed_body):
    if text:
        if text.replace("\ufffc", "").strip():
            return text
    if isinstance(attributed_body, list):
        parts = []
        for item in attributed_body:
            if isinstance(item, dict) and isinstance(item.get("string"), str):
                parts.append(item["string"])
        joined = "".join(parts)
        if joined.replace("\ufffc", "").strip():
            return joined
    return text or ""


def to_int_bool(val):
    return 1 if val else 0


def to_opt_int(val):
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def safe_fts_query(query, raw=False):
    q = (query or "").strip()
    if not q:
        raise ValueError("search query must not be empty")
    if raw:
        return q
    # Preserve quoted phrases and quote individual terms so punctuation (emails,
    # phone numbers, hyphens, C++) never triggers FTS5 syntax errors.
    tokens = re.findall(r'"[^"]+"|\S+', q)
    out = []
    for tok in tokens:
        if len(tok) >= 2 and tok.startswith('"') and tok.endswith('"'):
            inner = tok[1:-1].replace('"', '""')
            if inner:
                out.append(f'"{inner}"')
        else:
            escaped = tok.replace('"', '""')
            out.append(f'"{escaped}"')
    return " ".join(out)


def format_contact_name(contact):
    if not contact:
        return ""
    disp = (contact.get("displayName") or "").strip()
    if disp:
        return disp
    first = (contact.get("firstName") or "").strip()
    last = (contact.get("lastName") or "").strip()
    full = " ".join(p for p in (first, last) if p).strip()
    if full:
        return full
    return (contact.get("nickname") or "").strip()


# ------------------------------------------------------------------ Schema
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    chats_upserted INTEGER NOT NULL DEFAULT 0,
    handles_upserted INTEGER NOT NULL DEFAULT 0,
    contacts_upserted INTEGER NOT NULL DEFAULT 0,
    messages_upserted INTEGER NOT NULL DEFAULT 0,
    attachments_upserted INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    first_name TEXT,
    last_name TEXT,
    nickname TEXT,
    display_name TEXT,
    birthday TEXT,
    source_type TEXT,
    raw_json TEXT,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS contact_addresses (
    contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    address TEXT NOT NULL,
    address_norm TEXT NOT NULL,
    PRIMARY KEY (contact_id, kind, address)
);
CREATE INDEX IF NOT EXISTS idx_contact_addresses_norm
    ON contact_addresses(address_norm);

CREATE TABLE IF NOT EXISTS handles (
    handle_key TEXT PRIMARY KEY,
    original_rowid INTEGER,
    address TEXT NOT NULL,
    address_norm TEXT NOT NULL,
    service TEXT,
    country TEXT,
    uncanonicalized_id TEXT,
    raw_json TEXT,
    updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_handles_address ON handles(address);
CREATE INDEX IF NOT EXISTS idx_handles_address_norm ON handles(address_norm);
CREATE INDEX IF NOT EXISTS idx_handles_rowid ON handles(original_rowid);

CREATE TABLE IF NOT EXISTS chats (
    guid TEXT PRIMARY KEY,
    original_rowid INTEGER,
    chat_identifier TEXT NOT NULL,
    service TEXT,
    style INTEGER,
    is_group INTEGER NOT NULL DEFAULT 0,
    display_name TEXT,
    group_id TEXT,
    last_addressed_handle TEXT,
    is_archived INTEGER NOT NULL DEFAULT 0,
    is_filtered INTEGER NOT NULL DEFAULT 0,
    last_message_guid TEXT,
    last_message_date_ms INTEGER,
    last_message_text TEXT,
    raw_json TEXT,
    updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chats_identifier ON chats(chat_identifier);
CREATE INDEX IF NOT EXISTS idx_chats_last_msg_date ON chats(last_message_date_ms DESC);
CREATE INDEX IF NOT EXISTS idx_chats_last_msg_date_coalesce ON chats(COALESCE(last_message_date_ms, 0) DESC);

CREATE TABLE IF NOT EXISTS chat_participants (
    chat_guid TEXT NOT NULL REFERENCES chats(guid) ON DELETE CASCADE,
    handle_key TEXT NOT NULL,
    address TEXT NOT NULL,
    address_norm TEXT NOT NULL,
    PRIMARY KEY (chat_guid, handle_key)
);
CREATE INDEX IF NOT EXISTS idx_chat_participants_handle ON chat_participants(handle_key);
CREATE INDEX IF NOT EXISTS idx_chat_participants_addr ON chat_participants(address_norm);

CREATE TABLE IF NOT EXISTS messages (
    guid TEXT PRIMARY KEY,
    original_rowid INTEGER,
    chat_guid TEXT,
    handle_key TEXT,
    sender_address TEXT,
    sender_address_norm TEXT,
    sender_service TEXT,
    is_from_me INTEGER NOT NULL DEFAULT 0,
    direction TEXT NOT NULL,
    text TEXT,
    subject TEXT,
    effective_text TEXT,
    date_created_ms INTEGER,
    date_created_iso TEXT,
    date_delivered_ms INTEGER,
    date_read_ms INTEGER,
    date_edited_ms INTEGER,
    date_retracted_ms INTEGER,
    date_played_ms INTEGER,
    is_delivered INTEGER NOT NULL DEFAULT 0,
    is_read INTEGER NOT NULL DEFAULT 0,
    is_edited INTEGER NOT NULL DEFAULT 0,
    is_retracted INTEGER NOT NULL DEFAULT 0,
    is_archived INTEGER NOT NULL DEFAULT 0,
    is_spam INTEGER NOT NULL DEFAULT 0,
    is_system_message INTEGER NOT NULL DEFAULT 0,
    is_service_message INTEGER NOT NULL DEFAULT 0,
    is_audio_message INTEGER NOT NULL DEFAULT 0,
    item_type INTEGER,
    group_title TEXT,
    group_action_type INTEGER,
    associated_message_guid TEXT,
    associated_message_type TEXT,
    reply_to_guid TEXT,
    thread_originator_guid TEXT,
    balloon_bundle_id TEXT,
    expressive_send_style_id TEXT,
    error_code INTEGER,
    part_count INTEGER,
    has_attachments INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT,
    synced_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_date ON messages(chat_guid, date_created_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_date_coalesce ON messages(chat_guid, COALESCE(date_created_ms, 0) DESC, COALESCE(original_rowid, 0) DESC);
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date_created_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_date_rowid ON messages(COALESCE(date_created_ms, 0) DESC, COALESCE(original_rowid, 0) DESC);
CREATE INDEX IF NOT EXISTS idx_messages_rowid ON messages(original_rowid);
CREATE INDEX IF NOT EXISTS idx_messages_sender_date ON messages(sender_address_norm, date_created_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_associated ON messages(associated_message_guid);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_originator_guid);
CREATE INDEX IF NOT EXISTS idx_messages_unread ON messages(is_from_me, is_read, date_created_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_unread ON messages(chat_guid, is_from_me, is_read);

CREATE TABLE IF NOT EXISTS attachments (
    guid TEXT PRIMARY KEY,
    original_rowid INTEGER,
    message_guid TEXT NOT NULL REFERENCES messages(guid) ON DELETE CASCADE,
    uti TEXT,
    mime_type TEXT,
    transfer_name TEXT,
    total_bytes INTEGER,
    transfer_state INTEGER,
    is_outgoing INTEGER NOT NULL DEFAULT 0,
    hide_attachment INTEGER NOT NULL DEFAULT 0,
    is_sticker INTEGER NOT NULL DEFAULT 0,
    has_live_photo INTEGER NOT NULL DEFAULT 0,
    original_guid TEXT,
    raw_json TEXT,
    updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachments_message ON attachments(message_guid);
CREATE INDEX IF NOT EXISTS idx_attachments_mime ON attachments(mime_type);
CREATE INDEX IF NOT EXISTS idx_attachments_name ON attachments(transfer_name);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    guid UNINDEXED,
    chat_guid UNINDEXED,
    sender_name,
    chat_name,
    subject,
    body,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIEW IF NOT EXISTS v_contact_lookup AS
SELECT
    ca.address_norm,
    COALESCE(
        NULLIF(TRIM(MAX(c.display_name)), ''),
        NULLIF(TRIM(MAX(TRIM(COALESCE(c.first_name, '') || ' ' || COALESCE(c.last_name, '')))), ''),
        NULLIF(TRIM(MAX(c.nickname)), '')
    ) AS contact_name
FROM contact_addresses ca
JOIN contacts c ON c.id = ca.contact_id
GROUP BY ca.address_norm;

CREATE VIEW IF NOT EXISTS v_chats AS
SELECT
    c.guid,
    c.original_rowid,
    c.chat_identifier,
    c.service,
    c.style,
    c.is_group,
    c.display_name,
    COALESCE(
        NULLIF(TRIM(c.display_name), ''),
        (
            SELECT GROUP_CONCAT(COALESCE(vc.contact_name, cp.address), ', ')
            FROM chat_participants cp
            LEFT JOIN v_contact_lookup vc ON vc.address_norm = cp.address_norm
            WHERE cp.chat_guid = c.guid
        ),
        c.chat_identifier
    ) AS resolved_name,
    c.group_id,
    c.last_addressed_handle,
    c.is_archived,
    c.is_filtered,
    c.last_message_guid,
    c.last_message_date_ms,
    c.last_message_text,
    (SELECT COUNT(*) FROM messages m WHERE m.chat_guid = c.guid) AS message_count,
    (
        SELECT COUNT(*) FROM messages m
        WHERE m.chat_guid = c.guid AND m.is_from_me = 0 AND m.is_read = 0
          AND m.associated_message_guid IS NULL
    ) AS unread_count,
    (
        SELECT COUNT(*) FROM attachments a
        JOIN messages m ON m.guid = a.message_guid
        WHERE m.chat_guid = c.guid
    ) AS attachment_count
FROM chats c;

CREATE VIEW IF NOT EXISTS v_messages AS
SELECT
    m.guid,
    m.original_rowid,
    m.chat_guid,
    COALESCE(vc_chat.resolved_name, m.chat_guid, '') AS chat_name,
    m.handle_key,
    m.sender_address,
    m.sender_address_norm,
    m.sender_service,
    CASE
        WHEN m.is_from_me = 1 THEN 'Me'
        ELSE COALESCE(vc.contact_name, m.sender_address, 'Unknown')
    END AS sender_name,
    m.is_from_me,
    m.direction,
    m.text,
    m.subject,
    m.effective_text,
    m.date_created_ms,
    m.date_created_iso,
    m.date_delivered_ms,
    m.date_read_ms,
    m.date_edited_ms,
    m.date_retracted_ms,
    m.date_played_ms,
    m.is_delivered,
    m.is_read,
    m.is_edited,
    m.is_retracted,
    m.is_archived,
    m.is_spam,
    m.is_system_message,
    m.is_service_message,
    m.is_audio_message,
    m.item_type,
    m.group_title,
    m.group_action_type,
    m.associated_message_guid,
    m.associated_message_type,
    m.reply_to_guid,
    m.thread_originator_guid,
    m.balloon_bundle_id,
    m.expressive_send_style_id,
    m.error_code,
    m.part_count,
    m.has_attachments,
    (SELECT COUNT(*) FROM attachments a WHERE a.message_guid = m.guid) AS attachment_count
FROM messages m
LEFT JOIN v_contact_lookup vc ON vc.address_norm = m.sender_address_norm
LEFT JOIN v_chats vc_chat ON vc_chat.guid = m.chat_guid;
"""


def open_db(db_path, read_only=False):
    db_path = os.path.abspath(db_path)
    if read_only:
        if not os.path.exists(db_path):
            raise FileNotFoundError(
                f"database not found at {db_path} (run `./db.sh sync` first)"
            )
        uri = f"file:{urllib.parse.quote(db_path)}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -32000")
        return conn

    parent = os.path.dirname(db_path)
    old_umask = os.umask(0o077)
    try:
        # Only create (and lock down) a parent directory that does not exist yet.
        # Never chmod a pre-existing directory: `--db /tmp/foo.sqlite3` or
        # `--db $HOME/foo.sqlite3` must not silently chmod /tmp or $HOME to 0700.
        # exist_ok=False makes creation atomic: if another process created the
        # directory concurrently we get FileExistsError and leave its mode alone.
        if parent:
            try:
                os.makedirs(parent, mode=0o700, exist_ok=False)
            except FileExistsError:
                if not os.path.isdir(parent):
                    raise
            else:
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass
    finally:
        os.umask(old_umask)

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -32000")
    init_schema(conn)
    _ensure_fts_alignment(conn)
    return conn


def _ensure_fts_alignment(conn):
    """One-time migration: align messages_fts rowids with messages.rowid.

    Upserts then delete FTS entries by rowid (O(log n)) instead of scanning the
    unindexed guid column (O(n) per message, quadratic for bulk sync).
    """
    if get_state(conn, "fts_rowid_aligned") == "1":
        return
    rebuild_fts(conn)


def init_schema(conn):
    conn.executescript(SCHEMA_SQL)
    # Older databases have idx_messages_date_rowid on raw columns; CREATE INDEX IF NOT EXISTS
    # keeps it, so replace it with the COALESCE expression index the ordering now uses.
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_messages_date_rowid'"
    ).fetchone()
    if row is not None and row[0] and "COALESCE" not in row[0].upper():
        conn.execute("DROP INDEX idx_messages_date_rowid")
        conn.execute(
            "CREATE INDEX idx_messages_date_rowid ON messages("
            "COALESCE(date_created_ms, 0) DESC, COALESCE(original_rowid, 0) DESC)"
        )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    set_state(conn, "schema_version", str(SCHEMA_VERSION))
    conn.commit()


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_state(conn, key, value):
    conn.execute(
        "INSERT INTO sync_state (key, value, updated_at_ms) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
        (key, None if value is None else str(value), now_ms()),
    )


# ------------------------------------------------------- BlueBubbles Client
class BlueBubblesError(RuntimeError):
    """Sanitized BlueBubbles API error (never contains the API password)."""


class BlueBubblesClient:
    def __init__(self, base_url, password_file, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.password_file = password_file
        self.timeout = timeout
        self._password = self._load_password(password_file)

    @staticmethod
    def _load_password(path):
        if not path or not os.path.isfile(path):
            raise BlueBubblesError(f"BlueBubbles password file not found: {path}")
        with open(path, "r", encoding="utf-8") as f:
            pw = f.read().strip()
        if not pw:
            raise BlueBubblesError(f"BlueBubbles password file is empty: {path}")
        return pw

    def _sanitize(self, text):
        if not text:
            return ""
        s = str(text)
        if self._password:
            s = s.replace(self._password, "[REDACTED]")
            s = s.replace(urllib.parse.quote(self._password, safe=""), "[REDACTED]")
        s = re.sub(r"(password=)[^&\s\"']+", r"\1[REDACTED]", s)
        return s

    def _request(self, method, path, params=None, body=None):
        import urllib.error
        import urllib.request

        clean_path = path.lstrip("/")
        q = dict(params or {})
        q["password"] = self._password
        url = f"{self.base_url}/api/v1/{clean_path}?{urllib.parse.urlencode(q)}"
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            raise BlueBubblesError(
                f"BlueBubbles {method} /api/v1/{clean_path} failed with HTTP {exc.code}: "
                f"{self._sanitize(err_body or exc.reason)}"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BlueBubblesError(
                f"BlueBubbles {method} /api/v1/{clean_path} connection failed: {self._sanitize(exc)}"
            ) from None

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BlueBubblesError(
                f"BlueBubbles {method} /api/v1/{clean_path} returned invalid JSON: {exc}"
            ) from None
        if not isinstance(payload, dict):
            raise BlueBubblesError(
                f"BlueBubbles {method} /api/v1/{clean_path} returned unexpected payload type"
            )
        return payload

    def server_info(self):
        return self._request("GET", "server/info").get("data") or {}

    def contacts(self):
        res = self._request("GET", "contact")
        data = res.get("data")
        return data if isinstance(data, list) else []

    def query_handles(self, limit=250, offset=0):
        res = self._request("POST", "handle/query", body={"limit": limit, "offset": offset})
        data = res.get("data")
        return (data if isinstance(data, list) else []), (res.get("metadata") or {})

    def query_chats(self, limit=250, offset=0):
        res = self._request(
            "POST",
            "chat/query",
            body={
                "limit": limit,
                "offset": offset,
                "with": ["participants", "lastMessage"],
            },
        )
        data = res.get("data")
        return (data if isinstance(data, list) else []), (res.get("metadata") or {})

    def query_messages(self, limit=250, offset=0, sort="ASC", after=None, before=None, where=None):
        body = {
            "limit": limit,
            "offset": offset,
            "sort": sort,
            "with": ["chat", "handle", "attachment", "attributedBody"],
        }
        if after is not None:
            body["after"] = int(after)
        if before is not None:
            body["before"] = int(before)
        if where:
            body["where"] = where
        res = self._request("POST", "message/query", body=body)
        data = res.get("data")
        return (data if isinstance(data, list) else []), (res.get("metadata") or {})


# --------------------------------------------------------------- Ingestion
def upsert_contacts(conn, contacts):
    ts = now_ms()
    count = 0
    for c in contacts:
        if not isinstance(c, dict):
            continue
        cid = c.get("id")
        if cid is None:
            continue
        cid_str = str(cid)
        raw_copy = {k: v for k, v in c.items() if k != "avatar"}
        conn.execute(
            """
            INSERT INTO contacts (
                id, first_name, last_name, nickname, display_name,
                birthday, source_type, raw_json, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                nickname = excluded.nickname,
                display_name = excluded.display_name,
                birthday = excluded.birthday,
                source_type = excluded.source_type,
                raw_json = excluded.raw_json,
                updated_at_ms = excluded.updated_at_ms
            """,
            (
                cid_str,
                c.get("firstName"),
                c.get("lastName"),
                c.get("nickname"),
                format_contact_name(c) or c.get("displayName"),
                c.get("birthday"),
                c.get("sourceType"),
                json.dumps(raw_copy, separators=(",", ":")),
                ts,
            ),
        )
        conn.execute("DELETE FROM contact_addresses WHERE contact_id = ?", (cid_str,))
        for kind, field in (("phone", "phoneNumbers"), ("email", "emails")):
            for entry in c.get(field) or []:
                addr = entry.get("address") if isinstance(entry, dict) else entry
                if not addr:
                    continue
                addr_s = str(addr).strip()
                norm = normalize_address(addr_s)
                if not norm:
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO contact_addresses (contact_id, kind, address, address_norm)
                    VALUES (?, ?, ?, ?)
                    """,
                    (cid_str, kind, addr_s, norm),
                )
        count += 1
    return count


def upsert_handle(conn, h, ts=None):
    if not isinstance(h, dict):
        return None
    addr = (h.get("address") or "").strip()
    if not addr:
        return None
    ts = ts or now_ms()
    svc = (h.get("service") or "").strip() or None
    hkey = make_handle_key(addr, svc)
    norm = normalize_address(addr)
    conn.execute(
        """
        INSERT INTO handles (
            handle_key, original_rowid, address, address_norm, service,
            country, uncanonicalized_id, raw_json, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(handle_key) DO UPDATE SET
            original_rowid = COALESCE(excluded.original_rowid, handles.original_rowid),
            address = excluded.address,
            address_norm = excluded.address_norm,
            service = COALESCE(excluded.service, handles.service),
            country = COALESCE(excluded.country, handles.country),
            uncanonicalized_id = COALESCE(excluded.uncanonicalized_id, handles.uncanonicalized_id),
            raw_json = excluded.raw_json,
            updated_at_ms = excluded.updated_at_ms
        """,
        (
            hkey,
            to_opt_int(h.get("originalROWID")),
            addr,
            norm,
            svc,
            h.get("country"),
            h.get("uncanonicalizedId"),
            json.dumps(h, separators=(",", ":")),
            ts,
        ),
    )
    return hkey


def upsert_chats(conn, chats):
    ts = now_ms()
    count = 0
    for ch in chats:
        if not isinstance(ch, dict):
            continue
        guid = ch.get("guid")
        if not guid:
            continue
        style = to_opt_int(ch.get("style"))
        participants = ch.get("participants") or []
        is_group = 1 if (style == 43 or len(participants) > 1 or ";+;" in guid) else 0
        last_msg = ch.get("lastMessage") if isinstance(ch.get("lastMessage"), dict) else None
        last_msg_guid = last_msg.get("guid") if last_msg else None
        last_msg_date = to_opt_int(last_msg.get("dateCreated")) if last_msg else None
        last_msg_text = (
            extract_effective_text(last_msg.get("text"), last_msg.get("attributedBody"))
            if last_msg
            else None
        )
        raw_copy = {k: v for k, v in ch.items() if k not in ("messages", "lastMessage")}
        conn.execute(
            """
            INSERT INTO chats (
                guid, original_rowid, chat_identifier, service, style, is_group,
                display_name, group_id, last_addressed_handle, is_archived, is_filtered,
                last_message_guid, last_message_date_ms, last_message_text,
                raw_json, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guid) DO UPDATE SET
                original_rowid = COALESCE(excluded.original_rowid, chats.original_rowid),
                chat_identifier = excluded.chat_identifier,
                service = COALESCE(excluded.service, chats.service),
                style = COALESCE(excluded.style, chats.style),
                is_group = excluded.is_group,
                display_name = excluded.display_name,
                group_id = COALESCE(excluded.group_id, chats.group_id),
                last_addressed_handle = COALESCE(excluded.last_addressed_handle, chats.last_addressed_handle),
                is_archived = excluded.is_archived,
                is_filtered = excluded.is_filtered,
                last_message_guid = COALESCE(excluded.last_message_guid, chats.last_message_guid),
                last_message_date_ms = MAX(COALESCE(excluded.last_message_date_ms, 0), COALESCE(chats.last_message_date_ms, 0)),
                last_message_text = CASE
                    WHEN COALESCE(excluded.last_message_date_ms, 0) >= COALESCE(chats.last_message_date_ms, 0)
                    THEN COALESCE(excluded.last_message_text, chats.last_message_text)
                    ELSE chats.last_message_text
                END,
                raw_json = excluded.raw_json,
                updated_at_ms = excluded.updated_at_ms
            """,
            (
                guid,
                to_opt_int(ch.get("originalROWID")),
                ch.get("chatIdentifier") or guid,
                extract_service_from_guid(guid),
                style,
                is_group,
                (ch.get("displayName") or "").strip() or None,
                ch.get("groupId"),
                ch.get("lastAddressedHandle"),
                to_int_bool(ch.get("isArchived")),
                to_int_bool(ch.get("isFiltered")),
                last_msg_guid,
                last_msg_date,
                last_msg_text,
                json.dumps(raw_copy, separators=(",", ":")),
                ts,
            ),
        )
        if participants:
            conn.execute("DELETE FROM chat_participants WHERE chat_guid = ?", (guid,))
            for p in participants:
                hkey = upsert_handle(conn, p, ts=ts)
                if not hkey:
                    continue
                addr = (p.get("address") or "").strip()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO chat_participants (chat_guid, handle_key, address, address_norm)
                    VALUES (?, ?, ?, ?)
                    """,
                    (guid, hkey, addr, normalize_address(addr)),
                )
        count += 1
    return count


def _resolve_chat_name_map(conn):
    rows = conn.execute("SELECT guid, resolved_name FROM v_chats").fetchall()
    return {r["guid"]: (r["resolved_name"] or r["guid"]) for r in rows}


def _resolve_contact_name_map(conn):
    rows = conn.execute("SELECT address_norm, contact_name FROM v_contact_lookup").fetchall()
    return {r["address_norm"]: r["contact_name"] for r in rows if r["contact_name"]}


def _sender_label(is_from_me, sender_norm, sender_addr, contact_names):
    if is_from_me:
        return "Me"
    if sender_norm:
        name = contact_names.get(sender_norm)
        if name:
            return name
    if sender_addr is not None:
        return sender_addr
    return "Unknown"


def _chat_label(chat_guid, chat_names):
    if not chat_guid:
        return ""
    return chat_names.get(chat_guid, chat_guid)


def _chunks(items, size=400):
    for i in range(0, len(items), size):
        yield items[i : i + size]


_MESSAGE_UPSERT_SQL = """
    INSERT INTO messages (
        guid, original_rowid, chat_guid, handle_key,
        sender_address, sender_address_norm, sender_service,
        is_from_me, direction, text, subject, effective_text,
        date_created_ms, date_created_iso, date_delivered_ms,
        date_read_ms, date_edited_ms, date_retracted_ms, date_played_ms,
        is_delivered, is_read, is_edited, is_retracted,
        is_archived, is_spam, is_system_message, is_service_message,
        is_audio_message, item_type, group_title, group_action_type,
        associated_message_guid, associated_message_type,
        reply_to_guid, thread_originator_guid,
        balloon_bundle_id, expressive_send_style_id,
        error_code, part_count, has_attachments, raw_json, synced_at_ms
    ) VALUES (
        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
    )
    ON CONFLICT(guid) DO UPDATE SET
        original_rowid = COALESCE(excluded.original_rowid, messages.original_rowid),
        chat_guid = COALESCE(excluded.chat_guid, messages.chat_guid),
        handle_key = COALESCE(excluded.handle_key, messages.handle_key),
        sender_address = COALESCE(excluded.sender_address, messages.sender_address),
        sender_address_norm = COALESCE(excluded.sender_address_norm, messages.sender_address_norm),
        sender_service = COALESCE(excluded.sender_service, messages.sender_service),
        is_from_me = excluded.is_from_me,
        direction = excluded.direction,
        text = excluded.text,
        subject = excluded.subject,
        effective_text = excluded.effective_text,
        date_created_ms = COALESCE(excluded.date_created_ms, messages.date_created_ms),
        date_created_iso = COALESCE(excluded.date_created_iso, messages.date_created_iso),
        date_delivered_ms = COALESCE(excluded.date_delivered_ms, messages.date_delivered_ms),
        date_read_ms = COALESCE(excluded.date_read_ms, messages.date_read_ms),
        date_edited_ms = COALESCE(excluded.date_edited_ms, messages.date_edited_ms),
        date_retracted_ms = COALESCE(excluded.date_retracted_ms, messages.date_retracted_ms),
        date_played_ms = COALESCE(excluded.date_played_ms, messages.date_played_ms),
        is_delivered = MAX(excluded.is_delivered, messages.is_delivered),
        is_read = MAX(excluded.is_read, messages.is_read),
        is_edited = MAX(excluded.is_edited, messages.is_edited),
        is_retracted = MAX(excluded.is_retracted, messages.is_retracted),
        is_archived = excluded.is_archived,
        is_spam = excluded.is_spam,
        is_system_message = excluded.is_system_message,
        is_service_message = excluded.is_service_message,
        is_audio_message = excluded.is_audio_message,
        item_type = excluded.item_type,
        group_title = excluded.group_title,
        group_action_type = excluded.group_action_type,
        associated_message_guid = excluded.associated_message_guid,
        associated_message_type = excluded.associated_message_type,
        reply_to_guid = excluded.reply_to_guid,
        thread_originator_guid = excluded.thread_originator_guid,
        balloon_bundle_id = excluded.balloon_bundle_id,
        expressive_send_style_id = excluded.expressive_send_style_id,
        error_code = excluded.error_code,
        part_count = excluded.part_count,
        has_attachments = MAX(excluded.has_attachments, messages.has_attachments),
        raw_json = excluded.raw_json,
        synced_at_ms = excluded.synced_at_ms
"""

_ATTACHMENT_UPSERT_SQL = """
    INSERT INTO attachments (
        guid, original_rowid, message_guid, uti, mime_type,
        transfer_name, total_bytes, transfer_state, is_outgoing,
        hide_attachment, is_sticker, has_live_photo,
        original_guid, raw_json, updated_at_ms
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(guid) DO UPDATE SET
        original_rowid = COALESCE(excluded.original_rowid, attachments.original_rowid),
        message_guid = excluded.message_guid,
        uti = COALESCE(excluded.uti, attachments.uti),
        mime_type = COALESCE(excluded.mime_type, attachments.mime_type),
        transfer_name = COALESCE(excluded.transfer_name, attachments.transfer_name),
        total_bytes = COALESCE(excluded.total_bytes, attachments.total_bytes),
        transfer_state = COALESCE(excluded.transfer_state, attachments.transfer_state),
        is_outgoing = excluded.is_outgoing,
        hide_attachment = excluded.hide_attachment,
        is_sticker = excluded.is_sticker,
        has_live_photo = excluded.has_live_photo,
        original_guid = COALESCE(excluded.original_guid, attachments.original_guid),
        raw_json = excluded.raw_json,
        updated_at_ms = excluded.updated_at_ms
"""


def upsert_messages(conn, messages):
    ts = now_ms()
    msg_count = 0
    att_count = 0
    max_rowid = 0
    max_date_created = 0
    max_update_ts = 0

    chat_names = _resolve_chat_name_map(conn)
    contact_names = _resolve_contact_name_map(conn)
    handle_cache = {}
    chat_updates = {}
    msg_rows = []
    att_rows = []
    fts_pending = {}

    for m in messages:
        if not isinstance(m, dict):
            continue
        guid = m.get("guid")
        if not guid:
            continue

        handle = m.get("handle") if isinstance(m.get("handle"), dict) else None
        hkey = None
        if handle:
            cache_key = (
                (handle.get("address") or "").strip(),
                (handle.get("service") or "").strip() or None,
            )
            if cache_key in handle_cache:
                hkey = handle_cache[cache_key]
            else:
                hkey = upsert_handle(conn, handle, ts=ts)
                handle_cache[cache_key] = hkey
        sender_addr = (handle.get("address") or "").strip() if handle else None
        sender_svc = (handle.get("service") or "").strip() if handle else None
        sender_norm = normalize_address(sender_addr) if sender_addr else None

        chat_guid = None
        chats_list = m.get("chats")
        if isinstance(chats_list, list) and chats_list:
            first_chat = chats_list[0]
            if isinstance(first_chat, dict) and first_chat.get("guid"):
                chat_guid = first_chat["guid"]
                if chat_guid not in chat_names:
                    upsert_chats(conn, [first_chat])
                    chat_names[chat_guid] = (
                        (first_chat.get("displayName") or "").strip()
                        or first_chat.get("chatIdentifier")
                        or chat_guid
                    )
        if not chat_guid and m.get("chatGuid"):
            chat_guid = m["chatGuid"]

        is_from_me = to_int_bool(m.get("isFromMe"))
        direction = "outbound" if is_from_me else "inbound"

        raw_text = m.get("text")
        eff_text = extract_effective_text(raw_text, m.get("attributedBody"))
        subject = m.get("subject")

        date_created = to_opt_int(m.get("dateCreated"))
        date_delivered = to_opt_int(m.get("dateDelivered"))
        date_read = to_opt_int(m.get("dateRead"))
        date_edited = to_opt_int(m.get("dateEdited"))
        date_retracted = to_opt_int(m.get("dateRetracted"))
        date_played = to_opt_int(m.get("datePlayed"))
        orig_rowid = to_opt_int(m.get("originalROWID"))

        is_delivered = 1 if (m.get("isDelivered") or (date_delivered or 0) > 0) else 0
        is_read = 1 if (m.get("isRead") or (date_read or 0) > 0) else 0
        is_edited = 1 if (date_edited or 0) > 0 else 0
        is_retracted = 1 if (date_retracted or 0) > 0 else 0

        attachments = m.get("attachments") if isinstance(m.get("attachments"), list) else []
        has_attachments = 1 if attachments else 0

        raw_copy = {k: v for k, v in m.items() if k not in ("chats", "attachments")}

        msg_rows.append(
            (
                guid,
                orig_rowid,
                chat_guid,
                hkey,
                sender_addr,
                sender_norm,
                sender_svc,
                is_from_me,
                direction,
                raw_text,
                subject,
                eff_text,
                date_created,
                ms_to_iso(date_created),
                date_delivered,
                date_read,
                date_edited,
                date_retracted,
                date_played,
                is_delivered,
                is_read,
                is_edited,
                is_retracted,
                to_int_bool(m.get("isArchived")),
                to_int_bool(m.get("isSpam")),
                to_int_bool(m.get("isSystemMessage")),
                to_int_bool(m.get("isServiceMessage")),
                to_int_bool(m.get("isAudioMessage")),
                to_opt_int(m.get("itemType")),
                m.get("groupTitle"),
                to_opt_int(m.get("groupActionType")),
                m.get("associatedMessageGuid"),
                m.get("associatedMessageType"),
                m.get("replyToGuid"),
                m.get("threadOriginatorGuid"),
                m.get("balloonBundleId"),
                m.get("expressiveSendStyleId"),
                to_opt_int(m.get("error")),
                to_opt_int(m.get("partCount")),
                has_attachments,
                json.dumps(raw_copy, separators=(",", ":")),
                ts,
            )
        )

        # Upsert attachments metadata
        for att in attachments:
            if not isinstance(att, dict) or not att.get("guid"):
                continue
            att_rows.append(
                (
                    att["guid"],
                    to_opt_int(att.get("originalROWID")),
                    guid,
                    att.get("uti"),
                    att.get("mimeType"),
                    att.get("transferName"),
                    to_opt_int(att.get("totalBytes")),
                    to_opt_int(att.get("transferState")),
                    to_int_bool(att.get("isOutgoing")),
                    to_int_bool(att.get("hideAttachment")),
                    to_int_bool(att.get("isSticker")),
                    to_int_bool(att.get("hasLivePhoto")),
                    att.get("originalGuid"),
                    json.dumps(att, separators=(",", ":")),
                    ts,
                )
            )
            att_count += 1

        # Keep FTS5 entry synced for this message (written after rowids resolve)
        sender_label = _sender_label(is_from_me, sender_norm, sender_addr, contact_names)
        chat_label = _chat_label(chat_guid, chat_names)
        # Keyed by guid (last write wins) so duplicate guids in one batch never
        # insert the same rowid into messages_fts twice.
        fts_pending[guid] = (
            chat_guid or "",
            sender_label,
            chat_label,
            subject or "",
            eff_text or "",
        )

        # Keep chats.last_message_* current (coalesced to one UPDATE per chat)
        if chat_guid and date_created is not None:
            prev = chat_updates.get(chat_guid)
            if prev is None or date_created >= prev[0]:
                chat_updates[chat_guid] = (date_created, guid, eff_text)

        if orig_rowid and orig_rowid > max_rowid:
            max_rowid = orig_rowid
        if date_created and date_created > max_date_created:
            max_date_created = date_created
        for candidate in (date_created, date_delivered, date_read, date_edited, date_retracted):
            if candidate and candidate > max_update_ts:
                max_update_ts = candidate
        msg_count += 1

    if msg_rows:
        conn.executemany(_MESSAGE_UPSERT_SQL, msg_rows)
        rowid_map = {}
        for chunk in _chunks(list(fts_pending)):
            placeholders = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT guid, rowid FROM messages WHERE guid IN ({placeholders})", chunk
            ).fetchall():
                rowid_map[r[0]] = r[1]
        fts_delete = []
        fts_insert = []
        for guid, (chat_guid, sender_label, chat_label, subject, eff_text) in fts_pending.items():
            rowid = rowid_map.get(guid)
            if rowid is None:
                continue
            fts_delete.append((rowid,))
            fts_insert.append(
                (rowid, guid, chat_guid, sender_label, chat_label, subject, eff_text)
            )
        if fts_delete:
            conn.executemany("DELETE FROM messages_fts WHERE rowid = ?", fts_delete)
            conn.executemany(
                "INSERT INTO messages_fts(rowid, guid, chat_guid, sender_name, chat_name, subject, body) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                fts_insert,
            )

    if att_rows:
        conn.executemany(_ATTACHMENT_UPSERT_SQL, att_rows)

    if chat_updates:
        conn.executemany(
            "UPDATE chats SET last_message_guid = ?, last_message_date_ms = ?, last_message_text = ? "
            "WHERE guid = ? AND COALESCE(last_message_date_ms, 0) <= ?",
            [
                (guid, date_created, eff_text, chat_guid, date_created)
                for chat_guid, (date_created, guid, eff_text) in chat_updates.items()
            ],
        )

    return {
        "messages": msg_count,
        "attachments": att_count,
        "max_rowid": max_rowid,
        "max_date_created": max_date_created,
        "max_update_ts": max_update_ts,
    }


_FTS_REBUILD_SQL = """
    WITH chat_names AS (
        SELECT
            c.guid,
            COALESCE(
                NULLIF(TRIM(c.display_name), ''),
                (
                    SELECT GROUP_CONCAT(COALESCE(vc2.contact_name, cp.address), ', ')
                    FROM chat_participants cp
                    LEFT JOIN v_contact_lookup vc2 ON vc2.address_norm = cp.address_norm
                    WHERE cp.chat_guid = c.guid
                ),
                c.chat_identifier
            ) AS resolved_name
        FROM chats c
    )
    INSERT INTO messages_fts(rowid, guid, chat_guid, sender_name, chat_name, subject, body)
    SELECT
        m.rowid,
        m.guid,
        COALESCE(m.chat_guid, ''),
        CASE
            WHEN m.is_from_me = 1 THEN 'Me'
            ELSE COALESCE(vc.contact_name, m.sender_address, 'Unknown')
        END,
        COALESCE(cn.resolved_name, m.chat_guid, ''),
        COALESCE(m.subject, ''),
        COALESCE(m.effective_text, '')
    FROM messages m
    LEFT JOIN v_contact_lookup vc ON vc.address_norm = m.sender_address_norm
    LEFT JOIN chat_names cn ON cn.guid = m.chat_guid
"""


def rebuild_fts(conn):
    conn.execute("DELETE FROM messages_fts")
    conn.execute(_FTS_REBUILD_SQL)
    set_state(conn, "fts_rowid_aligned", "1")
    count = conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
    conn.commit()
    return count


def _paginate(fetch_page, page_size):
    offset = 0
    while True:
        items, meta = fetch_page(limit=page_size, offset=offset)
        if not items:
            break
        yield items
        offset += len(items)
        total = meta.get("total") if isinstance(meta, dict) else None
        if len(items) < page_size:
            break
        if isinstance(total, int) and offset >= total:
            break


@contextlib.contextmanager
def sync_lock(db_path):
    lock_path = db_path + ".sync.lock"
    parent = os.path.dirname(os.path.abspath(lock_path))
    old_umask = os.umask(0o077)
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        f = open(lock_path, "w", encoding="utf-8")
    finally:
        os.umask(old_umask)
    try:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"another sync is already running ({lock_path})") from None
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def run_sync(
    db_path,
    client,
    full=False,
    page_size=DEFAULT_PAGE_SIZE,
    overlap_sec=DEFAULT_OVERLAP_SEC,
):
    started = now_ms()
    with sync_lock(db_path):
        conn = open_db(db_path, read_only=False)
        try:
            prev_rowid = to_opt_int(get_state(conn, "last_message_rowid")) or 0
            prev_date_ms = to_opt_int(get_state(conn, "last_message_date_created_ms")) or 0
            prev_update_ms = to_opt_int(get_state(conn, "last_update_watermark_ms")) or 0
            has_existing = prev_rowid > 0 or prev_date_ms > 0
            mode = "full" if (full or not has_existing) else "incremental"

            cur = conn.execute(
                "INSERT INTO sync_runs (started_at_ms, mode, status) VALUES (?, ?, 'running')",
                (started, mode),
            )
            run_id = cur.lastrowid
            conn.commit()

            totals = {
                "mode": mode,
                "contacts": 0,
                "handles": 0,
                "chats": 0,
                "messages": 0,
                "attachments": 0,
                "warnings": [],
            }

            try:
                # 1. Server metadata
                info = client.server_info()
                if isinstance(info, dict):
                    for src_k, dst_k in (
                        ("server_version", "server_version"),
                        ("os_version", "os_version"),
                        ("detected_imessage", "detected_imessage"),
                    ):
                        if info.get(src_k) is not None:
                            set_state(conn, dst_k, info[src_k])

                # 2. Contacts (best effort — Contacts TCC may be unset if SIP=on)
                try:
                    contacts = client.contacts()
                    totals["contacts"] = upsert_contacts(conn, contacts)
                except BlueBubblesError as exc:
                    totals["warnings"].append(f"contacts skipped: {exc}")

                # 3. Handles
                ts = now_ms()
                for page in _paginate(client.query_handles, page_size):
                    for h in page:
                        if upsert_handle(conn, h, ts=ts):
                            totals["handles"] += 1

                # 4. Chats + participants
                for page in _paginate(client.query_chats, page_size):
                    totals["chats"] += upsert_chats(conn, page)

                conn.commit()

                # 5. Messages + attachments
                max_rowid = prev_rowid
                max_date_ms = prev_date_ms
                max_update_ms = prev_update_ms
                update_pass_ok = True
                seen_guids = set()

                def ingest_batch(batch):
                    nonlocal max_rowid, max_date_ms, max_update_ms
                    fresh = []
                    for item in batch:
                        g = item.get("guid") if isinstance(item, dict) else None
                        if g and g not in seen_guids:
                            seen_guids.add(g)
                            fresh.append(item)
                    if not fresh:
                        return
                    res = upsert_messages(conn, fresh)
                    totals["messages"] += res["messages"]
                    totals["attachments"] += res["attachments"]
                    if res["max_rowid"] > max_rowid:
                        max_rowid = res["max_rowid"]
                    if res["max_date_created"] > max_date_ms:
                        max_date_ms = res["max_date_created"]
                    if res["max_update_ts"] > max_update_ms:
                        max_update_ms = res["max_update_ts"]
                    conn.commit()

                def fetch_messages(**kwargs):
                    return lambda limit, offset: client.query_messages(
                        limit=limit, offset=offset, sort="ASC", **kwargs
                    )

                if mode == "full":
                    for page in _paginate(fetch_messages(), page_size):
                        ingest_batch(page)
                else:
                    overlap_ms = max(0, int(overlap_sec)) * 1000
                    # 5a. New messages by ROWID (immune to clock skew)
                    if prev_rowid > 0:
                        for page in _paginate(
                            fetch_messages(
                                where=[
                                    {
                                        "statement": "message.ROWID > :rid",
                                        "args": {"rid": prev_rowid},
                                    }
                                ],
                            ),
                            page_size,
                        ):
                            ingest_batch(page)

                    # 5b. Recent window by dateCreated (catches anything created around watermark)
                    after_ms = max(0, prev_date_ms - overlap_ms)
                    for page in _paginate(fetch_messages(after=after_ms), page_size):
                        ingest_batch(page)

                    # 5c. Updated messages (read receipts, deliveries, edits, retractions)
                    upd_since_ms = max(APPLE_EPOCH_MS, (prev_update_ms or prev_date_ms) - overlap_ms)
                    upd_ns = ms_to_apple_ns(upd_since_ms)
                    try:
                        for page in _paginate(
                            fetch_messages(
                                where=[
                                    {
                                        "statement": (
                                            "(message.dateRead >= :ns OR "
                                            "message.dateDelivered >= :ns OR "
                                            "message.dateEdited >= :ns OR "
                                            "message.dateRetracted >= :ns)"
                                        ),
                                        "args": {"ns": upd_ns},
                                    }
                                ],
                            ),
                            page_size,
                        ):
                            ingest_batch(page)
                    except BlueBubblesError as exc:
                        update_pass_ok = False
                        totals["warnings"].append(f"updated-messages pass skipped: {exc}")

                # Update watermarks
                finished = now_ms()
                set_state(conn, "last_sync_at_ms", str(finished))
                set_state(conn, "last_sync_at_iso", ms_to_iso(finished))
                set_state(conn, "last_sync_mode", mode)
                if max_rowid > 0:
                    set_state(conn, "last_message_rowid", str(max_rowid))
                if max_date_ms > 0:
                    set_state(conn, "last_message_date_created_ms", str(max_date_ms))
                # If the updated-messages pass failed, keep the previous update watermark so
                # read receipts/edits are retried instead of being silently skipped forever.
                if update_pass_ok:
                    watermark_ms = max(max_update_ms, max_date_ms, started)
                else:
                    watermark_ms = prev_update_ms
                set_state(conn, "last_update_watermark_ms", str(watermark_ms))
                total_syncs = (to_opt_int(get_state(conn, "total_syncs")) or 0) + 1
                set_state(conn, "total_syncs", str(total_syncs))

                conn.execute(
                    """
                    UPDATE sync_runs
                    SET finished_at_ms = ?, status = ?,
                        chats_upserted = ?, handles_upserted = ?,
                        contacts_upserted = ?, messages_upserted = ?,
                        attachments_upserted = ?
                    WHERE id = ?
                    """,
                    (
                        finished,
                        "ok" if update_pass_ok else "partial",
                        totals["chats"],
                        totals["handles"],
                        totals["contacts"],
                        totals["messages"],
                        totals["attachments"],
                        run_id,
                    ),
                )
                conn.commit()
                totals["partial"] = not update_pass_ok
                totals["duration_ms"] = finished - started
                totals["db_path"] = os.path.abspath(db_path)
                return totals
            except Exception as exc:
                conn.execute(
                    "UPDATE sync_runs SET finished_at_ms = ?, status = 'error', error = ? WHERE id = ?",
                    (now_ms(), str(exc)[:500], run_id),
                )
                conn.commit()
                raise
        finally:
            conn.close()


# ------------------------------------------------------------------ Queries
def resolve_chat_guids(conn, chat_filter):
    if not chat_filter:
        return None
    q = chat_filter.strip()
    exact = conn.execute(
        "SELECT guid FROM chats WHERE guid = ? OR chat_identifier = ?", (q, q)
    ).fetchall()
    if exact:
        return [r["guid"] for r in exact]
    like = f"%{q}%"
    rows = conn.execute(
        """
        SELECT guid FROM v_chats
        WHERE LOWER(COALESCE(resolved_name, '')) LIKE LOWER(?)
           OR LOWER(COALESCE(display_name, '')) LIKE LOWER(?)
           OR LOWER(chat_identifier) LIKE LOWER(?)
           OR LOWER(guid) LIKE LOWER(?)
        ORDER BY last_message_date_ms DESC
        """,
        (like, like, like, like),
    ).fetchall()
    return [r["guid"] for r in rows]


def query_stats(conn, db_path):
    msg_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN is_from_me = 0 THEN 1 ELSE 0 END), 0) AS inbound,
            COALESCE(SUM(CASE WHEN is_from_me = 1 THEN 1 ELSE 0 END), 0) AS outbound,
            COALESCE(SUM(CASE WHEN is_from_me = 0 AND is_read = 0
                               AND associated_message_guid IS NULL THEN 1 ELSE 0 END), 0) AS unread
        FROM messages
        """
    ).fetchone()
    chat_row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(CASE WHEN is_group = 1 THEN 1 ELSE 0 END), 0) AS groups "
        "FROM chats"
    ).fetchone()
    counts = {
        "chats": chat_row["total"],
        "group_chats": chat_row["groups"],
        "messages": msg_row["total"],
        "inbound": msg_row["inbound"],
        "outbound": msg_row["outbound"],
        "unread": msg_row["unread"],
        "attachments": conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0],
        "handles": conn.execute("SELECT COUNT(*) FROM handles").fetchone()[0],
        "contacts": conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
        "fts_rows": conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0],
    }
    bounds = conn.execute(
        "SELECT MIN(date_created_ms) AS first_ms, MAX(date_created_ms) AS last_ms FROM messages"
    ).fetchone()
    state_rows = conn.execute("SELECT key, value FROM sync_state ORDER BY key").fetchall()
    runs = conn.execute(
        """
        SELECT id, started_at_ms, finished_at_ms, mode, status,
               chats_upserted, messages_upserted, attachments_upserted, error
        FROM sync_runs ORDER BY id DESC LIMIT 5
        """
    ).fetchall()
    sync_state = {r["key"]: r["value"] for r in state_rows}
    recent_runs = [dict(r) for r in runs]
    size_bytes = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    return {
        "db_path": os.path.abspath(db_path),
        "size_bytes": size_bytes,
        "counts": counts,
        "first_message_iso": ms_to_iso(bounds["first_ms"]) if bounds else None,
        "last_message_iso": ms_to_iso(bounds["last_ms"]) if bounds else None,
        "last_sync": {
            "at_ms": to_opt_int(sync_state.get("last_sync_at_ms")),
            "at_iso": sync_state.get("last_sync_at_iso"),
            "mode": sync_state.get("last_sync_mode"),
            "total_syncs": to_opt_int(sync_state.get("total_syncs")),
            "last_run_status": recent_runs[0]["status"] if recent_runs else None,
        },
        "fts": {
            "rows": counts["fts_rows"],
            "message_rows": counts["messages"],
            "up_to_date": counts["fts_rows"] == counts["messages"],
        },
        "sync_state": sync_state,
        "recent_runs": recent_runs,
    }


def query_chats(conn, search=None, unread_only=False, groups_only=False, dm_only=False, limit=50, offset=0):
    clauses = []
    params = []
    if search:
        like = f"%{search.strip()}%"
        clauses.append(
            "(LOWER(COALESCE(resolved_name, '')) LIKE LOWER(?) "
            "OR LOWER(chat_identifier) LIKE LOWER(?) OR LOWER(guid) LIKE LOWER(?))"
        )
        params.extend([like, like, like])
    if unread_only:
        clauses.append("unread_count > 0")
    if groups_only:
        clauses.append("is_group = 1")
    if dm_only:
        clauses.append("is_group = 0")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT guid, chat_identifier, service, is_group, display_name, resolved_name,
               is_archived, message_count, unread_count, attachment_count,
               last_message_guid, last_message_date_ms, last_message_text
        FROM v_chats
        {where_sql}
        ORDER BY COALESCE(last_message_date_ms, 0) DESC
        LIMIT ? OFFSET ?
    """
    params.extend([int(limit), int(offset)])
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    for r in rows:
        r["last_message_iso"] = ms_to_iso(r["last_message_date_ms"])
    return rows


def _message_filter_clauses(
    conn,
    chat=None,
    sender=None,
    direction=None,
    since=None,
    until=None,
    alias="",
    sender_name_expr=None,
):
    clauses = []
    params = []
    if chat:
        guids = resolve_chat_guids(conn, chat)
        if not guids:
            return None, None
        placeholders = ",".join("?" for _ in guids)
        clauses.append(f"{alias}chat_guid IN ({placeholders})")
        params.extend(guids)
    if sender:
        s = sender.strip()
        norm = normalize_address(s)
        like = f"%{s}%"
        name_sql = sender_name_expr or f"{alias}sender_name"
        clauses.append(
            f"({alias}sender_address_norm = ? OR LOWER(COALESCE({alias}sender_address, '')) LIKE LOWER(?) "
            f"OR LOWER(COALESCE({name_sql}, '')) LIKE LOWER(?))"
        )
        params.extend([norm, like, like])
    if direction in ("inbound", "outbound"):
        clauses.append(f"{alias}direction = ?")
        params.append(direction)
    since_ms = parse_time_spec(since) if since is not None else None
    if since_ms is not None:
        clauses.append(f"{alias}date_created_ms >= ?")
        params.append(since_ms)
    until_ms = parse_time_spec(until) if until is not None else None
    if until_ms is not None:
        clauses.append(f"{alias}date_created_ms <= ?")
        params.append(until_ms)
    return clauses, params


def query_messages(
    conn,
    chat=None,
    sender=None,
    direction=None,
    since=None,
    until=None,
    unread_only=False,
    has_attachments=False,
    include_reactions=True,
    limit=50,
    offset=0,
    order="desc",
):
    clauses, params = _message_filter_clauses(
        conn, chat=chat, sender=sender, direction=direction, since=since, until=until
    )
    if clauses is None:
        return []
    if unread_only:
        clauses.append("is_from_me = 0 AND is_read = 0 AND associated_message_guid IS NULL")
    if has_attachments:
        clauses.append("attachment_count > 0")
    if not include_reactions:
        clauses.append("associated_message_guid IS NULL")

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    dir_sql = "ASC" if str(order).lower() == "asc" else "DESC"
    sql = f"""
        SELECT guid, original_rowid, chat_guid, chat_name, sender_address, sender_name,
               is_from_me, direction, text, subject, effective_text,
               date_created_ms, date_created_iso, date_delivered_ms, date_read_ms,
               date_edited_ms, date_retracted_ms, is_delivered, is_read,
               is_edited, is_retracted, associated_message_guid, associated_message_type,
               reply_to_guid, thread_originator_guid, attachment_count
        FROM v_messages
        {where_sql}
        ORDER BY COALESCE(date_created_ms, 0) {dir_sql}, COALESCE(original_rowid, 0) {dir_sql}
        LIMIT ? OFFSET ?
    """
    params.extend([int(limit), int(offset)])
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_search(
    conn,
    query_text,
    chat=None,
    sender=None,
    direction=None,
    since=None,
    until=None,
    include_reactions=True,
    limit=30,
    raw_fts=False,
):
    fts_expr = safe_fts_query(query_text, raw=raw_fts)
    sender_join = ""
    sender_name_expr = None
    if sender:
        sender_join = (
            "LEFT JOIN v_contact_lookup vc_sender "
            "ON vc_sender.address_norm = m.sender_address_norm"
        )
        sender_name_expr = (
            "CASE WHEN m.is_from_me = 1 THEN 'Me' "
            "ELSE COALESCE(vc_sender.contact_name, m.sender_address, 'Unknown') END"
        )
    clauses, params = _message_filter_clauses(
        conn,
        chat=chat,
        sender=sender,
        direction=direction,
        since=since,
        until=until,
        alias="m.",
        sender_name_expr=sender_name_expr,
    )
    if clauses is None:
        return []
    clauses = ["messages_fts MATCH ?"] + clauses
    params = [fts_expr] + params
    if not include_reactions:
        clauses.append("m.associated_message_guid IS NULL")

    where_sql = "WHERE " + " AND ".join(clauses)
    sql = f"""
        WITH ranked AS (
            SELECT
                messages_fts.rowid AS fts_rowid,
                messages_fts.guid AS guid,
                bm25(messages_fts) AS rank,
                m.date_created_ms AS date_created_ms,
                m.original_rowid AS original_rowid
            FROM messages_fts
            JOIN messages m ON m.guid = messages_fts.guid
            {sender_join}
            {where_sql}
            ORDER BY rank ASC, COALESCE(m.date_created_ms, 0) DESC, COALESCE(m.original_rowid, 0) DESC
            LIMIT ?
        ),
        hits AS (
            SELECT
                messages_fts.guid AS guid,
                snippet(messages_fts, 5, '[', ']', '...', 16) AS snippet,
                ranked.rank AS rank,
                ranked.date_created_ms AS date_created_ms,
                ranked.original_rowid AS original_rowid
            FROM messages_fts
            JOIN ranked ON ranked.fts_rowid = messages_fts.rowid
            WHERE messages_fts MATCH ?
        )
        SELECT
            m.guid, m.chat_guid, m.chat_name, m.sender_address, m.sender_name,
            m.direction, m.effective_text, m.subject, m.date_created_ms, m.date_created_iso,
            m.is_read, m.is_edited, m.is_retracted, m.attachment_count,
            hits.snippet AS snippet, hits.rank AS rank
        FROM hits
        JOIN v_messages m ON m.guid = hits.guid
        ORDER BY hits.rank ASC, COALESCE(hits.date_created_ms, 0) DESC, COALESCE(hits.original_rowid, 0) DESC
    """
    params.extend([int(limit), fts_expr])
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_attachments(conn, chat=None, mime_prefix=None, limit=50, offset=0):
    clauses, params = _message_filter_clauses(conn, chat=chat, alias="m.")
    if clauses is None:
        return []
    if mime_prefix:
        clauses.append("LOWER(COALESCE(a.mime_type, '')) LIKE LOWER(?)")
        params.append(mime_prefix.strip() + "%")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT a.guid, a.message_guid, m.chat_guid, m.chat_name, m.sender_name,
               m.date_created_ms, m.date_created_iso,
               a.transfer_name, a.mime_type, a.uti, a.total_bytes,
               a.is_outgoing, a.is_sticker, a.has_live_photo
        FROM attachments a
        JOIN v_messages m ON m.guid = a.message_guid
        {where_sql}
        ORDER BY COALESCE(m.date_created_ms, 0) DESC
        LIMIT ? OFFSET ?
    """
    params.extend([int(limit), int(offset)])
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_contacts(conn, search=None, limit=100, offset=0):
    clauses = []
    params = []
    if search:
        like = f"%{search.strip()}%"
        clauses.append(
            "(LOWER(COALESCE(c.display_name, '')) LIKE LOWER(?) "
            "OR LOWER(COALESCE(c.first_name, '')) LIKE LOWER(?) "
            "OR LOWER(COALESCE(c.last_name, '')) LIKE LOWER(?) "
            "OR EXISTS (SELECT 1 FROM contact_addresses ca2 "
            "WHERE ca2.contact_id = c.id AND LOWER(ca2.address) LIKE LOWER(?)))"
        )
        params.extend([like, like, like, like])
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT c.id, c.display_name, c.first_name, c.last_name, c.nickname,
               GROUP_CONCAT(ca.kind || ':' || ca.address, ', ') AS addresses
        FROM contacts c
        LEFT JOIN contact_addresses ca ON ca.contact_id = c.id
        {where_sql}
        GROUP BY c.id
        ORDER BY LOWER(COALESCE(c.display_name, c.first_name, c.id)) ASC
        LIMIT ? OFFSET ?
    """
    params.extend([int(limit), int(offset)])
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ------------------------------------------------------- Read-only HTTP API
def _validate_loopback_host(host):
    """Return a canonical loopback IP for host, or raise ValueError if non-loopback."""
    import ipaddress

    raw = (host or "").strip()
    if not raw:
        raise ValueError(
            "refusing to bind DB HTTP server to an empty host "
            "(loopback only: 127.0.0.1, ::1, or localhost)"
        )
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if raw.lower() == "localhost":
        return "127.0.0.1"
    if "%" in raw:
        raise ValueError(
            f"refusing to bind DB HTTP server to non-loopback host {host!r} "
            "(loopback only: 127.0.0.1, ::1, or localhost)"
        )
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        raise ValueError(
            f"refusing to bind DB HTTP server to non-loopback host {host!r} "
            "(loopback only: 127.0.0.1, ::1, or localhost)"
        ) from None
    if not ip.is_loopback:
        raise ValueError(
            f"refusing to bind DB HTTP server to non-loopback address {host!r} "
            "(loopback only: 127.0.0.1, ::1, or localhost)"
        )
    return str(ip)


def _parse_host_header(raw):
    """Parse an HTTP Host header into (canonical_host, port_or_None), or None if malformed."""
    import ipaddress

    if not raw or any(ch.isspace() for ch in raw):
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return None
        host = raw[1:end]
        rest = raw[end + 1 :]
        if not host or "%" in host:
            return None
        if not rest:
            port = None
        elif rest.startswith(":"):
            port_str = rest[1:]
            if not re.fullmatch(r"[1-9][0-9]*", port_str):
                return None
            port = int(port_str)
        else:
            return None
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return None
        if ip.version != 6:
            return None
        return str(ip), port

    if ":" in raw:
        host, port_str = raw.rsplit(":", 1)
        if ":" in host or not host or not re.fullmatch(r"[1-9][0-9]*", port_str):
            return None
        port = int(port_str)
    else:
        host = raw
        port = None
    return host.lower(), port


def _is_valid_loopback_host_header(hosts, bound_host, bound_port):
    """Return True iff Host headers contain a single loopback host matching bound_port."""
    import ipaddress

    if len(hosts) != 1:
        return False
    parsed = _parse_host_header(hosts[0].strip())
    if parsed is None:
        return False
    host, port = parsed
    if port is not None and port != bound_port:
        return False
    if host == "localhost" or host == bound_host:
        return True
    if "%" in host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback


def _make_threading_http_server():
    import http.server
    import socket
    import socketserver

    class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
            bind_host = _validate_loopback_host(server_address[0])
            if ":" in bind_host:
                self.address_family = socket.AF_INET6
            super().__init__((bind_host, server_address[1]), RequestHandlerClass, bind_and_activate)

    return ThreadingHTTPServer


def __getattr__(name):
    if name == "ThreadingHTTPServer":
        cls = _make_threading_http_server()
        globals()[name] = cls
        return cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def make_http_handler(db_path):
    import http.server

    class ReadOnlyDBHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write(
                "%s [imsgdb-http] %s - %s\n"
                % (time.strftime("%H:%M:%S"), self.address_string(), fmt % args)
            )

        def _send_json(self, code, payload):
            raw = json.dumps(payload, indent=None, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _int_param(self, qs, name, default, lo=0, hi=1000):
            raw = qs.get(name, [None])[0]
            if raw is None or raw == "":
                return default
            try:
                val = int(raw)
            except ValueError as exc:
                raise ValueError(f"parameter {name!r} must be an integer") from exc
            return max(lo, min(hi, val))

        def _bool_param(self, qs, name):
            raw = (qs.get(name, [""])[0] or "").strip().lower()
            return raw in ("1", "true", "yes")

        def _check_host(self):
            hosts = self.headers.get_all("Host") or []
            bound_host = self.server.server_address[0]
            bound_port = self.server.server_port
            if not _is_valid_loopback_host_header(hosts, bound_host, bound_port):
                self._send_json(403, {"error": "forbidden host"})
                return False
            return True

        def do_GET(self):
            if not self._check_host():
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/health":
                try:
                    conn = open_db(db_path, read_only=True)
                    try:
                        last_sync = get_state(conn, "last_sync_at_iso")
                    finally:
                        conn.close()
                    self._send_json(200, {"status": "ok", "read_only": True, "last_sync_at": last_sync})
                except FileNotFoundError as exc:
                    self._send_json(503, {"error": str(exc)})
                return

            try:
                conn = open_db(db_path, read_only=True)
            except FileNotFoundError as exc:
                self._send_json(503, {"error": str(exc)})
                return

            try:
                if path == "/api/stats":
                    self._send_json(200, query_stats(conn, db_path))
                elif path == "/api/chats":
                    rows = query_chats(
                        conn,
                        search=qs.get("search", [None])[0],
                        unread_only=self._bool_param(qs, "unread"),
                        groups_only=self._bool_param(qs, "groups_only"),
                        dm_only=self._bool_param(qs, "dm_only"),
                        limit=self._int_param(qs, "limit", 50, 1, 500),
                        offset=self._int_param(qs, "offset", 0, 0, 100000),
                    )
                    self._send_json(200, {"count": len(rows), "data": rows})
                elif path.startswith("/api/chats/") and path.endswith("/messages"):
                    guid = urllib.parse.unquote(path[len("/api/chats/") : -len("/messages")])
                    rows = query_messages(
                        conn,
                        chat=guid,
                        since=qs.get("since", [None])[0],
                        until=qs.get("until", [None])[0],
                        limit=self._int_param(qs, "limit", 50, 1, 500),
                        offset=self._int_param(qs, "offset", 0, 0, 100000),
                        order=qs.get("order", ["asc"])[0],
                    )
                    self._send_json(200, {"chat": guid, "count": len(rows), "data": rows})
                elif path == "/api/messages":
                    rows = query_messages(
                        conn,
                        chat=qs.get("chat", [None])[0],
                        sender=qs.get("sender", [None])[0],
                        direction=qs.get("direction", [None])[0],
                        since=qs.get("since", [None])[0],
                        until=qs.get("until", [None])[0],
                        unread_only=self._bool_param(qs, "unread"),
                        has_attachments=self._bool_param(qs, "has_attachments"),
                        limit=self._int_param(qs, "limit", 50, 1, 500),
                        offset=self._int_param(qs, "offset", 0, 0, 100000),
                        order=qs.get("order", ["desc"])[0],
                    )
                    self._send_json(200, {"count": len(rows), "data": rows})
                elif path == "/api/search":
                    q = (qs.get("q", [""])[0] or "").strip()
                    if not q:
                        self._send_json(400, {"error": "missing required query parameter 'q'"})
                        return
                    rows = query_search(
                        conn,
                        q,
                        chat=qs.get("chat", [None])[0],
                        sender=qs.get("sender", [None])[0],
                        direction=qs.get("direction", [None])[0],
                        since=qs.get("since", [None])[0],
                        until=qs.get("until", [None])[0],
                        include_reactions=not self._bool_param(qs, "no_reactions"),
                        limit=self._int_param(qs, "limit", 30, 1, 200),
                        raw_fts=self._bool_param(qs, "raw_fts"),
                    )
                    self._send_json(200, {"query": q, "count": len(rows), "data": rows})
                elif path == "/api/attachments":
                    rows = query_attachments(
                        conn,
                        chat=qs.get("chat", [None])[0],
                        mime_prefix=qs.get("mime", [None])[0],
                        limit=self._int_param(qs, "limit", 50, 1, 500),
                        offset=self._int_param(qs, "offset", 0, 0, 100000),
                    )
                    self._send_json(200, {"count": len(rows), "data": rows})
                elif path == "/api/contacts":
                    rows = query_contacts(
                        conn,
                        search=qs.get("search", [None])[0],
                        limit=self._int_param(qs, "limit", 100, 1, 1000),
                        offset=self._int_param(qs, "offset", 0, 0, 100000),
                    )
                    self._send_json(200, {"count": len(rows), "data": rows})
                else:
                    self._send_json(
                        404,
                        {
                            "error": "not found",
                            "endpoints": [
                                "/health",
                                "/api/stats",
                                "/api/chats",
                                "/api/chats/<guid>/messages",
                                "/api/messages",
                                "/api/search?q=...",
                                "/api/attachments",
                                "/api/contacts",
                            ],
                        },
                    )
            except (ValueError, sqlite3.OperationalError) as exc:
                self._send_json(400, {"error": str(exc)})
            finally:
                conn.close()

        def _reject_write(self):
            if not self._check_host():
                return
            self._send_json(405, {"error": "this HTTP API is read-only"})

        do_POST = do_PUT = do_DELETE = _reject_write

    return ReadOnlyDBHandler


# ----------------------------------------------------------- Output helpers
def _truncate(text, width):
    s = (text or "").replace("\r", " ").replace("\n", " ").strip()
    if len(s) <= width:
        return s
    return s[: max(0, width - 3)] + "..."


def _short_ts(iso):
    if not iso:
        return "-------------------"
    return iso[:19].replace("T", " ")


def print_chats(rows):
    if not rows:
        print("No chats found.")
        return
    for r in rows:
        unread = f" [{r['unread_count']} unread]" if r["unread_count"] else ""
        kind = "GRP" if r["is_group"] else "DM "
        print(
            f"{_short_ts(r['last_message_iso'])}  {kind}  "
            f"{_truncate(r['resolved_name'], 28):28s}  "
            f"({r['message_count']} msgs{unread})  {_truncate(r['last_message_text'], 52)}"
        )
        print(f"    guid: {r['guid']}")


def print_messages(rows, show_chat=True):
    if not rows:
        print("No messages found.")
        return
    for r in rows:
        arrow = "->" if r["is_from_me"] else "<-"
        flags = []
        if r.get("attachment_count"):
            flags.append(f"{r['attachment_count']} att")
        if r.get("is_edited"):
            flags.append("edited")
        if r.get("is_retracted"):
            flags.append("retracted")
        if not r["is_from_me"] and not r.get("is_read"):
            flags.append("unread")
        if r.get("associated_message_type"):
            flags.append(str(r["associated_message_type"]))
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        chat_part = f" [{_truncate(r['chat_name'], 20)}]" if show_chat else ""
        body = _truncate(r.get("effective_text") or r.get("text") or "", 140)
        print(
            f"{_short_ts(r.get('date_created_iso'))} {arrow} "
            f"{_truncate(r.get('sender_name') or '', 22)}{chat_part}{flag_str}: {body}"
        )


def print_search(rows):
    if not rows:
        print("No matches.")
        return
    for r in rows:
        arrow = "->" if r["direction"] == "outbound" else "<-"
        text = r.get("snippet") or _truncate(r.get("effective_text") or "", 120)
        print(
            f"{_short_ts(r.get('date_created_iso'))} {arrow} "
            f"{_truncate(r.get('sender_name') or '', 20)} "
            f"[{_truncate(r.get('chat_name') or '', 22)}]: {text}"
        )


def print_stats(st):
    c = st["counts"]
    s = st["sync_state"]
    sz_kb = st["size_bytes"] / 1024.0
    sz_str = f"{sz_kb / 1024.0:.2f} MB" if sz_kb >= 1024 else f"{sz_kb:.1f} KB"
    print(f"DB           {st['db_path']} ({sz_str})")
    print(f"Chats        {c['chats']} ({c['group_chats']} group)")
    print(f"Messages     {c['messages']} ({c['inbound']} inbound, {c['outbound']} outbound, {c['unread']} unread)")
    print(f"Attachments  {c['attachments']}")
    print(f"Handles      {c['handles']} | Contacts {c['contacts']} | FTS rows {c['fts_rows']}")
    if st["first_message_iso"] or st["last_message_iso"]:
        print(f"Range        {st['first_message_iso'] or '?'} .. {st['last_message_iso'] or '?'}")
    if s.get("last_sync_at_iso"):
        print(
            f"Last sync    {s['last_sync_at_iso']} (mode: {s.get('last_sync_mode', '?')}, "
            f"total runs: {s.get('total_syncs', '?')})"
        )
    if s.get("detected_imessage") or s.get("server_version"):
        print(
            f"Source       BlueBubbles {s.get('server_version', '?')} on macOS {s.get('os_version', '?')} "
            f"({s.get('detected_imessage', 'unknown')})"
        )


# ---------------------------------------------------------------------- CLI
def build_parser():
    p = argparse.ArgumentParser(
        prog="db.sh",
        description="Host-side queryable SQLite database for imessage-box.",
    )
    p.add_argument("--db", required=True, help="Path to SQLite database file")
    p.add_argument("--api-url", default="", help="BlueBubbles base URL (e.g. http://127.0.0.1:1234)")
    p.add_argument("--password-file", default="", help="Path to BlueBubbles password file")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sync", help="Sync chats, handles, contacts, messages and attachments from BlueBubbles")
    sp.add_argument("--full", action="store_true", help="Force a full backfill instead of incremental sync")
    sp.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help="API pagination batch size")
    sp.add_argument("--overlap-sec", type=int, default=DEFAULT_OVERLAP_SEC, help="Incremental overlap window in seconds")
    sp.add_argument("--timeout", type=int, default=30, help="HTTP timeout per request in seconds")
    sp.add_argument("--json", action="store_true", help="Print JSON output")

    sp = sub.add_parser("stats", help="Show database counts and sync status")
    sp.add_argument("--json", action="store_true", help="Print JSON output")

    sp = sub.add_parser("chats", help="List chats ordered by latest activity")
    sp.add_argument("--search", help="Filter by chat name, identifier or GUID")
    sp.add_argument("--unread", action="store_true", help="Only chats with unread inbound messages")
    sp.add_argument("--groups-only", action="store_true", help="Only group chats")
    sp.add_argument("--dm-only", action="store_true", help="Only 1:1 chats")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("messages", help="Query messages with filters")
    sp.add_argument("--chat", help="Chat GUID, identifier, or display name substring")
    sp.add_argument("--sender", help="Sender address or contact name substring")
    sp.add_argument("--direction", choices=("inbound", "outbound"))
    sp.add_argument("--since", help="ISO-8601 timestamp or relative duration (e.g. 24h, 7d)")
    sp.add_argument("--until", help="ISO-8601 timestamp or relative duration")
    sp.add_argument("--unread", action="store_true")
    sp.add_argument("--has-attachments", action="store_true")
    sp.add_argument("--no-reactions", action="store_true", help="Exclude tapbacks/associated messages")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--order", choices=("asc", "desc"), default="desc")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("thread", help="Show recent messages in a chat chronologically")
    sp.add_argument("chat", help="Chat GUID, identifier, or display name substring")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--since", help="ISO-8601 or relative duration")
    sp.add_argument("--until", help="ISO-8601 or relative duration")
    sp.add_argument("--no-reactions", action="store_true")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("search", help="Full-text search (SQLite FTS5) over messages")
    sp.add_argument("query", help="Search query")
    sp.add_argument("--chat", help="Restrict to a chat")
    sp.add_argument("--sender", help="Restrict to a sender")
    sp.add_argument("--direction", choices=("inbound", "outbound"))
    sp.add_argument("--since", help="ISO-8601 or relative duration")
    sp.add_argument("--until", help="ISO-8601 or relative duration")
    sp.add_argument("--no-reactions", action="store_true", help="Exclude tapbacks/associated messages")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--raw-fts", action="store_true", help="Pass query directly to SQLite FTS5 MATCH")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("attachments", help="List attachment metadata")
    sp.add_argument("--chat", help="Restrict to a chat")
    sp.add_argument("--mime", help="MIME type prefix (e.g. image/, video/, application/pdf)")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("contacts", help="List synced contacts and addresses")
    sp.add_argument("--search", help="Filter by name or address")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("sql", help="Run a read-only SQL query against the SQLite DB")
    sp.add_argument("statement", help="SQL SELECT statement")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("rebuild-fts", help="Rebuild the FTS5 index from stored messages")

    sp = sub.add_parser("serve", help="Run a local read-only HTTP JSON API")
    sp.add_argument("--host", default="127.0.0.1", help="Loopback bind address (127.0.0.1, ::1, or localhost)")
    sp.add_argument("--port", type=int, default=1235)

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.cmd == "sync":
            if not args.api_url:
                raise BlueBubblesError("missing --api-url for sync")
            client = BlueBubblesClient(args.api_url, args.password_file, timeout=args.timeout)
            res = run_sync(
                args.db,
                client,
                full=args.full,
                page_size=args.page_size,
                overlap_sec=args.overlap_sec,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"sync ({res['mode']}) ok in {res['duration_ms']} ms: "
                    f"{res['chats']} chats, {res['handles']} handles, {res['contacts']} contacts, "
                    f"{res['messages']} messages, {res['attachments']} attachments"
                )
                for w in res["warnings"]:
                    print(f"warning: {w}", file=sys.stderr)
            return 1 if res.get("partial") else 0

        if args.cmd == "rebuild-fts":
            conn = open_db(args.db, read_only=False)
            try:
                n = rebuild_fts(conn)
            finally:
                conn.close()
            print(f"rebuilt messages_fts ({n} rows)")
            return 0

        if args.cmd == "serve":
            bind_host = _validate_loopback_host(args.host)
            # Verify DB is readable before binding, or warn if not yet synced
            if not os.path.exists(args.db):
                print(
                    f"warning: database {args.db} does not exist yet; /health will return 503 until synced",
                    file=sys.stderr,
                )
            srv_cls = globals().get("ThreadingHTTPServer") or _make_threading_http_server()
            srv = srv_cls((bind_host, args.port), make_http_handler(args.db))
            host_disp = f"[{bind_host}]" if ":" in bind_host else bind_host
            print(
                f"listening (read-only) on http://{host_disp}:{srv.server_port} -> {os.path.abspath(args.db)}",
                flush=True,
            )
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                srv.server_close()
            return 0

        # Read-only query commands
        conn = open_db(args.db, read_only=True)
        try:
            if args.cmd == "stats":
                st = query_stats(conn, args.db)
                if args.json:
                    print(json.dumps(st, indent=2))
                else:
                    print_stats(st)
            elif args.cmd == "chats":
                rows = query_chats(
                    conn,
                    search=args.search,
                    unread_only=args.unread,
                    groups_only=args.groups_only,
                    dm_only=args.dm_only,
                    limit=args.limit,
                    offset=args.offset,
                )
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    print_chats(rows)
            elif args.cmd == "messages":
                rows = query_messages(
                    conn,
                    chat=args.chat,
                    sender=args.sender,
                    direction=args.direction,
                    since=args.since,
                    until=args.until,
                    unread_only=args.unread,
                    has_attachments=args.has_attachments,
                    include_reactions=not args.no_reactions,
                    limit=args.limit,
                    offset=args.offset,
                    order=args.order,
                )
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    print_messages(rows, show_chat=not bool(args.chat))
            elif args.cmd == "thread":
                rows = query_messages(
                    conn,
                    chat=args.chat,
                    since=args.since,
                    until=args.until,
                    include_reactions=not args.no_reactions,
                    limit=args.limit,
                    order="desc",
                )
                rows.reverse()
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    print_messages(rows, show_chat=False)
            elif args.cmd == "search":
                rows = query_search(
                    conn,
                    args.query,
                    chat=args.chat,
                    sender=args.sender,
                    direction=args.direction,
                    since=args.since,
                    until=args.until,
                    include_reactions=not args.no_reactions,
                    limit=args.limit,
                    raw_fts=args.raw_fts,
                )
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    print_search(rows)
            elif args.cmd == "attachments":
                rows = query_attachments(
                    conn,
                    chat=args.chat,
                    mime_prefix=args.mime,
                    limit=args.limit,
                    offset=args.offset,
                )
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    if not rows:
                        print("No attachments found.")
                    for r in rows:
                        sz = f"{r['total_bytes']} B" if r["total_bytes"] is not None else "?"
                        print(
                            f"{_short_ts(r['date_created_iso'])}  "
                            f"{_truncate(r['chat_name'], 22):22s}  "
                            f"{_truncate(r['mime_type'] or r['uti'] or '?', 24):24s}  "
                            f"{sz:>10s}  {r['transfer_name'] or r['guid']}"
                        )
            elif args.cmd == "contacts":
                rows = query_contacts(conn, search=args.search, limit=args.limit, offset=args.offset)
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    if not rows:
                        print("No contacts found.")
                    for r in rows:
                        name = r["display_name"] or f"{r['first_name'] or ''} {r['last_name'] or ''}".strip() or r["id"]
                        print(f"{_truncate(name, 28):28s}  {r['addresses'] or ''}")
            elif args.cmd == "sql":
                cur = conn.execute(args.statement)
                cols = [d[0] for d in (cur.description or [])]
                rows = [dict(zip(cols, row)) for row in cur.fetchall()]
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    if not cols:
                        print("(no columns)")
                    else:
                        print("\t".join(cols))
                        for r in rows:
                            print("\t".join("" if r[c] is None else str(r[c]) for c in cols))
        finally:
            conn.close()
        return 0
    except (BlueBubblesError, FileNotFoundError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
