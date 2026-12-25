#!/usr/bin/env python3
"""Behavioral tests for doctor.sh using isolated stub CLI fixtures."""
import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path

DOCTOR = str(Path(__file__).resolve().parent.parent / "doctor.sh")


def write_exe(path, body):
    Path(path).write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8"); os.chmod(path, 0o755)
def status_json(**kw):
    d = {
        "schema": 1, "exit_code": 0, "vnc": {"enabled": False}, "service": {"active": True, "enabled": True},
        "vm": {"running": True, "pid": 4242, "uptime": "01:02:03", "rss_mb": 2048, "cpu_percent": 3.5, "cpu_sample": "average"},
        "disk": {"overlay_bytes": 536870912, "base_bytes": 11811160064},
        "bluebubbles": {"installed": True, "reachable": True, "version": "1.9.12", "os_version": "13.7.8",
                        "private_api": True, "helper_connected": True, "signed_in": True},
    }
    for k, v in kw.items():
        if isinstance(v, dict) and isinstance(d.get(k), dict): d[k].update(v)
        else: d[k] = v
    return json.dumps(d)
def fixture(tmp, st_json, free_gb=8, ssh_rc=0, ss_body=None, ip_ok=True, devs='"isa-applesmc" "vmware-svga" "nvme"'):
    root = Path(tmp)
    b, state, home = root / "bin", root / "state", root / "home"
    b.mkdir(parents=True); home.mkdir(parents=True)
    kvm, cpu, msr, rep = root / "kvm", root / "cpuinfo", root / "msr", root / "report-msrs"
    kvm.write_text("", encoding="utf-8"); cpu.write_text("flags\t: fpu vmx avx2\n", encoding="utf-8")
    msr.write_text("Y\n", encoding="utf-8"); rep.write_text("N\n", encoding="utf-8")
    st, inst = root / "status.sh", root / "install.sh"
    write_exe(st, f"printf '%s\\n' '{st_json}'\n")
    write_exe(inst, f'touch "{root}/install.called"\necho "00:00:00 WARN: /dev/kvm is missing" >&2\nexit 1\n')
    for name, body in (
        ("qemu-system-x86_64", f"printf '%s\\n' '{devs}'\n"), ("qemu-img", "exit 0\n"), ("curl", "exit 0\n"), ("systemctl", "exit 1\n"),
        ("df", f'printf "FS 1K Used Avail Cap Mnt\\n/dev/x 10 5 {free_gb * 1048576} 50%% /\\n"\n'),
        ("ip", 'echo "1: lo inet 127.0.0.1/8"\n' if ip_ok else "exit 0\n"),
        ("ss", ss_body or 'printf "LISTEN 0 1 127.0.0.1:1234 0.0.0.0:* users:((\\"q\\",pid=4242,fd=1))\\nLISTEN 0 1 127.0.0.1:2222 0.0.0.0:* users:((\\"q\\",pid=4242,fd=2))\\n"\n'),
        ("ssh", f'printf "%s\\n" "$@" > "{root}/ssh.argv"\nif [ {ssh_rc} -eq 0 ]; then printf "GUEST_PROBE=1\\nGUEST_DISK=83886080 20971520 62914560\\nGUEST_AGENT=bluebubbles:ok\\nGUEST_AGENT=keepalive:ok\\nGUEST_KEEPALIVE=ok\\n"; fi\nexit {ssh_rc}\n'),
    ):
        write_exe(b / name, body)
    return {
        **os.environ, "HOME": str(home), "PATH": f"{b}:{os.environ['PATH']}", "VM_NAME": "doc-test",
        "BOX_CONF": str(root / "no-box.conf"), "STATE_DIR": str(state),
        "DOCTOR_STATUS_SH": str(st), "DOCTOR_INSTALL_SH": str(inst), "DOCTOR_SSH_TIMEOUT": "2",
        "DOCTOR_KVM_DEV": str(kvm), "DOCTOR_CPUINFO": str(cpu), "DOCTOR_KVM_IGNORE_MSRS": str(msr),
        "DOCTOR_KVM_REPORT_MSRS": str(rep),
    }, state, home
class TestDoctor(unittest.TestCase):
    def test_installed_healthy_skips_install_check_no_secrets_no_known_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, state, home = fixture(tmp, status_json(), free_gb=8)
            for s in ("progress", "secrets", "vm"): (state / s).mkdir(parents=True)
            for f in ("progress/firstboot", "progress/snapshot", "vm/disk.qcow2"): (state / f).write_text("", encoding="utf-8")
            key = state / "secrets/guest_ssh_ed25519"
            key.write_text("PRIV_KEY_SECRET\n", encoding="utf-8"); os.chmod(key, 0o600)
            (state / "secrets/bluebubbles-password").write_text("BB_SECRET_PW\n", encoding="utf-8")
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse((Path(tmp) / "install.called").exists())
            for sec in ("BB_SECRET_PW", "PRIV_KEY_SECRET"): self.assertNotIn(sec, r.stdout + r.stderr)
            self.assertFalse((state / "secrets/guest_known_hosts").exists())
            self.assertFalse((home / ".ssh/known_hosts").exists())
            argv = (Path(tmp) / "ssh.argv").read_text(encoding="utf-8")
            self.assertIn(f"UserKnownHostsFile={state}/secrets/guest_known_hosts", argv)
            self.assertIn("StrictHostKeyChecking=yes", argv)

    def test_paths_with_spaces_bad_status_no_cascade_and_invalid_ports(self):
        with tempfile.TemporaryDirectory(prefix="doctor space ") as tmp:
            root = Path(tmp) / "my box dir"
            env, state, _ = fixture(root, status_json(), free_gb=8)
            for s in ("progress", "secrets", "vm"): (state / s).mkdir(parents=True)
            for f in ("progress/firstboot", "progress/snapshot", "vm/disk.qcow2"): (state / f).write_text("", encoding="utf-8")
            key = state / "secrets/guest_ssh_ed25519"; key.write_text("", encoding="utf-8"); os.chmod(key, 0o600)
            (state / "secrets/bluebubbles-password").write_text("PW\n", encoding="utf-8")
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            argv = (root / "ssh.argv").read_text(encoding="utf-8")
            self.assertIn(f'UserKnownHostsFile="{state}/secrets/guest_known_hosts"', argv)

            # When status.sh fails, doctor must not fabricate "VM not running" or "password file missing".
            bad_st = root / "bad-status.sh"
            write_exe(bad_st, "echo 'corrupt'\nexit 1\n")
            r_bad = subprocess.run([DOCTOR], env={**env, "DOCTOR_STATUS_SH": str(bad_st)}, capture_output=True, text=True)
            self.assertEqual(r_bad.returncode, 1)
            self.assertIn("could not read box status", r_bad.stdout)
            self.assertNotIn("BlueBubbles password file missing", r_bad.stdout)
            self.assertNotIn("[FAIL] vm", r_bad.stdout)

            # Invalid ports in box.conf must fail config and never emit "[PASS] ports ... (notaport ...)".
            p_down = status_json(vm={"running": False, "pid": None}, service={"active": False, "enabled": False},
                                 bluebubbles={"reachable": False, "signed_in": None}, exit_code=1)
            write_exe(root / "status.sh", f"printf '%s\\n' '{p_down}'\n")
            conf = root / "my box.conf"
            conf.write_text(f'STATE_DIR="{state}"\nBB_PORT=notaport\nSSH_PORT=badport\nVNC_PORT=99999\n', encoding="utf-8")
            r_cfg = subprocess.run([DOCTOR], env={**env, "BOX_CONF": str(conf)}, capture_output=True, text=True)
            self.assertEqual(r_cfg.returncode, 1)
            self.assertIn("[FAIL] config", r_cfg.stdout)
            self.assertNotIn("[PASS] ports", r_cfg.stdout)
            self.assertNotIn("notaport", "\n".join(l for l in r_cfg.stdout.splitlines() if "ports" in l))

    def test_redacts_bearer_uri_creds_and_osc_escapes_in_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = status_json(vm={"running": False, "pid": None}, bluebubbles={"installed": False, "reachable": False, "signed_in": None}, exit_code=1)
            env, state, _ = fixture(tmp, p)
            (state / "progress").mkdir(parents=True); (state / "logs").mkdir(parents=True)
            for f in ("progress/vm-built", "progress/stage1-started"): (state / f).write_text("", encoding="utf-8")
            payload = (
                "Authorization: Bearer BEARER_TOK_1 api_key=API_KEY_2 pw=PW_3 "
                "curl -u admin:BASIC_4 ssh://u:SSH_5@h X-Api-Key: HDR_6 "
                "msg \x1b]0;OSC_TITLE_7\x07 \x1b[31mRED\x1b[0m\x07"
            )
            (state / "logs/guest-events.log").write_text(
                f"2026-12-21T01:00:00 stage1-error {payload}\n", encoding="utf-8")
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertIn("stage1-error", r.stdout)
            for sec in ("BEARER_TOK_1", "API_KEY_2", "PW_3", "BASIC_4", "SSH_5", "HDR_6",
                        "OSC_TITLE_7", "\x1b", "\x07"):
                self.assertNotIn(sec, r.stdout + r.stderr)

    def test_guest_health_config_limits_and_private_api_sip_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, state, _ = fixture(tmp, status_json(), free_gb=8)
            for s in ("progress", "secrets", "vm"): (state / s).mkdir(parents=True)
            for f in ("progress/firstboot", "progress/snapshot", "vm/disk.qcow2"): (state / f).write_text("", encoding="utf-8")
            key = state / "secrets/guest_ssh_ed25519"; key.write_text("", encoding="utf-8"); os.chmod(key, 0o600)
            (state / "secrets/bluebubbles-password").write_text("PW\n", encoding="utf-8")
            ssh_bin = Path(tmp) / "bin/ssh"

            # Missing/malformed agents and keepalive.sh must suggest working recovery actions, never ./install.sh.
            write_exe(ssh_bin, 'printf "GUEST_PROBE=1\\nGUEST_DISK=102400 99328 3072\\nGUEST_AGENT=bluebubbles:malformed\\nGUEST_AGENT=keepalive:unloaded\\nGUEST_KEEPALIVE=missing\\n"\n')
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("[WARN] guest-disk", r.stdout)
            self.assertIn("[WARN] guest-agents", r.stdout)
            self.assertIn("[WARN] guest-keepalive", r.stdout)
            self.assertNotIn("./install.sh", r.stdout)
            self.assertNotIn("./vm.sh reset", r.stdout)
            self.assertIn("./vm.sh ssh", r.stdout)

            # With base.qcow2 present, ./vm.sh reset is offered; unloaded-only agents suggest ./vm.sh restart.
            (state / "vm/base.qcow2").write_text("", encoding="utf-8")
            r_base = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r_base.returncode, 2, r_base.stdout + r_base.stderr)
            self.assertIn("./vm.sh reset", r_base.stdout)
            self.assertNotIn("./install.sh", r_base.stdout)

            write_exe(ssh_bin, 'printf "GUEST_PROBE=1\\nGUEST_DISK=83886080 20971520 62914560\\nGUEST_AGENT=bluebubbles:unloaded\\nGUEST_AGENT=keepalive:ok\\nGUEST_KEEPALIVE=ok\\n"\n')
            r_unloaded = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r_unloaded.returncode, 2, r_unloaded.stdout + r_unloaded.stderr)
            self.assertIn("[WARN] guest-agents", r_unloaded.stdout)
            self.assertIn("./vm.sh restart", r_unloaded.stdout)
            self.assertNotIn("recreate", r_unloaded.stdout)

            # Capture the real SSH probe script and execute it under POSIX sh (and zsh when available)
            # to guard against zsh-only regressions like `path=` clobbering PATH or SH_WORD_SPLIT.
            probe_file = Path(tmp) / "probe.sh"
            write_exe(ssh_bin, f'printf "%s" "${{@: -1}}" > "{probe_file}"\nprintf "GUEST_PROBE=1\\nGUEST_DISK=83886080 20971520 62914560\\nGUEST_AGENT=bluebubbles:ok\\nGUEST_AGENT=keepalive:ok\\nGUEST_KEEPALIVE=ok\\n"\n')
            r_cap = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r_cap.returncode, 0, r_cap.stdout + r_cap.stderr)
            probe_src = probe_file.read_text(encoding="utf-8")
            self.assertNotIn("path=", probe_src)
            self.assertNotIn("set --", probe_src)
            gbin, ghome = Path(tmp) / "gbin", Path(tmp) / "ghome"
            gbin.mkdir(); (ghome / "Library/LaunchAgents").mkdir(parents=True)
            for name in ("bluebubbles", "keepalive"):
                (ghome / f"Library/LaunchAgents/local.imessagebox.{name}.plist").write_text("<plist/>", encoding="utf-8")
            write_exe(gbin / "df", 'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/disk3s5 83886080 20971520 62914560 25%% /System/Volumes/Data\\n"\n')
            write_exe(gbin / "id", 'printf "501\\n"\n')
            write_exe(gbin / "plutil", '[ "$1" = "-lint" ] && [ -f "$2" ]\n')
            write_exe(gbin / "launchctl", '[ "$1" = "print" ] && case "$2" in gui/501/local.imessagebox.*) exit 0 ;; *) exit 113 ;; esac\n')
            shells = ["/bin/sh"]
            zsh_bin = shutil.which("zsh")
            if zsh_bin:
                shells.append(zsh_bin)
            for sh in shells:
                p_probe = subprocess.run([sh, "-c", probe_src], env={"HOME": str(ghome), "PATH": f"{gbin}:/usr/bin:/bin"}, capture_output=True, text=True)
                self.assertEqual(p_probe.returncode, 0, f"{sh}: {p_probe.stdout}{p_probe.stderr}")
                self.assertIn("GUEST_PROBE=1", p_probe.stdout)
                self.assertIn("GUEST_DISK=83886080 20971520 62914560", p_probe.stdout)
                self.assertIn("GUEST_AGENT=bluebubbles:ok", p_probe.stdout)
                self.assertIn("GUEST_AGENT=keepalive:ok", p_probe.stdout)

            conf = Path(tmp) / "box.conf"
            conf.write_text(f'STATE_DIR="{state}"\nSERVER_URL=ftp://bad.example\nCPU_QUOTA=200\nIO_WEIGHT=bogus\n', encoding="utf-8")
            r_cfg = subprocess.run([DOCTOR], env={**env, "BOX_CONF": str(conf)}, capture_output=True, text=True)
            self.assertEqual(r_cfg.returncode, 1, r_cfg.stdout + r_cfg.stderr)
            self.assertIn("[FAIL] config", r_cfg.stdout)
            self.assertIn("SERVER_URL", r_cfg.stdout)
            self.assertIn("CPU_QUOTA", r_cfg.stdout)
            self.assertIn("IO_WEIGHT", r_cfg.stdout)

            p_sip = status_json(bluebubbles={"private_api": False, "helper_connected": False})
            write_exe(Path(tmp) / "status.sh", f"printf '%s\\n' '{p_sip}'\n")
            conf.write_text(f'STATE_DIR="{state}"\nSIP=on\nPRIVATE_API=1\n', encoding="utf-8")
            r_sip = subprocess.run([DOCTOR], env={**env, "BOX_CONF": str(conf)}, capture_output=True, text=True)
            self.assertEqual(r_sip.returncode, 2, r_sip.stdout + r_sip.stderr)
            self.assertNotIn("[PASS] private-api", r_sip.stdout)
            self.assertIn("[WARN] private-api", r_sip.stdout)

        # Uninstalled box must still validate SERVER_URL and optional cgroup/unit limits in box.conf.
        with tempfile.TemporaryDirectory() as tmp2:
            p_uninst = status_json(vm={"running": False, "pid": None}, service={"active": False, "enabled": False},
                                   bluebubbles={"installed": False, "reachable": False, "signed_in": None}, exit_code=1)
            env2, state2, _ = fixture(tmp2, p_uninst)
            write_exe(Path(tmp2) / "install.sh", 'echo "00:00:00 host looks fine"\nexit 0\n')
            conf2 = Path(tmp2) / "box.conf"
            conf2.write_text(
                f'STATE_DIR="{state2}"\nSERVER_URL=ftp://bad.example\nMEM_HIGH_MB=4G\nCPU_QUOTA=200\nIO_WEIGHT=bogus\nOOM_SCORE_ADJUST=bogus\nNICE=99\n',
                encoding="utf-8",
            )
            r_pre = subprocess.run([DOCTOR], env={**env2, "BOX_CONF": str(conf2)}, capture_output=True, text=True)
            self.assertEqual(r_pre.returncode, 1, r_pre.stdout + r_pre.stderr)
            self.assertIn("[FAIL] config", r_pre.stdout)
            for k in ("SERVER_URL", "MEM_HIGH_MB", "CPU_QUOTA", "IO_WEIGHT", "OOM_SCORE_ADJUST", "NICE"):
                self.assertIn(k, r_pre.stdout)
            self.assertIn("before running ./install.sh", r_pre.stdout)

            write_exe(Path(tmp2) / "install.sh", 'echo "00:00:00 WARN: PRIVATE_API=1 requires SIP=off; BlueBubbles Private API will stay disabled while SIP=on" >&2\nexit 0\n')
            conf2.write_text(f'STATE_DIR="{state2}"\nSIP=on\nPRIVATE_API=1\n', encoding="utf-8")
            r_pre_sip = subprocess.run([DOCTOR], env={**env2, "BOX_CONF": str(conf2)}, capture_output=True, text=True)
            self.assertEqual(r_pre_sip.returncode, 1, r_pre_sip.stdout + r_pre_sip.stderr)
            self.assertIn("[WARN] config", r_pre_sip.stdout)
            self.assertIn("1 warnings", r_pre_sip.stdout)


if __name__ == "__main__": unittest.main()
