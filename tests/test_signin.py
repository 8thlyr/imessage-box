#!/usr/bin/env python3
"""Behavioral tests for signin.sh with isolated state and stubbed external commands."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

SIGNIN = str(Path(__file__).resolve().parent.parent / "signin.sh")
VM_NAME = "imsg-signin-test"

CURL_STUB = """\
#!/bin/sh
case "$*" in
  *"/api/v1/ping"*) printf 'pong'; exit 0 ;;
  *"/api/v1/server/info"*) ;;
  *) printf 'unexpected curl: %s\\n' "$*" >&2; exit 9 ;;
esac
dir=$SIGNIN_STUB_DIR
n=0
[ -f "$dir/info.calls" ] && read -r n < "$dir/info.calls"
n=$((n + 1))
printf '%s\\n' "$n" > "$dir/info.calls"
i=0
line=""
while IFS= read -r candidate; do
  i=$((i + 1))
  if [ "$i" -le "$n" ] || [ -z "$line" ]; then line=$candidate; fi
done < "$dir/info_seq.jsonl"
printf '%s\\n' "$line"
"""

SSH_STUB = """\
#!/bin/sh
last=""
for a in "$@"; do last=$a; done
printf '%s\\n' "$last" >> "$SIGNIN_STUB_DIR/ssh.calls"
case "$last" in
  *"pgrep -x Messages"*) exit "${SIGNIN_PGREP_RC:-0}" ;;
esac
exit 0
"""

SLEEP_STUB = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$SIGNIN_STUB_DIR/sleep.calls"
exit 0
"""

# signin.sh polls 36 times; bound the loop so the failure test stays fast.
SEQ_STUB = """\
#!/bin/sh
printf '1\\n2\\n3\\n'
"""


def write_exe(path, body):
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def info(detected="", private_api=False):
    return {"status": 200, "data": {"detected_imessage": detected, "private_api": private_api}}


class Harness:
    def __init__(self, env, state, stub_dir):
        self.env = env
        self.state = state
        self.stub_dir = stub_dir
        self.qmp_tool = str(state / "vm" / "qmp-tools.sock")

    def run(self, *args, stdin=""):
        return subprocess.run([SIGNIN, *args], env=self.env, input=stdin, text=True,
                              capture_output=True, timeout=10)

    def lines(self, name):
        path = self.stub_dir / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def boxctl(self):
        return self.lines("boxctl.calls")

    def typed_stdin(self):
        return [c.split("\t")[1:] for c in self.boxctl() if c.startswith("type-stdin\t")]

    def ssh(self):
        return self.lines("ssh.calls")

    def sleeps(self):
        return self.lines("sleep.calls")


@contextmanager
def harness(tmp, info_seq, pgrep_rc=0):
    root = Path(tmp)
    bin_dir = root / "bin"
    stub_dir = root / "stub"
    state = root / "state"
    home = root / "home"
    cache = root / "cache"
    for d in (bin_dir, stub_dir, state / "vm", home, cache):
        d.mkdir(parents=True, exist_ok=True)
    (stub_dir / "info_seq.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in info_seq), encoding="utf-8")
    real_python = shlex.quote(sys.executable)
    # signin.sh runs python3 for JSON parsing and for boxctl.py; intercept only boxctl.py.
    write_exe(bin_dir / "python3", f"""#!/bin/sh
case "${{1:-}}" in
  */lib/boxctl.py)
    shift
    case "${{1:-}}" in
      type-stdin)
        text=""
        IFS= read -r text || true
        printf 'type-stdin\\t%s\\t%s\\n' "${{2:-}}" "$text" >> "$SIGNIN_STUB_DIR/boxctl.calls"
        ;;
      *)
        printf '%s\\n' "$*" >> "$SIGNIN_STUB_DIR/boxctl.calls"
        ;;
    esac
    exit 0
    ;;
esac
exec {real_python} "$@"
""")
    write_exe(bin_dir / "curl", CURL_STUB)
    write_exe(bin_dir / "ssh", SSH_STUB)
    write_exe(bin_dir / "sleep", SLEEP_STUB)
    write_exe(bin_dir / "seq", SEQ_STUB)
    if ":" in str(bin_dir):
        raise RuntimeError(f"stub bin directory must not contain ':': {bin_dir}")
    for name in ("bash", "cat", "date", "dirname", "grep", "mkdir", "sed", "tr"):
        src = shutil.which(name)
        if not src:
            raise RuntimeError(f"required host utility not found: {name}")
        os.symlink(src, bin_dir / name)
    # vm_running checks that the PIDFILE points at a live process whose cmdline has "-name VM_NAME ".
    vm = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "-name", VM_NAME, "x"])
    try:
        (state / "vm" / "qemu.pid").write_text(str(vm.pid), encoding="utf-8")
        env = {
            "PATH": str(bin_dir),
            "HOME": str(home),
            "LC_ALL": "C",
            "VM_NAME": VM_NAME,
            "BOX_CONF": str(root / "missing-box.conf"),
            "STATE_DIR": str(state),
            "CACHE_DIR": str(cache),
            "BIND_ADDR": "127.0.0.1",
            "SERVER_URL": "",
            "SIGNIN_STUB_DIR": str(stub_dir),
            "SIGNIN_PGREP_RC": str(pgrep_rc),
        }
        yield Harness(env, state, stub_dir)
    finally:
        vm.terminate()
        try:
            vm.wait(timeout=2)
        except subprocess.TimeoutExpired:
            vm.kill()
            vm.wait()


class TestSignin(unittest.TestCase):
    def test_already_signed_in_without_force_skips_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, \
                harness(tmp, [info("alice@example.com")]) as h:
            r = h.run(stdin="alice@example.com\nsecretpw\n123456\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("already signed in to iMessage as alice@example.com", r.stderr)
            self.assertEqual(h.boxctl(), [])
            self.assertEqual(h.ssh(), [])
            self.assertEqual(h.sleeps(), [])
            self.assertNotIn("secretpw", r.stdout + r.stderr)

    def test_force_proceeds_despite_detected_account(self):
        seq = [info("alice@example.com", True), info("", True), info("alice@example.com", True)]
        with tempfile.TemporaryDirectory() as tmp, harness(tmp, seq) as h:
            r = h.run("--force", stdin="alice@example.com\nsecretpw\n654321\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("iMessage is signed in as alice@example.com", r.stderr)
            self.assertEqual(h.typed_stdin(), [[h.qmp_tool, "alice@example.com"],
                                               [h.qmp_tool, "secretpw"]])
            types = [c for c in h.boxctl() if c.startswith("type ")]
            self.assertEqual(types, [f"type {h.qmp_tool} 654321"])
            self.assertNotIn("secretpw", r.stdout + r.stderr)

    def test_private_api_messages_launch_branch(self):
        with self.subTest("private_api and Messages running opens without killall"):
            seq = [info("", True), info("", True), info("alice@example.com", True)]
            with tempfile.TemporaryDirectory() as tmp, \
                    harness(tmp, seq, pgrep_rc=0) as h:
                r = h.run(stdin="alice@example.com\nsecretpw\n\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                cmds = h.ssh()
                self.assertIn("pgrep -x Messages >/dev/null 2>&1", cmds)
                self.assertIn("open -a Messages", cmds)
                self.assertFalse(any("killall" in c for c in cmds))
                self.assertNotIn("8", h.sleeps())
        with self.subTest("private_api with no Messages process uses killall"):
            seq = [info("", True), info("", True), info("alice@example.com", True)]
            with tempfile.TemporaryDirectory() as tmp, \
                    harness(tmp, seq, pgrep_rc=1) as h:
                r = h.run(stdin="alice@example.com\nsecretpw\n\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                cmds = h.ssh()
                self.assertIn("killall Messages 2>/dev/null; sleep 2; open -a Messages", cmds)
                self.assertNotIn("open -a Messages", cmds)
                self.assertIn("8", h.sleeps())
        with self.subTest("private_api false skips pgrep and uses killall"):
            seq = [info("", False), info("", False), info("alice@example.com", False)]
            with tempfile.TemporaryDirectory() as tmp, \
                    harness(tmp, seq, pgrep_rc=0) as h:
                r = h.run(stdin="alice@example.com\nsecretpw\n\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                cmds = h.ssh()
                self.assertFalse(any("pgrep -x Messages" in c for c in cmds))
                self.assertIn("killall Messages 2>/dev/null; sleep 2; open -a Messages", cmds)
                self.assertIn("8", h.sleeps())

    def test_two_factor_code_is_sanitized_and_typed(self):
        seq = [info("", False), info("", False), info("alice@example.com", False)]
        with tempfile.TemporaryDirectory() as tmp, harness(tmp, seq) as h:
            r = h.run(stdin="alice@example.com\nsecretpw\n 123-45 6 \n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            types = [c for c in h.boxctl() if c.startswith("type ")]
            self.assertEqual(types, [f"type {h.qmp_tool} 123456"])

    def test_non_six_digit_code_fails_before_typing(self):
        seq = [info("", False), info("", False), info("alice@example.com", False)]
        with tempfile.TemporaryDirectory() as tmp, harness(tmp, seq) as h:
            r = h.run(stdin="alice@example.com\nsecretpw\n12-34\n")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("the code must be 6 digits", r.stderr)
            self.assertEqual([c for c in h.boxctl() if c.startswith("type ")], [])

    def test_missing_account_exits_1_with_warning_and_screenshot(self):
        seq = [info("", False)]
        with tempfile.TemporaryDirectory() as tmp, harness(tmp, seq) as h:
            r = h.run(stdin="alice@example.com\nsecretpw\n\n")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("BlueBubbles does not see an iMessage account yet", r.stderr)
            self.assertIn("WARN:", r.stderr)
            shot = str(h.state / "shots" / "signin.png")
            self.assertIn(shot, r.stderr)
            shots = [c for c in h.boxctl() if c.startswith("shot ")]
            self.assertEqual(shots, [f"shot {h.qmp_tool} {shot}"])
            self.assertIn("vm.sh vnc on", r.stdout)
            self.assertGreaterEqual(h.sleeps().count("5"), 1)

    def test_account_appearing_on_later_poll_exits_0(self):
        seq = [
            info("", False),
            info("", False),
            info("", False),
            info("alice@example.com", False),
        ]
        with tempfile.TemporaryDirectory() as tmp, harness(tmp, seq) as h:
            r = h.run(stdin="alice@example.com\nsecretpw\n\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("iMessage is signed in as alice@example.com", r.stderr)
            self.assertNotIn("does not see an iMessage account", r.stderr)
            self.assertEqual(h.sleeps().count("5"), 1)


if __name__ == "__main__":
    unittest.main()
