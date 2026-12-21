#!/usr/bin/env python3
"""Edge-case behavioral tests for ./compat.sh and lib/compat.py (isolated fixtures only)."""
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPAT_SH = os.path.join(REPO, "compat.sh")
sys.path.insert(0, os.path.join(REPO, "lib"))
import compat  # noqa: E402


def _run_cli(*args, env=None):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [COMPAT_SH, *args], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=merged, check=False,
    )


def _write_probe(probe_dir, files):
    os.makedirs(probe_dir, exist_ok=True)
    for name, body in files.items():
        with open(os.path.join(probe_dir, name), "w", encoding="utf-8") as f:
            f.write(body)


class TestCompat(unittest.TestCase):
    def test_seed_validate_help_and_filters(self):
        self.assertEqual(_run_cli("--help").returncode, 0)
        self.assertEqual(_run_cli("validate").returncode, 0)
        res = _run_cli("list", "--vendor", "amd", "--disk-bus", "nvme", "--nested", "true", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = json.loads(res.stdout)
        self.assertTrue(any(r["distro"] == "ubuntu" and r["source"] == "REPORT.md#2026-12-10-run-b" for r in rows))
        self.assertTrue(all(r["cpu_vendor"] == "amd" and r["disk_bus"] == "nvme" and r["nested"] for r in rows))
        smoke = json.loads(_run_cli("list", "--stage", "smoke-test", "-q", "i5-10400", "--json").stdout)
        self.assertTrue(any(r["disk_bus"] == "nvme" and r["stage"] == "smoke-test" for r in smoke))

    def test_validation_rejects_pii_extra_fields_and_bad_types(self):
        with tempfile.TemporaryDirectory() as d:
            base = compat.collect_report("working", stage="complete", disk_bus="nvme", probe_dir=d, report_date="2026-12-10")
            self.assertEqual(compat.validate_report(base), [])
            bad_cases = (
                {"notes": "private"}, {"hostname": "box01"}, {"cpu_model": "Intel 192.168.1.10"},
                {"cpu_model": "Intel /home/alice"}, {"cpu_model": "Intel user@example.com"},
                {"cpu_model": "Intel 550e8400-e29b-41d4-a716-446655440000"},
                {"cpu_model": "Intel C02ABC123456"}, {"cpu_model": "Intel 52-54-00-11-22-33"},
                {"cpu_model": "Intel deadbeef01234567"}, {"status": "failed", "stage": "complete"},
                {"nested": 1}, {"schema_version": True}, {"date": "2026-02-30"}, {"source": "/etc/passwd"},
            )
            for patch in bad_cases:
                self.assertTrue(compat.validate_report(dict(base, **patch)), f"expected fail: {patch}")
            dup = os.path.join(d, "dup.json")
            with open(dup, "w", encoding="utf-8") as f:
                f.write('{"status":"working","status":"failed"}')
            self.assertTrue(compat.load_json_strict(dup)[1])

    def test_collect_sanitization_and_missing_fields(self):
        with tempfile.TemporaryDirectory() as d:
            noisy = os.path.join(d, "noisy")
            _write_probe(noisy, {
                "cpuinfo": "vendor_id : GenuineIntel\nmodel name : Intel(R) Core(TM) i7-10700K CPU @ 3.80GHz /home/bob 10.0.0.5 bob@lan.local C02ZZZ999999\nflags : fpu vmx avx2\n",
                "os-release": 'ID="arch"\n', "meminfo": "MemTotal:       8000000 kB\n",
                "kernel": "6.12.4-custom-myhostname\n", "qemu-version": "QEMU emulator version 9.1.2 (Arch)\n",
                "virt": "none\n",
            })
            rep = compat.collect_report("working", stage="complete", disk_bus="nvme", probe_dir=noisy, report_date="2026-12-20")
            self.assertEqual(
                (rep["cpu_model"], rep["distro_version"], rep["kernel"], rep["qemu_version"], rep["ram_bucket"], rep["nested"]),
                ("Intel Core i7-10700K", "rolling", "6.12.4", "9.1.2", "8-15gb", False),
            )
            empty = os.path.join(d, "empty")
            os.mkdir(empty)
            unk = compat.collect_report("failed", stage="preflight", disk_bus="bad", probe_dir=empty, report_date="2026-12-20")
            self.assertEqual((unk["cpu_model"], unk["ram_bucket"], unk["nested"]), ("unknown", "unknown", None))
            self.assertEqual(compat.validate_report(unk), [])

    def test_cli_opt_in_box_conf_flock_and_import_workflow(self):
        with tempfile.TemporaryDirectory() as d:
            probe, state, reports = os.path.join(d, "probe"), os.path.join(d, "state"), os.path.join(d, "reports")
            conf = os.path.join(d, "box.conf")
            _write_probe(probe, {
                "cpuinfo": "vendor_id: AuthenticAMD\nmodel name: AMD Ryzen 5 5600X\n",
                "os-release": "ID=fedora\nVERSION_ID=41\n", "meminfo": "MemTotal: 16384000 kB\n",
                "kernel": "6.11.5-200.fc41.x86_64\n", "qemu-version": "QEMU emulator version 9.1.0\n", "virt": "kvm\n",
            })
            with open(conf, "w", encoding="utf-8") as f:
                f.write(f"DISK_BUS=sata\nSTATE_DIR={state}\n")
            env = {"BOX_CONF": conf, "COMPAT_REPORTS_DIR": reports}
            self.assertEqual(_run_cli("collect", "--status", "working", "--probe-dir", probe, "--preview", env=env).returncode, 0)
            self.assertFalse(os.path.exists(state))
            self.assertNotEqual(_run_cli("collect", "--status", "working", "--probe-dir", probe, "--write", env=env).returncode, 0)
            self.assertFalse(os.path.exists(state))
            self.assertNotEqual(_run_cli("collect", "--status", "working", "--probe-dir", probe, "--output", os.path.join(reports, "x.json"), "--yes", env=env).returncode, 0)
            os.makedirs(os.path.join(state, "progress"), exist_ok=True)
            with open(os.path.join(state, "progress", "firstboot"), "w", encoding="utf-8"):
                pass
            with open(os.path.join(state, "install.lock"), "w", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertNotEqual(_run_cli("collect", "--status", "working", "--probe-dir", probe, "--write", "--yes", "--date", "2026-12-20", env=env).returncode, 0)
            ok_w = _run_cli("collect", "--status", "working", "--probe-dir", probe, "--write", "--yes", "--date", "2026-12-20", env=env)
            self.assertEqual(ok_w.returncode, 0, ok_w.stderr)
            saved = os.path.join(state, "compat-report.json")
            with open(saved, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual((data["disk_bus"], data["stage"], data["ram_bucket"], data["nested"]), ("sata", "firstboot", "16-31gb", True))
            self.assertEqual(_run_cli("import", saved, "--dir", reports, "--dry-run", env=env).returncode, 0)
            self.assertFalse(os.path.exists(reports) and os.listdir(reports))
            self.assertEqual(_run_cli("import", saved, "--dir", reports, env=env).returncode, 0)
            self.assertEqual(_run_cli("import", saved, "--dir", reports, env=env).returncode, 0)
            self.assertEqual(len(os.listdir(reports)), 1)
            self.assertEqual(_run_cli("validate", reports, env=env).returncode, 0)


if __name__ == "__main__":
    unittest.main()
