#!/usr/bin/env python3
"""Behavioral tests for ./status.sh --json and --fast compatibility."""
import http.server, json, os, socket, subprocess, tempfile, threading, unittest, urllib.parse

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATUS = os.path.join(REPO, "status.sh")
KEYS = {"schema", "vm", "disk", "service", "bluebubbles", "vnc", "exit_code"}
PW, EMAIL = "s3cr3t-bb-pw-99", "alice.private@icloud.com"


def wr(path, data):
    with open(path, "wb" if isinstance(data, bytes) else "w") as f: f.write(data)
def serve_qmp(sock_path, vnc_box):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path); srv.listen(4)
    def loop():
        while True:
            try: conn, _ = srv.accept()
            except OSError: return
            with conn, conn.makefile("rwb") as f:
                f.write(b'{"QMP":{"version":{},"capabilities":[]}}\n'); f.flush()
                for line in f:
                    cmd = json.loads(line).get("execute")
                    f.write((json.dumps({"return": vnc_box[0] if cmd == "query-vnc" else {}}) + "\n").encode()); f.flush()
    threading.Thread(target=loop, daemon=True).start()
    return srv


class TestStatusJson(unittest.TestCase):
    def setUp(self):
        self.calls, self.st = [], {"info_code": 200, "info_body": b"{}"}
        t = self
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                pw = (urllib.parse.parse_qs(u.query).get("password") or [""])[0]
                t.calls.append((u.path, pw))
                if pw != PW:
                    self.send_response(401); self.end_headers(); return
                code, body = (200, b'{"message":"pong"}') if u.path == "/api/v1/ping" else (
                    (t.st["info_code"], t.st["info_body"]) if u.path == "/api/v1/server/info" else (404, b""))
                self.send_response(code); self.end_headers(); self.wfile.write(body)
            def log_message(self, *a): pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv_up = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.d, self.sdir = self.tmp.name, os.path.join(self.tmp.name, "state")
        self.vmd, self.sec = os.path.join(self.sdir, "vm"), os.path.join(self.sdir, "secrets")
        os.makedirs(self.vmd); os.makedirs(self.sec)
        conf = os.path.join(self.d, "box.conf")
        wr(conf, f"VM_NAME=imbox-json-host\nSTATE_DIR={self.sdir}\nBIND_ADDR=127.0.0.1\n"
                 f"BB_PORT={self.srv.server_address[1]}\nSERVER_URL=https://secret.example.ts.net\n")
        self.env = {**os.environ, "BOX_CONF": conf, "STATUS_CPU_SAMPLE_S": "0"}
    def tearDown(self):
        if self.srv_up: self.srv.shutdown()
        self.srv.server_close(); self.tmp.cleanup()
    def run_json(self, *args, env=None):
        res = subprocess.run([STATUS, *args], env=env or self.env, capture_output=True, text=True)
        self.assertEqual(res.stderr, "", res.stderr)
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, res.stdout)
        data = json.loads(lines[0])
        self.assertEqual((set(data), data["schema"], data["exit_code"]), (KEYS, 1, res.returncode))
        for secret in (PW, EMAIL, self.sdir, "secret.example.ts.net", "imbox-json-host", "127.0.0.1"):
            self.assertNotIn(secret, res.stdout)
        return res.returncode, data

    def test_help_and_not_installed(self):
        h = subprocess.run([STATUS, "--help"], env=self.env, capture_output=True, text=True)
        self.assertEqual(h.returncode, 0); self.assertIn("--json", h.stdout)
        self.assertNotEqual(subprocess.run([STATUS, "--nope"], env=self.env, capture_output=True).returncode, 0)
        rc, d = self.run_json("--json", "--fast")
        self.assertEqual((rc, self.calls, d["vm"]["running"], d["bluebubbles"]["installed"], d["vnc"]["enabled"]),
                         (1, [], False, False, None))
        self.assertEqual(d["disk"], {"overlay_bytes": None, "base_bytes": None})

    def test_ready_fast_live_vnc_service_disk_and_no_account(self):
        wr(os.path.join(self.sec, "bluebubbles-password"), PW + "\n")
        for n in ("disk.qcow2", "base.qcow2"): wr(os.path.join(self.vmd, n), b"x" * 4096)
        mbin = os.path.join(self.d, "bin"); os.makedirs(mbin)
        sc = os.path.join(mbin, "systemctl")
        wr(sc, '#!/usr/bin/env bash\ncase "$1" in cat) exit 0;; is-enabled) echo enabled;; is-active) echo active;; esac\n')
        os.chmod(sc, 0o755)
        env = {**self.env, "PATH": f"{mbin}:{self.env['PATH']}"}
        self.st["info_body"] = json.dumps({"data": {"server_version": "1.9.12", "os_version": "13.6",
            "private_api": True, "helper_connected": True, "detected_imessage": EMAIL}}).encode()
        vnc = [{"enabled": True, "host": "127.0.0.1", "service": "5910"}]
        qmp = serve_qmp(os.path.join(self.vmd, "qmp.sock"), vnc)
        try:
            with subprocess.Popen(["bash", "-c", "read -r _", "-name", "imbox-json-host"], stdin=subprocess.PIPE) as vm:
                wr(os.path.join(self.vmd, "qemu.pid"), str(vm.pid)); self.calls.clear()
                rc, d = self.run_json("--json", env=env)
                self.assertEqual((rc, self.calls), (0, [("/api/v1/ping", PW), ("/api/v1/server/info", PW)]))
                self.assertEqual((d["vm"]["cpu_sample"], d["vm"]["pid"], d["service"], d["vnc"]),
                                 ("live", vm.pid, {"active": True, "enabled": True}, {"enabled": True}))
                self.assertGreater(d["disk"]["overlay_bytes"], 0)
                self.assertEqual(d["bluebubbles"], {"installed": True, "reachable": True, "version": "1.9.12",
                    "os_version": "13.6", "private_api": True, "helper_connected": True, "signed_in": True})
                vnc[0] = {"enabled": False}
                rc_f, df = self.run_json("--fast", "--json", env=env)
                self.assertEqual((rc_f, df["vm"]["cpu_sample"], df["vnc"]["enabled"]), (0, "average", False))
                self.st["info_body"] = json.dumps({"data": {"server_version": "1.9.12", "detected_imessage": ""}}).encode()
                rc_na, dna = self.run_json("--json", "--fast", env=env)
                self.assertEqual((rc_na, dna["bluebubbles"]["signed_in"]), (2, False))
        finally: qmp.close()

    def test_down_invalid_and_untrusted_replies(self):
        wr(os.path.join(self.sec, "bluebubbles-password"), "wrong-pw")
        rc, d = self.run_json("--json", "--fast")
        self.assertEqual((rc, len(self.calls), d["bluebubbles"]["installed"], d["bluebubbles"]["reachable"]), (1, 1, True, False))
        wr(os.path.join(self.sec, "bluebubbles-password"), PW)
        for code, body in [(500, b"<html>err</html>"), (200, b"not-json"), (200, b'{"data": null}')]:
            self.st["info_code"], self.st["info_body"] = code, body
            rc_b, db = self.run_json("--json", "--fast")
            self.assertEqual((rc_b, db["bluebubbles"]["reachable"], db["bluebubbles"]["signed_in"]), (1, True, None))
        self.st["info_code"], self.st["info_body"] = 200, json.dumps({"data": {
            "server_version": "1.0\nFAKE", "os_version": "https://evil.test/x",
            "private_api": "yes", "helper_connected": 1, "detected_imessage": EMAIL}}).encode()
        rc_s, ds = self.run_json("--json", "--fast")
        self.assertEqual((rc_s, ds["bluebubbles"]), (1, {"installed": True, "reachable": True, "version": None,
            "os_version": None, "private_api": None, "helper_connected": None, "signed_in": True}))
        self.srv.shutdown(); self.srv_up = False; self.srv.server_close()
        rc_dn, d_dn = self.run_json("--json", "--fast")
        self.assertEqual((rc_dn, d_dn["bluebubbles"]["installed"], d_dn["bluebubbles"]["reachable"]), (1, True, False))

    def test_malformed_2xx_envelopes_truncated_and_osc_sanitization(self):
        wr(os.path.join(self.sec, "bluebubbles-password"), PW)
        with subprocess.Popen(["bash", "-c", "read -r _", "-name", "imbox-json-host"], stdin=subprocess.PIPE) as vm:
            wr(os.path.join(self.vmd, "qemu.pid"), str(vm.pid))
            # 200 OK ping responses that are not valid pong payloads must not report reachable/ready.
            for bad_ping in (
                b'{"status":500,"message":"pong"}',
                b'{"status":200,"message":"sponge"}',
                b'<html><body>Not pong here</body></html>',
            ):
                srv2, srv2_stop = self._raw_server(bad_ping, status_line=b"HTTP/1.1 200 OK\r\n")
                try:
                    env2 = self._conf_env(srv2.getsockname()[1])
                    rc, d = self.run_json("--json", "--fast", env=env2)
                    self.assertEqual((rc, d["bluebubbles"]["reachable"]), (1, False), bad_ping)
                finally:
                    srv2_stop.set(); srv2.close()
            # Truncated fixed-length 200 OK must not report reachable.
            srv_tr, tr_stop = self._raw_server(
                b'{"message":"pong',
                raw_response=b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{"message":"pong',
            )
            try:
                rc, d = self.run_json("--json", "--fast", env=self._conf_env(srv_tr.getsockname()[1]))
                self.assertEqual((rc, d["bluebubbles"]["reachable"]), (1, False))
            finally:
                tr_stop.set(); srv_tr.close()
            # 200 OK server/info with non-2xx status envelope, empty/unrelated data, or NaN must fail (exit 1).
            for bad_info in (
                json.dumps({"status": 500, "data": {"server_version": "1.9.12", "detected_imessage": EMAIL}}).encode(),
                b'{"data":{}}',
                b'{"data":{"foo":"bar"}}',
                b'{"data":{"server_version":"1.9.12","extra":NaN,"detected_imessage":"a@b.com"}}',
            ):
                self.st["info_code"], self.st["info_body"] = 200, bad_info
                rc, d = self.run_json("--json", "--fast")
                self.assertEqual((rc, d["bluebubbles"]["reachable"], d["bluebubbles"]["signed_in"]), (1, True, None), bad_info)
            # Text output must strip OSC escape sequences completely.
            self.st["info_code"], self.st["info_body"] = 200, json.dumps({"data": {
                "server_version": "1.9.12\x1b]0;PWNED\x07", "os_version": "13.6",
                "proxy_service": "dynamic-dns", "private_api": True, "helper_connected": True,
                "detected_imessage": EMAIL + "\x1b]2;TITLE\x07"}}).encode()
            txt = subprocess.run([STATUS, "--fast"], env=self.env, capture_output=True, text=True)
            self.assertEqual(txt.returncode, 0, txt.stderr)
            for bad in ("\x1b", "\x07", "PWNED", "TITLE"):
                self.assertNotIn(bad, txt.stdout)

    def test_trickle_http_deadline_malformed_qmp_and_mid_sample_vm_exit(self):
        import time
        wr(os.path.join(self.sec, "bluebubbles-password"), PW)
        # Slow trickle server: sends 1 byte every 0.2s (well below socket idle timeout if unguarded).
        trickle_stop = threading.Event()
        tsrv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tsrv.bind(("127.0.0.1", 0)); tsrv.listen(4); tsrv.settimeout(0.1)
        def trickle_loop():
            while not trickle_stop.is_set():
                try: conn, _ = tsrv.accept()
                except socket.timeout: continue
                except OSError: return
                def handle(c):
                    try:
                        c.settimeout(1.0); req = c.recv(4096)
                        if b"/api/v1/ping" in req:
                            body = b'{"status":200,"message":"pong"}'
                            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                        else:
                            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
                            for _ in range(30):
                                if trickle_stop.is_set(): break
                                c.sendall(b" "); time.sleep(0.2)
                    except OSError: pass
                    finally: c.close()
                threading.Thread(target=handle, args=(conn,), daemon=True).start()
        threading.Thread(target=trickle_loop, daemon=True).start()
        # Malformed QMP server replying with JSON null (must not traceback).
        qsrv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        qsrv.bind(os.path.join(self.vmd, "qmp.sock")); qsrv.listen(4)
        def qloop():
            while True:
                try: conn, _ = qsrv.accept()
                except OSError: return
                with conn, conn.makefile("rwb") as f:
                    f.write(b'{"QMP":{"version":{},"capabilities":[]}}\n'); f.flush()
                    f.readline(); f.write(b"null\n"); f.flush()
        threading.Thread(target=qloop, daemon=True).start()
        try:
            with subprocess.Popen(["bash", "-c", "read -r _", "-name", "imbox-json-host"], stdin=subprocess.PIPE) as vm:
                wr(os.path.join(self.vmd, "qemu.pid"), str(vm.pid))
                env_t = {**self._conf_env(tsrv.getsockname()[1]), "STATUS_BB_TIMEOUT_S": "0.6"}
                t0 = time.monotonic()
                rc, d = self.run_json("--json", "--fast", env=env_t)
                dt = time.monotonic() - t0
                self.assertEqual((rc, d["bluebubbles"]["reachable"], d["bluebubbles"]["signed_in"], d["vnc"]["enabled"]),
                                 (1, True, None, None))
                self.assertLess(dt, 2.5, f"trickle HTTP exceeded deadline: {dt:.2f}s")
            # Mid-sample VM exit must report running=False, not stale running=True.
            p = subprocess.Popen(["bash", "-c", "sleep 0.25; true", "-name", "imbox-json-host"])
            wr(os.path.join(self.vmd, "qemu.pid"), str(p.pid))
            env_die = {**self.env, "STATUS_CPU_SAMPLE_S": "0.55"}
            rc_d, dd = self.run_json("--json", env=env_die)
            p.wait()
            self.assertEqual((rc_d, dd["vm"]["running"], dd["vm"]["pid"]), (1, False, None))
        finally:
            trickle_stop.set(); tsrv.close(); qsrv.close()

    def _conf_env(self, port):
        conf = os.path.join(self.d, f"box-{port}.conf")
        wr(conf, f"VM_NAME=imbox-json-host\nSTATE_DIR={self.sdir}\nBIND_ADDR=127.0.0.1\n"
                 f"BB_PORT={port}\nSERVER_URL=https://secret.example.ts.net\n")
        return {**self.env, "BOX_CONF": conf}

    def _raw_server(self, body, status_line=b"HTTP/1.1 200 OK\r\n", raw_response=None):
        stop = threading.Event()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0)); s.listen(4); s.settimeout(0.1)
        payload = raw_response if raw_response is not None else (
            status_line + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
        )
        def loop():
            while not stop.is_set():
                try: c, _ = s.accept()
                except socket.timeout: continue
                except OSError: return
                try: c.settimeout(1.0); c.recv(4096); c.sendall(payload)
                except OSError: pass
                finally: c.close()
        threading.Thread(target=loop, daemon=True).start()
        return s, stop


if __name__ == "__main__": unittest.main()
