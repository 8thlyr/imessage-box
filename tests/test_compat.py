#!/usr/bin/env python3
"""Edge-case behavioral tests for ./compat.sh and lib/compat.py (isolated fixtures only)."""
import contextlib
import fcntl
import io
import json
import multiprocessing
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


def _concurrent_import_worker(barrier, src, reports_dir, queue):
    out, err = io.StringIO(), io.StringIO()
    barrier.wait()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = compat.main(["import", src, "--dir", reports_dir])
    queue.put((rc, out.getvalue().strip(), err.getvalue().strip()))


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
                {"cpu_model": "Intel_192.168.1.50"}, {"cpu_model": "Intel_C02XYZ123456"},
                {"cpu_model": "AMD_52-54-00-11-22-33"}, {"cpu_model": "AMD_deadbeef01234567"},
                {"distro": "box_192.168.1.50"}, {"distro": "box_deadbeef01234567"},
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
                "cpuinfo": "vendor_id : GenuineIntel\nmodel name : Intel(R) Core(TM) i7-10700K CPU @ 3.80GHz /home/bob 10.0.0.5 bob@lan.local C02ZZZ999999 Intel_192.168.1.50 AMD_52-54-00-11-22-33\nflags : fpu vmx avx2\n",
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

    def test_collect_output_safety_state_dir_and_probe_dir_errors(self):
        with tempfile.TemporaryDirectory() as d:
            probe, state, alt_state = os.path.join(d, "probe"), os.path.join(d, "state"), os.path.join(d, "alt_state")
            reports = os.path.join(d, "reports")
            os.makedirs(reports, exist_ok=True)
            _write_probe(probe, {
                "cpuinfo": "vendor_id: AuthenticAMD\nmodel name: AMD Ryzen 7 7840U\n",
                "os-release": "ID=ubuntu\nVERSION_ID=24.04\n",
                "meminfo": "MemTotal: 16384000 kB\n",
                "kernel": "6.8.0-49-generic\n",
                "qemu-version": "QEMU emulator version 8.2.2\n",
                "virt": "none\n",
            })
            env = {"BOX_CONF": os.path.join(d, "box.conf"), "STATE_DIR": state, "COMPAT_REPORTS_DIR": reports}

            # Non-existent --probe-dir must fail cleanly instead of returning all-unknown
            bad_probe = _run_cli("collect", "--status", "working", "--probe-dir", os.path.join(d, "missing"), "--preview", env=env)
            self.assertEqual(bad_probe.returncode, 2)

            # --state-dir override with --write must write into alt_state, not default STATE_DIR
            w_alt = _run_cli(
                "collect", "--status", "working", "--stage", "complete",
                "--probe-dir", probe, "--state-dir", alt_state, "--write", "--yes", "--date", "2026-12-20", env=env,
            )
            self.assertEqual(w_alt.returncode, 0, w_alt.stderr)
            self.assertTrue(os.path.isfile(os.path.join(alt_state, "compat-report.json")))
            self.assertFalse(os.path.exists(state))

            # Symlinked directory into COMPAT_REPORTS_DIR must still be blocked
            sym_reports = os.path.join(d, "sym_reports")
            os.symlink(reports, sym_reports)
            r_bypass = _run_cli(
                "collect", "--status", "working", "--stage", "complete",
                "--probe-dir", probe, "--output", os.path.join(sym_reports, "bypass.json"), "--yes", "--date", "2026-12-20", env=env,
            )
            self.assertEqual(r_bypass.returncode, 2)
            self.assertEqual(os.listdir(reports), [])

            # Invalid --output targets: '-', empty, directory, trailing slash, symlink
            sym_out = os.path.join(d, "link.json")
            os.symlink(os.path.join(d, "target.json"), sym_out)
            for bad_out in ("-", "", d, os.path.join(d, "trail.json/"), sym_out):
                r_bad = _run_cli(
                    "collect", "--status", "working", "--stage", "complete",
                    "--probe-dir", probe, "--output", bad_out, "--yes", "--date", "2026-12-20", env=env,
                )
                self.assertEqual(r_bad.returncode, 2, bad_out)
            self.assertFalse(os.path.exists(os.path.join(REPO, "-")))

    def test_fifo_rejection_portability_and_concurrent_import(self):
        with tempfile.TemporaryDirectory() as d:
            reports = os.path.join(d, "reports")
            probe = os.path.join(d, "probe")
            _write_probe(probe, {"cpuinfo": "vendor_id: GenuineIntel\nmodel name: Intel Core i5-12400\n"})
            rep = compat.collect_report("working", stage="complete", disk_bus="nvme", probe_dir=probe, report_date="2026-12-20")
            src = os.path.join(d, "rep.json")
            with open(src, "w", encoding="utf-8") as f:
                f.write(compat.format_report_json(rep))

            # FIFO must fail immediately rather than hanging
            fifo = os.path.join(d, "pipe.json")
            os.mkfifo(fifo)
            r_fifo = subprocess.run(
                [COMPAT_SH, "validate", fifo], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, check=False,
            )
            self.assertNotEqual(r_fifo.returncode, 0)
            self.assertIn("regular file", r_fifo.stderr)

            # Same file passed twice validates OK; two distinct duplicate files still fail
            self.assertEqual(_run_cli("validate", src, src).returncode, 0)
            src_dup = os.path.join(d, "rep_copy.json")
            with open(src_dup, "w", encoding="utf-8") as f:
                f.write(compat.format_report_json(rep))
            self.assertNotEqual(_run_cli("validate", src, src_dup).returncode, 0)

            # Symlinked compat.sh and --help with broken BOX_CONF
            bad_conf = os.path.join(d, "broken.conf")
            with open(bad_conf, "w", encoding="utf-8") as f:
                f.write("if then fi ((\n")
            self.assertEqual(_run_cli("--help", env={"BOX_CONF": bad_conf}).returncode, 0)
            link_dir = os.path.join(d, "bin")
            os.mkdir(link_dir)
            sym_compat = os.path.join(link_dir, "my-compat")
            os.symlink(COMPAT_SH, sym_compat)
            r_sym = subprocess.run(
                [sym_compat, "validate", src], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            self.assertEqual(r_sym.returncode, 0, r_sym.stderr)

            # 8-process synchronized concurrent import of the same report: 1 Imported, 7 skipped, no lock files left
            mp = multiprocessing.get_context("fork")
            barrier = mp.Barrier(8)
            q = mp.Queue()
            procs = [mp.Process(target=_concurrent_import_worker, args=(barrier, src, reports, q)) for _ in range(8)]
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=10)
                self.assertEqual(p.exitcode, 0)
            results = [q.get() for _ in range(8)]
            self.assertTrue(all(rc == 0 and not err for rc, _, err in results), results)
            self.assertEqual(sum(1 for _, out, _ in results if out.startswith("Imported ")), 1, results)
            self.assertEqual(sum(1 for _, out, _ in results if "Already present" in out), 7, results)
            files = os.listdir(reports)
            self.assertEqual(len(files), 1, files)
            self.assertEqual(_run_cli("validate", reports).returncode, 0)


if __name__ == "__main__":
    unittest.main()
