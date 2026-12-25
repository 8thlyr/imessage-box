#!/usr/bin/env python3
"""Behavioral tests for backup.sh and lib/backup.py (Python 3.8+ stdlib)."""
import fcntl, hashlib, io, json, os, shutil, stat, subprocess, sys, tarfile, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP = str(ROOT / "backup.sh")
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
            self.assertEqual({p.name: _sha256(p) for p in (dst_st / "secrets").iterdir()}, orig_sec)
            q = _run(["qemu-io", "-r", "-c", "read -P 0x11 0 32k", "-c", "read -P 0xAA 32k 32k",
                      "-c", "read -P 0x00 1M 64k", "-c", "read -P 0xBB 2M 64k", str(dst_st / "vm/disk.qcow2")])
            self.assertEqual(q.returncode, 0, q.stderr)


if __name__ == "__main__":
    unittest.main()
