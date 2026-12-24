#!/usr/bin/env python3
"""Offline unit and mock-server integration tests for lib/imsgdb.py and db.sh (stdlib only)."""
import contextlib
from contextlib import closing
import http.server
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import imsgdb  # noqa: E402


SECRET_PW = "s3cr3t-BB-pass-DO-NOT-LEAK-98765"

# Base timestamps (Unix ms) around 2026-12-20T12:00:00Z
T0 = 1797768000000


def make_fixture_state():
    alice = {
        "originalROWID": 1,
        "address": "+15551112222",
        "service": "iMessage",
        "country": "US",
        "uncanonicalizedId": None,
    }
    bob = {
        "originalROWID": 2,
        "address": "bob@example.com",
        "service": "iMessage",
        "country": "US",
        "uncanonicalizedId": None,
    }
    contacts = [
        {
            "id": 101,
            "firstName": "Alice",
            "lastName": "Example",
            "displayName": "Alice Example",
            "nickname": "",
            "sourceType": "db",
            "phoneNumbers": [{"id": 1, "address": "(555) 111-2222"}],
            "emails": [],
            "avatar": "base64-not-stored",
        },
        {
            "id": 102,
            "firstName": "Bob",
            "lastName": "Builder",
            "displayName": "Bob Builder",
            "nickname": "Bobby",
            "sourceType": "db",
            "phoneNumbers": [],
            "emails": [{"id": 2, "address": "BOB@example.com"}],
        },
    ]
    dm_chat = {
        "originalROWID": 10,
        "guid": "iMessage;-;+15551112222",
        "style": 45,
        "chatIdentifier": "+15551112222",
        "isArchived": False,
        "isFiltered": False,
        "displayName": "",
        "groupId": "grp-dm-1",
        "lastAddressedHandle": "+15550009999",
        "participants": [alice],
        "messages": [],
    }
    group_chat = {
        "originalROWID": 11,
        "guid": "iMessage;+;chat987654321",
        "style": 43,
        "chatIdentifier": "chat987654321",
        "isArchived": False,
        "isFiltered": False,
        "displayName": "Project Alpha",
        "groupId": "grp-proj-alpha",
        "lastAddressedHandle": "+15550009999",
        "participants": [alice, bob],
        "messages": [],
    }
    messages = [
        {
            "originalROWID": 100,
            "guid": "msg-100",
            "text": "Hey, did the foo-bar deploy finish?",
            "attributedBody": None,
            "handle": alice,
            "handleId": 1,
            "attachments": [],
            "subject": "Deploy Check",
            "error": 0,
            "dateCreated": T0,
            "dateRead": T0 + 5000,
            "dateDelivered": None,
            "isDelivered": False,
            "isFromMe": False,
            "isArchived": False,
            "isSpam": False,
            "isSystemMessage": False,
            "isServiceMessage": False,
            "isAudioMessage": False,
            "itemType": 0,
            "groupActionType": 0,
            "associatedMessageGuid": None,
            "associatedMessageType": None,
            "replyToGuid": None,
            "threadOriginatorGuid": None,
            "chats": [dm_chat],
            "dateEdited": None,
            "dateRetracted": None,
            "partCount": 1,
        },
        {
            "originalROWID": 101,
            "guid": "msg-101",
            "text": "",
            "attributedBody": [{"string": "Yep, shipped v2.4 and uploaded report.pdf!", "runs": []}],
            "handle": None,
            "handleId": 0,
            "attachments": [
                {
                    "originalROWID": 501,
                    "guid": "att-501",
                    "uti": "com.adobe.pdf",
                    "mimeType": "application/pdf",
                    "transferName": "report.pdf",
                    "totalBytes": 42000,
                    "transferState": 5,
                    "isOutgoing": True,
                    "hideAttachment": False,
                    "isSticker": False,
                    "hasLivePhoto": False,
                    "originalGuid": "att-501",
                }
            ],
            "subject": None,
            "error": 0,
            "dateCreated": T0 + 60_000,
            "dateRead": None,
            "dateDelivered": T0 + 61_000,
            "isDelivered": True,
            "isFromMe": True,
            "isArchived": False,
            "isSpam": False,
            "isSystemMessage": False,
            "isServiceMessage": False,
            "isAudioMessage": False,
            "itemType": 0,
            "groupActionType": 0,
            "associatedMessageGuid": None,
            "associatedMessageType": None,
            "replyToGuid": "msg-100",
            "threadOriginatorGuid": "msg-100",
            "chats": [dm_chat],
            "dateEdited": None,
            "dateRetracted": None,
            "partCount": 2,
        },
        {
            "originalROWID": 102,
            "guid": "msg-102",
            "text": 'Liked "Yep, shipped v2.4 and uploaded report.pdf!"',
            "attributedBody": None,
            "handle": alice,
            "handleId": 1,
            "attachments": [],
            "subject": None,
            "error": 0,
            "dateCreated": T0 + 90_000,
            "dateRead": None,
            "dateDelivered": None,
            "isDelivered": False,
            "isFromMe": False,
            "associatedMessageGuid": "p:0/msg-101",
            "associatedMessageType": "like",
            "chats": [dm_chat],
            "dateEdited": None,
            "dateRetracted": None,
            "partCount": 1,
        },
        {
            "originalROWID": 103,
            "guid": "msg-103",
            "text": "Coffee at 3pm? Email bob@example.com if late.",
            "attributedBody": None,
            "handle": bob,
            "handleId": 2,
            "attachments": [],
            "subject": None,
            "error": 0,
            "dateCreated": T0 + 120_000,
            "dateRead": None,  # Unread inbound!
            "dateDelivered": None,
            "isDelivered": False,
            "isFromMe": False,
            "associatedMessageGuid": None,
            "associatedMessageType": None,
            "chats": [group_chat],
            "dateEdited": None,
            "dateRetracted": None,
            "partCount": 1,
        },
    ]
    dm_chat["lastMessage"] = {**messages[2], "chats": []}
    group_chat["lastMessage"] = {**messages[3], "chats": []}
    return {
        "password": SECRET_PW,
        "handles": [alice, bob],
        "contacts": contacts,
        "chats": [dm_chat, group_chat],
        "messages": messages,
        "fail_contacts": False,
        "fail_server_info": False,
        "fail_updated_pass": False,
        "requests": [],
    }


class MockBlueBubblesServer:
    def __init__(self, state):
        self.state = state
        self.server = imsgdb.ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def _make_handler(self):
        state = self.state

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self):
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if (qs.get("password", [""])[0] or "").strip() != state["password"]:
                    self._send(401, {"status": 401, "message": "Unauthorized"})
                    return False
                return True

            def do_GET(self):
                if not self._check_auth():
                    return
                path = urllib.parse.urlsplit(self.path).path
                state["requests"].append(("GET", path, None))
                if path == "/api/v1/ping":
                    self._send(200, {"status": 200, "message": "pong", "data": "pong"})
                elif path == "/api/v1/server/info":
                    if state["fail_server_info"]:
                        self._send(500, {"status": 500, "message": f"boom with {state['password']}"})
                        return
                    self._send(
                        200,
                        {
                            "status": 200,
                            "data": {
                                "server_version": "1.9.12",
                                "os_version": "13.7.8",
                                "detected_imessage": "tester@example.com",
                                "private_api": True,
                                "helper_connected": True,
                            },
                        },
                    )
                elif path == "/api/v1/contact":
                    if state["fail_contacts"]:
                        self._send(500, {"status": 500, "message": "Contacts unavailable"})
                        return
                    self._send(200, {"status": 200, "data": state["contacts"]})
                else:
                    self._send(404, {"status": 404, "message": "Not Found"})

            def do_POST(self):
                if not self._check_auth():
                    return
                path = urllib.parse.urlsplit(self.path).path
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                state["requests"].append(("POST", path, body))
                limit = int(body.get("limit", 100))
                offset = int(body.get("offset", 0))

                if path == "/api/v1/handle/query":
                    items = state["handles"]
                    page = items[offset : offset + limit]
                    self._send(
                        200,
                        {"status": 200, "data": page, "metadata": {"total": len(items), "offset": offset, "limit": limit}},
                    )
                elif path == "/api/v1/chat/query":
                    items = state["chats"]
                    page = items[offset : offset + limit]
                    self._send(
                        200,
                        {"status": 200, "data": page, "metadata": {"total": len(items), "offset": offset, "limit": limit}},
                    )
                elif path == "/api/v1/message/query":
                    items = list(state["messages"])
                    after = body.get("after")
                    if after is not None:
                        items = [m for m in items if (m.get("dateCreated") or 0) >= int(after)]
                    for clause in body.get("where") or []:
                        stmt = clause.get("statement", "")
                        args = clause.get("args") or {}
                        if "message.ROWID > :rid" in stmt:
                            rid = int(args["rid"])
                            items = [m for m in items if (m.get("originalROWID") or 0) > rid]
                        elif "message.dateRead >= :ns" in stmt:
                            if state.get("fail_updated_pass"):
                                self._send(500, {"status": 500, "message": "updated pass failed"})
                                return
                            ns = int(args["ns"])
                            matched = []
                            for m in items:
                                for f in ("dateRead", "dateDelivered", "dateEdited", "dateRetracted"):
                                    v = m.get(f)
                                    if v and imsgdb.ms_to_apple_ns(v) >= ns:
                                        matched.append(m)
                                        break
                            items = matched
                    reverse = str(body.get("sort", "ASC")).upper() == "DESC"
                    items.sort(key=lambda m: (m.get("dateCreated") or 0, m.get("originalROWID") or 0), reverse=reverse)
                    page = items[offset : offset + limit]
                    self._send(
                        200,
                        {"status": 200, "data": page, "metadata": {"total": len(items), "offset": offset, "limit": limit}},
                    )
                else:
                    self._send(404, {"status": 404, "message": "Not Found"})

        return Handler


class TestImsgDBUnit(unittest.TestCase):
    def test_normalize_address(self):
        self.assertEqual(imsgdb.normalize_address("(555) 111-2222"), "+15551112222")
        self.assertEqual(imsgdb.normalize_address("+1 555-111-2222"), "+15551112222")
        self.assertEqual(imsgdb.normalize_address("1-555-111-2222"), "+15551112222")
        self.assertEqual(imsgdb.normalize_address("+44 20 7946 0958"), "+442079460958")
        self.assertEqual(imsgdb.normalize_address("  BOB@Example.COM "), "bob@example.com")

    def test_extract_effective_text(self):
        self.assertEqual(imsgdb.extract_effective_text("hello", None), "hello")
        self.assertEqual(
            imsgdb.extract_effective_text("", [{"string": "from attr"}]),
            "from attr",
        )
        self.assertEqual(
            imsgdb.extract_effective_text("\ufffc", [{"string": "rich caption"}]),
            "rich caption",
        )

    def test_safe_fts_query(self):
        self.assertEqual(imsgdb.safe_fts_query("foo-bar bob@example.com"), '"foo-bar" "bob@example.com"')
        self.assertEqual(imsgdb.safe_fts_query('"exact phrase" c++'), '"exact phrase" "c++"')
        self.assertEqual(imsgdb.safe_fts_query("deploy NEAR/3 finish", raw=True), "deploy NEAR/3 finish")
        with self.assertRaises(ValueError):
            imsgdb.safe_fts_query("   ")

    def test_parse_time_spec(self):
        self.assertEqual(imsgdb.parse_time_spec("2026-12-20T00:00:00Z"), 1797724800000)
        rel = imsgdb.parse_time_spec("24h")
        self.assertAlmostEqual(rel, imsgdb.now_ms() - 86400 * 1000, delta=5000)
        with self.assertRaises(ValueError):
            imsgdb.parse_time_spec("not-a-date")

    def test_open_db_never_chmods_preexisting_parent_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = os.path.join(tmp, "shared")
            os.makedirs(shared)
            os.chmod(shared, 0o755)
            db_path = os.path.join(shared, "imessage.sqlite3")
            conn = imsgdb.open_db(db_path)
            conn.close()
            self.assertEqual(stat.S_IMODE(os.stat(shared).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)

            fresh = os.path.join(tmp, "state", "db", "imessage.sqlite3")
            conn = imsgdb.open_db(fresh)
            conn.close()
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(fresh)).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(fresh).st_mode), 0o600)

    def test_open_db_does_not_chmod_parent_created_concurrently(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = os.path.join(tmp, "shared")
            os.makedirs(shared)
            os.chmod(shared, 0o755)
            db_path = os.path.join(shared, "imessage.sqlite3")
            # Simulate another process winning the mkdir race.
            with mock.patch("os.makedirs", side_effect=FileExistsError) as makedirs:
                conn = imsgdb.open_db(db_path)
                conn.close()
            makedirs.assert_called_once()
            self.assertEqual(stat.S_IMODE(os.stat(shared).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)


class TestImsgDBIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.state_dir = os.path.join(self.dir, "state")
        self.secrets_dir = os.path.join(self.state_dir, "secrets")
        os.makedirs(self.secrets_dir, mode=0o700)
        self.pw_file = os.path.join(self.secrets_dir, "bluebubbles-password")
        with open(self.pw_file, "w", encoding="utf-8") as f:
            f.write(SECRET_PW + "\n")
        os.chmod(self.pw_file, 0o600)
        self.db_path = os.path.join(self.state_dir, "db", "imessage.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def _box_env(self, port):
        conf = os.path.join(self.dir, "box.conf")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(f"BIND_ADDR=127.0.0.1\nBB_PORT={port}\nSTATE_DIR={self.state_dir}\n")
        env = os.environ.copy()
        env["BOX_CONF"] = conf
        return env

    def test_backfill_incremental_sync_and_secret_hygiene(self):
        state = make_fixture_state()
        with MockBlueBubblesServer(state) as srv:
            client = imsgdb.BlueBubblesClient(srv.url, self.pw_file)

            # 1. Initial full backfill with small page_size=2 to exercise pagination
            r1 = imsgdb.run_sync(self.db_path, client, page_size=2)
            self.assertEqual(r1["mode"], "full")
            self.assertEqual(r1["chats"], 2)
            self.assertEqual(r1["handles"], 2)
            self.assertEqual(r1["contacts"], 2)
            self.assertEqual(r1["messages"], 4)
            self.assertEqual(r1["attachments"], 1)

            # Verify 0700 dir and 0600 db file permissions
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.db_path)).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(self.db_path).st_mode), 0o600)

            # FTS rowids stay aligned with messages.rowid after bulk sync
            with closing(sqlite3.connect(self.db_path)) as raw_conn:
                self.assertEqual(
                    raw_conn.execute(
                        "SELECT COUNT(*) FROM messages m JOIN messages_fts f "
                        "ON f.rowid = m.rowid AND f.guid = m.guid"
                    ).fetchone()[0],
                    4,
                )

            # Verify password never written to DB bytes
            with open(self.db_path, "rb") as f:
                self.assertNotIn(SECRET_PW.encode("utf-8"), f.read())

            conn = imsgdb.open_db(self.db_path, read_only=True)
            try:
                st = imsgdb.query_stats(conn, self.db_path)
                self.assertEqual(st["counts"]["messages"], 4)
                self.assertEqual(st["counts"]["unread"], 1)  # msg-103 (reaction msg-102 excluded)
                self.assertEqual(st["counts"]["attachments"], 1)
                self.assertEqual(st["sync_state"]["detected_imessage"], "tester@example.com")

                # Contact name resolved through normalized phone number
                msgs = imsgdb.query_messages(conn, chat="Alice", order="asc")
                self.assertEqual(len(msgs), 3)
                self.assertEqual(msgs[0]["sender_name"], "Alice Example")
                self.assertEqual(msgs[1]["effective_text"], "Yep, shipped v2.4 and uploaded report.pdf!")
                self.assertEqual(msgs[1]["attachment_count"], 1)

                # FTS5 punctuation-safe search
                hits = imsgdb.query_search(conn, "foo-bar")
                self.assertEqual([h["guid"] for h in hits], ["msg-100"])
                hits_email = imsgdb.query_search(conn, "bob@example.com")
                self.assertEqual([h["guid"] for h in hits_email], ["msg-103"])
            finally:
                conn.close()

            # 2. Mutate mock server: mark msg-103 read, edit msg-100, add msg-104
            now = imsgdb.now_ms()
            state["messages"][3]["dateRead"] = now
            state["messages"][0]["text"] = "Hey, did the foo-bar deploy finish? (edited-zeta)"
            state["messages"][0]["dateEdited"] = now
            state["messages"].append(
                {
                    "originalROWID": 104,
                    "guid": "msg-104",
                    "text": "On my way now!",
                    "attributedBody": None,
                    "handle": None,
                    "attachments": [],
                    "dateCreated": T0 + 180_000,
                    "isDelivered": True,
                    "isFromMe": True,
                    "chats": [state["chats"][1]],
                }
            )
            state["requests"].clear()

            r2 = imsgdb.run_sync(self.db_path, client, page_size=2)
            self.assertEqual(r2["mode"], "incremental")
            # Should ingest msg-104 (new), msg-103 (recent/read update), msg-100 (edited), not full history
            self.assertGreaterEqual(r2["messages"], 3)

            conn = imsgdb.open_db(self.db_path, read_only=True)
            try:
                st2 = imsgdb.query_stats(conn, self.db_path)
                self.assertEqual(st2["counts"]["messages"], 5)
                self.assertEqual(st2["counts"]["unread"], 0)  # msg-103 now read!
                self.assertEqual(st2["counts"]["fts_rows"], 5)
                self.assertTrue(st2["fts"]["up_to_date"])
                self.assertEqual(st2["last_sync"]["mode"], "incremental")
                self.assertIsNotNone(st2["last_sync"]["at_iso"])
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM messages m JOIN messages_fts f "
                        "ON f.rowid = m.rowid AND f.guid = m.guid"
                    ).fetchone()[0],
                    5,
                )
                edited = imsgdb.query_search(conn, "edited-zeta")
                self.assertEqual([h["guid"] for h in edited], ["msg-100"])
                self.assertEqual(edited[0]["is_edited"], 1)
                new_hit = imsgdb.query_search(conn, "On my way")
                self.assertEqual([h["guid"] for h in new_hit], ["msg-104"])
            finally:
                conn.close()

    def test_failed_updated_pass_preserves_watermark_and_marks_partial(self):
        state = make_fixture_state()
        with MockBlueBubblesServer(state) as srv:
            client = imsgdb.BlueBubblesClient(srv.url, self.pw_file)
            imsgdb.run_sync(self.db_path, client)
            with closing(sqlite3.connect(self.db_path)) as conn:
                prev_wm = conn.execute(
                    "SELECT value FROM sync_state WHERE key='last_update_watermark_ms'"
                ).fetchone()[0]
            state["messages"][0]["text"] = "Hey, did the foo-bar deploy finish? (edited-zeta)"
            state["messages"][0]["dateEdited"] = imsgdb.now_ms()
            state["fail_updated_pass"] = True
            res = imsgdb.run_sync(self.db_path, client)
            self.assertTrue(res["partial"])
            self.assertTrue(any("updated-messages pass skipped" in w for w in res["warnings"]))
            with closing(sqlite3.connect(self.db_path)) as conn:
                wm = conn.execute(
                    "SELECT value FROM sync_state WHERE key='last_update_watermark_ms'"
                ).fetchone()[0]
                run = conn.execute(
                    "SELECT status, error FROM sync_runs ORDER BY id DESC LIMIT 1"
                ).fetchone()
                is_edited = conn.execute(
                    "SELECT is_edited FROM messages WHERE guid='msg-100'"
                ).fetchone()[0]
            self.assertEqual(wm, prev_wm)
            self.assertEqual(run[0], "partial")
            self.assertEqual(is_edited, 0)

            # CLI must exit non-zero so a failed update pass is not reported as success.
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = imsgdb.main([
                    "--db", self.db_path, "--api-url", srv.url,
                    "--password-file", self.pw_file, "sync",
                ])
            self.assertEqual(rc, 1)
            self.assertIn("updated-messages pass skipped", stderr.getvalue())

            # Next successful sync retries the preserved window and applies the read receipt.
            state["fail_updated_pass"] = False
            res2 = imsgdb.run_sync(self.db_path, client)
            self.assertFalse(res2["partial"])
            with closing(sqlite3.connect(self.db_path)) as conn:
                wm2 = conn.execute(
                    "SELECT value FROM sync_state WHERE key='last_update_watermark_ms'"
                ).fetchone()[0]
                status2 = conn.execute(
                    "SELECT status FROM sync_runs ORDER BY id DESC LIMIT 1"
                ).fetchone()[0]
                is_edited2 = conn.execute(
                    "SELECT is_edited FROM messages WHERE guid='msg-100'"
                ).fetchone()[0]
                text2 = conn.execute(
                    "SELECT text FROM messages WHERE guid='msg-100'"
                ).fetchone()[0]
            self.assertEqual(status2, "ok")
            self.assertGreater(int(wm2), int(prev_wm))
            self.assertEqual(is_edited2, 1)
            self.assertIn("edited-zeta", text2)

    def test_contacts_failure_is_non_fatal_and_errors_never_leak_secret(self):
        state = make_fixture_state()
        state["fail_contacts"] = True
        with MockBlueBubblesServer(state) as srv:
            client = imsgdb.BlueBubblesClient(srv.url, self.pw_file)
            res = imsgdb.run_sync(self.db_path, client)
            self.assertEqual(res["messages"], 4)
            self.assertTrue(any("contacts skipped" in w for w in res["warnings"]))

            state["fail_server_info"] = True
            with self.assertRaises(imsgdb.BlueBubblesError) as ctx:
                client.server_info()
            self.assertNotIn(SECRET_PW, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

    def test_db_sh_cli_and_read_only_sql(self):
        state = make_fixture_state()
        with MockBlueBubblesServer(state) as srv:
            env = self._box_env(srv.port)
            db_sh = os.path.join(REPO, "db.sh")

            # Sync via db.sh
            sync_res = subprocess.run([db_sh, "sync", "--json"], env=env, capture_output=True, text=True)
            self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
            self.assertNotIn(SECRET_PW, sync_res.stdout + sync_res.stderr)
            payload = json.loads(sync_res.stdout)
            self.assertEqual(payload["messages"], 4)

            # Query subcommands via db.sh
            stats_payload = None
            for subcmd in (
                ["stats", "--json"],
                ["chats", "--unread", "--json"],
                ["chats", "--groups-only", "--json"],
                ["messages", "--has-attachments", "--json"],
                ["messages", "--no-reactions", "--json"],
                ["thread", "Project Alpha", "--json"],
                ["search", "report.pdf", "--no-reactions", "--json"],
                ["attachments", "--mime", "application/pdf", "--json"],
                ["contacts", "--search", "Alice", "--json"],
                ["sql", "SELECT COUNT(*) AS n FROM messages", "--json"],
            ):
                r = subprocess.run([db_sh] + subcmd, env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{subcmd} failed: {r.stderr}")
                self.assertNotIn(SECRET_PW, r.stdout + r.stderr)
                parsed = json.loads(r.stdout)
                if subcmd[0] == "stats":
                    stats_payload = parsed
                elif subcmd[0] == "sql":
                    self.assertEqual(parsed, [{"n": 4}])
                elif subcmd[0] == "attachments":
                    self.assertEqual(len(parsed), 1)
                    self.assertEqual(parsed[0]["transfer_name"], "report.pdf")
                elif subcmd[0] == "search":
                    self.assertEqual(len(parsed), 1)
                    self.assertEqual(parsed[0]["guid"], "msg-101")
            self.assertEqual(stats_payload["counts"]["messages"], 4)
            self.assertEqual(stats_payload["last_sync"]["mode"], "full")
            self.assertIsNotNone(stats_payload["last_sync"]["at_iso"])
            self.assertEqual(stats_payload["last_sync"]["total_syncs"], 1)
            self.assertEqual(stats_payload["fts"]["rows"], 4)
            self.assertTrue(stats_payload["fts"]["up_to_date"])

            # Read-only enforcement on `sql`
            bad_sql = subprocess.run(
                [db_sh, "sql", "DELETE FROM messages"], env=env, capture_output=True, text=True
            )
            self.assertNotEqual(bad_sql.returncode, 0)

            # render-systemd prints templates without touching /etc/systemd/system
            units = subprocess.run(
                [db_sh, "render-systemd", "--sync-interval", "5min", "--with-http"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(units.returncode, 0, units.stderr)
            self.assertIn("OnUnitActiveSec=5min", units.stdout)
            self.assertIn("db.sh sync", units.stdout)
            self.assertIn("db.sh serve", units.stdout)

    def test_readonly_http_api(self):
        state = make_fixture_state()
        with MockBlueBubblesServer(state) as mock_bb:
            client = imsgdb.BlueBubblesClient(mock_bb.url, self.pw_file)
            imsgdb.run_sync(self.db_path, client)

        api = imsgdb.ThreadingHTTPServer(("127.0.0.1", 0), imsgdb.make_http_handler(self.db_path))
        port = api.server_address[1]
        t = threading.Thread(target=api.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"

            def get_json(path):
                with urllib.request.urlopen(base + path, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            st, health = get_json("/health")
            self.assertEqual(st, 200)
            self.assertTrue(health["read_only"])

            st, stats = get_json("/api/stats")
            self.assertEqual(st, 200)
            self.assertEqual(stats["counts"]["messages"], 4)

            st, chats = get_json("/api/chats?unread=1")
            self.assertEqual(st, 200)
            self.assertEqual(chats["count"], 1)
            self.assertEqual(chats["data"][0]["display_name"], "Project Alpha")

            chat_guid = urllib.parse.quote("iMessage;-;+15551112222", safe="")
            st, thread = get_json(f"/api/chats/{chat_guid}/messages?order=asc")
            self.assertEqual(st, 200)
            self.assertEqual(thread["count"], 3)
            self.assertEqual(thread["data"][0]["guid"], "msg-100")

            st, search = get_json("/api/search?q=report.pdf")
            self.assertEqual(st, 200)
            self.assertEqual(search["count"], 2)

            st, search_nr = get_json("/api/search?q=report.pdf&no_reactions=1")
            self.assertEqual(st, 200)
            self.assertEqual(search_nr["count"], 1)
            self.assertEqual(search_nr["data"][0]["guid"], "msg-101")

            st, atts = get_json("/api/attachments?mime=application/pdf")
            self.assertEqual(st, 200)
            self.assertEqual(atts["count"], 1)

            st, contacts = get_json("/api/contacts?search=Bob")
            self.assertEqual(st, 200)
            self.assertEqual(contacts["count"], 1)

            # Missing q -> 400
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/search", timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

            # Unknown route -> 404
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/nope", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
            ctx.exception.close()

            # Write methods -> 405
            req = urllib.request.Request(base + "/api/messages", data=b"{}", method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 405)
            ctx.exception.close()
        finally:
            api.shutdown()
            api.server_close()


class _RecordingConnection:
    def __init__(self, conn):
        self._conn = conn
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class TestImsgDBQueryOptimizations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = imsgdb.open_db(os.path.join(self.tmp.name, "test.sqlite3"))
        t0 = 1797768000000
        self.conn.executemany(
            "INSERT INTO chats (guid, original_rowid, chat_identifier, service, style, "
            "is_group, display_name, last_message_date_ms, last_message_text, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("chat-a", 1, "+15551112222", "iMessage", 45, 0, "Chat A", t0 + 3000, "approved", t0),
                ("chat-b", 2, "+15552223333", "iMessage", 45, 0, "Chat B", t0 + 2000, "pending", t0),
            ],
        )
        self.conn.executemany(
            "INSERT INTO contacts (id, first_name, last_name, display_name, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?)",
            [("1", "Alice", "Example", "Alice Example", t0)],
        )
        self.conn.execute(
            "INSERT INTO contact_addresses (contact_id, kind, address, address_norm) "
            "VALUES ('1', 'phone', '+15551112222', '+15551112222')"
        )

        def add_message(guid, rowid, chat_guid, chat_name, sender_name, sender_address, sender_norm,
                        is_from_me, direction, body, date_ms, is_read, associated=None):
            self.conn.execute(
                "INSERT INTO messages (guid, original_rowid, chat_guid, sender_address, "
                "sender_address_norm, is_from_me, direction, text, effective_text, "
                "date_created_ms, is_read, associated_message_guid, synced_at_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    guid, rowid, chat_guid, sender_address, sender_norm, is_from_me,
                    direction, body, body, date_ms, is_read, associated, t0,
                ),
            )
            self.conn.execute(
                "INSERT INTO messages_fts (guid, chat_guid, sender_name, chat_name, subject, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (guid, chat_guid, sender_name, chat_name, "", body),
            )

        add_message("m1", 1, "chat-a", "Chat A", "Alice Example", "+15551112222",
                    "+15551112222", 0, "inbound", "weekly report", t0 + 1000, 0)
        add_message("m2", 2, "chat-a", "Chat A", "Me", None, None,
                    1, "outbound", "approved", t0 + 3000, 1)
        add_message("m3", 3, "chat-b", "Chat B", "Alice Example", "+15551112222",
                    "+15551112222", 0, "inbound", "pending", t0 + 2000, 0)
        self.conn.execute(
            "INSERT INTO attachments (guid, message_guid, mime_type, transfer_name, updated_at_ms) "
            "VALUES ('att-1', 'm2', 'application/pdf', 'report.pdf', ?)",
            (t0,),
        )
        # Equal-text messages produce equal bm25 scores; dates/rowids break the tie.
        for guid, rowid, date_ms in (
            ("t1", 10, t0 + 1000),
            ("t2", 5, t0 + 2000),
            ("t3", 50, t0 + 1000),
            ("t4", 9, t0 + 2000),
            ("t5", 100, t0),
        ):
            add_message(guid, rowid, "chat-a", "Chat A", "Me", None, None,
                        1, "outbound", "search tie", date_ms, 1)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _plan(self, sql, params):
        rows = self.conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
        return [r["detail"] for r in rows]

    def _assert_no_unindexed_scan(self, plan, tables):
        """Accept both SQLite < 3.36 ('SCAN TABLE t AS a') and newer ('SCAN a') wording."""
        scan_re = re.compile(r"^\s*SCAN\s+(?:TABLE\s+)?(\w+)(?:\s+AS\s+(\w+))?(.*)$")
        for detail in plan:
            m = scan_re.match(detail)
            if not m:
                continue
            table, alias, rest = m.group(1), m.group(2), m.group(3)
            if table in tables or alias in tables:
                self.assertIn("USING", rest, f"unindexed scan in plan: {detail}")

    def test_query_plans_use_indexes(self):
        rec = _RecordingConnection(self.conn)
        self.assertTrue(imsgdb.query_messages(rec, limit=50))
        sql, params = rec.calls[-1]
        plan = self._plan(sql, params)
        self.assertTrue(any("idx_messages_date_rowid" in d for d in plan), plan)
        self._assert_no_unindexed_scan(plan, {"messages", "m"})
        self.assertNotIn("TEMP B-TREE FOR ORDER BY", "\n".join(plan))

        rec = _RecordingConnection(self.conn)
        self.assertTrue(imsgdb.query_chats(rec, limit=50))
        sql, params = rec.calls[-1]
        plan = self._plan(sql, params)
        self.assertTrue(any("idx_chats_last_msg_date_coalesce" in d for d in plan), plan)
        self.assertNotIn("TEMP B-TREE FOR ORDER BY", "\n".join(plan))
        self.assertTrue(
            any(
                "idx_messages_chat_unread" in d
                and "is_from_me=?" in d
                and "is_read=?" in d
                for d in plan
            ),
            plan,
        )
        self._assert_no_unindexed_scan(plan, {"messages", "m"})

    def test_query_messages_orders_missing_and_zero_dates_by_rowid(self):
        self.conn.execute("DELETE FROM messages")
        self.conn.execute("DELETE FROM messages_fts")
        for guid, rowid, date_ms in (("null-20", 20, None), ("zero-10", 10, 0)):
            self.conn.execute(
                "INSERT INTO messages (guid, original_rowid, chat_guid, is_from_me, direction, "
                "text, date_created_ms, synced_at_ms) VALUES (?, ?, 'chat-a', 0, 'inbound', 'undated tie token', ?, ?)",
                (guid, rowid, date_ms, 1797768000000),
            )
            self.conn.execute(
                "INSERT INTO messages_fts (guid, chat_guid, sender_name, chat_name, subject, body) "
                "VALUES (?, 'chat-a', '', '', '', 'undated tie token')",
                (guid,),
            )
        self.conn.commit()

        desc_first = imsgdb.query_messages(self.conn, limit=1)
        self.assertEqual([r["guid"] for r in desc_first], ["null-20"])
        desc = imsgdb.query_messages(self.conn, limit=10)
        self.assertEqual([r["guid"] for r in desc], ["null-20", "zero-10"])

        asc_first = imsgdb.query_messages(self.conn, order="asc", limit=1)
        self.assertEqual([r["guid"] for r in asc_first], ["zero-10"])
        asc = imsgdb.query_messages(self.conn, order="asc", limit=10)
        self.assertEqual([r["guid"] for r in asc], ["zero-10", "null-20"])

        search_first = imsgdb.query_search(self.conn, "undated tie token", limit=1)
        self.assertEqual([r["guid"] for r in search_first], ["null-20"])
        search_all = imsgdb.query_search(self.conn, "undated tie token", limit=10)
        self.assertEqual([r["guid"] for r in search_all], ["null-20", "zero-10"])

    def test_query_search_recency_tie_break_and_fts_error_precedence(self):
        rows = imsgdb.query_search(self.conn, "search tie", limit=3)
        self.assertEqual([r["guid"] for r in rows], ["t4", "t2", "t3"])
        self.assertEqual(len({r["rank"] for r in rows}), 1)
        all_rows = imsgdb.query_search(self.conn, "search tie", limit=10)
        self.assertEqual([r["guid"] for r in all_rows], ["t4", "t2", "t3", "t1", "t5"])
        self.assertTrue(all("[search]" in r["snippet"].lower() for r in all_rows))

        with self.assertRaises(ValueError):
            imsgdb.query_search(self.conn, "   ", chat="no-such-chat")
        self.assertEqual(imsgdb.query_search(self.conn, "search tie", chat="no-such-chat"), [])

    def test_open_db_realigns_legacy_fts_rowids(self):
        path = os.path.join(self.tmp.name, "test.sqlite3")
        self.conn.execute("DELETE FROM sync_state WHERE key = 'fts_rowid_aligned'")
        self.conn.execute("DELETE FROM messages_fts")
        self.conn.execute(
            "INSERT INTO messages_fts(rowid, guid, chat_guid, sender_name, chat_name, subject, body) "
            "SELECT rowid + 100, guid, COALESCE(chat_guid, ''), '', '', "
            "COALESCE(subject, ''), COALESCE(effective_text, '') FROM messages"
        )
        self.conn.commit()

        conn = imsgdb.open_db(path)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM messages m JOIN messages_fts f "
                    "ON f.rowid = m.rowid AND f.guid = m.guid"
                ).fetchone()[0],
                8,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT value FROM sync_state WHERE key = 'fts_rowid_aligned'"
                ).fetchone()[0],
                "1",
            )
            self.assertEqual(
                [h["guid"] for h in imsgdb.query_search(conn, "search tie", limit=10)],
                ["t4", "t2", "t3", "t1", "t5"],
            )
        finally:
            conn.close()

    def test_rebuild_fts_aligns_rowids_and_preserves_search_results(self):
        # CTE must stay compatible with SQLite < 3.35 (no AS MATERIALIZED).
        self.assertNotIn("MATERIALIZED", imsgdb._FTS_REBUILD_SQL.upper())
        before = imsgdb.query_search(self.conn, "search tie", limit=10)
        self.assertEqual(len(before), 5)
        n = imsgdb.rebuild_fts(self.conn)
        self.assertEqual(n, 8)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM messages m JOIN messages_fts f "
                "ON f.rowid = m.rowid AND f.guid = m.guid"
            ).fetchone()[0],
            8,
        )
        after = imsgdb.query_search(self.conn, "search tie", limit=10)
        self.assertEqual(
            [(r["guid"], r["snippet"], r["sender_name"], r["chat_name"]) for r in before],
            [(r["guid"], r["snippet"], r["sender_name"], r["chat_name"]) for r in after],
        )
        row = self.conn.execute(
            "SELECT f.sender_name, f.chat_name, f.body FROM messages_fts f "
            "JOIN messages m ON m.rowid = f.rowid WHERE m.guid = 'm1'"
        ).fetchone()
        self.assertEqual(row["sender_name"], "Alice Example")
        self.assertEqual(row["chat_name"], "Chat A")
        self.assertEqual(row["body"], "weekly report")

    def test_upsert_messages_batches_fts_handles_and_chat_last_message(self):
        base = 1797768000000
        msgs = [
            {
                "guid": "u1",
                "text": "alpha-token first",
                "handle": {"address": "+15551112222", "service": "iMessage"},
                "chats": [{"guid": "chat-a"}],
                "dateCreated": base + 9000,
                "isFromMe": False,
            },
            {
                "guid": "u2",
                "text": "beta-token second",
                "handle": {"address": "+15551112222", "service": "iMessage"},
                "chats": [{"guid": "chat-a"}],
                "dateCreated": base + 10000,
                "isFromMe": False,
            },
        ]
        res = imsgdb.upsert_messages(self.conn, msgs)
        self.conn.commit()
        self.assertEqual(res["messages"], 2)
        self.assertEqual([h["guid"] for h in imsgdb.query_search(self.conn, "alpha-token")], ["u1"])
        self.assertEqual([h["guid"] for h in imsgdb.query_search(self.conn, "beta-token")], ["u2"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM handles WHERE handle_key = 'iMessage:+15551112222'"
            ).fetchone()[0],
            1,
        )
        chat = self.conn.execute("SELECT last_message_guid FROM chats WHERE guid = 'chat-a'").fetchone()
        self.assertEqual(chat["last_message_guid"], "u2")

        # Re-upserting an edited message replaces its FTS row without duplicates
        imsgdb.upsert_messages(self.conn, [dict(msgs[0], text="gamma-token edited")])
        self.conn.commit()
        self.assertEqual(imsgdb.query_search(self.conn, "alpha-token"), [])
        self.assertEqual([h["guid"] for h in imsgdb.query_search(self.conn, "gamma-token")], ["u1"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0], 10)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM messages m JOIN messages_fts f "
                "ON f.rowid = m.rowid AND f.guid = m.guid"
            ).fetchone()[0],
            10,
        )

    def test_upsert_messages_handles_duplicate_guid_in_batch(self):
        base = 1797768000000
        msgs = [
            {
                "guid": "dup1",
                "text": "first duplicate",
                "handle": {"address": "+15551112222", "service": "iMessage"},
                "chats": [{"guid": "chat-a"}],
                "dateCreated": base + 20000,
                "isFromMe": False,
            },
            {
                "guid": "dup1",
                "text": "second duplicate",
                "handle": {"address": "+15551112222", "service": "iMessage"},
                "chats": [{"guid": "chat-a"}],
                "dateCreated": base + 21000,
                "isFromMe": False,
            },
        ]
        res = imsgdb.upsert_messages(self.conn, msgs)
        self.conn.commit()
        self.assertEqual(res["messages"], 2)
        self.assertEqual(imsgdb.query_search(self.conn, "first duplicate"), [])
        hits = imsgdb.query_search(self.conn, "second duplicate")
        self.assertEqual([h["guid"] for h in hits], ["dup1"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0], 9)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM messages m JOIN messages_fts f "
                "ON f.rowid = m.rowid AND f.guid = m.guid"
            ).fetchone()[0],
            9,
        )


if __name__ == "__main__":
    unittest.main()
