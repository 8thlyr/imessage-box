#!/usr/bin/env python3
"""Behavioral tests for backup.sh and lib/backup.py (Python 3.8+ stdlib)."""
import concurrent.futures, errno, fcntl, hashlib, io, json, multiprocessing, os, select, shlex, shutil, signal, stat, subprocess, sys, tarfile, tempfile, time, unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP = str(ROOT / "backup.sh")
sys.path.insert(0, str(ROOT / "lib"))
import backup as backup_mod


def _state_lock_racer(barrier, state_dir, q, idx, fail):
    barrier.wait()
    try:
        with backup_mod.StateLock(state_dir, mode="restore") as lk:
            time.sleep(0.002)
            if fail:
                raise backup_mod.BackupError("simulated failure")
            os.mkdir(os.path.join(state_dir, "vm"), 0o700)
            lk.mark_committed()
            q.put((idx, "ok", ""))
    except backup_mod.BackupError as exc:
        q.put((idx, "backup_err", str(exc)))
    except Exception as exc:
        q.put((idx, "unhandled", f"{type(exc).__name__}: {exc}"))


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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
    _run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", "base.qcow2", "-F", "qcow2", str(disk)], check=True)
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
    @classmethod
    def setUpClass(cls):
        cls._tpl = Path(tempfile.mkdtemp(prefix="imbox-bak-tpl-"))
        cls.addClassCleanup(shutil.rmtree, cls._tpl, True)
        _mk_fixture(cls._tpl)

    def _fixture(self, root):
        root = Path(root)
        st = root / "state"
        shutil.copytree(self._tpl / "state", st)
        with open(st / "vm/OVMF_VARS.fd", "wb") as f:
            f.write(b"NVHEAD"); f.seek(4 * 1024 * 1024); f.write(b"NVTAIL")
        pwn, conf = root / "pwned", root / "box.conf"
        conf.write_text(f"VM_NAME=test-box\nSTATE_DIR={st}\ntouch {pwn}\n"); conf.chmod(0o640)
        return str(st), str(conf), pwn

    def _env(self, state_dir, box_conf, mock_bin=None):
        env = {**os.environ, "STATE_DIR": str(state_dir), "BOX_CONF": str(box_conf), "VM_NAME": "test-box"}
        if mock_bin:
            env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
        return env

    def test_roundtrip_migration_sparse_perms_and_no_exec(self):
        with tempfile.TemporaryDirectory() as d:
            key, pub = _mk_key(d)
            src = Path(d) / "src"; src.mkdir()
            src_st, src_conf, pwn = self._fixture(src)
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
            conf_text = dst_conf.read_text(encoding="utf-8")
            self.assertIn(f"STATE_DIR={shlex.quote(str(dst_st))}\n", conf_text)
            self.assertNotIn(str(src_st), conf_text)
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
            src_st, src_conf, _ = self._fixture(d)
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
            src_st, src_conf, _ = self._fixture(d)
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
            src_st, src_conf, _ = self._fixture(d)
            arc = Path(d) / "ok.age"
            _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf), check=True)
            bad = Path(d) / "bad.age"; data = bytearray(arc.read_bytes()); data[-10] ^= 0xFF; bad.write_bytes(data)
            t_bad = Path(d) / "t-bad"
            self.assertNotEqual(_run([BACKUP, "restore", str(bad), "-i", key], env=self._env(t_bad, Path(d) / "c1")).returncode, 0)
            self.assertFalse(t_bad.exists())
            wrong = Path(d) / "wrong.key"; _run(["age-keygen", "-o", str(wrong)], check=True)
            wk = Path(d) / "wrong"; wk.mkdir()
            r = _run([BACKUP, "restore", str(arc), "-i", str(wrong)], env=self._env(wk / "st", wk / "c.conf"))
            self.assertEqual(r.returncode, 1)
            self.assertEqual(list(wk.iterdir()), [])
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
    def test_migration_spaces_overlay_blocks_and_zeroed_regions(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key = root / "my age key.txt"
            _run(["age-keygen", "-o", str(key)], check=True)
            src = root / "src box dir"
            src_st, src_conf, _ = self._fixture(src)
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

            arc = root / "archives dir" / "box move 1.tar.age"
            arc.parent.mkdir()
            r1 = _run([BACKUP, "create", str(arc), "-i", str(key)], env=self._env(src_st, src_conf))
            self.assertEqual(r1.returncode, 0, r1.stderr)
            shutil.rmtree(src)

            dst = root / "dest box dir"; dst.mkdir()
            dst_st, dst_conf = dst / "my state", dst / "my box.conf"
            r2 = _run([BACKUP, "restore", str(arc), "-i", str(key)], env=self._env(dst_st, dst_conf))
            self.assertEqual(r2.returncode, 0, r2.stderr)
            sourced = _run(["bash", "-c", '. "$1" && printf "%s" "$STATE_DIR"', "_", str(dst_conf)], check=True)
            self.assertEqual(sourced.stdout, str(dst_st))
            self.assertEqual({p.name: _sha256(p) for p in (dst_st / "secrets").iterdir()}, orig_sec)
            q = _run(["qemu-io", "-r", "-c", "read -P 0x11 0 32k", "-c", "read -P 0xAA 32k 32k",
                      "-c", "read -P 0x00 1M 64k", "-c", "read -P 0xBB 2M 64k", str(dst_st / "vm/disk.qcow2")])
            self.assertEqual(q.returncode, 0, q.stderr)

            # Raw external backing file with spaces in filename must roundtrip cleanly
            raw_src = root / "raw-src"
            r_st, r_conf, _ = self._fixture(raw_src)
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
            src_st, src_conf, _ = self._fixture(root / "src")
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
            c_bin = root / "create-race-bin"; c_bin.mkdir()
            gate = root / "create-race.gate"
            age_gate = c_bin / "age"
            age_gate.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys, time\n"
                "deadline = time.monotonic() + 15.0\n"
                "while not os.path.exists(os.environ['TEST_AGE_GATE']) and time.monotonic() < deadline:\n"
                "    time.sleep(0.01)\n"
                "os.execv(os.environ['TEST_REAL_AGE'], [os.environ['TEST_REAL_AGE']] + sys.argv[1:])\n",
                encoding="utf-8",
            )
            age_gate.chmod(0o755)
            c_env = self._env(src_st, src_conf, mock_bin=c_bin)
            c_env.update({"TEST_REAL_AGE": shutil.which("age"), "TEST_AGE_GATE": str(gate)})
            cprocs = [
                subprocess.Popen(
                    [BACKUP, "create", str(c_dir / f"a{i}.age"), "-r", pub],
                    env=c_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for i in range(4)
            ]
            couts = []
            try:
                deadline = time.monotonic() + 10.0
                while sum(1 for p in cprocs if p.poll() is not None) < 3 and time.monotonic() < deadline:
                    time.sleep(0.01)
                gate.write_text("go\n", encoding="utf-8")
                for p in cprocs:
                    _, err = p.communicate(timeout=10)
                    couts.append((p.returncode, err))
            finally:
                if not gate.exists():
                    gate.write_text("go\n", encoding="utf-8")
                for p in cprocs:
                    if p.poll() is None:
                        p.kill()
                        p.communicate()
                    else:
                        for s in (p.stdout, p.stderr):
                            if s is not None:
                                s.close()
            self.assertEqual(sum(1 for rc, _ in couts if rc == 0), 1)
            self.assertFalse(any("Traceback" in err for _, err in couts))
            self.assertEqual(len(list(c_dir.iterdir())), 1)

    def test_signal_interruption_cleans_up_no_leaked_plaintext_or_stale_lock(self):
        real_age = shutil.which("age")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key, _ = _mk_key(d)
            wrong_key = root / "wrong.key"
            _run(["age-keygen", "-o", str(wrong_key)], check=True)
            src_st, src_conf, _ = self._fixture(root / "src")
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

            # SIGKILL mid-extraction leaves stale lock + staging dir inside state; retry cleans and succeeds.
            kd = root / "r-sigkill"; kd.mkdir()
            kst, kconf = kd / "state", kd / "box.conf"
            kfifo = root / "rf-sigkill"; os.mkfifo(kfifo)
            k_env = self._env(kst, kconf, mock_bin=wrap_bin)
            k_env.update({"TEST_REAL_AGE": real_age, "TEST_AGE_FIFO": str(kfifo), "TEST_STAGE_PARENT": str(kd)})
            kfd = os.open(kfifo, os.O_RDWR | os.O_NONBLOCK)
            try:
                pk = subprocess.Popen(
                    [BACKUP, "restore", str(arc), "-i", key],
                    env=k_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                )
                rdy, _, _ = select.select([kfd], [], [], 5.0)
                self.assertTrue(rdy and os.read(kfd, 64), "restore did not extract secret before SIGKILL")
            finally:
                os.close(kfd)
            os.killpg(pk.pid, signal.SIGKILL)
            pk.communicate(timeout=10)
            self.assertTrue((kst / "install.lock").exists())
            self.assertTrue(any(kst.rglob("guest_ssh_ed25519")))
            self.assertEqual([p.name for p in kd.iterdir()], ["state"])

            retry_k = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(kst, kconf))
            self.assertEqual(retry_k.returncode, 0, retry_k.stderr)
            self.assertTrue((kst / "vm/disk.qcow2").is_file() and kconf.is_file())
            self.assertEqual([p.name for p in kst.iterdir() if p.name.startswith(".")], [])
            self.assertEqual(sorted(p.name for p in kd.iterdir()), ["box.conf", "state"])

    def test_symlinked_and_omitted_box_conf_and_fs_errors(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key, pub = _mk_key(d)
            src_st, src_conf, _ = self._fixture(root / "src")
            real_conf = root / "dotfiles-box.conf"
            real_conf.write_text("VM_NAME=test-box\nRAM_MB=3072\n# symlink-sentinel\n", encoding="utf-8")
            real_conf.chmod(0o640)
            sym_conf = root / "sym-box.conf"
            sym_conf.symlink_to(real_conf)

            sym_arc = root / "sym.age"
            rc = _run([BACKUP, "create", str(sym_arc), "-r", pub], env=self._env(src_st, sym_conf))
            self.assertEqual(rc.returncode, 0, rc.stderr)
            sym_dst = root / "sym-dst"; sym_dst.mkdir()
            rr = _run([BACKUP, "restore", str(sym_arc), "-i", key], env=self._env(sym_dst / "state", sym_dst / "box.conf"))
            self.assertEqual(rr.returncode, 0, rr.stderr)
            restored_conf = sym_dst / "box.conf"
            self.assertTrue(restored_conf.is_file() and not restored_conf.is_symlink())
            self.assertEqual(restored_conf.read_text(encoding="utf-8"), real_conf.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(restored_conf.stat().st_mode), 0o640)

            # Archive without box.conf warns on restore unless --skip-config is given.
            noconf_arc = root / "noconf.age"
            _run([BACKUP, "create", str(noconf_arc), "-r", pub], env=self._env(src_st, root / "missing.conf"), check=True)
            (root / "nc1").mkdir(); (root / "nc2").mkdir()
            nc1 = _run([BACKUP, "restore", str(noconf_arc), "-i", key], env=self._env(root / "nc1/state", root / "nc1/box.conf"))
            self.assertEqual(nc1.returncode, 0, nc1.stderr)
            self.assertIn("WARN:", nc1.stderr)
            self.assertIn("box.conf", nc1.stderr)
            nc2 = _run([BACKUP, "restore", str(noconf_arc), "-i", key, "--skip-config"], env=self._env(root / "nc2/state", root / "nc2/box.conf"))
            self.assertEqual(nc2.returncode, 0, nc2.stderr)
            self.assertNotIn("WARN:", nc2.stderr)

            # Extraction ENOSPC and commit OSError report clear space/filesystem errors without traceback or corrupt.
            fs1 = root / "fs1"; fs1.mkdir()
            buf1 = io.StringIO()
            with mock.patch("os.write", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                 mock.patch.object(sys, "stderr", buf1):
                code = backup_mod.main([
                    "restore", "--state-dir", str(fs1 / "state"), "--box-conf", str(fs1 / "box.conf"),
                    "--vm-name", "test-box", "--identity", key, str(sym_arc),
                ])
            self.assertEqual(code, 1)
            self.assertIn("not enough free space", buf1.getvalue().lower())
            self.assertNotIn("corrupt", buf1.getvalue().lower())
            self.assertNotIn("Traceback", buf1.getvalue())
            self.assertEqual(list(fs1.iterdir()), [])

            fs2 = root / "fs2"; fs2.mkdir()
            buf2 = io.StringIO()
            with mock.patch("shutil.copyfileobj", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                 mock.patch.object(sys, "stderr", buf2):
                code2 = backup_mod.main([
                    "restore", "--state-dir", str(fs2 / "state"), "--box-conf", str(fs2 / "box.conf"),
                    "--vm-name", "test-box", "--identity", key, str(sym_arc),
                ])
            self.assertEqual(code2, 1)
            self.assertIn("not enough free space", buf2.getvalue().lower())
            self.assertNotIn("Traceback", buf2.getvalue())
            self.assertEqual(list(fs2.iterdir()), [])

    def test_restore_clears_mismatched_state_dir_for_default_location(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key, pub = _mk_key(d)
            src = root / "src"; src.mkdir()
            src_st, src_conf, _ = self._fixture(src)
            Path(src_conf).write_text(
                f'VM_NAME=test-box\nexport STATE_DIR=/other/old\nSTATE_DIR="{src_st}" # old host\nBIND_ADDR=127.0.0.1\n',
                encoding="utf-8",
            )
            arc = root / "box.age"
            _run([BACKUP, "create", str(arc), "-r", pub], env=self._env(src_st, src_conf), check=True)
            shutil.rmtree(src)

            def_dir = root / "default-repo"; def_dir.mkdir()
            def_st, def_conf = def_dir / "state", def_dir / "box.conf"
            buf = io.StringIO()
            with mock.patch.object(backup_mod, "_DEFAULT_STATE_DIR", str(def_st)), \
                 mock.patch.object(sys, "stderr", buf):
                code = backup_mod.main([
                    "restore", "--state-dir", str(def_st), "--box-conf", str(def_conf),
                    "--vm-name", "test-box", "--identity", key, str(arc),
                ])
            self.assertEqual(code, 0, buf.getvalue())
            self.assertEqual(def_conf.read_text(encoding="utf-8"), "VM_NAME=test-box\nBIND_ADDR=127.0.0.1\n")
            self.assertNotIn("WARN:", buf.getvalue())

            # Restoring to a custom directory preserves inline comments and updates STATE_DIR.
            cust = root / "custom"; cust.mkdir()
            cust_st, cust_conf = cust / "my state", cust / "box.conf"
            rc = _run([BACKUP, "restore", str(arc), "-i", key], env=self._env(cust_st, cust_conf))
            self.assertEqual(rc.returncode, 0, rc.stderr)
            cust_text = cust_conf.read_text(encoding="utf-8")
            self.assertIn("# old host", cust_text)
            self.assertNotIn(str(src_st), cust_text)
            self.assertNotIn("/other/old", cust_text)
            sourced = _run(["bash", "-c", '. "$1" && printf "%s" "$STATE_DIR"', "_", str(cust_conf)], check=True)
            self.assertEqual(sourced.stdout, str(cust_st))


if __name__ == "__main__":
    unittest.main()
