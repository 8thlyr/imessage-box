#!/usr/bin/env python3
"""Behavioral tests for backup.sh and lib/backup.py (Python 3.8+ stdlib)."""
import concurrent.futures, fcntl, hashlib, io, json, multiprocessing, os, select, shutil, signal, stat, subprocess, sys, tarfile, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP = str(ROOT / "backup.sh")
sys.path.insert(0, str(ROOT / "lib"))
import backup as backup_mod


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _state_lock_racer(barrier, state_dir, q, idx, fail):
    barrier.wait()
    try:
        with backup_mod.StateLock(state_dir, mode="restore") as lk:
            time.sleep(0.002)
            if fail:
                raise backup_mod.BackupError("simulated failure")
            lk.mark_committed()
            q.put((idx, "ok", ""))
    except backup_mod.BackupError as exc:
        q.put((idx, "backup_err", str(exc)))
    except Exception as exc:
        q.put((idx, "unhandled", f"{type(exc).__name__}: {exc}"))


def _run(cmd, env=None, **kw):
    return subprocess.run(cmd, env=env, capture_output=True, text=True, **kw)

def _mk_key(d):
    key = Path(d) / "age.key"
    r = _run(["age-keygen", "-o", str(key)], check=True)
    pub = next(l.split(": ", 1)[1].strip() for l in (r.stdout + r.stderr).splitlines() if "public key:" in l.lower())
    return str(key), pub

def _mk_fixture(root):
    root = Path(root)
    st, vmd, sec, prog = root / "state", root / "state/vm", root / "state/secrets", root / "state/progress"
    for p in (vmd, sec, prog):
        p.mkdir(parents=True, mode=0o700)
    base, disk, oc = vmd / "base.qcow2", vmd / "disk.qcow2", vmd / "opencore-run.qcow2"
    _run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "1M"], check=True); base.chmod(0o444)
    _run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(disk)], check=True)
    _run(["qemu-img", "create", "-q", "-f", "qcow2", str(oc), "1M"], check=True); oc.chmod(0o600)
    (vmd / "OVMF_CODE_4M.fd").write_bytes(b"OVMF_CODE")
    with open(vmd / "OVMF_VARS.fd", "wb") as f:
        f.write(b"NVHEAD"); f.seek(4 * 1024 * 1024); f.write(b"NVTAIL")
    for fn, val in [("osk", "ourhardwork"), ("boot-mode", "run\n"), ("serial.log", "ignore")]:
        (vmd / fn).write_text(val)
    for k, v in {"smbios-model": "iMacPro1,1", "smbios-serial": "C02TEST00001", "smbios-mlb": "C0200000000000001",
                 "smbios-uuid": "11111111-2222-3333-4444-555555555555", "smbios-rom-mac": "52:54:00:aa:bb:cc",
                 "guest_ssh_ed25519": "PRIVATE-SSH-KEY-DATA", "bluebubbles-password": "bb-secret-pw"}.items():
        p = sec / k; p.write_text(v + "\n"); p.chmod(0o600)
    (prog / "firstboot").write_text("2026-01-01T00:00:00Z\n")
    pwn, conf = root / "pwned", root / "box.conf"
    conf.write_text(f"VM_NAME=test-box\nSTATE_DIR={st}\ntouch {pwn}\n"); conf.chmod(0o640)
    return str(st), str(conf), pwn


@unittest.skipUnless(shutil.which("age") and shutil.which("qemu-img"), "age and qemu-img required")
class TestBackup(unittest.TestCase):
    def _env(self, state_dir, box_conf, mock_bin=None):
        env = {**os.environ, "STATE_DIR": str(state_dir), "BOX_CONF": str(box_conf), "VM_NAME": "test-box"}
        if mock_bin:
            env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
        return env

    def test_roundtrip_migration_sparse_perms_and_no_exec(self):
        with tempfile.TemporaryDirectory() as d:
            key, pub = _mk_key(d)
            src = Path(d) / "src"; src.mkdir()
            src_st, src_conf, pwn = _mk_fixture(src)
            arc = Path(d) / "box.age"
            r = _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(stat.S_IMODE(arc.stat().st_mode), 0o600)
            raw = arc.read_bytes()
            self.assertTrue(raw.startswith(b"age-encryption.org/") and b"PRIVATE-SSH-KEY-DATA" not in raw)
            self.assertLess(len(raw), 1024 * 1024)
            self.assertNotEqual(_run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf)).returncode, 0)
            shutil.rmtree(src)
            dst = Path(d) / "dst"; dst.mkdir()
            dst_st, dst_conf = dst / "state", dst / "box.conf"
            r2 = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(dst_st, dst_conf))
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertFalse(pwn.exists())
            self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (
                dst_st / "vm/base.qcow2", dst_st / "secrets", dst_st / "secrets/guest_ssh_ed25519", dst_conf)],
                [0o444, 0o700, 0o600, 0o640])
            self.assertFalse((dst_st / "vm/serial.log").exists())
            nv = (dst_st / "vm/OVMF_VARS.fd").stat()
            self.assertEqual(nv.st_size, 4 * 1024 * 1024 + 6); self.assertLess(nv.st_blocks * 512, 512 * 1024)
            chain = json.loads(_run(["qemu-img", "info", "--output=json", "--backing-chain", str(dst_st / "vm/disk.qcow2")], check=True).stdout)
            self.assertEqual((chain[0]["backing-filename"], len(chain)), ("base.qcow2", 2))

    def test_refuses_active_service_running_pid_and_install_lock(self):
        with tempfile.TemporaryDirectory() as d:
            key, pub = _mk_key(d)
            src_st, src_conf, _ = _mk_fixture(d)
            mbin = Path(d) / "bin"; mbin.mkdir()
            sc = mbin / "systemctl"; sc.write_text("#!/usr/bin/env bash\nexit 0\n"); sc.chmod(0o755)
            arc = Path(d) / "b.age"
            self.assertNotEqual(_run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf, mbin)).returncode, 0)
            with subprocess.Popen(["bash", "-c", "read -r _", "-name", "test-box"], stdin=subprocess.PIPE) as vm:
                pidf = Path(src_st) / "vm/qemu.pid"; pidf.write_text(str(vm.pid))
                self.assertNotEqual(_run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf)).returncode, 0)
                vm.terminate(); vm.wait()
            pidf.unlink()
            with open(Path(src_st) / "install.lock", "w") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertNotEqual(_run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf)).returncode, 0)
            _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf), check=True)
            dst_st = Path(d) / "locked-dst"; dst_st.mkdir()
            with open(dst_st / "install.lock", "w") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertNotEqual(_run([BACKUP, "restore", str(arc), "-i", key], env=self._env(dst_st, Path(d) / "c")).returncode, 0)

    def test_create_refuses_matching_vm_inside_state_lock(self):
        with tempfile.TemporaryDirectory() as d:
            key, pub = _mk_key(d)
            src_st, src_conf, _ = _mk_fixture(d)
            arc = Path(d) / "box.age"
            py = [sys.executable, str(ROOT / "lib/backup.py"), "create",
                  "--state-dir", src_st, "--box-conf", src_conf, "--vm-name", "test-box",
                  "--recipient", pub, str(arc)]
            with subprocess.Popen(["bash", "-c", "read -r _", "-name", "test-box"],
                                  stdin=subprocess.PIPE) as vm:
                (Path(src_st) / "vm/qemu.pid").write_text(str(vm.pid), encoding="utf-8")
                r = _run(py)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("still running", r.stderr)
                self.assertFalse(arc.exists())
                vm.terminate(); vm.wait()
            with subprocess.Popen(["bash", "-c", "read -r _", "-name", "other-box"],
                                  stdin=subprocess.PIPE) as vm:
                (Path(src_st) / "vm/qemu.pid").write_text(str(vm.pid), encoding="utf-8")
                r = _run(py)
                self.assertEqual(r.returncode, 0, r.stderr)
                vm.terminate(); vm.wait()

    def test_refuses_corruption_nonempty_target_and_unsafe_entries(self):
        with tempfile.TemporaryDirectory() as d:
            key, pub = _mk_key(d)
            src_st, src_conf, _ = _mk_fixture(d)
            arc = Path(d) / "ok.age"
            _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf), check=True)
            bad = Path(d) / "bad.age"; data = bytearray(arc.read_bytes()); data[-10] ^= 0xFF; bad.write_bytes(data)
            t_bad = Path(d) / "t-bad"
            self.assertNotEqual(_run([BACKUP, "restore", str(bad), "-i", key], env=self._env(t_bad, Path(d) / "c1")).returncode, 0)
            self.assertFalse(t_bad.exists())
            nonempty = Path(d) / "nonempty"; nonempty.mkdir(); (nonempty / "keep").write_text("x")
            self.assertNotEqual(_run([BACKUP, "restore", str(arc), "-i", key], env=self._env(nonempty, Path(d) / "c2")).returncode, 0)
            self.assertEqual([p.name for p in nonempty.iterdir()], ["keep"])
            exist_conf = Path(d) / "exist.conf"; exist_conf.write_text("KEEP=1\n")
            t_conf = Path(d) / "t-conf"
            self.assertNotEqual(_run([BACKUP, "restore", str(arc), "-i", key], env=self._env(t_conf, exist_conf)).returncode, 0)
            self.assertFalse(t_conf.exists())
            sym = tarfile.TarInfo("secrets/link"); sym.type = tarfile.SYMTYPE; sym.linkname = "/etc/passwd"
            for item in (tarfile.TarInfo("../escape"), sym):
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tf:
                    tf.addfile(item, io.BytesIO(b""))
                unsafe = Path(d) / "unsafe.age"
                subprocess.run(["age", "--encrypt", "-r", pub, "-o", str(unsafe)], input=buf.getvalue(), check=True)
                t_u = Path(d) / "t-unsafe"
                self.assertNotEqual(_run([BACKUP, "restore", str(unsafe), "-i", key], env=self._env(t_u, Path(d) / "cu")).returncode, 0)
                self.assertFalse(t_u.exists())

    @unittest.skipUnless(shutil.which("qemu-io"), "qemu-io required")
    def test_migration_spaces_overlay_blocks_and_raw_backing_with_spaces(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key = root / "my age key.txt"
            _run(["age-keygen", "-o", str(key)], check=True)
            src = root / "src box dir"
            src_st, src_conf, _ = _mk_fixture(src)
            src_st_p = Path(src_st)
            # Rebuild base + overlay with real data blocks (base, overwritten, overlay-only, zeroed)
            base, disk = src_st_p / "vm/base.qcow2", src_st_p / "vm/disk.qcow2"
            base.chmod(0o644); base.unlink(); disk.unlink()
            _run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "4M"], check=True)
            _run(["qemu-io", "-c", "write -P 0x11 0 64k", "-c", "write -P 0x22 1M 64k", str(base)], check=True)
            base.chmod(0o444)
            _run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(disk)], check=True)
            _run(["qemu-io", "-c", "write -P 0xAA 32k 32k", "-c", "write -P 0xBB 2M 64k",
                  "-c", "write -z 1M 64k", str(disk)], check=True)
            orig_sec = {p.name: _sha256(p) for p in (src_st_p / "secrets").iterdir()}
            Path(src_conf).write_text(f'VM_NAME="test-box"\nSTATE_DIR="{src_st}"\n')

            arc1 = root / "archives dir" / "box move 1.tar.age"
            arc1.parent.mkdir()
            r1 = _run([BACKUP, "create", str(arc1), "-i", str(key)], env=self._env(src_st, src_conf))
            self.assertEqual(r1.returncode, 0, r1.stderr)
            shutil.rmtree(src)

            dst1 = root / "dest box dir"
            dst1.mkdir()
            dst1_st, dst1_conf = dst1 / "my state", dst1 / "my box.conf"
            r2 = _run([BACKUP, "restore", str(arc1), "-i", str(key)], env=self._env(dst1_st, dst1_conf))
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual({p.name: _sha256(p) for p in (dst1_st / "secrets").iterdir()}, orig_sec)
            q1 = _run(["qemu-io", "-r", "-c", "read -P 0x11 0 32k", "-c", "read -P 0xAA 32k 32k",
                       "-c", "read -P 0x00 1M 64k", "-c", "read -P 0xBB 2M 64k", str(dst1_st / "vm/disk.qcow2")])
            self.assertEqual(q1.returncode, 0, q1.stderr)

            # Mutate restored overlay and repeat migration to a 3rd path with spaces
            _run(["qemu-io", "-c", "write -P 0xCC 512k 64k", str(dst1_st / "vm/disk.qcow2")], check=True)
            dst1_conf.write_text(f'VM_NAME="test-box"\nSTATE_DIR="{dst1_st}"\n')
            arc2 = root / "archives dir" / "box move 2.tar.age"
            _run([BACKUP, "create", str(arc2), "-i", str(key)], env=self._env(dst1_st, dst1_conf), check=True)
            shutil.rmtree(dst1)
            dst2 = root / "third box dir"; dst2.mkdir()
            dst2_st, dst2_conf = dst2 / "state 3", dst2 / "conf 3.conf"
            r3 = _run([BACKUP, "restore", str(arc2), "-i", str(key)], env=self._env(dst2_st, dst2_conf))
            self.assertEqual(r3.returncode, 0, r3.stderr)
            q2 = _run(["qemu-io", "-r", "-c", "read -P 0x11 0 32k", "-c", "read -P 0xAA 32k 32k",
                       "-c", "read -P 0xCC 512k 64k", "-c", "read -P 0xBB 2M 64k", str(dst2_st / "vm/disk.qcow2")])
            self.assertEqual(q2.returncode, 0, q2.stderr)

            # Raw external backing file with spaces in filename must roundtrip cleanly
            raw_src = root / "raw-src"
            r_st, r_conf, _ = _mk_fixture(raw_src)
            r_st_p = Path(r_st)
            (r_st_p / "vm/base.qcow2").chmod(0o644); (r_st_p / "vm/base.qcow2").unlink()
            (r_st_p / "vm/disk.qcow2").unlink()
            ext = raw_src / "ext backing dir"; ext.mkdir()
            raw_base = ext / "my base image.raw"
            _run(["qemu-img", "create", "-q", "-f", "raw", str(raw_base), "2M"], check=True)
            _run(["qemu-io", "-f", "raw", "-c", "write -P 0x77 0 64k", str(raw_base)], check=True)
            _run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(raw_base), "-F", "raw",
                  str(r_st_p / "vm/disk.qcow2")], check=True)
            _run(["qemu-io", "-c", "write -P 0x88 64k 64k", str(r_st_p / "vm/disk.qcow2")], check=True)
            Path(r_conf).write_text(f'VM_NAME="test-box"\nSTATE_DIR="{r_st}"\n')
            raw_arc = root / "raw.tar.age"
            _run([BACKUP, "create", str(raw_arc), "-i", str(key)], env=self._env(r_st, r_conf), check=True)
            shutil.rmtree(raw_src)
            raw_dst = root / "raw-dst"
            rr = _run([BACKUP, "restore", str(raw_arc), "-i", str(key)], env=self._env(raw_dst, root / "raw.conf"))
            self.assertEqual(rr.returncode, 0, rr.stderr)
            self.assertTrue((raw_dst / "vm/backing-1.raw").is_file())
            qr = _run(["qemu-io", "-r", "-c", "read -P 0x77 0 64k", "-c", "read -P 0x88 64k 64k",
                       str(raw_dst / "vm/disk.qcow2")])
            self.assertEqual(qr.returncode, 0, qr.stderr)

    def test_broken_pipe_stdout_and_readonly_dir_errors(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key, _ = _mk_key(d)
            src_st, src_conf, _ = _mk_fixture(root / "src")
            arc = root / "bp.age"
            r1 = subprocess.run(
                f'set -o pipefail; "{BACKUP}" create "{arc}" -i "{key}" | head -c 0',
                shell=True, executable="/bin/bash",
                env=self._env(src_st, src_conf), capture_output=True, text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertNotIn("BrokenPipeError", r1.stderr)
            self.assertTrue(arc.is_file())

            dst_st, dst_conf = root / "bp-dst", root / "bp.conf"
            r2 = subprocess.run(
                f'set -o pipefail; "{BACKUP}" restore "{arc}" -i "{key}" | head -c 0',
                shell=True, executable="/bin/bash",
                env=self._env(dst_st, dst_conf), capture_output=True, text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertNotIn("BrokenPipeError", r2.stderr)
            self.assertTrue((dst_st / "vm/disk.qcow2").is_file())

            # Read-only output / target parent / config parent fail with BackupError, not traceback
            ro_out = root / "ro-out"; ro_out.mkdir(mode=0o500)
            ro_st = root / "ro-st"; ro_st.mkdir(mode=0o500)
            ro_cfg = root / "ro-cfg"; ro_cfg.mkdir(mode=0o500)
            try:
                rc1 = _run([BACKUP, "create", str(ro_out / "x.age"), "-i", key], env=self._env(src_st, src_conf))
                self.assertEqual(rc1.returncode, 1)
                self.assertNotIn("Traceback", rc1.stderr)
                rc2 = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(ro_st / "state", root / "c2.conf"))
                self.assertEqual(rc2.returncode, 1)
                self.assertNotIn("Traceback", rc2.stderr)
                rc3 = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(root / "st3", ro_cfg / "box.conf"))
                self.assertEqual(rc3.returncode, 1)
                self.assertNotIn("Traceback", rc3.stderr)
                self.assertFalse((root / "st3").exists())
            finally:
                for p in (ro_out, ro_st, ro_cfg):
                    p.chmod(0o700)

    def test_concurrent_restore_race_no_unhandled_errors(self):
        ctx = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # Synchronized StateLock race on nonexistent STATE_DIR (success and failure paths)
            for fail in (False, True):
                for rnd in range(2):
                    st = root / f"sl-{fail}-{rnd}" / "state"
                    st.parent.mkdir()
                    barrier = ctx.Barrier(4)
                    q = ctx.Queue()
                    procs = [ctx.Process(target=_state_lock_racer, args=(barrier, str(st), q, i, fail)) for i in range(4)]
                    for p in procs:
                        p.start()
                    for p in procs:
                        p.join(timeout=10)
                    res = [q.get() for _ in range(4)]
                    unhandled = [m for _, s, m in res if s == "unhandled"]
                    self.assertEqual(unhandled, [], f"unhandled errors in race: {unhandled}")
                    wins = sum(1 for _, s, _ in res if s == "ok")
                    self.assertEqual(wins, 0 if fail else 1)
                    if fail:
                        self.assertFalse((st / "install.lock").exists())

            # End-to-end competing CLI restores to same target + competing creates on same state dir
            key, pub = _mk_key(d)
            src_st, src_conf, _ = _mk_fixture(root / "src")
            arc = root / "box.age"
            _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf), check=True)
            race_dir = root / "cli-race"; race_dir.mkdir()
            target = race_dir / "state"
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                res = list(ex.map(
                    lambda i: _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(target, race_dir / f"c{i}.conf")),
                    range(4),
                ))
            self.assertEqual(sum(1 for r in res if r.returncode == 0), 1)
            self.assertFalse(any("Traceback" in r.stderr for r in res))
            self.assertEqual([p.name for p in race_dir.iterdir() if p.name.startswith(".imessage-box-")], [])

            c_dir = root / "create-race"; c_dir.mkdir()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                cres = list(ex.map(
                    lambda i: _run([BACKUP, "create", str(c_dir / f"a{i}.age"), "-r", pub], env=self._env(src_st, src_conf)),
                    range(4),
                ))
            self.assertEqual(sum(1 for r in cres if r.returncode == 0), 1)
            self.assertFalse(any("Traceback" in r.stderr for r in cres))
            self.assertEqual(len(list(c_dir.iterdir())), 1)

    def test_signal_interruption_cleans_up_no_leaked_plaintext_or_stale_lock(self):
        real_age = shutil.which("age")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key, _ = _mk_key(d)
            wrong_key = root / "wrong.key"
            _run(["age-keygen", "-o", str(wrong_key)], check=True)
            src_st, src_conf, _ = _mk_fixture(root / "src")
            arc = root / "box.age"
            _run([BACKUP, "create", str(arc), "-i", key], env=self._env(src_st, src_conf), check=True)

            # Wrong key leaves no state dir, staging dir, or stale lock
            wk_dir = root / "wk"; wk_dir.mkdir()
            rwk = _run([BACKUP, "restore", str(arc), "-i", str(wrong_key)], env=self._env(wk_dir / "st", wk_dir / "c.conf"))
            self.assertEqual(rwk.returncode, 1)
            self.assertEqual(list(wk_dir.iterdir()), [])

            # Deterministic wrapper around real age that signals a FIFO mid-stream and pauses for cancellation.
            wrap_bin = root / "wrap-bin"; wrap_bin.mkdir()
            age_wrap = wrap_bin / "age"
            age_wrap.write_text(
                "#!/usr/bin/env python3\n"
                "import os, pathlib, signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
                "real_age, fifo = os.environ['TEST_REAL_AGE'], os.environ['TEST_AGE_FIFO']\n"
                "if '--encrypt' in sys.argv:\n"
                "    with open(fifo, 'wb') as f: f.write(b'1\\n')\n"
                "    signal.pause()\n"
                "elif '--decrypt' in sys.argv:\n"
                "    res = subprocess.run([real_age] + sys.argv[1:], capture_output=True)\n"
                "    if res.returncode != 0:\n"
                "        sys.stderr.buffer.write(res.stderr); sys.exit(res.returncode)\n"
                "    stage_parent = pathlib.Path(os.environ['TEST_STAGE_PARENT'])\n"
                "    data = res.stdout\n"
                "    # Stream all but the final 4KB so backup.py extracts secrets and blocks mid-read on vm/.\n"
                "    limit = max(0, len(data) - 4096)\n"
                "    for pos in range(0, limit, 4096):\n"
                "        sys.stdout.buffer.write(data[pos:min(pos + 4096, limit)])\n"
                "        sys.stdout.buffer.flush()\n"
                "    deadline = time.monotonic() + 5.0\n"
                "    while not any(stage_parent.rglob('guest_ssh_ed25519')) and time.monotonic() < deadline:\n"
                "        time.sleep(0.005)\n"
                "    with open(fifo, 'wb') as f: f.write(b'1\\n')\n"
                "    signal.pause()\n"
                "else:\n"
                "    os.execv(real_age, [real_age] + sys.argv[1:])\n",
                encoding="utf-8",
            )
            age_wrap.chmod(0o755)

            for mode, sig, exp_rc in [("kill_pid", signal.SIGTERM, 143), ("killpg", signal.SIGTERM, 143), ("killpg", signal.SIGINT, 130)]:
                # Interrupt create mid-stream
                od = root / f"c-{mode}-{sig.value}"; od.mkdir()
                td = root / f"ct-{mode}-{sig.value}"; td.mkdir()
                cfifo = root / f"cf-{mode}-{sig.value}"; os.mkfifo(cfifo)
                c_env = self._env(src_st, src_conf, mock_bin=wrap_bin)
                c_env.update({"TMPDIR": str(td), "TEST_REAL_AGE": real_age, "TEST_AGE_FIFO": str(cfifo)})
                cfd = os.open(cfifo, os.O_RDWR | os.O_NONBLOCK)
                try:
                    p = subprocess.Popen(
                        [BACKUP, "create", str(od / "out.age"), "-i", key],
                        env=c_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                    )
                    rdy, _, _ = select.select([cfd], [], [], 5.0)
                    self.assertTrue(rdy and os.read(cfd, 64), f"create did not reach age ({mode}, {sig})")
                finally:
                    os.close(cfd)
                self.assertTrue(any(x.name.startswith(".backup.") for x in od.iterdir()))
                (os.kill if mode == "kill_pid" else os.killpg)(p.pid, sig)
                _, err = p.communicate(timeout=10)
                self.assertEqual(p.returncode, exp_rc, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(list(od.iterdir()), [])
                self.assertEqual(list(td.iterdir()), [])
                with self.assertRaises(ProcessLookupError):
                    os.killpg(p.pid, 0)

                # Interrupt restore mid-stream: must leave no staging plaintext, no stale lock, and retry must succeed
                rd = root / f"r-{mode}-{sig.value}"; rd.mkdir()
                rst, rconf = rd / "state", rd / "box.conf"
                rfifo = root / f"rf-{mode}-{sig.value}"; os.mkfifo(rfifo)
                r_env = self._env(rst, rconf, mock_bin=wrap_bin)
                r_env.update({"TEST_REAL_AGE": real_age, "TEST_AGE_FIFO": str(rfifo), "TEST_STAGE_PARENT": str(rd)})
                rfd = os.open(rfifo, os.O_RDWR | os.O_NONBLOCK)
                try:
                    p2 = subprocess.Popen(
                        [BACKUP, "restore", str(arc), "-i", key],
                        env=r_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                    )
                    rdy, _, _ = select.select([rfd], [], [], 5.0)
                    self.assertTrue(rdy and os.read(rfd, 64), f"restore did not extract secret ({mode}, {sig})")
                finally:
                    os.close(rfd)
                self.assertTrue(any(rd.rglob("guest_ssh_ed25519")), "expected plaintext secret in stage before signal")
                (os.kill if mode == "kill_pid" else os.killpg)(p2.pid, sig)
                _, err2 = p2.communicate(timeout=10)
                self.assertEqual(p2.returncode, exp_rc, err2)
                self.assertNotIn("Traceback", err2)
                self.assertEqual(list(rd.iterdir()), [])
                with self.assertRaises(ProcessLookupError):
                    os.killpg(p2.pid, 0)

                retry = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(rst, rconf))
                self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_swallowed_finalizer_interrupt_still_cancels_cleanly(self):
        """A signal delivered inside a __del__ finalizer must not be swallowed into a commit or exit 1."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key, pub = _mk_key(d)
            src_st, src_conf, _ = _mk_fixture(root / "src")
            arc = root / "box.age"
            _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf), check=True)

            # 1. Restore: fire SIGINT deterministically inside a __del__ finalizer while extracting secrets.
            rd = root / "fin-restore"; rd.mkdir()
            rst, rconf = rd / "state", rd / "box.conf"
            restore_driver = (
                "import os, signal, sys\n"
                f"sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
                "import backup\n"
                "orig_write = backup._write_sparse_member\n"
                "fired = False\n"
                "class _FinalizerSignal:\n"
                "    def __del__(self):\n"
                "        os.kill(os.getpid(), signal.SIGINT)\n"
                "def wrapped_write(stream, dst_path, *a, **kw):\n"
                "    global fired\n"
                "    res = orig_write(stream, dst_path, *a, **kw)\n"
                "    if not fired and os.path.basename(dst_path) == 'guest_ssh_ed25519':\n"
                "        fired = True\n"
                "        obj = _FinalizerSignal()\n"
                "        del obj\n"
                "    return res\n"
                "backup._write_sparse_member = wrapped_write\n"
                f"sys.exit(backup.main(['restore', '--state-dir', {str(rst)!r}, '--box-conf', {str(rconf)!r}, '--identity', {key!r}, {str(arc)!r}]))\n"
            )
            r_res = _run([sys.executable, "-W", "default", "-c", restore_driver], env=self._env(rst, rconf))
            self.assertEqual(r_res.returncode, 130, r_res.stderr)
            self.assertIn("interrupted (signal 2)", r_res.stderr)
            self.assertNotIn("Traceback", r_res.stderr)
            self.assertNotIn("Exception ignored", r_res.stderr)
            self.assertEqual(list(rd.iterdir()), [])
            # Retry after cancelled restore must succeed cleanly.
            retry = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(rst, rconf))
            self.assertEqual(retry.returncode, 0, retry.stderr)

            # 2. Create: fire SIGTERM deterministically inside a __del__ finalizer during hashing.
            od = root / "fin-create"; od.mkdir()
            td = root / "fin-tmp"; td.mkdir()
            out_arc = od / "out.age"
            create_driver = (
                "import os, signal, sys\n"
                f"sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
                "import backup\n"
                "orig_sha = backup._sha256_file\n"
                "fired = False\n"
                "class _FinalizerSignal:\n"
                "    def __del__(self):\n"
                "        os.kill(os.getpid(), signal.SIGTERM)\n"
                "def wrapped_sha(path):\n"
                "    global fired\n"
                "    res = orig_sha(path)\n"
                "    if not fired:\n"
                "        fired = True\n"
                "        obj = _FinalizerSignal()\n"
                "        del obj\n"
                "    return res\n"
                "backup._sha256_file = wrapped_sha\n"
                f"sys.exit(backup.main(['create', '--state-dir', {src_st!r}, '--box-conf', {src_conf!r}, '--vm-name', 'test-box', '--recipient', {pub!r}, {str(out_arc)!r}]))\n"
            )
            c_env = self._env(src_st, src_conf); c_env["TMPDIR"] = str(td)
            c_res = _run([sys.executable, "-W", "default", "-c", create_driver], env=c_env)
            self.assertEqual(c_res.returncode, 143, c_res.stderr)
            self.assertIn("interrupted (signal 15)", c_res.stderr)
            self.assertNotIn("Traceback", c_res.stderr)
            self.assertNotIn("Exception ignored", c_res.stderr)
            self.assertEqual(list(od.iterdir()), [])
            self.assertEqual(list(td.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
