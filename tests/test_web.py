#!/usr/bin/env python3
"""Behavioral HTTP and CLI edge-case tests for web.sh and lib/web.py."""
import fcntl, http.client, json, os, pathlib, re, select, shutil, stat, subprocess, tempfile, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PNG_HDR = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
FIX_STATUS = (
    '#!/usr/bin/env bash\nrc="${STATUS_RC:-0}"\n'
    'printf \'{"schema":1,"vm":{"running":true,"pid":42,"uptime":"01:00","rss_mb":512,"cpu_percent":1.5,"cpu_sample":"average"},'
    '"disk":{"overlay_bytes":10,"base_bytes":20},"service":{"active":true,"enabled":false},'
    '"bluebubbles":{"installed":true,"reachable":true,"version":"1.9","os_version":"13.6","private_api":true,"helper_connected":true,"signed_in":%s},'
    '"vnc":{"enabled":false},"exit_code":%s,"email":"leak@example.com"}\\n\' "$([ "$rc" = 0 ] && echo true || echo false)" "$rc"\nexit "$rc"\n'
)
FIX_VM = (
    '#!/usr/bin/env bash\n[ "$1" = "restart" ] || exit 2\n'
    '[ "${VM_FAIL_SUDO:-0}" = "1" ] && { echo "sudo: a terminal is required" >&2; exit 1; }\n'
    '[ -f "$STATE_DIR/vm_fail_stderr" ] && { cat "$STATE_DIR/vm_fail_stderr" >&2; exit 1; }\n'
    '[ -z "${SUDO_ASKPASS:-}" ] && [ -z "${DISPLAY:-}" ] || exit 3\n'
    'printf "restarted %s\\n" "$VM_NAME" > "$STATE_DIR/restart.marker"\n'
)
FIX_BOXCTL = '#!/usr/bin/env python3\nimport sys\nif sys.argv[1] == "shot": open(sys.argv[3], "wb").write(b"\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR")\n'


class TestWebServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="imbox-webtest-")
        d = self.tmp.name
        self.repo, self.state, self.conf = os.path.join(d, "repo"), os.path.join(d, "state"), os.path.join(d, "box.conf")
        for sub in ("repo/lib", "repo/web", "state/logs", "state/secrets"):
            os.makedirs(os.path.join(d, sub))
        for rel in ("web.sh", "lib/common.sh", "lib/web.py"):
            shutil.copy2(os.path.join(REPO, rel), os.path.join(self.repo, rel))
        for rel, body in (("status.sh", FIX_STATUS), ("vm.sh", FIX_VM), ("lib/boxctl.py", FIX_BOXCTL)):
            p = pathlib.Path(self.repo, rel)
            p.write_text(body)
            os.chmod(p, stat.S_IRWXU)
        for name, body in (("index.html", "<!doctype html>"), ("app.js", "/*js*/"), ("style.css", "body{}")):
            pathlib.Path(self.repo, "web", name).write_text(body)
        pathlib.Path(self.conf).write_text("# note\nBIND_ADDR=100.64.0.1\nRAM_MB=3072 # lean\nCPUS=2; EXTRA=1\nif false; then\n  NICE=5\nfi\n")
        self.proc = None

    def tearDown(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.terminate(); self.proc.wait(timeout=5)
            err = self.proc.stderr.read()
            self.proc.stdout.close(); self.proc.stderr.close()
            if hasattr(self, "token"): self.assertNotIn(self.token, err)
        self.tmp.cleanup()

    def _start(self, extra_env=None):
        env = dict(os.environ, BOX_CONF=self.conf, STATE_DIR=self.state, VM_NAME="test-imbox", SUDO_ASKPASS="/bin/false", DISPLAY=":0", **(extra_env or {}))
        self.proc = subprocess.Popen([os.path.join(self.repo, "web.sh"), "--port", "0"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/#([A-Za-z0-9_-]{32,})", self.proc.stdout.readline().strip())
        self.assertIsNotNone(m)
        self.port, self.token = int(m.group(1)), m.group(2)

    def _req(self, method, path, body=None, headers=None, auth=True, origin=True):
        h = {"Host": f"127.0.0.1:{self.port}"}
        if auth: h["Authorization"] = f"Bearer {self.token}"
        if method == "POST":
            h["Content-Type"] = "application/json"
            if origin: h["Origin"] = f"http://127.0.0.1:{self.port}"
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            conn.close()

    def test_cli_and_security_controls(self):
        self.assertNotEqual(subprocess.run([os.path.join(self.repo, "web.sh"), "--port", "70000"], capture_output=True).returncode, 0)
        self._start()
        for p, ct in (("/", "text/html"), ("/app.js", "application/javascript"), ("/style.css", "text/css")):
            st, hdrs, _ = self._req("GET", p, auth=False)
            self.assertEqual((st, hdrs["Cache-Control"], ct in hdrs["Content-Type"], "script-src 'self'" in hdrs["Content-Security-Policy"]), (200, "no-store", True, True))
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)
        for bad_path in ("/../box.conf", "/index.html", "/favicon.ico"):
            self.assertEqual(self._req("GET", bad_path, auth=False)[0], 404)
        for bad_host in (f"localhost:{self.port}", f"127.0.0.1.evil:{self.port}", "127.0.0.1:9999"):
            self.assertEqual((self._req("GET", "/", auth=False, headers={"Host": bad_host})[0], self._req("GET", "/api/status", headers={"Host": bad_host})[0]), (403, 403))
        self.assertEqual((self._req("GET", "/api/status", auth=False)[0], self._req("GET", "/api/status", headers={"Authorization": "Bearer wrong"})[0]), (401, 401))
        self.assertEqual((self._req("GET", f"/api/status?token={self.token}", auth=False)[0], self._req("OPTIONS", "/api/status")[0]), (400, 405))
        for hdrs, orig, body, code in ((None, False, "{}", 403), ({"Origin": "null"}, True, "{}", 403), ({"Content-Type": "text/plain"}, True, "{}", 415), (None, True, "{" + " " * 5000 + "}", 413)):
            self.assertEqual(self._req("POST", "/api/restart", body=body, headers=hdrs, origin=orig)[0], code)

    def test_status_logs_and_shot(self):
        pathlib.Path(self.state, "secrets/bluebubbles-password").write_text("SuperSecretBB99!\n")
        self._start({"STATUS_RC": "2"})
        ev = [f"2026-12-21T00:00:00 step{i} ok" for i in range(210)] + [f"2026-12-21T00:01:00 leak \x1b[31mSuperSecretBB99! {self.token} password=abc user@example.com"]
        pathlib.Path(self.state, "logs/guest-events.log").write_text("\n".join(ev) + "\n")
        st, _, body = self._req("GET", "/api/status")
        data = json.loads(body)
        self.assertEqual((st, data["exit_code"], "email" in data), (200, 2, False))
        lines = json.loads(self._req("GET", "/api/logs")[2])["lines"]
        self.assertEqual(len(lines), 200)
        for bad in ("SuperSecretBB99!", self.token, "password=abc", "user@example.com", "\x1b"):
            self.assertNotIn(bad, "\n".join(lines))
        self.assertEqual((self._req("GET", "/api/shot")[0], self._req("POST", "/api/shot", body='{"x":1}')[0]), (405, 400))
        st, hdrs, png = self._req("POST", "/api/shot", body="{}")
        self.assertEqual((st, hdrs["Content-Type"], png[:len(PNG_HDR)], os.path.exists(os.path.join(self.state, "shots"))), (200, "image/png", PNG_HDR, False))

    def test_config_lock_and_restart(self):
        self._start()
        self.assertEqual(json.loads(self._req("GET", "/api/config")[2]), {"RAM_MB": 3072, "CPUS": 2, "NICE": 10})
        for bad in ({"RAM_MB": "4096; id", "CPUS": 2, "NICE": 10}, {"RAM_MB": 4096, "CPUS": True, "NICE": 10}, {"RAM_MB": 1024, "CPUS": 2, "NICE": 10}, {"RAM_MB": 4096, "CPUS": 2, "NICE": 10, "BIND_ADDR": "0.0.0.0"}):
            self.assertEqual(self._req("POST", "/api/config", body=json.dumps(bad))[0], 400)
        with open(os.path.join(self.state, "install.lock"), "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual((self._req("POST", "/api/config", body='{"RAM_MB":4096,"CPUS":4,"NICE":5}')[0], self._req("POST", "/api/restart", body="{}")[0]), (409, 409))
        st, _, body = self._req("POST", "/api/config", body='{"RAM_MB":4096,"CPUS":4,"NICE":5}')
        self.assertEqual((st, "apply-config" in json.loads(body)["message"]), (200, True))
        self.assertEqual(json.loads(self._req("GET", "/api/config")[2]), {"RAM_MB": 4096, "CPUS": 4, "NICE": 5})
        conf = pathlib.Path(self.conf).read_text()
        for kept in ("# note", "BIND_ADDR=100.64.0.1", "RAM_MB=4096 # lean", "CPUS=2; EXTRA=1", "if false; then"):
            self.assertIn(kept, conf)
        self.assertEqual(self._req("POST", "/api/restart", body="{}")[0], 200)
        self.assertIn("test-imbox", pathlib.Path(self.state, "restart.marker").read_text())
        with open(os.path.join(self.state, "install.lock"), "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_restart_sudo_failure_noninteractive(self):
        self._start({"VM_FAIL_SUDO": "1"})
        st, _, body = self._req("POST", "/api/restart", body="{}")
        self.assertEqual((st, "./vm.sh restart" in json.loads(body)["error"]), (503, True))

    def test_restart_non_sudo_failure_diagnostics(self):
        pathlib.Path(self.state, "secrets/bluebubbles-password").write_text("SuperSecretBB99!\n")
        self._start()
        fail_file = pathlib.Path(self.state, "vm_fail_stderr")

        fail_file.write_text("11:43:38 test-imbox is not running\n11:43:38 ERROR: port 127.0.0.2:1234 is in use (set BB_PORT in box.conf)\n")
        st, _, body = self._req("POST", "/api/restart", body="{}")
        self.assertEqual((st, json.loads(body)["error"]), (500, "port 127.0.0.2:1234 is in use (set BB_PORT in box.conf)"))

        fail_file.write_text("11:43:38 test-imbox is not running\n11:43:38 ERROR: another VM startup, backup or disk operation is in progress\n")
        st, _, body = self._req("POST", "/api/restart", body="{}")
        self.assertEqual((st, json.loads(body)["error"]), (500, "another VM startup, backup or disk operation is in progress"))

        fail_file.write_text("\x1b[31mqemu start error: password=SuperSecretBB99! token=tok123 failed\x1b[0m\n")
        st, _, body = self._req("POST", "/api/restart", body="{}")
        err = json.loads(body)["error"]
        self.assertEqual(st, 500)
        self.assertIn("qemu start error", err)
        for bad in ("SuperSecretBB99!", "tok123", "\x1b"):
            self.assertNotIn(bad, err)

        fail_file.write_text("")
        st, _, body = self._req("POST", "/api/restart", body="{}")
        self.assertEqual((st, json.loads(body)["error"]), (500, "VM restart failed"))

    def test_timeout_kills_grandchild_process_group(self):
        import importlib.util, signal, time
        spec = importlib.util.spec_from_file_location("imbox_web_mod", os.path.join(REPO, "lib", "web.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertGreaterEqual(mod.RESTART_TIMEOUT_S, 500)
        gpid_file = os.path.join(self.tmp.name, "grandchild.pid")
        script = os.path.join(self.tmp.name, "hang.sh")
        pathlib.Path(script).write_text(f"#!/usr/bin/env bash\nsleep 30 &\necho $! > {gpid_file}\nwait\n")
        os.chmod(script, stat.S_IRWXU)
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            mod._run_process_group([script], dict(os.environ), timeout=0.3, text=True)
        self.assertLess(time.monotonic() - t0, 3.0)
        gpid = int(pathlib.Path(gpid_file).read_text().strip())
        alive = True
        for _ in range(20):
            try:
                os.kill(gpid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        if alive:
            os.kill(gpid, signal.SIGKILL)
        self.assertFalse(alive, "grandchild process survived timeout")

    def test_connection_cap_returns_503_json(self):
        import concurrent.futures, importlib.util, threading
        spec = importlib.util.spec_from_file_location("imbox_web_cap", os.path.join(REPO, "lib", "web.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        started_fifo = os.path.join(self.tmp.name, "started.fifo")
        release_fifo = os.path.join(self.tmp.name, "release.fifo")
        os.mkfifo(started_fifo)
        os.mkfifo(release_fifo)
        pathlib.Path(self.repo, "status.sh").write_text(
            f"#!/usr/bin/env bash\necho 1 > {started_fifo!r}\nread -r _ < {release_fifo!r} || true\n"
            + FIX_STATUS.split("\n", 1)[1]
        )
        os.chmod(os.path.join(self.repo, "status.sh"), stat.S_IRWXU)
        orig_cap = mod.MAX_CONCURRENT_REQUESTS
        mod.MAX_CONCURRENT_REQUESTS = 2
        srv = mod.WebServer(0, self.repo, self.conf, self.state, "cap-vm", "tok_" + "a" * 32)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        sfd = os.open(started_fifo, os.O_RDWR | os.O_NONBLOCK)
        rfd_r = os.open(release_fifo, os.O_RDONLY | os.O_NONBLOCK)
        rfd_w = os.open(release_fifo, os.O_WRONLY | os.O_NONBLOCK)
        try:
            self.port, self.token = srv.server_port, srv.auth_token
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                inflight = [ex.submit(self._req, "GET", "/api/status") for _ in range(2)]
                seen = b""
                while seen.count(b"\n") < 2:
                    rdy, _, _ = select.select([sfd], [], [], 5.0)
                    self.assertTrue(rdy, "in-flight requests did not occupy cap")
                    seen += os.read(sfd, 64)
                st503, hdrs503, body503 = self._req("GET", "/api/status")
                self.assertEqual(st503, 503)
                self.assertEqual(hdrs503.get("Retry-After"), "1")
                self.assertEqual(hdrs503.get("Cache-Control"), "no-store")
                self.assertIn("busy", json.loads(body503)["error"].lower())
                # Closing instead would strand a script that has not opened the FIFO yet.
                os.write(rfd_w, b"\n\n")
                self.assertEqual([f.result()[0] for f in inflight], [200, 200])
        finally:
            for fd in (sfd, rfd_w, rfd_r):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)
            mod.MAX_CONCURRENT_REQUESTS = orig_cap

if __name__ == "__main__":
    unittest.main()
