#!/usr/bin/env python3
"""Encrypted host-migration backup and restore for imessage-box (Python 3.8+ stdlib)."""
import argparse
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

FORMAT_NAME = "imessage-box-backup"
FORMAT_VERSION = 1
CHUNK_SIZE = 65536
ZERO_CHUNK = b"\x00" * CHUNK_SIZE
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_TRAILING_BYTES = 1024 * 1024

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ALLOWED_TOP_DIRS = frozenset(("vm", "secrets", "progress", "config"))
RESTORE_STAGE_PREFIX = ".imessage-box-restore."

VM_REQUIRED_FILES = (
    "vm/disk.qcow2",
    "vm/OVMF_CODE_4M.fd",
    "vm/OVMF_VARS.fd",
    "vm/osk",
    "vm/opencore-run.qcow2",
)
VM_OPTIONAL_FILES = (
    "vm/base.qcow2",
    "vm/OVMF_VARS.base.fd",
    "vm/opencore-install.qcow2",
    "vm/opencore-recovery.qcow2",
    "vm/config-run.plist",
    "vm/config-install.plist",
    "vm/config-recovery.plist",
    "vm/boot-mode",
)
VM_DISALLOWED_NAMES = frozenset((
    "qemu.pid",
    "qmp.sock",
    "qmp-tools.sock",
    "serial.log",
))
SECRETS_REQUIRED_FILES = (
    "secrets/smbios-model",
    "secrets/smbios-serial",
    "secrets/smbios-mlb",
    "secrets/smbios-uuid",
    "secrets/smbios-rom-mac",
)
ALLOWED_BACKING_FORMATS = frozenset(("qcow2", "raw"))


class BackupError(Exception):
    pass


class _RestoreFsError(BackupError):
    """Filesystem I/O error on the restore target (distinct from archive corruption)."""


def _fs_error(action, path, exc, cls=BackupError):
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return cls("not enough free space while %s (%s): %s" % (action, path, exc.strerror or exc))
    return cls("filesystem error while %s (%s): %s" % (action, path, exc))


class _Interrupted(BaseException):
    def __init__(self, signum):
        self.signum = signum
        super().__init__("interrupted by signal %d" % signum)


_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
_pending = None
_interrupted_sig = None


def _interrupt(signum, _frame):
    global _interrupted_sig
    if _pending is not None:
        _pending.append(signum)
        return
    if _interrupted_sig is None:
        _interrupted_sig = signum
    # A second signal must not interrupt cleanup.
    for sig in _SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise _Interrupted(_interrupted_sig)


def _check_interrupted():
    if _interrupted_sig is not None:
        raise _Interrupted(_interrupted_sig)


def _make_unraisablehook(orig_hook):
    def _hook(unraisable):
        global _interrupted_sig
        if unraisable.exc_type is _Interrupted and isinstance(unraisable.exc_value, _Interrupted):
            if _interrupted_sig is None:
                _interrupted_sig = unraisable.exc_value.signum
            return
        if orig_hook is not None:
            orig_hook(unraisable)

    return _hook


@contextmanager
def _acquiring():
    """Don't cancel between creating a resource and recording how to clean it up."""
    global _pending
    pending = _pending = []
    try:
        yield
    finally:
        _pending = None
        if pending:
            _interrupt(pending[0], None)


def _terminate_proc(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _print_stdout(msg):
    try:
        print(msg, flush=True)
    except BrokenPipeError:
        # Redirect stdout to devnull so Python's shutdown flush does not print
        # "Exception ignored while flushing sys.stdout" and exit 120.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except OSError:
            pass


def _rmtree_force(path):
    if not path or not os.path.lexists(path):
        return

    def _onerr(func, p, _exc):
        try:
            parent = os.path.dirname(p)
            if parent and os.path.isdir(parent):
                os.chmod(parent, os.stat(parent).st_mode | 0o700)
            if not os.path.islink(p):
                os.chmod(p, os.stat(p).st_mode | 0o700)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_onerr)


def _atomic_place_no_overwrite(src, dst):
    """Move src to dst without overwriting an existing dst."""
    try:
        os.link(src, dst)
    except FileExistsError:
        raise BackupError("refusing to overwrite existing file: %s" % dst)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV):
            raise
        if os.path.lexists(dst):
            raise BackupError("refusing to overwrite existing file: %s" % dst)
        if exc.errno == errno.EXDEV:
            try:
                shutil.copy2(src, dst)
            except BaseException:
                try:
                    os.unlink(dst)
                except OSError:
                    pass
                raise
        else:
            os.rename(src, dst)
            return
    os.unlink(src)


class StateLock:
    """Serialize with install.sh via flock on $STATE_DIR/install.lock."""

    def __init__(self, state_dir, mode):
        self.state_dir = os.path.abspath(state_dir)
        self.mode = mode
        self.lock_path = os.path.join(self.state_dir, "install.lock")
        self.fd = None
        self.created_state_dir = False
        self.created_lock = False
        self.committed = False
        self.disk_fd = None

    def _acquire_fd(self, create, excl=False):
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        if create:
            flags |= os.O_CREAT
            if excl:
                flags |= os.O_EXCL
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except FileExistsError:
            if excl:
                raise
            raise BackupError("cannot open lock file %s" % self.lock_path)
        except FileNotFoundError:
            if not create:
                raise BackupError(
                    "another install or backup operation is in progress (lock: %s)" % self.lock_path
                )
            raise BackupError("cannot open lock file %s: not found" % self.lock_path)
        except OSError as exc:
            raise BackupError("cannot open lock file %s: %s" % (self.lock_path, exc))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise BackupError(
                "another install or backup operation is in progress (lock: %s)" % self.lock_path
            )
        except OSError as exc:
            os.close(fd)
            raise BackupError("cannot lock %s: %s" % (self.lock_path, exc))
        try:
            fd_st = os.fstat(fd)
            path_st = os.lstat(self.lock_path)
        except OSError:
            os.close(fd)
            raise BackupError(
                "another install or backup operation is in progress (lock: %s)" % self.lock_path
            )
        if fd_st.st_ino != path_st.st_ino or fd_st.st_dev != path_st.st_dev:
            os.close(fd)
            raise BackupError(
                "another install or backup operation is in progress (lock: %s)" % self.lock_path
            )
        self.fd = fd

    def _create_locked_restore_lock(self):
        """Create and lock install.lock atomically so it is never visible unlocked."""
        parent = os.path.dirname(self.state_dir) or "."
        tmp_lock = None
        fd = None
        try:
            fd, tmp_lock = tempfile.mkstemp(prefix=".imessage-box-lock.", dir=parent)
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.link(tmp_lock, self.lock_path)
            self.fd = fd
            self.created_lock = True
            fd = None
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise BackupError(
                    "another install or backup operation is in progress (lock: %s)" % self.lock_path
                )
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EXDEV, errno.EOPNOTSUPP):
                raise BackupError("cannot create lock file %s: %s" % (self.lock_path, exc))
            # Fallback when parent is read-only or link across mountpoint is unsupported.
            try:
                self._acquire_fd(create=True, excl=True)
                self.created_lock = True
                return True
            except FileExistsError:
                return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_lock and os.path.lexists(tmp_lock):
                try:
                    os.unlink(tmp_lock)
                except OSError:
                    pass

    def _cleanup_uncommitted(self):
        if self.created_lock:
            try:
                os.unlink(self.lock_path)
            except OSError:
                pass
            self.created_lock = False
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.created_state_dir:
            try:
                os.rmdir(self.state_dir)
            except OSError:
                pass
            self.created_state_dir = False

    def __enter__(self):
        stale_stages = self._enter_maintenance()
        try:
            try:
                self.disk_fd = os.open(self.state_dir, os.O_DIRECTORY | os.O_RDONLY)
            except OSError as exc:
                raise _fs_error("opening state directory", self.state_dir, exc)
            try:
                fcntl.flock(self.disk_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BackupError("VM startup or disk maintenance in progress")
            except OSError as exc:
                raise _fs_error("locking state directory", self.state_dir, exc)
            if self.mode == "restore":
                # Holding both install.lock and state_dir flocks on a target confirmed to
                # contain no real state: claim stale lock cleanup and purge crashed staging dirs.
                self.created_lock = True
                for stale in stale_stages:
                    _rmtree_force(stale)
                    if os.path.lexists(stale):
                        raise BackupError("cannot remove stale staging directory: %s" % stale)
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def _enter_maintenance(self):
        if self.mode == "create":
            if not os.path.isdir(self.state_dir) or os.path.islink(self.state_dir):
                raise BackupError("state directory does not exist: %s" % self.state_dir)
            self._acquire_fd(create=True)
            return []

        # restore mode: create target dir or validate existing dir, then atomically claim install.lock
        try:
            try:
                os.mkdir(self.state_dir, 0o700)
                self.created_state_dir = True
            except FileExistsError:
                if os.path.islink(self.state_dir) or not os.path.isdir(self.state_dir):
                    raise BackupError("restore target is not a directory: %s" % self.state_dir)
            except FileNotFoundError:
                parent = os.path.dirname(self.state_dir)
                raise BackupError("parent directory for STATE_DIR does not exist: %s" % parent)
            except OSError as exc:
                raise _fs_error("creating restore target", self.state_dir, exc)

            if not self._create_locked_restore_lock():
                # install.lock already exists: acquire non-blocking to reject an active
                # operation while allowing recovery after a SIGKILL/OOM crash.
                self._acquire_fd(create=False)

            # Re-check after acquiring lock so pre-existing non-empty dirs are rejected.
            # Stale restore staging dirs are allowed only when no other state exists.
            try:
                entries = os.listdir(self.state_dir)
            except OSError as exc:
                raise _fs_error("inspecting restore target", self.state_dir, exc)

            stale_stages = []
            others = []
            for name in entries:
                if name == "install.lock":
                    continue
                full = os.path.join(self.state_dir, name)
                if name.startswith(RESTORE_STAGE_PREFIX) and os.path.isdir(full) and not os.path.islink(full):
                    stale_stages.append(full)
                else:
                    others.append(name)
            if others:
                raise BackupError("restore target is not empty: %s" % self.state_dir)
            return stale_stages
        except BaseException:
            self._cleanup_uncommitted()
            raise

    def mark_committed(self):
        self.committed = True

    def __exit__(self, exc_type, exc, tb):
        if self.disk_fd is not None:
            os.close(self.disk_fd)
            self.disk_fd = None
        if self.mode == "restore" and not self.committed:
            self._cleanup_uncommitted()
            return False

        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        return False


def _check_vm_not_running(state_dir, vm_name):
    """Refuse while this box's qemu is alive, called after StateLock holds the state-dir flock."""
    if not vm_name:
        return
    pidfile = os.path.join(state_dir, "vm", "qemu.pid")
    try:
        with open(pidfile, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return
    if pid <= 0:
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    except PermissionError:
        pass
    except OSError:
        return
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            parts = f.read().split(b"\0")
    except OSError:
        return
    name_b = vm_name.encode("utf-8", errors="replace")
    for i in range(len(parts) - 1):
        if parts[i] == b"-name" and parts[i + 1] == name_b:
            raise BackupError("%s is still running (pid %d); stop it first (./vm.sh stop)" % (vm_name, pid))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            _check_interrupted()
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _run_qemu_img(args, desc):
    res = subprocess.run(["qemu-img"] + args, capture_output=True, text=True)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout or "").strip()
        raise BackupError("%s failed: %s" % (desc, msg or ("exit %d" % res.returncode)))
    return res.stdout


def _qemu_info(path, backing_chain=False):
    args = ["info", "--output=json"]
    if backing_chain:
        args.append("--backing-chain")
    args.append(path)
    out = _run_qemu_img(args, "qemu-img info %s" % os.path.basename(path))
    try:
        return json.loads(out)
    except ValueError as exc:
        raise BackupError("invalid qemu-img JSON for %s: %s" % (path, exc))


def _qemu_check(path):
    _run_qemu_img(["check", "-q", path], "qemu-img check %s" % os.path.basename(path))


def _is_safe_leaf_name(name):
    return (
        bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
        and bool(SAFE_NAME_RE.match(name))
    )


def _is_subpath(path, parent):
    path_r = os.path.realpath(path)
    parent_r = os.path.realpath(parent)
    return path_r == parent_r or path_r.startswith(parent_r + os.sep)


def _check_regular_file(path, label):
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise BackupError("missing %s (%s): %s" % (label, path, exc))
    if not stat.S_ISREG(st.st_mode):
        raise BackupError("%s must be a regular file: %s" % (label, path))
    if st.st_mode & 0o7000:
        raise BackupError("%s has special permission bits set: %s" % (label, path))
    return st


def _collect_create_sources(state_dir, box_conf):
    vmd = os.path.join(state_dir, "vm")
    secrets_dir = os.path.join(state_dir, "secrets")
    progress_dir = os.path.join(state_dir, "progress")

    if not os.path.isdir(vmd) or os.path.islink(vmd):
        raise BackupError("missing VM directory: %s" % vmd)
    if not os.path.isdir(secrets_dir) or os.path.islink(secrets_dir):
        raise BackupError("missing secrets directory: %s" % secrets_dir)

    sources = {}  # archive_path -> abs_source_path
    dirs = {}     # archive_dir -> mode (int)
    backing_chain = []

    dirs["vm"] = stat.S_IMODE(os.lstat(vmd).st_mode) & 0o777
    dirs["secrets"] = 0o700

    # Required VM files
    for ap in VM_REQUIRED_FILES:
        src = os.path.join(state_dir, ap)
        _check_regular_file(src, ap)
        sources[ap] = os.path.abspath(src)

    # Optional allowlisted VM files
    for ap in VM_OPTIONAL_FILES:
        src = os.path.join(state_dir, ap)
        if os.path.lexists(src):
            _check_regular_file(src, ap)
            sources[ap] = os.path.abspath(src)

    # Inspect disk.qcow2 + full backing chain (including external or absolute backing paths)
    disk_path = sources["vm/disk.qcow2"]
    chain = _qemu_info(disk_path, backing_chain=True)
    if not isinstance(chain, list) or not chain:
        raise BackupError("unexpected qemu-img backing-chain output for disk.qcow2")

    real_to_archive = {os.path.realpath(v): k for k, v in sources.items()}
    vmd_real = os.path.realpath(vmd)
    chain_archive_paths = []
    for idx, entry in enumerate(chain):
        fn = entry.get("filename")
        if not fn:
            raise BackupError("missing filename in backing chain entry %d" % idx)
        real_fn = os.path.realpath(fn)
        _check_regular_file(real_fn, "disk backing file")
        fmt = entry.get("format")
        if idx == 0:
            ap = "vm/disk.qcow2"
        elif real_fn in real_to_archive:
            ap = real_to_archive[real_fn]
        else:
            base = os.path.basename(real_fn)
            if not _is_safe_leaf_name(base) or base in VM_DISALLOWED_NAMES:
                ext = ".raw" if fmt == "raw" else ".qcow2"
                base = "backing-%d%s" % (idx, ext)
            ap = "vm/%s" % base
            if os.path.dirname(real_fn) != vmd_real or ap in sources:
                if ap in sources:
                    ap = "vm/backing-%d-%s" % (idx, base)
            sources[ap] = real_fn
            real_to_archive[real_fn] = ap
        chain_archive_paths.append(ap)

        if fmt == "qcow2":
            _qemu_check(real_fn)

    for idx in range(len(chain) - 1):
        child_entry = chain[idx]
        backing_entry = chain[idx + 1]
        bfmt = child_entry.get("backing-filename-format") or backing_entry.get("format") or "qcow2"
        if bfmt not in ALLOWED_BACKING_FORMATS:
            raise BackupError("unsupported backing format %r for %s" % (bfmt, chain_archive_paths[idx]))
        backing_chain.append({
            "child": chain_archive_paths[idx],
            "backing": chain_archive_paths[idx + 1],
            "backing_format": bfmt,
        })

    # Check OpenCore qcow2 images too
    for ap, src in list(sources.items()):
        if ap.startswith("vm/opencore-") and ap.endswith(".qcow2"):
            _qemu_check(src)

    # Secrets: require SMBIOS identity files and archive all regular files in secrets/
    for ap in SECRETS_REQUIRED_FILES:
        src = os.path.join(state_dir, ap)
        _check_regular_file(src, ap)
    for name in sorted(os.listdir(secrets_dir)):
        if not _is_safe_leaf_name(name):
            raise BackupError("unsafe filename in secrets/: %r" % name)
        src = os.path.join(secrets_dir, name)
        _check_regular_file(src, "secrets/%s" % name)
        sources["secrets/%s" % name] = os.path.abspath(src)

    # Progress markers (optional)
    if os.path.isdir(progress_dir) and not os.path.islink(progress_dir):
        prog_files = sorted(os.listdir(progress_dir))
        if prog_files:
            dirs["progress"] = stat.S_IMODE(os.lstat(progress_dir).st_mode) & 0o777
            for name in prog_files:
                if not _is_safe_leaf_name(name):
                    raise BackupError("unsafe filename in progress/: %r" % name)
                src = os.path.join(progress_dir, name)
                _check_regular_file(src, "progress/%s" % name)
                sources["progress/%s" % name] = os.path.abspath(src)

    # Config: archive $BOX_CONF if it exists as a regular file or symlink to one (ignore /dev/null etc.)
    archived_box_conf = None
    if box_conf and os.path.lexists(box_conf):
        try:
            st = os.stat(box_conf)
        except FileNotFoundError:
            raise BackupError("BOX_CONF is a broken symlink: %s" % box_conf)
        except OSError as exc:
            raise BackupError("cannot stat BOX_CONF (%s): %s" % (box_conf, exc))
        if stat.S_ISREG(st.st_mode):
            if st.st_mode & 0o7000:
                raise BackupError("BOX_CONF has special permission bits set: %s" % box_conf)
            dirs["config"] = 0o700
            sources["config/box.conf"] = os.path.realpath(box_conf)
            archived_box_conf = os.path.abspath(box_conf)

    return dirs, sources, backing_chain, archived_box_conf


def _validate_age_file_arg(path, flag):
    if path == "-":
        raise BackupError("%s cannot be '-' (stdin is used for the archive stream)" % flag)
    if not os.path.isfile(path) or not os.access(path, os.R_OK):
        raise BackupError("cannot read %s file: %s" % (flag, path))


def create_backup(state_dir, box_conf, vm_name, out_file, recipients, recipients_files, identities, passphrase):
    os.umask(0o077)
    if not out_file or out_file == "-":
        raise BackupError("backup FILE must be a filesystem path")
    out_abs = os.path.abspath(out_file)
    out_dir = os.path.dirname(out_abs)
    if not os.path.isdir(out_dir):
        raise BackupError("output directory does not exist: %s" % out_dir)
    if os.path.lexists(out_abs):
        raise BackupError("refusing to overwrite existing backup file: %s" % out_abs)
    if _is_subpath(out_abs, state_dir):
        raise BackupError("backup FILE cannot be inside STATE_DIR: %s" % out_abs)

    if passphrase and (recipients or recipients_files or identities):
        raise BackupError("--passphrase cannot be combined with --recipient, --recipients-file, or --identity")
    if not (passphrase or recipients or recipients_files or identities):
        raise BackupError(
            "specify encryption key(s) with -r/--recipient, -R/--recipients-file, -i/--identity, or -p/--passphrase"
        )
    for rf in recipients_files:
        _validate_age_file_arg(rf, "--recipients-file")
    for idf in identities:
        _validate_age_file_arg(idf, "--identity")

    age_cmd = ["age", "--encrypt"]
    if passphrase:
        age_cmd.append("--passphrase")
    for r in recipients:
        age_cmd.extend(["-r", r])
    for rf in recipients_files:
        age_cmd.extend(["-R", rf])
    for idf in identities:
        age_cmd.extend(["-i", idf])

    with StateLock(state_dir, mode="create"):
        _check_vm_not_running(state_dir, vm_name)
        dirs, sources, backing_chain, archived_box_conf = _collect_create_sources(state_dir, box_conf)

        files_meta = {}
        for ap in sorted(sources):
            src = sources[ap]
            st = os.lstat(src)
            files_meta[ap] = {
                "size": st.st_size,
                "mode": stat.S_IMODE(st.st_mode) & 0o777,
                "sha256": _sha256_file(src),
            }

        manifest = {
            "format": FORMAT_NAME,
            "version": FORMAT_VERSION,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "vm_name": vm_name,
            "source_state_dir": os.path.abspath(state_dir),
            "source_box_conf": archived_box_conf,
            "dirs": dirs,
            "files": files_meta,
            "backing_chain": backing_chain,
        }

        stage = None
        tmp_out = None
        tar_proc = None
        age_proc = None
        t = None
        try:
            with _acquiring():
                stage = tempfile.mkdtemp(prefix=".imessage-box-backup-stage.")
            # Stage contains ONLY manifest.json, file list, empty dirs, and symlinks (no cleartext data copies).
            manifest_path = os.path.join(stage, "manifest.json")
            with open(manifest_path, "wb") as f:
                f.write((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            os.chmod(manifest_path, 0o600)

            tar_entries = ["manifest.json"]
            for d in sorted(dirs):
                dp = os.path.join(stage, d)
                os.mkdir(dp, 0o700)
                os.chmod(dp, dirs[d])
                tar_entries.append(d)
                for ap in sorted(sources):
                    if ap.startswith(d + "/"):
                        os.symlink(sources[ap], os.path.join(stage, ap))
                        tar_entries.append(ap)

            list_path = os.path.join(stage, ".files.list")
            with open(list_path, "wb") as f:
                f.write(b"\x00".join(e.encode("utf-8") for e in tar_entries) + b"\x00")

            tar_cmd = [
                "tar",
                "--format=posix",
                "--sparse",
                "--numeric-owner",
                "-h",
                "-cf",
                "-",
                "-C",
                stage,
                "--no-recursion",
                "--null",
                "-T",
                list_path,
            ]
            with _acquiring():
                try:
                    fd, tmp_out = tempfile.mkstemp(prefix=".backup.", suffix=".age.tmp", dir=out_dir)
                except OSError as exc:
                    raise BackupError("cannot create temporary backup file in %s: %s" % (out_dir, exc))
                # Write directly to the open file. A late-starting age process must
                # never recreate an archive path that cancellation just removed.
                with os.fdopen(fd, "wb") as output:
                    tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    age_proc = subprocess.Popen(
                        age_cmd, stdin=tar_proc.stdout, stdout=output, stderr=subprocess.PIPE
                    )
                    tar_proc.stdout.close()

            tar_err_chunks = []

            def _drain_tar_err():
                while True:
                    chunk = tar_proc.stderr.read(4096)
                    if not chunk:
                        break
                    tar_err_chunks.append(chunk)

            t = threading.Thread(target=_drain_tar_err, daemon=True)
            t.start()
            _, age_err = age_proc.communicate()
            tar_rc = tar_proc.wait()
            t.join(timeout=5)
            tar_proc.stderr.close()
            _check_interrupted()

            if age_proc.returncode != 0:
                err = (age_err or b"").decode("utf-8", errors="replace").strip()
                raise BackupError("age encryption failed (exit %d): %s" % (age_proc.returncode, err))
            if tar_rc != 0:
                err = b"".join(tar_err_chunks).decode("utf-8", errors="replace").strip()
                raise BackupError("tar failed (exit %d): %s" % (tar_rc, err))

            _check_interrupted()
            os.chmod(tmp_out, 0o600)
            _atomic_place_no_overwrite(tmp_out, out_abs)
            tmp_out = None
        finally:
            _terminate_proc(age_proc)
            _terminate_proc(tar_proc)
            if t is not None and t.ident is not None:
                try:
                    t.join(timeout=2)
                except RuntimeError:
                    pass
            for proc in (tar_proc, age_proc):
                if proc is not None:
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
            _rmtree_force(stage)
            if tmp_out and os.path.lexists(tmp_out):
                try:
                    os.unlink(tmp_out)
                except OSError:
                    pass

    _print_stdout("backup created: %s (%d files)" % (out_abs, len(files_meta)))


def _validate_archive_member(member):
    raw_name = member.name
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise BackupError("unsafe archive entry name: %r" % raw_name)
    if raw_name.startswith("/"):
        raise BackupError("unsafe absolute archive entry: %r" % raw_name)

    is_dir = member.isdir()
    is_reg = member.isreg()
    if not (is_dir or is_reg):
        raise BackupError("unsafe archive entry type (%r) for %r" % (member.type, raw_name))

    if member.mode & 0o7000:
        raise BackupError("unsafe special mode bits (%o) on %r" % (member.mode, raw_name))
    if member.size < 0:
        raise BackupError("invalid negative size on %r" % raw_name)

    clean = raw_name.rstrip("/") if is_dir else raw_name
    if not clean or posixpath.normpath(clean) != clean:
        raise BackupError("unsafe non-canonical archive entry: %r" % raw_name)
    parts = clean.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise BackupError("unsafe path component in archive entry: %r" % raw_name)

    if is_dir:
        if len(parts) != 1 or parts[0] not in ALLOWED_TOP_DIRS:
            raise BackupError("unexpected directory in archive: %r" % raw_name)
        return clean, True

    # Regular file
    if clean == "manifest.json":
        if member.size > MAX_MANIFEST_BYTES:
            raise BackupError("manifest.json exceeds size limit")
        return clean, False
    if len(parts) != 2:
        raise BackupError("unexpected archive entry depth: %r" % raw_name)
    top, leaf = parts
    if top not in ALLOWED_TOP_DIRS:
        raise BackupError("unexpected archive top-level directory: %r" % raw_name)
    if not _is_safe_leaf_name(leaf):
        raise BackupError("unsafe archive filename: %r" % raw_name)
    if top == "config" and leaf != "box.conf":
        raise BackupError("unexpected file in config/: %r" % raw_name)
    if top == "vm" and leaf in VM_DISALLOWED_NAMES:
        raise BackupError("disallowed runtime file in vm/: %r" % raw_name)
    return clean, False


def _write_sparse_member(src_stream, dst_path, expected_size, mode, mtime):
    h = hashlib.sha256()
    total = 0
    trailing_zero = False
    try:
        fd = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise _fs_error("creating extracted file", dst_path, exc, cls=_RestoreFsError)
    closed = False
    try:
        while True:
            _check_interrupted()
            chunk = src_stream.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            n = len(chunk)
            total += n
            is_zero = (chunk == ZERO_CHUNK) if n == CHUNK_SIZE else (chunk == b"\x00" * n)
            try:
                if is_zero:
                    os.lseek(fd, n, os.SEEK_CUR)
                    trailing_zero = True
                else:
                    view = memoryview(chunk)
                    written = 0
                    while written < n:
                        written += os.write(fd, view[written:])
                    trailing_zero = False
            except OSError as exc:
                raise _fs_error("writing extracted file", dst_path, exc, cls=_RestoreFsError)
        if trailing_zero or total == 0:
            try:
                os.ftruncate(fd, total)
            except OSError as exc:
                raise _fs_error("sizing extracted file", dst_path, exc, cls=_RestoreFsError)
        if total != expected_size:
            raise BackupError("truncated entry %s (got %d, expected %d)" % (dst_path, total, expected_size))
        try:
            os.fchmod(fd, mode)
            os.close(fd)
            closed = True
        except OSError as exc:
            raise _fs_error("finalizing extracted file", dst_path, exc, cls=_RestoreFsError)
    finally:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        os.utime(dst_path, (mtime, mtime))
    except OSError:
        pass
    return total, h.hexdigest()


def _maybe_btrfs_nodatacow(path):
    try:
        res = subprocess.run(["stat", "-f", "-c", "%T", path], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip() == "btrfs":
            subprocess.run(["chattr", "+C", path], capture_output=True)
    except OSError:
        pass


def _validate_and_rebase_disks(stage, manifest, extracted_files):
    stage_vm = os.path.join(stage, "vm")
    stage_vm_real = os.path.realpath(stage_vm)
    chain_spec = manifest.get("backing_chain", [])
    if not isinstance(chain_spec, list):
        raise BackupError("invalid manifest backing_chain")

    declared_backing = {}
    declared_raw_backings = set()
    for link in chain_spec:
        if not isinstance(link, dict):
            raise BackupError("invalid backing_chain entry in manifest")
        child = link.get("child")
        backing = link.get("backing")
        bfmt = link.get("backing_format")
        if (
            not isinstance(child, str)
            or not isinstance(backing, str)
            or not child.startswith("vm/")
            or not backing.startswith("vm/")
            or child not in extracted_files
            or backing not in extracted_files
            or child == backing
            or bfmt not in ALLOWED_BACKING_FORMATS
        ):
            raise BackupError("invalid backing_chain reference in manifest: %r" % (link,))
        declared_backing[child] = (os.path.basename(backing), bfmt)
        if bfmt == "raw":
            declared_raw_backings.add(backing)

    # Rebase any declared backing paths to relative filenames within vm/
    for child, (rel_backing, bfmt) in declared_backing.items():
        child_path = os.path.join(stage, child)
        info = _qemu_info(child_path, backing_chain=False)
        if info.get("format") != "qcow2":
            raise BackupError("%s is not a valid qcow2 image" % child)
        cur_backing = info.get("backing-filename")
        cur_fmt = info.get("backing-filename-format")
        if cur_backing != rel_backing or cur_fmt != bfmt:
            orig_mode = extracted_files[child]["mode"]
            if not (orig_mode & 0o200):
                os.chmod(child_path, orig_mode | 0o200)
            try:
                _run_qemu_img(
                    ["rebase", "-u", "-b", rel_backing, "-F", bfmt, child_path],
                    "qemu-img rebase %s" % child,
                )
            finally:
                os.chmod(child_path, orig_mode)

    # Security audit EVERY qcow2 image in stage/vm so no undeclared or escaping backing file exists
    for ap in sorted(extracted_files):
        if not (ap.startswith("vm/") and ap.endswith(".qcow2")):
            continue
        if ap in declared_raw_backings:
            continue
        p = os.path.join(stage, ap)
        info = _qemu_info(p, backing_chain=False)
        if info.get("format") != "qcow2":
            raise BackupError("%s is not a valid qcow2 image" % ap)
        bf = info.get("backing-filename")
        if bf is not None:
            if ap not in declared_backing:
                raise BackupError("unsafe undeclared qcow2 backing file on %s: %r" % (ap, bf))
            expected_rel, _ = declared_backing[ap]
            if bf != expected_rel or "/" in bf or "\\" in bf or bf in (".", ".."):
                raise BackupError("unsafe qcow2 backing path on %s: %r" % (ap, bf))
            target = os.path.join(stage_vm, bf)
            if not os.path.isfile(target) or os.path.dirname(os.path.realpath(target)) != stage_vm_real:
                raise BackupError("qcow2 backing file escapes vm/: %r" % bf)

    # Verify full backing chain of disk.qcow2 stays inside stage/vm and passes qemu-img check
    disk_path = os.path.join(stage_vm, "disk.qcow2")
    resolved = _qemu_info(disk_path, backing_chain=True)
    if not isinstance(resolved, list) or not resolved:
        raise BackupError("failed to resolve disk.qcow2 backing chain")
    for entry in resolved:
        fn = entry.get("filename")
        if not fn or os.path.dirname(os.path.realpath(fn)) != stage_vm_real:
            raise BackupError("resolved backing file escapes staging vm/: %r" % fn)
        if entry.get("format") == "qcow2":
            _qemu_check(fn)

    for ap in sorted(extracted_files):
        if ap.startswith("vm/opencore-") and ap.endswith(".qcow2"):
            _qemu_check(os.path.join(stage, ap))


_STATE_DIR_ASSIGN_RE = re.compile(r"^([ \t]*(?:export[ \t]+)?)STATE_DIR=(.*)$")
_DEFAULT_STATE_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state"))


def _same_path(a, b):
    aa, ba = os.path.abspath(a), os.path.abspath(b)
    return aa == ba or os.path.realpath(aa) == os.path.realpath(ba)


def _parse_shell_word(s):
    """Parse one bash assignment RHS word. Returns (value, rest) or None if malformed."""
    out = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in (" ", "\t", ";", "&", "|"):
            break
        if ch == "'":
            end = s.find("'", i + 1)
            if end < 0:
                return None
            out.append(s[i + 1:end])
            i = end + 1
        elif ch == '"':
            i += 1
            while i < n and s[i] != '"':
                if s[i] == "\\" and i + 1 < n and s[i + 1] in ('"', "\\", "$", "`"):
                    out.append(s[i + 1])
                    i += 2
                else:
                    out.append(s[i])
                    i += 1
            if i >= n:
                return None
            i += 1
        elif ch == "\\":
            if i + 1 < n:
                out.append(s[i + 1])
                i += 2
            else:
                return None
        else:
            out.append(ch)
            i += 1
    return "".join(out), s[i:]


def _matches_state_dir(cfg_state, state_abs, default_state):
    if cfg_state in ("", "$BOX_DIR/state", "${BOX_DIR}/state"):
        return _same_path(default_state, state_abs)
    if "$" in cfg_state or "`" in cfg_state:
        return False
    if cfg_state.startswith("~"):
        expanded = os.path.expanduser(cfg_state)
        if expanded.startswith("~"):
            return False
        return _same_path(expanded, state_abs)
    if not os.path.isabs(cfg_state):
        return False
    return _same_path(cfg_state, state_abs)


def _rewrite_restored_box_conf(staged_conf, state_abs):
    """Rewrite or clear mismatched STATE_DIR assignments in staged box.conf (never execute it)."""
    with open(staged_conf, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8", errors="surrogateescape")
    is_default = _same_path(state_abs, _DEFAULT_STATE_DIR)
    quoted_state = shlex.quote(state_abs)

    out_lines = []
    changed = False
    last_old = None
    has_unrewritten = False

    for raw_line in text.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            body, eol = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, eol = raw_line[:-1], "\n"
        else:
            body, eol = raw_line, ""

        m = _STATE_DIR_ASSIGN_RE.match(body)
        if not m:
            out_lines.append(raw_line)
            continue

        prefix, rhs = m.group(1), m.group(2)
        parsed = _parse_shell_word(rhs)
        if parsed is None:
            has_unrewritten = True
            out_lines.append(raw_line)
            continue

        cfg_state, rest = parsed
        rest_stripped = rest.lstrip()
        if rest_stripped and not rest_stripped.startswith("#"):
            has_unrewritten = True
            out_lines.append(raw_line)
            continue

        if _matches_state_dir(cfg_state, state_abs, _DEFAULT_STATE_DIR):
            out_lines.append(raw_line)
            continue

        changed = True
        last_old = cfg_state
        if not is_default:
            comment = rest if rest_stripped.startswith("#") else ""
            out_lines.append("%sSTATE_DIR=%s%s%s" % (prefix, quoted_state, comment, eol))

    if not changed:
        return None, None, has_unrewritten

    action = ("cleared" if is_default else "rewritten", last_old)
    return "".join(out_lines).encode("utf-8", errors="surrogateescape"), action, has_unrewritten


def _check_restored_box_conf_hints(box_conf_path, state_dir, state_dir_action=None, has_unrewritten_state_dir=False):
    """Report STATE_DIR adjustments and check restored box.conf (plain text, never executed) for migration hints."""
    if state_dir_action:
        action, old_val = state_dir_action
        if action == "cleared":
            print(
                "NOTE: cleared mismatched STATE_DIR=%s in restored %s (using default %s)"
                % (old_val, box_conf_path, state_dir),
                file=sys.stderr,
            )
        elif action == "rewritten":
            print(
                "NOTE: updated STATE_DIR in restored %s to %s (was %s)"
                % (box_conf_path, state_dir, old_val or "empty"),
                file=sys.stderr,
            )
    if has_unrewritten_state_dir:
        print(
            "WARN: restored %s has a STATE_DIR line that could not be updated automatically (restored to %s); review before starting"
            % (box_conf_path, state_dir),
            file=sys.stderr,
        )
    try:
        with open(box_conf_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(65536)
    except OSError:
        return
    m_bind = re.search(r"^[ \t]*BIND_ADDR[ \t]*=[ \t]*['\"]?([^'\"#\n]+?)['\"]?[ \t]*(?:#.*)?$", text, re.M)
    if m_bind:
        bind = m_bind.group(1).strip()
        if bind and bind not in ("127.0.0.1", "0.0.0.0"):
            print(
                "WARN: restored %s sets BIND_ADDR=%s; verify this address exists on this host"
                % (box_conf_path, bind),
                file=sys.stderr,
            )


def restore_backup(state_dir, box_conf, in_file, identities, skip_config, vm_name=None):
    os.umask(0o077)
    if not in_file or in_file == "-":
        raise BackupError("backup FILE must be a filesystem path")
    in_abs = os.path.abspath(in_file)
    if not os.path.isfile(in_abs) or not os.access(in_abs, os.R_OK):
        raise BackupError("backup file not found or unreadable: %s" % in_abs)

    for idf in identities:
        _validate_age_file_arg(idf, "--identity")

    if not identities:
        # Non-interactive restore requires -i/--identity so age -d does not hang waiting for a TTY passphrase.
        has_tty = sys.stdin.isatty() or sys.stderr.isatty()
        if has_tty:
            try:
                with open("/dev/tty", "rb"):
                    pass
            except OSError:
                has_tty = False
        if not has_tty:
            raise BackupError(
                "non-interactive restore requires -i/--identity FILE (or run interactively for passphrase)"
            )

    age_cmd = ["age", "--decrypt"]
    for idf in identities:
        age_cmd.extend(["-i", idf])
    age_cmd.append(in_abs)

    state_abs = os.path.abspath(state_dir)
    state_dir_action = None
    has_unrewritten_state_dir = False

    with StateLock(state_abs, mode="restore") as lock:
        _check_vm_not_running(state_abs, vm_name)
        stage = None
        tmp_conf = None
        committed_dirs = []
        committed_conf = False
        age_proc = None
        err_thread = None
        try:
            with _acquiring():
                try:
                    stage = tempfile.mkdtemp(prefix=RESTORE_STAGE_PREFIX, dir=state_abs)
                except OSError as exc:
                    raise _fs_error("creating staging directory", state_abs, exc)
            # Prepare top-level stage dirs before extracting so btrfs nodatacow applies to vm/
            try:
                os.mkdir(os.path.join(stage, "vm"), 0o700)
            except OSError as exc:
                raise _fs_error("preparing staging directory", os.path.join(stage, "vm"), exc)
            _maybe_btrfs_nodatacow(os.path.join(stage, "vm"))

            with _acquiring():
                age_proc = subprocess.Popen(
                    age_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                )
            age_err_chunks = []

            def _drain_age_err():
                while True:
                    chunk = age_proc.stderr.read(4096)
                    if not chunk:
                        break
                    age_err_chunks.append(chunk)

            err_thread = threading.Thread(target=_drain_age_err, daemon=True)
            err_thread.start()

            seen = set()
            extracted_files = {}
            dir_modes = {}
            manifest_raw = None

            try:
                with tarfile.open(fileobj=age_proc.stdout, mode="r|") as tf:
                    for member in tf:
                        _check_interrupted()
                        clean, is_dir = _validate_archive_member(member)
                        if clean in seen:
                            raise BackupError("duplicate archive entry: %r" % clean)
                        seen.add(clean)
                        mode = member.mode & 0o777
                        if is_dir:
                            dir_modes[clean] = mode
                            dp = os.path.join(stage, clean)
                            if not os.path.isdir(dp):
                                try:
                                    os.mkdir(dp, 0o700)
                                except OSError as exc:
                                    raise _fs_error("creating directory " + clean, dp, exc, cls=_RestoreFsError)
                            continue
                        stream = tf.extractfile(member)
                        if stream is None:
                            raise BackupError("could not read archive entry: %r" % clean)
                        with stream:
                            if clean == "manifest.json":
                                data = stream.read(MAX_MANIFEST_BYTES + 1)
                                if len(data) > MAX_MANIFEST_BYTES or len(data) != member.size:
                                    raise BackupError("invalid or truncated manifest.json")
                                manifest_raw = data
                            else:
                                top = clean.split("/", 1)[0]
                                top_dir = os.path.join(stage, top)
                                if not os.path.isdir(top_dir):
                                    try:
                                        os.mkdir(top_dir, 0o700)
                                    except OSError as exc:
                                        raise _fs_error("creating directory " + top, top_dir, exc, cls=_RestoreFsError)
                                dst_path = os.path.join(stage, clean)
                                size, digest = _write_sparse_member(stream, dst_path, member.size, mode, member.mtime)
                                extracted_files[clean] = {"size": size, "mode": mode, "sha256": digest}
                        _check_interrupted()

                # Drain trailing tar zero-padding so age finishes authenticating the final AEAD chunk.
                trailing = 0
                while True:
                    _check_interrupted()
                    extra = age_proc.stdout.read(CHUNK_SIZE)
                    if not extra:
                        break
                    trailing += len(extra)
                    if trailing > MAX_TRAILING_BYTES or any(extra):
                        raise BackupError("unexpected trailing data after archive end")
            except BaseException as exc:
                _terminate_proc(age_proc)
                try:
                    age_proc.stdout.close()
                except OSError:
                    pass
                if err_thread.ident is not None:
                    try:
                        err_thread.join(timeout=5)
                    except RuntimeError:
                        pass
                try:
                    age_proc.stderr.close()
                except OSError:
                    pass
                if isinstance(exc, _Interrupted):
                    raise
                _check_interrupted()
                if isinstance(exc, _RestoreFsError):
                    raise
                age_err = b"".join(age_err_chunks).decode("utf-8", errors="replace").strip()
                if age_proc.returncode not in (0, -15) and age_err:
                    raise BackupError("age decryption failed: %s" % age_err)
                if isinstance(exc, BackupError):
                    raise
                if isinstance(exc, Exception):
                    raise BackupError("corrupt or unreadable archive: %s" % exc)
                raise

            age_proc.stdout.close()
            age_rc = age_proc.wait()
            err_thread.join(timeout=5)
            age_proc.stderr.close()
            _check_interrupted()
            if age_rc != 0:
                age_err = b"".join(age_err_chunks).decode("utf-8", errors="replace").strip()
                raise BackupError("age decryption failed (exit %d): %s" % (age_rc, age_err))

            if manifest_raw is None:
                raise BackupError("archive is missing manifest.json")
            try:
                manifest = json.loads(manifest_raw.decode("utf-8"))
            except ValueError as exc:
                raise BackupError("invalid manifest.json: %s" % exc)
            if (
                not isinstance(manifest, dict)
                or manifest.get("format") != FORMAT_NAME
                or manifest.get("version") != FORMAT_VERSION
            ):
                raise BackupError("unsupported backup manifest format or version")

            expected_files = manifest.get("files")
            if not isinstance(expected_files, dict) or not expected_files:
                raise BackupError("manifest.json has no files map")

            if set(expected_files.keys()) != set(extracted_files.keys()):
                missing = sorted(set(expected_files.keys()) - set(extracted_files.keys()))
                extra = sorted(set(extracted_files.keys()) - set(expected_files.keys()))
                raise BackupError("archive file list mismatch (missing=%s, extra=%s)" % (missing, extra))

            for ap, exp in expected_files.items():
                got = extracted_files[ap]
                if not isinstance(exp, dict):
                    raise BackupError("invalid manifest metadata for %s" % ap)
                if got["size"] != exp.get("size"):
                    raise BackupError("size mismatch for %s" % ap)
                if got["mode"] != exp.get("mode"):
                    raise BackupError("mode mismatch for %s" % ap)
                if got["sha256"] != exp.get("sha256"):
                    raise BackupError("checksum mismatch for %s" % ap)

            for req in VM_REQUIRED_FILES + SECRETS_REQUIRED_FILES:
                if req not in extracted_files:
                    raise BackupError("archive missing required file: %s" % req)

            _validate_and_rebase_disks(stage, manifest, extracted_files)

            has_conf = "config/box.conf" in extracted_files
            restore_conf = has_conf and (not skip_config)
            box_conf_abs = os.path.abspath(box_conf) if box_conf else None
            if restore_conf:
                if not box_conf_abs:
                    raise BackupError("BOX_CONF path is empty")
                if os.path.lexists(box_conf_abs):
                    raise BackupError(
                        "target config already exists: %s (move it aside, change BOX_CONF, or pass --skip-config)"
                        % box_conf_abs
                    )
                conf_parent = os.path.dirname(box_conf_abs)
                if not os.path.isdir(conf_parent):
                    raise BackupError("parent directory for BOX_CONF does not exist: %s" % conf_parent)

            # Prepare empty runtime directories in staging before commit
            try:
                for d in ("progress", "logs", "shots", "serve"):
                    dp = os.path.join(stage, d)
                    if not os.path.isdir(dp):
                        os.mkdir(dp, 0o700)

                # Set directory permissions (keep secrets/serve private 0700)
                os.chmod(os.path.join(stage, "vm"), dir_modes.get("vm", 0o700) | 0o700)
                os.chmod(os.path.join(stage, "secrets"), 0o700)
                os.chmod(os.path.join(stage, "serve"), 0o700)
                os.chmod(os.path.join(stage, "progress"), dir_modes.get("progress", 0o700) | 0o700)
            except OSError as exc:
                raise _fs_error("preparing staged directories", stage, exc)

            # Transactional commit: stage box.conf in target parent, place without overwrite, rename state subdirs
            _check_interrupted()
            if restore_conf:
                staged_conf = os.path.join(stage, "config", "box.conf")
                conf_mode = extracted_files["config/box.conf"]["mode"]
                conf_parent = os.path.dirname(box_conf_abs)
                try:
                    rewritten_conf, state_dir_action, has_unrewritten_state_dir = _rewrite_restored_box_conf(
                        staged_conf, state_abs
                    )
                    with _acquiring():
                        fd, tmp_conf = tempfile.mkstemp(prefix=".box.conf.", suffix=".tmp", dir=conf_parent)
                    with os.fdopen(fd, "wb") as df:
                        if rewritten_conf is not None:
                            shutil.copyfileobj(io.BytesIO(rewritten_conf), df)
                        else:
                            with open(staged_conf, "rb") as sf:
                                shutil.copyfileobj(sf, df)
                    os.chmod(tmp_conf, conf_mode)
                    with _acquiring():
                        _atomic_place_no_overwrite(tmp_conf, box_conf_abs)
                        tmp_conf = None
                        committed_conf = True
                except OSError as exc:
                    raise _fs_error("writing config", box_conf_abs, exc)

            for sub in ("vm", "secrets", "progress", "logs", "shots", "serve"):
                dst_sub = os.path.join(state_abs, sub)
                try:
                    with _acquiring():
                        os.rename(os.path.join(stage, sub), dst_sub)
                        committed_dirs.append(sub)
                except OSError as exc:
                    raise _fs_error("committing %s" % sub, dst_sub, exc)

            try:
                os.chmod(state_abs, 0o700)
            except OSError as exc:
                raise _fs_error("setting permissions on state directory", state_abs, exc)
            lock.mark_committed()
        except BaseException:
            # Roll back any partial commit
            for sub in reversed(committed_dirs):
                try:
                    os.rename(os.path.join(state_abs, sub), os.path.join(stage, sub))
                except OSError:
                    pass
            if committed_conf and box_conf:
                try:
                    os.unlink(os.path.abspath(box_conf))
                except OSError:
                    pass
            raise
        finally:
            _terminate_proc(age_proc)
            if err_thread is not None and err_thread.ident is not None:
                try:
                    err_thread.join(timeout=2)
                except RuntimeError:
                    pass
            if age_proc is not None:
                for stream in (age_proc.stdout, age_proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            if tmp_conf and os.path.lexists(tmp_conf):
                try:
                    os.unlink(tmp_conf)
                except OSError:
                    pass
            _rmtree_force(stage)

    if restore_conf:
        _check_restored_box_conf_hints(box_conf_abs, state_abs, state_dir_action, has_unrewritten_state_dir)
        _print_stdout("restored state to %s and config to %s (%d files)" % (state_abs, box_conf_abs, len(extracted_files)))
    else:
        if not has_conf and not skip_config:
            print(
                "WARN: archive does not contain box.conf; %s was not written"
                % (box_conf_abs or "box.conf"),
                file=sys.stderr,
            )
        _print_stdout("restored state to %s (%d files)" % (state_abs, len(extracted_files)))


def main(argv):
    p = argparse.ArgumentParser(prog="backup.py", add_help=True)
    sub = p.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("create")
    pc.add_argument("--state-dir", required=True)
    pc.add_argument("--box-conf", required=True)
    pc.add_argument("--vm-name", required=True)
    pc.add_argument("--recipient", action="append", default=[])
    pc.add_argument("--recipients-file", action="append", default=[])
    pc.add_argument("--identity", action="append", default=[])
    pc.add_argument("--passphrase", action="store_true")
    pc.add_argument("file")

    pr = sub.add_parser("restore")
    pr.add_argument("--state-dir", required=True)
    pr.add_argument("--box-conf", required=True)
    pr.add_argument("--vm-name")
    pr.add_argument("--identity", action="append", default=[])
    pr.add_argument("--skip-config", action="store_true")
    pr.add_argument("file")

    global _interrupted_sig
    args = p.parse_args(argv)
    _interrupted_sig = None
    orig_handlers = {sig: signal.signal(sig, _interrupt) for sig in _SIGNALS}
    has_unraisablehook = hasattr(sys, "unraisablehook")
    orig_unraisablehook = getattr(sys, "unraisablehook", None)
    if has_unraisablehook:
        sys.unraisablehook = _make_unraisablehook(orig_unraisablehook)
    try:
        if args.cmd == "create":
            create_backup(
                state_dir=args.state_dir,
                box_conf=args.box_conf,
                vm_name=args.vm_name,
                out_file=args.file,
                recipients=args.recipient,
                recipients_files=args.recipients_file,
                identities=args.identity,
                passphrase=args.passphrase,
            )
        else:
            restore_backup(
                state_dir=args.state_dir,
                box_conf=args.box_conf,
                in_file=args.file,
                identities=args.identity,
                skip_config=args.skip_config,
                vm_name=args.vm_name,
            )
            print("Review %s before running ./vm.sh apply-config or ./vm.sh start." % args.box_conf, file=sys.stderr)
    except BackupError as exc:
        if _interrupted_sig is not None:
            print("ERROR: interrupted (signal %d)" % _interrupted_sig, file=sys.stderr)
            return 128 + _interrupted_sig
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1
    except OSError as exc:
        if _interrupted_sig is not None:
            print("ERROR: interrupted (signal %d)" % _interrupted_sig, file=sys.stderr)
            return 128 + _interrupted_sig
        print("ERROR: %s" % _fs_error("running backup operation", exc.filename or "filesystem", exc), file=sys.stderr)
        return 1
    except _Interrupted as exc:
        print("ERROR: interrupted (signal %d)" % exc.signum, file=sys.stderr)
        return 128 + exc.signum
    finally:
        if has_unraisablehook:
            sys.unraisablehook = orig_unraisablehook
        for sig, handler in orig_handlers.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
