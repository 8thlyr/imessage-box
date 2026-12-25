#!/usr/bin/env python3
"""Behavioral tests for guest/stage1.sh and guest/stage2.sh with stubbed macOS tools."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAGE1 = os.path.join(REPO, "guest", "stage1.sh")
STAGE2 = os.path.join(REPO, "guest", "stage2.sh")
BASH = shutil.which("bash") or "/bin/bash"
SAFE_HOST_TOOLS = (
    "awk", "grep", "sed", "cat", "mkdir", "rm", "tr", "head", "tail",
    "cut", "chmod", "touch", "date", "mktemp", "cp", "mv",
)
BASE = "http://127.0.0.1:9/token"
BOX_ENV = (
    "GUEST_USER=guest\n"
    'GUEST_FULLNAME="Guest User"\n'
    "GUEST_UID=501\n"
    "GUEST_GUID=11111111-2222-3333-4444-555555555555\n"
    "GUEST_PASSWORD=secretpass\n"
    "DISK_BYTES=68719476736\n"
)
BLOCKED_HOSTS = [
    "api.trycloudflare.com",
    "trycloudflare.com",
    "region1.v2.argotunnel.com",
    "region2.v2.argotunnel.com",
    "update.argotunnel.com",
    "api.ngrok.com",
    "connect.ngrok-agent.com",
]

STUB_CURL = """#!/bin/bash
args=("$@")
out=""
url=""
i=0
while [ $i -lt ${#args[@]} ]; do
  case "${args[$i]}" in
    -o)
      i=$((i + 1))
      out="${args[$i]}"
      ;;
    http://*|https://*)
      url="${args[$i]}"
      ;;
  esac
  i=$((i + 1))
done
if [ -n "$out" ]; then
  name="${url##*/}"
  src="$STUB_FIXTURES/$name"
  if [ -f "$src" ]; then cp "$src" "$out"; else printf 'stub %s\\n' "$name" > "$out"; fi
  exit 0
fi
s=""
m=""
for a in "${args[@]}"; do
  case "$a" in
    s=*) s="${a#s=}" ;;
    m=*) m="${a#m=}" ;;
  esac
done
printf '%s\\t%s\\n' "$s" "$m" >> "$STUB_REPORTS"
exit 0
"""

STUB_DISKUTIL = """#!/bin/bash
case "$1" in
  list)
    if [ -n "${STUB_DISK_SPEC:-}" ] && [ -f "$STUB_DISK_SPEC" ]; then
      while read -r dev bytes; do
        [ -n "$dev" ] && printf '%s\\n' "$dev"
      done < "$STUB_DISK_SPEC"
    fi
    ;;
  info)
    target="$2"
    if [ -n "${STUB_DISK_SPEC:-}" ] && [ -f "$STUB_DISK_SPEC" ]; then
      while read -r dev bytes; do
        if [ "$dev" = "$target" ]; then
          printf '   Disk Size: 0 GB (%s Bytes)\\n' "$bytes"
          exit 0
        fi
      done < "$STUB_DISK_SPEC"
    fi
    base="${target##*/}"
    if [ -n "${STUB_APFS_LIST:-}" ] && [ -f "$STUB_APFS_LIST" ] && grep -qx "$base" "$STUB_APFS_LIST"; then
      printf '   Type (Bundle):               apfs\\n'
    else
      printf '   Type (Bundle):               hfs\\n'
    fi
    ;;
  eraseDisk)
    printf 'eraseDisk %s\\n' "$*" >> "$STUB_CALLS"
    ;;
  mount)
    printf 'mount %s\\n' "$*" >> "$STUB_CALLS"
    ;;
  *)
    printf 'diskutil %s\\n' "$*" >> "$STUB_CALLS"
    ;;
esac
exit 0
"""

STUB_DSCl = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_DSCL"
state="$STUB_STATE/dscl-user-created"
case "$4" in
  -create)
    case "$5" in
      /Local/Default/Users/*) : > "$state" ;;
    esac
    ;;
  -read)
    if [ -e "$state" ]; then
      printf 'UniqueID: 501\\n'
      exit 0
    fi
    exit 1
    ;;
esac
exit 0
"""

STUB_DEFAULTS = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_DEFAULTS"
exit 0
"""

STUB_STARTOSINSTALL = """#!/bin/bash
printf 'startosinstall %s\\n' "$*" >> "$STUB_CALLS"
exit 0
"""


def write_file(path, text, executable=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if executable:
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def make_env(root, box_env=BOX_ENV, disks=None, apfs=None):
    bin_dir = os.path.join(root, "bin")
    if ":" in bin_dir:
        raise RuntimeError(f"stub bin directory must not contain ':': {bin_dir}")
    fixtures = os.path.join(root, "fixtures")
    tmp_dir = os.path.join(root, "tmp")
    state = os.path.join(root, "state")
    os.makedirs(tmp_dir, exist_ok=True)
    os.makedirs(state, exist_ok=True)
    paths = {
        "reports": os.path.join(root, "reports.log"),
        "defaults": os.path.join(root, "defaults.log"),
        "dscl": os.path.join(root, "dscl.log"),
        "calls": os.path.join(root, "calls.log"),
    }
    write_file(os.path.join(fixtures, "box.env"), box_env)
    write_file(os.path.join(bin_dir, "curl"), STUB_CURL, executable=True)
    write_file(os.path.join(bin_dir, "diskutil"), STUB_DISKUTIL, executable=True)
    write_file(os.path.join(bin_dir, "sw_vers"), "#!/bin/bash\necho 14.5\n", executable=True)
    write_file(os.path.join(bin_dir, "defaults"), STUB_DEFAULTS, executable=True)
    write_file(os.path.join(bin_dir, "dscl"), STUB_DSCl, executable=True)
    for name in ("chown", "ditto", "sync", "sleep"):
        write_file(os.path.join(bin_dir, name), "#!/bin/bash\nexit 0\n", executable=True)
    write_file(
        os.path.join(bin_dir, "shutdown"),
        '#!/bin/bash\nprintf \'shutdown %s\\n\' "$*" >> "$STUB_CALLS"\nexit 0\n',
        executable=True,
    )
    write_file(
        os.path.join(bin_dir, "reboot"),
        '#!/bin/bash\nprintf \'reboot %s\\n\' "$*" >> "$STUB_CALLS"\nexit 0\n',
        executable=True,
    )
    for name in SAFE_HOST_TOOLS:
        src = shutil.which(name)
        if not src:
            raise RuntimeError(f"required host utility not found: {name}")
        os.symlink(src, os.path.join(bin_dir, name))

    env = {
        "PATH": bin_dir,
        "HOME": os.path.join(root, "home"),
        "LC_ALL": "C",
        "STUB_FIXTURES": fixtures,
        "STUB_REPORTS": paths["reports"],
        "STUB_DEFAULTS": paths["defaults"],
        "STUB_DSCL": paths["dscl"],
        "STUB_CALLS": paths["calls"],
        "STUB_STATE": state,
        "STAGE1_TMPDIR": tmp_dir,
        "STAGE2_TMPDIR": tmp_dir,
    }
    if disks is not None:
        spec = os.path.join(root, "disks.spec")
        write_file(spec, "".join(f"{dev} {size}\n" for dev, size in disks))
        env["STUB_DISK_SPEC"] = spec
    if apfs is not None:
        apfs_list = os.path.join(root, "apfs.list")
        write_file(apfs_list, "".join(f"{name}\n" for name in apfs))
        env["STUB_APFS_LIST"] = apfs_list
    return env, paths


def make_installer(root):
    apps = os.path.join(root, "apps")
    app = os.path.join(apps, "Install macOS Test.app")
    write_file(os.path.join(app, "Contents", "Resources", "startosinstall"), STUB_STARTOSINSTALL, executable=True)
    return apps


def read_lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return f.read().splitlines()


def read_reports(path):
    events = []
    for line in read_lines(path):
        name, _, msg = line.partition("\t")
        events.append((name, msg))
    return events


class TestGuestStage(unittest.TestCase):
    def make_volume(self, path, *, data=False, system=False):
        if data:
            os.makedirs(os.path.join(path, "private", "var", "db", "dslocal", "nodes", "Default"), exist_ok=True)
            os.makedirs(os.path.join(path, "private", "etc"), exist_ok=True)
        if system:
            write_file(
                os.path.join(path, "System", "Library", "CoreServices", "SystemVersion.plist"),
                "<plist/>\n",
            )
            os.makedirs(os.path.join(path, "System", "Library", "User Template"), exist_ok=True)

    def make_stage2(self, root, *, data=True, system=True, lookalike=False, hosts="127.0.0.1 localhost\n"):
        apfs = []
        vols = os.path.join(root, "vols")
        data_dir = os.path.join(vols, "Data")
        sys_dir = os.path.join(vols, "System")
        look_dir = os.path.join(vols, "ZRecovery")
        if data:
            self.make_volume(data_dir, data=True)
            write_file(os.path.join(data_dir, "private", "etc", "hosts"), hosts)
            apfs.append("Data")
        if system:
            self.make_volume(sys_dir, system=True)
            apfs.append("System")
        if lookalike:
            self.make_volume(look_dir, data=True, system=True)
        env, paths = make_env(root, apfs=apfs)
        env["STAGE2_VOLUMES"] = vols
        return env, paths, data_dir, sys_dir, look_dir

    def run_stage(self, script, env):
        return subprocess.run(
            [BASH, script, BASE],
            env=env,
            text=True,
            capture_output=True,
        )

    def test_stage1_selects_disk_by_exact_size(self):
        with tempfile.TemporaryDirectory() as root:
            env, paths = make_env(
                root,
                disks=[
                    ("/dev/disk2", "1000000000"),
                    ("/dev/disk5", "68719476736"),
                    ("/dev/disk9", "500107862016"),
                ],
            )
            env["STAGE1_INSTALL_DIR"] = make_installer(root)
            env["STAGE1_DRYRUN"] = "1"
            proc = self.run_stage(STAGE1, env)
            events = read_reports(paths["reports"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([m for s, m in events if s == "disk-found"], ["/dev/disk5"])

    def test_stage1_no_matching_disk_reports_error(self):
        with tempfile.TemporaryDirectory() as root:
            env, paths = make_env(
                root,
                disks=[
                    ("/dev/disk2", "1000000000"),
                    ("/dev/disk5", "500107862016"),
                ],
            )
            env["STAGE1_INSTALL_DIR"] = make_installer(root)
            env["STAGE1_DRYRUN"] = "1"
            proc = self.run_stage(STAGE1, env)
            events = read_reports(paths["reports"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual([s for s, _ in events if s == "disk-found"], [])
            errors = [m for s, m in events if s == "stage1-error"]
            self.assertEqual(len(errors), 1)
            self.assertIn("no disk of 68719476736 bytes", errors[0])
            self.assertFalse(any("eraseDisk" in line for line in read_lines(paths["calls"])))

    def test_stage1_dryrun_stops_before_erase_and_install(self):
        with tempfile.TemporaryDirectory() as root:
            env, paths = make_env(root, disks=[("/dev/disk5", "68719476736")])
            env["STAGE1_INSTALL_DIR"] = make_installer(root)
            env["STAGE1_DRYRUN"] = "1"
            proc = self.run_stage(STAGE1, env)
            events = read_reports(paths["reports"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([m for s, m in events if s == "disk-found"], ["/dev/disk5"])
            self.assertEqual(len([s for s, _ in events if s == "stage1-dryrun-ok"]), 1)
            calls = read_lines(paths["calls"])
            self.assertFalse(any("eraseDisk" in line for line in calls))
            self.assertFalse(any("startosinstall" in line for line in calls))

    def test_stage1_stall_reboot_reports_prepared(self):
        with tempfile.TemporaryDirectory() as root:
            env, paths = make_env(root, disks=[("/dev/disk5", "68719476736")])
            vol = os.path.join(root, "vol")
            os.makedirs(os.path.join(vol, "macOS Install Data"))
            env["STAGE1_VOLUME"] = vol
            env["STAGE1_INSTALL_DIR"] = make_installer(root)
            stop = os.path.join(root, "stop")
            env["STUB_STOP"] = stop
            startos = os.path.join(
                env["STAGE1_INSTALL_DIR"], "Install macOS Test.app", "Contents", "Resources", "startosinstall"
            )
            write_file(
                startos,
                "#!/bin/bash\n"
                'printf \'startosinstall %s\\n\' "$*" >> "$STUB_CALLS"\n'
                'while [ ! -f "$STUB_STOP" ]; do /bin/sleep 0.05; done\n'
                "exit 0\n",
                executable=True,
            )
            write_file(
                os.path.join(root, "bin", "reboot"),
                "#!/bin/bash\n"
                'printf \'reboot %s\\n\' "$*" >> "$STUB_CALLS"\n'
                'touch "$STUB_STOP"\n'
                'kill -TERM "$PPID"\n'
                "exit 0\n",
                executable=True,
            )
            try:
                proc = subprocess.run(
                    [BASH, STAGE1, BASE], env=env, text=True, capture_output=True, timeout=30
                )
            finally:
                open(stop, "a", encoding="utf-8").close()
            events = read_reports(paths["reports"])
            names = [s for s, _ in events]
            self.assertIn("prepared", names, proc.stdout + proc.stderr)
            self.assertIn("stall-reboot", names, proc.stdout + proc.stderr)

    def test_stage2_hosts_tunnel_block_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            hosts = "127.0.0.1 localhost\n::1 localhost\n"
            env, _, data_dir, _, _ = self.make_stage2(root, hosts=hosts)
            hosts_path = os.path.join(data_dir, "private", "etc", "hosts")
            proc = self.run_stage(STAGE2, env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(hosts_path, encoding="utf-8") as f:
                first = f.read()
            self.assertTrue(first.startswith(hosts))
            self.assertIn("# imessage-box: no public tunnels from BlueBubbles", first)
            lines = first.splitlines()
            for host in BLOCKED_HOSTS:
                self.assertEqual(lines.count(f"0.0.0.0 {host}"), 1, host)
            proc = self.run_stage(STAGE2, env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(hosts_path, encoding="utf-8") as f:
                second = f.read()
            self.assertEqual(second, first)

    def test_stage2_selects_only_apfs_volumes(self):
        with tempfile.TemporaryDirectory() as root:
            env, paths, data_dir, sys_dir, look_dir = self.make_stage2(root, lookalike=True)
            proc = self.run_stage(STAGE2, env)
            events = read_reports(paths["reports"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            volumes = [m for s, m in events if s == "volumes"]
            self.assertEqual(len(volumes), 1)
            self.assertTrue(volumes[0].startswith(f"data={data_dir} system={sys_dir} "), volumes[0])
            self.assertNotIn(look_dir, volumes[0])
            self.assertFalse(os.path.exists(os.path.join(look_dir, "private", "var", "db", ".AppleSetupDone")))
            self.assertFalse(os.path.exists(os.path.join(look_dir, "private", "etc", "sudoers.d", "imessage-box")))
            self.assertTrue(os.path.isfile(os.path.join(data_dir, "private", "var", "db", ".AppleSetupDone")))
            defaults = read_lines(paths["defaults"])
            self.assertTrue(
                any("com.apple.loginwindow autoLoginUser guest" in line for line in defaults),
                defaults,
            )
            self.assertTrue(
                any("com.apple.xpc.launchd/disabled com.openssh.sshd -bool false" in line for line in defaults),
                defaults,
            )


if __name__ == "__main__":
    unittest.main()
