#!/usr/bin/env python3
"""Behavioral tests for ./pair.sh (Python 3.8+ stdlib only)."""
import json, os, pty, shutil, stat, subprocess, tempfile, unittest

PAIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pair.sh")


def make_fixture(root, conf="", password='Test"Pass\\123!'):
    secrets = os.path.join(root, "state", "secrets")
    os.makedirs(secrets, mode=0o700)
    conf_path, pw_path = os.path.join(root, "box.conf"), os.path.join(secrets, "bluebubbles-password")
    with open(conf_path, "w", encoding="utf-8") as fh:
        fh.write(conf)
    with open(pw_path, "w", encoding="utf-8") as fh:
        fh.write(password + ("\n" if password else ""))
    os.chmod(pw_path, 0o600)
    return {**os.environ, "BOX_CONF": conf_path, "STATE_DIR": os.path.join(root, "state")}, pw_path


def run_pair(args, env):
    return subprocess.run([PAIR] + args, env=env, capture_output=True, text=True)


def run_in_pty(args, env):
    master, slave = pty.openpty()
    chunks = []
    try:
        proc = subprocess.Popen([PAIR] + args, env=env, stdin=slave, stdout=slave, stderr=subprocess.PIPE)
        os.close(slave); slave = -1
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data: break
            chunks.append(data)
        _, err = proc.communicate(timeout=10)
    finally:
        if slave != -1: os.close(slave)
        os.close(master)
    return proc.returncode, b"".join(chunks).decode("utf-8", "replace"), err.decode("utf-8", "replace")


class TestPair(unittest.TestCase):
    def test_cli_and_url_validation(self):
        with tempfile.TemporaryDirectory() as d:
            env, _ = make_fixture(d)
            out = os.path.join(d, "qr.png")
            h = run_pair(["--help"], env)
            self.assertTrue(h.returncode == 0 and "--output" in h.stdout)
            for bad in (["--nope"], ["--url"], ["--url="], ["--output"], ["--output", "-"]):
                self.assertNotEqual(run_pair(bad, env).returncode, 0, bad)
            res = run_pair(["--output", out], env)
            self.assertTrue(res.returncode != 0 and "--url" in res.stderr)
            for url in (
                "http://127.0.0.1:1234", "http://127.1:1234", "http://localhost:1234",
                "http://box.localhost:1234", "http://[::1]:1234", "http://[::ffff:127.0.0.1]:1234",
                "http://0.0.0.0:1234", "http://[::]:1234", "ftp://100.64.1.2:1234",
                "100.64.1.2:1234", "http://u:p@100.64.1.2:1234", "http://100.64.1.2:99999",
                "http://100.64.1.2:1234?x=1", "http://[bad",
                "http://192.168.1.50:", "http://192.168.1.50:/", "http://[fd7a::1]:",
                "https://bb.example.org/?", "https://bb.example.org/#",
            ):
                r = run_pair(["--url", url, "--output", out], env)
                self.assertNotEqual(r.returncode, 0, url)
                self.assertFalse(os.path.exists(out), url)

    def test_interactive_tty_requirement(self):
        pw = "FakeSecretForTtyTest99!"
        with tempfile.TemporaryDirectory() as d:
            env, _ = make_fixture(d, conf="SERVER_URL=https://bb.example.ts.net\n", password=pw)
            res = run_pair([], env)
            self.assertTrue(res.returncode != 0 and "--output" in res.stderr and pw not in res.stdout + res.stderr)
            if not shutil.which("qrencode"):
                self.skipTest("qrencode not installed")
            rc, out, err = run_in_pty([], env)
            self.assertEqual(rc, 0, err)
            self.assertTrue("\x1b[" in out and pw not in out + err)

    @unittest.skipUnless(shutil.which("qrencode") and shutil.which("zbarimg"), "qrencode/zbarimg required")
    def test_png_qr_roundtrip_and_0600_permissions(self):
        pw = 'Fake"Pass\\With/Specials!42'
        with tempfile.TemporaryDirectory() as d:
            env, _ = make_fixture(d, conf="BIND_ADDR=100.64.10.20\nBB_PORT=2345\n", password=pw)
            out = os.path.join(d, "pair.png")
            open(out, "wb").close()
            os.chmod(out, 0o644)
            for args, expected in (
                (["--output", out], "http://100.64.10.20:2345"),
                (["--url", "https://bb.example.ts.net/", "--output", out], "https://bb.example.ts.net"),
                (["--url", "http://[fd7a:115c:a1e0::1]:1234", "--output", out], "http://[fd7a:115c:a1e0::1]:1234"),
            ):
                res = run_pair(args, env)
                self.assertTrue(res.returncode == 0 and pw not in res.stdout + res.stderr, res.stderr)
                self.assertEqual(stat.S_IMODE(os.lstat(out).st_mode), 0o600)
                raw = subprocess.check_output(["zbarimg", "--quiet", "--raw", out], text=True)
                self.assertEqual(json.loads(raw.rstrip("\r\n")), [pw, expected])

            with open(env["BOX_CONF"], "w") as f:
                f.write("BIND_ADDR=fd7a:115c:a1e0::1\nBB_PORT=1234\n")
            res = run_pair(["--output", out], env)
            self.assertEqual(res.returncode, 0, res.stderr)
            raw = subprocess.check_output(["zbarimg", "--quiet", "--raw", out], text=True)
            self.assertEqual(json.loads(raw), [pw, "http://[fd7a:115c:a1e0::1]:1234"])

    def test_secret_hygiene_missing_qrencode_and_file_safety(self):
        pw = "NeverInArgvOrEnvSecret77!"
        with tempfile.TemporaryDirectory() as d:
            env, pw_path = make_fixture(d, conf="SERVER_URL=https://bb.example.ts.net\n", password=pw)
            bin_dir, trace = os.path.join(d, "bin"), os.path.join(d, "trace.json")
            os.mkdir(bin_dir)
            fake = os.path.join(bin_dir, "qrencode")
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\nimport json,os,sys\n"
                         f"open({trace!r},'w').write(json.dumps({{'a':sys.argv,'e':dict(os.environ),'s':sys.stdin.read()}}))\n"
                         "sys.stdout.buffer.write(b'\\x89PNG\\r\\n\\x1a\\nfake')\n")
            os.chmod(fake, 0o755)
            self.assertEqual(run_pair(["--output", os.path.join(d, "q.png")], {**env, "PATH": bin_dir + ":" + env["PATH"]}).returncode, 0)
            with open(trace, encoding="utf-8") as fh:
                seen = json.load(fh)
            self.assertNotIn(pw, " ".join(seen["a"]) + json.dumps(seen["e"]))
            self.assertEqual(json.loads(seen["s"]), [pw, "https://bb.example.ts.net"])
            os.unlink(fake)
            for t in ("bash", "dirname", "python3", "sed"):
                if shutil.which(t): os.symlink(shutil.which(t), os.path.join(bin_dir, t))
            miss = run_pair(["--output", os.path.join(d, "m.png")], {**env, "PATH": bin_dir})
            self.assertTrue(miss.returncode != 0 and "qrencode" in miss.stderr and pw not in miss.stdout + miss.stderr)
            sym = os.path.join(d, "link.png")
            os.symlink(os.path.join(d, "real.png"), sym)
            for bad_out in (sym, d, os.path.join(d, "missing", "q.png")):
                self.assertNotEqual(run_pair(["--output", bad_out], env).returncode, 0)
            os.unlink(pw_path)
            self.assertNotEqual(run_pair(["--output", os.path.join(d, "n1.png")], env).returncode, 0)
            open(pw_path, "w", encoding="utf-8").close()
            self.assertNotEqual(run_pair(["--output", os.path.join(d, "n2.png")], env).returncode, 0)

    def test_error_handling_special_paths_fifo_password_and_portability(self):
        with tempfile.TemporaryDirectory() as d:
            env, pw_path = make_fixture(d, conf="BIND_ADDR=192.168.10.50\nBB_PORT=1234\n", password="DispPass!789")
            # Trailing-slash output path and read-only parent fail cleanly without tracebacks
            trail = run_pair(["--output", os.path.join(d, "trail.png/")], env)
            self.assertNotEqual(trail.returncode, 0)
            self.assertNotIn("Traceback", trail.stderr)

            ro_dir = os.path.join(d, "ro")
            os.mkdir(ro_dir, 0o555)
            try:
                if shutil.which("qrencode"):
                    ro_res = run_pair(["--output", os.path.join(ro_dir, "qr.png")], env)
                    self.assertNotEqual(ro_res.returncode, 0)
                    self.assertNotIn("Traceback", ro_res.stderr)
            finally:
                os.chmod(ro_dir, 0o755)

            # Symlinked pair.sh invocation and --help with broken BOX_CONF
            bad_conf = os.path.join(d, "broken.conf")
            with open(bad_conf, "w", encoding="utf-8") as fh:
                fh.write("if then fi ((\n")
            help_broken = run_pair(["--help"], {**env, "BOX_CONF": bad_conf})
            self.assertEqual(help_broken.returncode, 0, help_broken.stderr)
            self.assertIn("--output", help_broken.stdout)

            link_dir = os.path.join(d, "bin")
            os.mkdir(link_dir)
            sym_pair = os.path.join(link_dir, "my-pair")
            os.symlink(PAIR, sym_pair)
            sym_help = subprocess.run([sym_pair, "--help"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(sym_help.returncode, 0, sym_help.stderr)
            if shutil.which("qrencode") and shutil.which("zbarimg"):
                out_sym = os.path.join(d, "sym_out.png")
                sym_run = subprocess.run([sym_pair, "--output", out_sym], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(sym_run.returncode, 0, sym_run.stderr)
                raw = subprocess.check_output(["zbarimg", "--quiet", "--raw", out_sym], text=True)
                self.assertEqual(json.loads(raw.rstrip("\r\n")), ["DispPass!789", "http://192.168.10.50:1234"])

            # FIFO password file must fail cleanly without hanging
            os.unlink(pw_path)
            os.mkfifo(pw_path)
            fifo_res = subprocess.run(
                [PAIR, "--output", os.path.join(d, "fifo.png")],
                env=env, capture_output=True, text=True, timeout=5, check=False,
            )
            self.assertNotEqual(fifo_res.returncode, 0)
            self.assertIn("regular file", fifo_res.stderr)
if __name__ == "__main__":
    unittest.main()
