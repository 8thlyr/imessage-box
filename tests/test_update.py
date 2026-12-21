#!/usr/bin/env python3
"""Behavioral edge-case tests for ./update.sh and guest/update.sh (isolated temp fixtures)."""
import fcntl, hashlib, os, plistlib, shutil, subprocess, tempfile, unittest, zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SECRET_PW = "SUPER_SECRET_BB_PW_999"

def wexec(p: Path, text: str):
    p.write_text(text, encoding="utf-8"); p.chmod(0o755)

def bb_zip(path: Path, ver: str, min_os="13.0") -> str:
    plist = plistlib.dumps({"CFBundleIdentifier": "com.BlueBubbles.BlueBubbles-Server",
                            "CFBundleShortVersionString": ver, "CFBundleExecutable": "BlueBubbles",
                            "LSMinimumSystemVersion": min_os})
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
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT value FROM settings").fetchone()[0]

class Fix:
    def __init__(self, tc: unittest.TestCase):
        self.tmp = Path(tempfile.mkdtemp(prefix="imbox-upd-"))
        tc.addCleanup(shutil.rmtree, self.tmp, True)
        self.origin, self.work, self.state, self.cache = (self.tmp / n for n in ("origin.git", "repo", "state", "cache"))
        self.g_home, self.g_app = self.tmp / "guest/Users/imsg", self.tmp / "guest/Applications/BlueBubbles.app"
        self.g_db = self.g_home / "Library/Application Support/bluebubbles-server/config.db"
        self.hbin, self.gbin = self.tmp / "hbin", self.tmp / "gbin"
        for d in (self.work / "guest", self.cache, self.g_db.parent, self.g_app / "Contents/MacOS",
                  self.state / "vm", self.state / "secrets", self.hbin, self.gbin):
            d.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO / "lib", self.work / "lib")
        for rel in ("update.sh", "guest/update.sh", ".gitignore"):
            shutil.copy2(REPO / rel, self.work / rel)
        self.git(self.tmp, "init", "--bare", "-b", "master", str(self.origin))
        for args in (("init", "-b", "master"), ("config", "user.email", "t@e"), ("config", "user.name", "T"),
                     ("remote", "add", "origin", str(self.origin))):
            self.git(self.work, *args)
        set_pin(self.work / "lib/common.sh", "1.9.12", bb_zip(self.cache / "BlueBubbles-1.9.12-mac.zip", "1.9.12"))
        for args in (("add", "."), ("commit", "-m", "init"), ("push", "-u", "origin", "master")):
            self.git(self.work, *args)
        self.c1 = self.head()
        for n, v in (("guest_ssh_ed25519", "k\n"), ("bluebubbles-password", SECRET_PW)):
            (self.state / "secrets" / n).write_text(v, encoding="utf-8"); (self.state / "secrets" / n).chmod(0o600)
        (self.g_app / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "com.BlueBubbles.BlueBubbles-Server",
            "CFBundleShortVersionString": "1.9.12", "CFBundleExecutable": "BlueBubbles"}))
        wexec(self.g_app / "Contents/MacOS/BlueBubbles", "#!/bin/sh\nexit 0\n")
        import sqlite3
        with sqlite3.connect(self.g_db) as db:
            db.execute("CREATE TABLE settings AS SELECT 'imsg-ok' AS value")
        db.close()
        wexec(self.gbin / "sqlite3", '#!/usr/bin/env python3\nimport sqlite3, sys\nsrc = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2].split()[1]); src.backup(dst); src.close(); dst.close()\n')
        self.vm = subprocess.Popen(["python3", "-c", "import signal; signal.pause()", "-name", "imessage-box", "vm"])
        tc.addCleanup(lambda: (self.vm.terminate(), self.vm.wait(timeout=5)))
        (self.state / "vm/qemu.pid").write_text(f"{self.vm.pid}\n", encoding="utf-8")
        wexec(self.hbin / "ssh", f'#!/usr/bin/env bash\nwhile (( $# )); do case "$1" in -i|-p|-o) shift 2;; -*) shift;; *@*) shift; break;; *) break;; esac; done\nHOME={str(self.g_home)!r} GUEST_APP_PATH={str(self.g_app)!r} GUEST_STOP_WAIT_S=0 PATH={str(self.gbin)!r}:"$PATH" sh -c "$*"\n')
        wexec(self.hbin / "curl", f'#!/usr/bin/env python3\nimport json, os, plistlib, sys\nfrom pathlib import Path\np = Path({str(self.g_app / "Contents/Info.plist")!r})\nv = plistlib.loads(p.read_bytes())["CFBundleShortVersionString"] if p.exists() else ""\nif os.environ.get("TEST_FAIL_VER") == v: sys.exit(22)\na = " ".join(sys.argv[1:])\nif "/api/v1/ping" in a: print(\'{{"status":200,"message":"pong"}}\')\nelif "/api/v1/server/info" in a: print(json.dumps({{"data":{{"server_version":v,"os_version":"13.7.2","private_api":True,"helper_connected":True}}}}))\nelse: sys.exit(22)\n')
        wexec(self.gbin / "sw_vers", "#!/bin/sh\necho 13.7.2\n")
        wexec(self.gbin / "csrutil", "#!/bin/sh\necho 'System Integrity Protection status: disabled.'\n")
        wexec(self.gbin / "pgrep", "#!/bin/sh\nexit 1\n")
        for n in ("open", "osascript", "xattr", "launchctl", "codesign", "pkill"):
            wexec(self.gbin / n, "#!/bin/sh\nexit 0\n")
        wexec(self.gbin / "defaults", '#!/usr/bin/env python3\nimport plistlib, sys\nfrom pathlib import Path\nv = plistlib.loads(Path(sys.argv[2]).read_bytes()).get(sys.argv[3])\nif v is None: sys.exit(1)\nprint(v)\n')
        wexec(self.gbin / "ditto", '#!/usr/bin/env python3\nimport os, shutil, sys, zipfile\nif sys.argv[1:3] == ["-x", "-k"]:\n with zipfile.ZipFile(sys.argv[3]) as z:\n  z.extractall(sys.argv[4])\n  for i in z.infolist():\n   p = os.path.join(sys.argv[4], i.filename)\n   if os.path.isfile(p) and (i.external_attr >> 16): os.chmod(p, i.external_attr >> 16)\nelse: shutil.copytree(sys.argv[1], sys.argv[2], dirs_exist_ok=True)\n')

    def git(self, cwd: Path, *args) -> str:
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()
    def head(self) -> str: return self.git(self.work, "rev-parse", "HEAD")
    def gver(self) -> str:
        return plistlib.loads((self.g_app / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]
    def push_pin(self, ver: str, sha: str) -> str:
        up = self.tmp / f"up-{ver}"
        up.mkdir()
        self.git(up, "init", "-b", "master")
        self.git(up, "remote", "add", "origin", str(self.origin))
        self.git(up, "fetch", "origin", "master")
        self.git(up, "merge", "--ff-only", "FETCH_HEAD")
        self.git(up, "branch", "--set-upstream-to", "origin/master")
        self.git(up, "config", "user.email", "u@e"); self.git(up, "config", "user.name", "U")
        set_pin(up / "lib/common.sh", ver, sha)
        self.git(up, "commit", "-am", f"bump {ver}"); self.git(up, "push", "origin", "master")
        return self.git(up, "rev-parse", "HEAD")
    def run(self, *args, env=None, conf=None):
        e = {**os.environ, "PATH": f"{self.hbin}:{os.environ['PATH']}", "STATE_DIR": str(self.state),
             "CACHE_DIR": str(self.cache), "BOX_CONF": str(conf) if conf else os.devnull,
             "UPDATE_REPO_URL": str(self.origin), "UPDATE_API_TIMEOUT_S": "0", "UPDATE_API_POLL_S": "0"}
        if env: e.update(env)
        return subprocess.run([str(self.work / "update.sh"), *args], cwd=self.work, env=e, capture_output=True, text=True)

class TestUpdate(unittest.TestCase):
    def test_guards_help_lock_and_flow(self):
        f = Fix(self)
        self.assertEqual(f.run("--help").returncode, 0)
        self.assertNotEqual(f.run("--check", "--rollback").returncode, 0)
        self.assertNotEqual(f.run("--check", env={"UPDATE_REPO_URL": ""}).returncode, 0)
        (f.work / "dirty").write_text("x", encoding="utf-8"); self.assertNotEqual(f.run("--check").returncode, 0); (f.work / "dirty").unlink()
        f.git(f.work, "checkout", "-b", "other"); self.assertNotEqual(f.run("--check").returncode, 0); f.git(f.work, "checkout", "master")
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
        conf = f.tmp / "ov.conf"; conf.write_text(f"BB_VERSION=1.9.14\nBB_SHA256={bb_zip(f.cache / 'BlueBubbles-1.9.14-mac.zip', '1.9.14')}\n", encoding="utf-8")
        self.assertEqual((f.run(conf=conf).returncode, f.gver()), (0, "1.9.14"))

    def test_auto_undo_os_compat_and_nondestructive_rollback(self):
        f = Fix(self)
        f.push_pin("1.9.14", bb_zip(f.cache / "BlueBubbles-1.9.14-mac.zip", "1.9.14", min_os="14.0"))
        self.assertNotEqual(f.run().returncode, 0); self.assertEqual((f.head(), f.gver()), (f.c1, "1.9.12"))
        c3 = f.push_pin("1.9.15", bb_zip(f.cache / "BlueBubbles-1.9.15-mac.zip", "1.9.15"))
        self.assertNotEqual(f.run(env={"TEST_FAIL_VER": "1.9.15"}).returncode, 0)
        self.assertEqual((f.head(), f.gver(), db_value(f.g_db)), (f.c1, "1.9.12", "imsg-ok"))
        self.assertEqual((f.run().returncode, f.head()), (0, c3))
        (f.work / "local.txt").write_text("keep\n", encoding="utf-8")
        f.git(f.work, "add", "local.txt"); f.git(f.work, "commit", "-m", "user commit")
        uh = f.head()
        self.assertNotEqual(f.run("--rollback").returncode, 0); self.assertEqual(f.head(), uh)
        self.assertNotEqual(f.run("--check").returncode, 0)

if __name__ == "__main__":
    unittest.main()
