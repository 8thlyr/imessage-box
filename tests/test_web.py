#!/usr/bin/env python3
"""Behavioral HTTP and CLI edge-case tests for web.sh and lib/web.py."""
import fcntl, http.client, json, os, pathlib, re, shutil, stat, subprocess, tempfile, unittest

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
    '[ -z "${SUDO_ASKPASS:-}" ] && [ -z "${DISPLAY:-}" ] || exit 3\n'
    'for fd in /proc/$$/fd/*; do [ "$(readlink "$fd" 2>/dev/null)" = "$STATE_DIR/install.lock" ] && exit 4; done\n'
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
        self.assertEqual(subprocess.run([os.path.join(self.repo, "web.sh"), "--help"], capture_output=True).returncode, 0)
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

    def test_restart_sudo_failure_noninteractive(self):
        self._start({"VM_FAIL_SUDO": "1"})
        st, _, body = self._req("POST", "/api/restart", body="{}")
        self.assertEqual((st, "./vm.sh restart" in json.loads(body)["error"]), (503, True))


if __name__ == "__main__":
    unittest.main()
