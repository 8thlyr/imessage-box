#!/usr/bin/env python3
"""Behavioral edge-case tests for proxmox.sh and Proxmox/nested install.sh preflight."""
import fcntl, os, stat, subprocess, tempfile, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROXMOX_SH, INSTALL_SH = os.path.join(REPO, "proxmox.sh"), os.path.join(REPO, "install.sh")


def write_file(path, text, executable=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if executable:
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def make_fixture(root, *, flags="vmx avx2", vendor="GenuineIntel", nested=None,
                 kvm_dev=True, virt="none", qm_vms=None, pct_ids=()):
    sysroot, bin_dir = os.path.join(root, "sysroot"), os.path.join(root, "bin")
    state_dir, qm_log = os.path.join(root, "state"), os.path.join(root, "qm.log")
    os.makedirs(bin_dir, exist_ok=True)
    write_file(os.path.join(sysroot, "proc/cpuinfo"),
               f"vendor_id\t: {vendor}\nmodel name\t: Test CPU\nflags\t\t: {flags}\n")
    write_file(os.path.join(sysroot, "proc/meminfo"), "MemAvailable:    8388608 kB\n")
    if kvm_dev:
        write_file(os.path.join(sysroot, "dev/kvm"), "")
    if nested is not None:
        write_file(os.path.join(sysroot, f"sys/module/{nested[0]}/parameters/nested"), f"{nested[1]}\n")
    write_file(os.path.join(bin_dir, "systemd-detect-virt"),
               f'#!/usr/bin/env bash\nif [[ "${{1:-}}" == "--container" ]]; then\n'
               f'  case "{virt}" in lxc|docker|podman) echo "{virt}"; exit 0 ;; *) echo none; exit 1 ;; esac\n'
               f'fi\necho "{virt}"; [[ "{virt}" != none ]]\n', executable=True)
    if qm_vms is not None:
        vm_dir = os.path.join(root, "vms")
        for vmid, (st, cfg) in qm_vms.items():
            write_file(os.path.join(vm_dir, f"{vmid}.status"), f"status: {st}\n")
            write_file(os.path.join(vm_dir, f"{vmid}.conf"), cfg)
        write_file(os.path.join(bin_dir, "qm"), f"""#!/usr/bin/env python3
import os, sys
sub, vmid, rest = sys.argv[1], sys.argv[2], sys.argv[3:]
p = os.path.join({vm_dir!r}, f"{{vmid}}.conf")
if sub == "config":
    if not os.path.exists(p): sys.exit("VM does not exist")
    sys.stdout.write(open(p).read())
elif sub == "pending":
    cur, deleted, pending_out, sec = {{}}, set(), [], ""
    for ln in open(p).read().splitlines():
        if ln.startswith("["):
            sec = ln.strip().upper()
            continue
        if ":" not in ln: continue
        k, v = (s.strip() for s in ln.split(":", 1))
        if not sec: cur[k] = v
        elif sec == "[PENDING]":
            if k == "delete":
                for dk in v.replace(",", " ").split():
                    deleted.add(dk)
                    pending_out.append(f"del {{dk}}: {{cur.get(dk, '')}}")
            else:
                pending_out.append(f"new {{k}}: {{v}}")
    out = [f"cur {{k}}: {{v}}" for k, v in cur.items() if k not in deleted] + pending_out
    sys.stdout.write("\\n".join(out) + ("\\n" if out else ""))
elif sub == "status":
    sys.stdout.write(open(os.path.join({vm_dir!r}, f"{{vmid}}.status")).read())
elif sub == "set":
    open({qm_log!r}, "a").write("qm set " + vmid + " " + " ".join(rest) + "\\n")
    upd = {{rest[i][2:]: rest[i + 1] for i in range(0, len(rest), 2)}}
    out, done, in_sec = [], set(), False
    for ln in open(p).read().splitlines():
        if ln.startswith("["):
            for k, v in upd.items():
                if k not in done: out.append(f"{{k}}: {{v}}"); done.add(k)
            in_sec = True
        k = ln.split(":", 1)[0].strip() if ":" in ln and not in_sec else ""
        if k in upd: out.append(f"{{k}}: {{upd[k]}}"); done.add(k)
        else: out.append(ln)
    out.extend(f"{{k}}: {{v}}" for k, v in upd.items() if k not in done)
    open(p, "w").write("\\n".join(out) + "\\n")
""", executable=True)
    if pct_ids:
        ids = "|".join(str(i) for i in pct_ids)
        write_file(os.path.join(bin_dir, "pct"),
                   f'#!/usr/bin/env bash\n[[ "$1" == config && "$2" =~ ^({ids})$ ]] && echo "arch: amd64" || exit 2\n',
                   executable=True)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "IMESSAGE_BOX_SYSROOT": sysroot,
           "BOX_CONF": os.path.join(root, "box.conf"), "STATE_DIR": state_dir}
    return env, state_dir, qm_log


class TestProxmox(unittest.TestCase):
    def run_cmd(self, cmd, env):
        return subprocess.run(cmd, env=env, capture_output=True, text=True)

    def test_host_and_vm_checks(self):
        with tempfile.TemporaryDirectory() as d:
            env, st, _ = make_fixture(d, nested=("kvm_intel", "N"), qm_vms={})
            r = self.run_cmd([PROXMOX_SH, "check"], env)
            self.assertNotEqual(r.returncode, 0); self.assertIn("kvm-intel nested=Y", r.stderr)
            self.assertFalse(os.path.exists(st))
        with tempfile.TemporaryDirectory() as d:
            cfg = "cpu: host,hidden=1\ncores: 4\nmemory: 6144\nostype: l26\n"
            env, st, _ = make_fixture(d, flags="svm avx2", vendor="AuthenticAMD",
                                      nested=("kvm_amd", "1"), qm_vms={100: ("stopped", cfg)})
            self.assertEqual(self.run_cmd([PROXMOX_SH, "check", "--vmid", "100"], env).returncode, 0)
            self.assertFalse(os.path.exists(st))

    def test_plan_apply_preserves_config_stopped_only_and_idempotent(self):
        cfg = ("cpu: cputype=x86-64-v2-AES,hidden=1,flags=+pcid;-vmx;+aes,phys-bits=host\n"
               "kvm: 0\nmemory: 6144\ncores: 4\nostype: l26\n[snap1]\ncpu: kvm64\n")
        with tempfile.TemporaryDirectory() as d:
            env, st, log = make_fixture(d, qm_vms={101: ("running", cfg), 104: ("stopped", "cpu: kvm64\n")})
            want = "qm set 101 --cpu cputype=host,hidden=1,flags=+pcid;+aes,phys-bits=host --kvm 1"
            for args in (["plan", "101"], ["apply", "101", "--dry-run"]):
                p = self.run_cmd([PROXMOX_SH] + args, env)
                self.assertEqual(p.returncode, 0, p.stderr); self.assertIn(want, p.stderr)
            self.assertFalse(os.path.exists(log)); self.assertFalse(os.path.exists(st))
            self.assertNotEqual(self.run_cmd([PROXMOX_SH, "apply", "101"], env).returncode, 0)
            write_file(os.path.join(d, "vms/101.status"), "status: stopped\n")
            for vmid in ("101", "101", "104"):
                self.assertEqual(self.run_cmd([PROXMOX_SH, "apply", vmid], env).returncode, 0)
            with open(log, encoding="utf-8") as f:
                self.assertEqual(f.read().splitlines(), [want, "qm set 104 --cpu host"])

    def test_safety_refusals_lock_and_preflight_cases(self):
        with tempfile.TemporaryDirectory() as d:
            vms = {102: ("stopped", "cpu: kvm64\ntemplate: 1\n"), 103: ("stopped", "cpu: kvm64\n")}
            env, _, log = make_fixture(d, qm_vms=vms, pct_ids=(200,))
            conf_state = os.path.join(d, "conf-state")
            write_file(env["BOX_CONF"], f"STATE_DIR={conf_state}\n"); env.pop("STATE_DIR", None)
            self.assertIn("LXC container", self.run_cmd([PROXMOX_SH, "plan", "200"], env).stderr)
            self.assertIn("template", self.run_cmd([PROXMOX_SH, "apply", "102"], env).stderr)
            os.makedirs(conf_state, exist_ok=True)
            with open(os.path.join(conf_state, "install.lock"), "w", encoding="utf-8") as lk:
                fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                r = self.run_cmd([PROXMOX_SH, "apply", "103"], env)
            self.assertNotEqual(r.returncode, 0); self.assertIn("install.lock", r.stderr)
            self.assertFalse(os.path.exists(log))
        with tempfile.TemporaryDirectory() as d:
            env, st, _ = make_fixture(d, flags="vmx avx2", virt="lxc")
            self.assertNotEqual(self.run_cmd([PROXMOX_SH, "check", "--mode", "guest"], env).returncode, 0)
            r = self.run_cmd([INSTALL_SH, "--check"], env)
            self.assertNotEqual(r.returncode, 0); self.assertIn("LXC container", r.stderr); self.assertFalse(os.path.exists(st))
            r1 = self.run_cmd([INSTALL_SH, "--check"], make_fixture(d, flags="sse4_2", virt="kvm", kvm_dev=False)[0])
            r2 = self.run_cmd([INSTALL_SH, "--check"], make_fixture(d, flags="vmx sse4_2", virt="kvm")[0])
            self.assertIn("proxmox.sh", r1.stderr); self.assertIn("CPU type to 'host'", r2.stderr)

    def test_pending_after_snapshot_locked_vm_and_vmid_validation(self):
        cfg_snap_pending = (
            "cpu: host\ncores: 4\nmemory: 6144\nostype: l26\n"
            "[snap1]\ncpu: kvm64\n[PENDING]\ncpu: x86-64-v2-AES\n"
        )
        cfg_del_pending = (
            "cpu: host\ncores: 4\nmemory: 6144\nostype: l26\n"
            "[PENDING]\ndelete: cpu\n"
        )
        cfg_locked = "cpu: kvm64\ncores: 4\nmemory: 6144\nostype: l26\nlock: backup\n"
        with tempfile.TemporaryDirectory() as d:
            env, _, log = make_fixture(
                d, nested=("kvm_intel", "Y"),
                qm_vms={
                    110: ("stopped", cfg_snap_pending),
                    111: ("stopped", cfg_locked),
                    112: ("running", cfg_del_pending),
                }
            )
            for vmid in ("110", "112"):
                p_pend = self.run_cmd([PROXMOX_SH, "plan", vmid], env)
                self.assertEqual(p_pend.returncode, 0, p_pend.stderr)
                self.assertIn("pending Proxmox config changes", p_pend.stderr)
                c_pend = self.run_cmd([PROXMOX_SH, "check", "--vmid", vmid], env)
                self.assertNotEqual(c_pend.returncode, 0)
                self.assertIn("pending Proxmox config changes", c_pend.stderr)
                self.assertNotIn("Proxmox VE host is ready", c_pend.stderr)

            p_lock = self.run_cmd([PROXMOX_SH, "plan", "111"], env)
            self.assertEqual(p_lock.returncode, 0, p_lock.stderr)
            self.assertIn("lock: backup", p_lock.stderr)

            a_lock = self.run_cmd([PROXMOX_SH, "apply", "111"], env)
            self.assertNotEqual(a_lock.returncode, 0)
            self.assertIn("lock: backup", a_lock.stderr)
            self.assertFalse(os.path.exists(log))

            for bad_args in (
                ["check", "--vmid="],
                ["check", "--vmid", ""],
                ["plan", "99"],
                ["plan", "1000000000"],
                ["plan", "99999999999999999999999"],
            ):
                res = self.run_cmd([PROXMOX_SH] + bad_args, env)
                self.assertNotEqual(res.returncode, 0, f"expected failure for {bad_args}")


if __name__ == "__main__":
    unittest.main()
