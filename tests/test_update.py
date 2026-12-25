#!/usr/bin/env python3
"""Behavioral edge-case tests for ./update.sh and guest/update.sh (isolated temp fixtures)."""
import fcntl, hashlib, os, plistlib, select, shutil, signal, sqlite3, subprocess, tempfile, time, unittest, zipfile
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SECRET_PW = "SUPER_SECRET_BB_PW_999"

def wexec(p: Path, text: str):
    p.write_text(text, encoding="utf-8"); p.chmod(0o755)

def git(cwd: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

def bb_zip(path: Path, ver: str, min_os="13.0") -> str:
    plist = plistlib.dumps({"CFBundleIdentifier": "com.BlueBubbles.BlueBubbles-Server",
                            "CFBundleShortVersionString": ver, "CFBundleExecutable": "BlueBubbles",
                            "LSMinimumSystemVersion": min_os}, fmt=plistlib.FMT_XML)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("BlueBubbles.app/Contents/Info.plist", plist)
        zi = zipfile.ZipInfo("BlueBubbles.app/Contents/MacOS/BlueBubbles")
        zi.external_attr = 0o755 << 16
        zf.writestr(zi, b"#!/bin/sh\nexit 0\n")
    return hashlib.sha256(path.read_bytes()).hexdigest()

def set_pin(common: Path, ver: str, sha: str):
    lines = common.read_text(encoding="utf-8").splitlines()
    for k, v in (("BB_VERSION", ver), ("BB_SHA256", sha)):
        lines = [f'{k}="${{{k}:-{v}}}"' if l.startswith(f"{k}=") else l for l in lines]
    common.write_text("\n".join(lines) + "\n", encoding="utf-8")

def db_value(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT value FROM settings").fetchone()[0]

# Fast plist/zip helpers for the XML Info.plists the fixtures write.
PLIST_VER_AWK = '''awk '/<key>CFBundleShortVersionString<\\/key>/{getline; sub(/^[[:space:]]*<string>/,""); sub(/<\\/string>.*/,""); print; exit}' '''

class Fix:
    def __init__(self, tc: unittest.TestCase):
        tpl = TestUpdate._tpl
        self.tmp = Path(tempfile.mkdtemp(prefix="imbox-upd-"))
        tc.addCleanup(shutil.rmtree, self.tmp, True)
        self.origin, self.work, self.cache = (self.tmp / n for n in ("origin.git", "repo", "cache"))
        self.state = self.tmp / "state"
        self.g_home, self.g_app = self.tmp / "guest/Users/imsg", self.tmp / "guest/Applications/BlueBubbles.app"
        self.g_db = self.g_home / "Library/Application Support/bluebubbles-server/config.db"
        self.hbin, self.gbin = self.tmp / "hbin", self.tmp / "gbin"
        for src, dst in ((tpl / "origin.git", self.origin), (tpl / "repo", self.work), (tpl / "cache", self.cache)):
            shutil.copytree(src, dst)
        cfg = self.work / ".git/config"
        cfg.write_text(cfg.read_text(encoding="utf-8").replace(str(tpl / "origin.git"), str(self.origin)), encoding="utf-8")
        for d in (self.g_db.parent, self.g_app / "Contents/MacOS", self.state / "vm", self.state / "secrets", self.hbin, self.gbin):
            d.mkdir(parents=True, exist_ok=True)
        self.c1 = TestUpdate._c1
        for n, v in (("guest_ssh_ed25519", "k\n"), ("bluebubbles-password", SECRET_PW)):
            (self.state / "secrets" / n).write_text(v, encoding="utf-8"); (self.state / "secrets" / n).chmod(0o600)
        (self.g_app / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "com.BlueBubbles.BlueBubbles-Server",
            "CFBundleShortVersionString": "1.9.12", "CFBundleExecutable": "BlueBubbles"}, fmt=plistlib.FMT_XML))
        wexec(self.g_app / "Contents/MacOS/BlueBubbles", "#!/bin/sh\nexit 0\n")
        with closing(sqlite3.connect(self.g_db)) as db:
            db.execute("CREATE TABLE settings AS SELECT 'imsg-ok' AS value")
        wexec(self.gbin / "sqlite3", '#!/bin/sh\nexec /usr/bin/sqlite3 "$@"\n')
        self.vm = subprocess.Popen(["bash", "-c", "read -r _", "-name", "imessage-box", "vm"], stdin=subprocess.PIPE)
        def stop_vm():
            self.vm.terminate(); self.vm.wait(timeout=5); self.vm.stdin.close()
        tc.addCleanup(stop_vm)
        (self.state / "vm/qemu.pid").write_text(f"{self.vm.pid}\n", encoding="utf-8")
        wexec(self.hbin / "ssh", f'#!/usr/bin/env bash\nwhile (( $# )); do case "$1" in -i|-p|-o) shift 2;; -*) shift;; *@*) shift; break;; *) break;; esac; done\nHOME={str(self.g_home)!r} GUEST_APP_PATH={str(self.g_app)!r} GUEST_STOP_WAIT_S=0 PATH={str(self.gbin)!r}:"$PATH" sh -c "$*"\n')
        wexec(self.hbin / "curl", f'''#!/usr/bin/env bash
plist={str(self.g_app / "Contents/Info.plist")!r}
v=""
[ -f "$plist" ] && v=$({PLIST_VER_AWK}"$plist")
[ "${{TEST_FAIL_VER:-}}" = "$v" ] && exit 22
case " $* " in
  *"/api/v1/ping"*) printf '%s\\n' '{{"status":200,"message":"pong"}}' ;;
  *"/api/v1/server/info"*) printf '{{"data":{{"server_version":"%s","os_version":"13.7.2","private_api":true,"helper_connected":true}}}}\\n' "$v" ;;
  *) exit 22 ;;
esac
''')
        wexec(self.gbin / "sw_vers", "#!/bin/sh\necho 13.7.2\n")
        wexec(self.gbin / "csrutil", "#!/bin/sh\necho 'System Integrity Protection status: disabled.'\n")
        wexec(self.gbin / "pgrep", "#!/bin/sh\nexit 1\n")
        for n in ("open", "osascript", "xattr", "launchctl", "codesign", "pkill"):
            wexec(self.gbin / n, "#!/bin/sh\nexit 0\n")
        wexec(self.gbin / "defaults", '''#!/usr/bin/env bash
awk -v k="$3" '
  index($0, "<key>" k "</key>") { getline; sub(/^[[:space:]]*<string>/, ""); sub(/<\\/string>.*/, ""); print; found=1; exit }
  END { if (!found) exit 1 }
' "$2"
''')
        wexec(self.gbin / "ditto", '''#!/usr/bin/env bash
if [[ "$1" == "-x" && "$2" == "-k" ]]; then
  exec unzip -qq -o "$3" -d "$4"
fi
mkdir -p "$2" && exec /usr/bin/cp -a "$1/." "$2/"
''')

    def head(self) -> str: return git(self.work, "rev-parse", "HEAD")
    def gver(self) -> str:
        return plistlib.loads((self.g_app / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]
    def _up(self) -> Path:
        if not hasattr(self, "_updir"):
            self._updir = self.tmp / "up"
            shutil.copytree(TestUpdate._tpl / "repo", self._updir)
            cfg = self._updir / ".git/config"
            cfg.write_text(cfg.read_text(encoding="utf-8").replace(str(TestUpdate._tpl / "origin.git"), str(self.origin)), encoding="utf-8")
        return self._updir
    def push_pin(self, ver: str, sha: str) -> str:
        up = self._up()
        set_pin(up / "lib/common.sh", ver, sha)
        git(up, "commit", "-qam", f"bump {ver}")
        git(up, "push", "-q", "origin", "master")
        return git(up, "rev-parse", "HEAD")
    def run(self, *args, env=None, conf=None):
        e = {**os.environ, "PATH": f"{self.hbin}:{os.environ['PATH']}", "STATE_DIR": str(self.state),
             "CACHE_DIR": str(self.cache), "BOX_CONF": str(conf) if conf else os.devnull,
             "UPDATE_REPO_URL": str(self.origin), "UPDATE_API_TIMEOUT_S": "0", "UPDATE_API_POLL_S": "0"}
        if env: e.update(env)
        return subprocess.run([str(self.work / "update.sh"), *args], cwd=self.work, env=e, capture_output=True, text=True)

class TestUpdate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tpl = Path(tempfile.mkdtemp(prefix="imbox-upd-tpl-"))
        cls.addClassCleanup(shutil.rmtree, cls._tpl, True)
        origin, work, cache = cls._tpl / "origin.git", cls._tpl / "repo", cls._tpl / "cache"
        (work / "guest").mkdir(parents=True); cache.mkdir()
        shutil.copytree(REPO / "lib", work / "lib")
        for rel in ("update.sh", "guest/update.sh", ".gitignore"):
            shutil.copy2(REPO / rel, work / rel)
        git(cls._tpl, "init", "--bare", "-b", "master", str(origin))
        for args in (("init", "-b", "master"), ("config", "user.email", "t@e"), ("config", "user.name", "T"),
                     ("remote", "add", "origin", str(origin))):
            git(work, *args)
        set_pin(work / "lib/common.sh", "1.9.12", bb_zip(cache / "BlueBubbles-1.9.12-mac.zip", "1.9.12"))
        for args in (("add", "."), ("commit", "-m", "init"), ("push", "-u", "origin", "master")):
            git(work, *args)
        cls._c1 = git(work, "rev-parse", "HEAD")

    def test_guards_lock_and_flow(self):
        f = Fix(self)
        self.assertNotEqual(f.run("--check", "--rollback").returncode, 0)
        self.assertNotEqual(f.run("--check", env={"UPDATE_REPO_URL": ""}).returncode, 0)
        (f.work / "dirty").write_text("x", encoding="utf-8"); self.assertNotEqual(f.run("--check").returncode, 0); (f.work / "dirty").unlink()
        git(f.work, "checkout", "-q", "-b", "other"); self.assertNotEqual(f.run("--check").returncode, 0); git(f.work, "checkout", "-q", "master")
        bad = f.tmp / "bad.conf"; bad.write_text("BB_VERSION=1.9.99\n", encoding="utf-8")
        self.assertNotEqual(f.run("--check", conf=bad).returncode, 0)
        with open(f.state / "install.lock", "w", encoding="utf-8") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(f.run("--check").returncode, 0); self.assertNotEqual(f.run().returncode, 0)
        c2 = f.push_pin("1.9.13", bb_zip(f.cache / "BlueBubbles-1.9.13-mac.zip", "1.9.13"))
        chk = f.run("--check")
        self.assertEqual((chk.returncode, f.head(), f.gver()), (0, f.c1, "1.9.12")); self.assertNotIn(SECRET_PW, chk.stdout + chk.stderr)
        upd = f.run()
        self.assertEqual((upd.returncode, f.head(), f.gver(), db_value(f.g_db), f.vm.poll()), (0, c2, "1.9.13", "imsg-ok", None))
        self.assertNotIn(SECRET_PW, upd.stdout + upd.stderr); self.assertEqual(f.run().returncode, 0)
        self.assertEqual((f.run("--rollback").returncode, f.head(), f.gver()), (0, f.c1, "1.9.12"))

    def test_auto_undo_os_compat_and_nondestructive_rollback(self):
        f = Fix(self)
        f.push_pin("1.9.14", bb_zip(f.cache / "BlueBubbles-1.9.14-mac.zip", "1.9.14", min_os="14.0"))
        self.assertNotEqual(f.run().returncode, 0); self.assertEqual((f.head(), f.gver()), (f.c1, "1.9.12"))
        c3 = f.push_pin("1.9.15", bb_zip(f.cache / "BlueBubbles-1.9.15-mac.zip", "1.9.15"))
        self.assertNotEqual(f.run(env={"TEST_FAIL_VER": "1.9.15"}).returncode, 0)
        self.assertEqual((f.head(), f.gver(), db_value(f.g_db)), (f.c1, "1.9.12", "imsg-ok"))
        self.assertEqual((f.run().returncode, f.head()), (0, c3))
        (f.work / "local.txt").write_text("keep\n", encoding="utf-8")
        git(f.work, "add", "local.txt"); git(f.work, "commit", "-q", "-m", "user commit")
        uh = f.head()
        self.assertNotEqual(f.run("--rollback").returncode, 0); self.assertEqual(f.head(), uh)
        self.assertNotEqual(f.run("--check").returncode, 0)

    def test_interrupt_stale_lock_arch_and_rollback_retry(self):
        f = Fix(self)
        g_upd = f.g_home / "Library/Application Support/imessage-box-update"
        ka_plist = f.g_home / "Library/LaunchAgents/local.imessagebox.keepalive.plist"
        ka_state = f.tmp / "ka.loaded"
        ka_plist.parent.mkdir(parents=True, exist_ok=True)
        ka_plist.write_text("<plist/>", encoding="utf-8")
        ka_state.write_text("loaded\n", encoding="utf-8")
        wexec(f.gbin / "launchctl", f'''#!/usr/bin/env bash
case "$1" in
  print) [ -f {str(ka_state)!r} ] && exit 0 || exit 113 ;;
  bootout|unload) rm -f {str(ka_state)!r} ;;
  bootstrap|load) echo loaded > {str(ka_state)!r} ;;
esac
''')
        wexec(f.gbin / "uname", '#!/bin/sh\nif [ "${1:-}" = "-m" ]; then echo "${GUEST_FAKE_ARCH:-x86_64}"; else /usr/bin/uname "$@"; fi\n')
        # --check must reject non-x86_64 consistently with apply.
        self.assertNotEqual(f.run("--check", env={"GUEST_FAKE_ARCH": "arm64"}).returncode, 0)

        c2 = f.push_pin("1.9.13", bb_zip(f.cache / "BlueBubbles-1.9.13-mac.zip", "1.9.13"))

        # SIGTERM during SSH upload cleans stage, kills the whole ssh process group, and rolls back host git.
        upload_fifo = f.tmp / "upload.fifo"
        ssh_pids = f.tmp / "ssh.pids"
        os.mkfifo(upload_fifo)
        wexec(f.hbin / "ssh", f'''#!/usr/bin/env bash
while (( $# )); do case "$1" in -i|-p|-o) shift 2;; -*) shift;; *@*) shift; break;; *) break;; esac; done
if [[ "$*" == *"bluebubbles.zip"* && "${{HANG_UPLOAD:-0}}" == "1" ]]; then
  echo $$ > {str(ssh_pids)!r}
  sleep 30 &
  echo $! >> {str(ssh_pids)!r}
  echo 1 > {str(upload_fifo)!r}
  wait
fi
HOME={str(f.g_home)!r} GUEST_APP_PATH={str(f.g_app)!r} GUEST_STOP_WAIT_S=0 PATH={str(f.gbin)!r}:"$PATH" sh -c "$*"
''')
        head_before = f.head()
        env = {**os.environ, "PATH": f"{f.hbin}:{os.environ['PATH']}", "STATE_DIR": str(f.state),
               "CACHE_DIR": str(f.cache), "BOX_CONF": os.devnull, "UPDATE_REPO_URL": str(f.origin),
               "UPDATE_API_TIMEOUT_S": "0", "UPDATE_API_POLL_S": "0", "HANG_UPLOAD": "1"}
        ufd = os.open(upload_fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            with subprocess.Popen([str(f.work / "update.sh")], cwd=f.work, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                try:
                    rdy, _, _ = select.select([ufd], [], [], 5.0)
                    self.assertTrue(rdy and os.read(ufd, 64), "update.sh did not reach SSH upload")
                    proc.terminate()
                    proc.wait(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill(); proc.wait(timeout=5)
        finally:
            os.close(ufd)
        self.assertEqual(f.head(), head_before)
        self.assertEqual(list(g_upd.glob("stage.*")), [])
        pids = [int(x) for x in ssh_pids.read_text(encoding="utf-8").split()]
        for pid in pids:
            deadline = time.time() + 2
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.fail(f"ssh child {pid} survived interrupt")

        # Empty stale lock (>120s) + keepalive.paused marker from prior SIGKILL both recover on next update.
        ka_state.unlink()
        (g_upd / "keepalive.paused").write_text("", encoding="utf-8")
        (g_upd / "lock").mkdir(parents=True, exist_ok=True)
        old_t = time.time() - 150
        os.utime(g_upd / "lock", (old_t, old_t))
        self.assertEqual((f.run().returncode, f.head(), f.gver()), (0, c2, "1.9.13"))
        self.assertTrue(ka_state.exists())

        # Rollback retry succeeds after post-guest API verification failure.
        self.assertNotEqual(f.run("--rollback", env={"TEST_FAIL_VER": "1.9.12"}).returncode, 0)
        self.assertEqual((f.head(), f.gver()), (c2, "1.9.12"))
        self.assertEqual((f.run("--rollback").returncode, f.head(), f.gver()), (0, f.c1, "1.9.12"))

    def test_guest_interrupt_after_app_moved_aside_restores_previous_app(self):
        f = Fix(self)
        g_upd = f.g_home / "Library/Application Support/imessage-box-update"
        wexec(f.gbin / "mv", f'''#!/usr/bin/env bash
if [[ "$1" == {str(f.g_app)!r} && "$2" == {str(f.g_app)!r}.prev.* ]]; then
  /usr/bin/mv "$@" || exit $?
  kill -TERM "$PPID" 2>/dev/null || true
  exit 0
fi
exec /usr/bin/mv "$@"
''')
        zip_path = f.cache / "BlueBubbles-1.9.13-mac.zip"
        sha = bb_zip(zip_path, "1.9.13")
        stage = g_upd / "stage.interrupt"
        stage.mkdir(parents=True, exist_ok=True)
        shutil.copy2(zip_path, stage / "bluebubbles.zip")
        ge = {**os.environ, "HOME": str(f.g_home), "GUEST_APP_PATH": str(f.g_app),
              "GUEST_STOP_WAIT_S": "0", "PATH": f"{f.gbin}:{os.environ['PATH']}"}
        r = subprocess.run(
            ["bash", str(f.work / "guest/update.sh"), "apply", str(stage), "1.9.13", sha],
            env=ge, capture_output=True, text=True,
        )
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(f.gver(), "1.9.12")
        self.assertTrue((f.g_app / "Contents/Info.plist").exists())
        self.assertEqual(list(f.g_app.parent.glob("BlueBubbles.app.prev.*")), [])

    def test_mid_apply_and_rollback_failures_preserve_wal_and_backup(self):
        f = Fix(self)
        g_upd = f.g_home / "Library/Application Support/imessage-box-update"
        app_state = f.tmp / "app.running"
        app_state.write_text("1.9.12\n", encoding="utf-8")
        wexec(f.gbin / "pgrep", f'#!/usr/bin/env bash\n[[ "$*" == *"/Contents/MacOS/"* && -f {str(app_state)!r} ]] && exit 0 || exit 1\n')
        wexec(f.gbin / "osascript", f'#!/bin/sh\nrm -f {str(app_state)!r}\nexit 0\n')
        wexec(f.gbin / "open", f'#!/bin/sh\necho up > {str(app_state)!r}\n')
        wexec(f.gbin / "sqlite3", '#!/usr/bin/env bash\n[ "${INJECT_FAIL:-}" = sqlite3_backup ] && exit 1\nexec /usr/bin/sqlite3 "$@"\n')
        wexec(f.gbin / "cp", '''#!/usr/bin/env bash
if [[ "${INJECT_FAIL:-}" == "cp_db_restore" && "$*" == *"config.db"* ]]; then
  printf 'CORRUPT' > "${@: -1}" 2>/dev/null || true
  exit 1
fi
exec /usr/bin/cp "$@"
''')
        c2 = f.push_pin("1.9.13", bb_zip(f.cache / "BlueBubbles-1.9.13-mac.zip", "1.9.13"))
        self.assertEqual(f.run().returncode, 0)
        c3 = f.push_pin("1.9.14", bb_zip(f.cache / "BlueBubbles-1.9.14-mac.zip", "1.9.14"))
        # Mid-apply DB backup failure restores previous app, keeps it running, preserves prior backup, and allows retry.
        self.assertNotEqual(f.run(env={"INJECT_FAIL": "sqlite3_backup"}).returncode, 0)
        self.assertEqual((f.head(), f.gver()), (c2, "1.9.13"))
        self.assertTrue((g_upd / "backup/BlueBubbles.app/Contents/Info.plist").exists())
        self.assertFalse((g_upd / "backup.new").exists())
        self.assertTrue(app_state.exists())
        self.assertEqual((f.run().returncode, f.head(), f.gver()), (0, c3, "1.9.14"))

        # Mutate DB in uncheckpointed WAL mode; injected cp failure during rollback must not lose WAL or backup.
        with closing(sqlite3.connect(str(f.g_db))) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.commit()
        reader = sqlite3.connect(str(f.g_db))
        self.addCleanup(reader.close)
        reader.execute("BEGIN"); reader.execute("SELECT value FROM settings").fetchone()
        with closing(sqlite3.connect(str(f.g_db))) as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("UPDATE settings SET value='live-wal'")
            db.commit()
        self.assertTrue((f.g_db.parent / "config.db-wal").exists())
        self.assertNotEqual(f.run("--rollback", env={"INJECT_FAIL": "cp_db_restore"}).returncode, 0)
        self.assertEqual((f.head(), f.gver(), db_value(f.g_db)), (c3, "1.9.14", "live-wal"))
        self.assertTrue((g_upd / "backup/BlueBubbles.app/Contents/Info.plist").exists())
        reader.close()
        self.assertEqual((f.run("--rollback").returncode, f.head(), f.gver(), db_value(f.g_db)), (0, c2, "1.9.13", "imsg-ok"))

if __name__ == "__main__":
    unittest.main()
