#!/usr/bin/env python3
"""Local management web server for imessage-box (Python 3.8+ stdlib only).

Binds strictly to 127.0.0.1, requires exact Host/Origin checks and a per-run
Bearer token printed only once at startup as http://127.0.0.1:PORT/#TOKEN.
"""
import argparse
import fcntl
import hmac
import http.server
import json
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading

DEFAULT_PORT = 8768
REQUEST_TIMEOUT_S = 10.0
MAX_CONCURRENT_REQUESTS = 16
MAX_PATH_LEN = 1024
MAX_HEADERS = 50
MAX_BODY_BYTES = 4096
MAX_STATIC_BYTES = 1024 * 1024
MAX_CONF_BYTES = 1024 * 1024
MAX_LOG_READ_BYTES = 128 * 1024
MAX_LOG_LINES = 200
MAX_LOG_LINE_LEN = 500
MAX_PNG_BYTES = 20 * 1024 * 1024
CONFIG_READ_TIMEOUT_S = 5
STATUS_TIMEOUT_S = 15
SHOT_TIMEOUT_S = 15
# Exceeds systemd TimeoutStopSec (200) + TimeoutStartSec (300) and manual stop+start.
RESTART_TIMEOUT_S = 540

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' blob: data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'none'"
)

STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}

CONFIG_BOUNDS = {
    "RAM_MB": (2048, 65536),
    "CPUS": (1, 32),
    "NICE": (0, 19),
}
CONFIG_ORDER = ("RAM_MB", "CPUS", "NICE")

SECRET_FILES = (
    "bluebubbles-password",
    "mac-user-password",
    "vnc-password",
    "prov-token",
)

SIMPLE_ASSIGN_RE = re.compile(
    r"^(export[ \t]+)?(RAM_MB|CPUS|NICE)="
    r"(?:[A-Za-z0-9_./+-]*|\"[A-Za-z0-9_./+ -]*\"|'[A-Za-z0-9_./+ -]*')"
    r"([ \t]*(?:#.*)?)?$"
)

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
KEY_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization|cookie)\s*([:=])\s*([^\s,&;\"']+)"
)
BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+")
QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:password|passwd|token|secret|key|auth)=)[^&\s]+")
URL_CRED_RE = re.compile(r"(?i)(https?://)[^/@\s]+@")
PRIVKEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
RESTART_ERROR_RE = re.compile(r"^(?:\d{2}:\d{2}:\d{2}\s+)?ERROR:\s*(.+)$")
SUDO_AUTH_RE = re.compile(
    r"(?i)(?:\[sudo\]|\bsudoers\b|terminal is required|password is required|no tty present|not allowed to execute|sudo:[^\n]*(?:password|terminal|tty|askpass|auth))"
)


class LockBusyError(Exception):
    pass


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class InstallerLock:
    """Serialize mutations across threads and with install.sh via flock on STATE_DIR/install.lock."""

    def __init__(self, state_dir, thread_lock):
        self.state_dir = state_dir
        self.thread_lock = thread_lock
        self.fd = None
        self._thread_acquired = False

    def __enter__(self):
        if not self.thread_lock.acquire(blocking=False):
            raise LockBusyError("another operation is already in progress")
        self._thread_acquired = True
        try:
            os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
            lock_path = os.path.join(self.state_dir, "install.lock")
            flags = os.O_CREAT | os.O_WRONLY
            flags |= getattr(os, "O_CLOEXEC", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            self.fd = os.open(lock_path, flags, 0o600)
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LockBusyError("installer or another modifying operation is running")
        except BaseException:
            self._cleanup()
            raise
        return self

    def _cleanup(self):
        if self.fd is not None:
            # Close rather than unlock: restart may still own the shared lock.
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self._thread_acquired:
            self._thread_acquired = False
            self.thread_lock.release()

    def __exit__(self, *exc):
        self._cleanup()


def _reject_json_constant(val):
    raise ValueError("invalid JSON constant: " + val)


def _sanitized_env(box_conf, state_dir, vm_name):
    env = dict(os.environ)
    for k in ("SUDO_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "DISPLAY", "WAYLAND_DISPLAY"):
        env.pop(k, None)
    env["BOX_CONF"] = box_conf
    env["STATE_DIR"] = state_dir
    env["VM_NAME"] = vm_name
    return env


def _read_regular_file(path, max_bytes):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if st.st_size > max_bytes:
            raise ValueError("file exceeds size limit")
        with os.fdopen(fd, "rb") as f:
            fd = None
            return f.read(max_bytes + 1)
    finally:
        if fd is not None:
            os.close(fd)


def _is_int(v):
    return type(v) is int


def _is_bool(v):
    return type(v) is bool


def _is_opt_int(v):
    return v is None or type(v) is int


def _is_opt_bool(v):
    return v is None or type(v) is bool


def _is_opt_str(v):
    return v is None or isinstance(v, str)


def _is_opt_num(v):
    return v is None or ((type(v) is int or type(v) is float) and math.isfinite(v))


def validate_status_payload(raw):
    """Validate and whitelist the shared status.sh --json schema (strip any unexpected keys)."""
    if type(raw) is not dict:
        return None
    if raw.get("schema") != 1 or not _is_int(raw.get("schema")):
        return None
    exit_code = raw.get("exit_code")
    if not _is_int(exit_code) or exit_code not in (0, 1, 2):
        return None

    vm = raw.get("vm")
    disk = raw.get("disk")
    svc = raw.get("service")
    bb = raw.get("bluebubbles")
    vnc = raw.get("vnc")
    if not all(type(x) is dict for x in (vm, disk, svc, bb, vnc)):
        return None

    if not (
        _is_bool(vm.get("running"))
        and _is_opt_int(vm.get("pid"))
        and _is_opt_str(vm.get("uptime"))
        and _is_opt_int(vm.get("rss_mb"))
        and _is_opt_num(vm.get("cpu_percent"))
        and vm.get("cpu_sample") in ("live", "average", None)
    ):
        return None
    if not (_is_opt_int(disk.get("overlay_bytes")) and _is_opt_int(disk.get("base_bytes"))):
        return None
    if not (_is_bool(svc.get("active")) and _is_bool(svc.get("enabled"))):
        return None
    if not (
        _is_bool(bb.get("installed"))
        and _is_bool(bb.get("reachable"))
        and _is_opt_str(bb.get("version"))
        and _is_opt_str(bb.get("os_version"))
        and _is_opt_bool(bb.get("private_api"))
        and _is_opt_bool(bb.get("helper_connected"))
        and _is_opt_bool(bb.get("signed_in"))
    ):
        return None
    if not _is_opt_bool(vnc.get("enabled")):
        return None

    return {
        "schema": 1,
        "vm": {
            "running": vm["running"],
            "pid": vm["pid"],
            "uptime": vm["uptime"],
            "rss_mb": vm["rss_mb"],
            "cpu_percent": vm["cpu_percent"],
            "cpu_sample": vm["cpu_sample"],
        },
        "disk": {
            "overlay_bytes": disk["overlay_bytes"],
            "base_bytes": disk["base_bytes"],
        },
        "service": {
            "active": svc["active"],
            "enabled": svc["enabled"],
        },
        "bluebubbles": {
            "installed": bb["installed"],
            "reachable": bb["reachable"],
            "version": bb["version"],
            "os_version": bb["os_version"],
            "private_api": bb["private_api"],
            "helper_connected": bb["helper_connected"],
            "signed_in": bb["signed_in"],
        },
        "vnc": {
            "enabled": vnc["enabled"],
        },
        "exit_code": exit_code,
    }


def load_known_secrets(secrets_dir, auth_token):
    vals = []
    if auth_token and len(auth_token) >= 4:
        vals.append(auth_token)
    for name in SECRET_FILES:
        path = os.path.join(secrets_dir, name)
        try:
            data = _read_regular_file(path, 4096)
        except (OSError, ValueError):
            continue
        text = data.decode("utf-8", errors="ignore").strip()
        if len(text) >= 4:
            vals.append(text)
    vals.sort(key=len, reverse=True)
    return vals


def sanitize_log_line(line, secret_values):
    line = ANSI_RE.sub("", line)
    line = line.replace("\t", " ")
    line = CTRL_RE.sub("", line)
    for sec in secret_values:
        if sec in line:
            line = line.replace(sec, "[REDACTED]")
    line = PRIVKEY_RE.sub("[REDACTED PRIVATE KEY]", line)
    line = BEARER_RE.sub(r"\1 [REDACTED]", line)
    line = QUERY_SECRET_RE.sub(r"\1[REDACTED]", line)
    line = URL_CRED_RE.sub(r"\1[REDACTED]@", line)
    line = KEY_SECRET_RE.sub(r"\1\2[REDACTED]", line)
    line = EMAIL_RE.sub("[REDACTED]", line)
    if len(line) > MAX_LOG_LINE_LEN:
        line = line[:MAX_LOG_LINE_LEN]
    return line


def read_sanitized_logs(events_path, secrets_dir, auth_token):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(events_path, flags)
    except FileNotFoundError:
        return []
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        size = st.st_size
        start = max(0, size - MAX_LOG_READ_BYTES)
        with os.fdopen(fd, "rb") as f:
            fd = None
            if start > 0:
                f.seek(start)
            raw = f.read(MAX_LOG_READ_BYTES)
    finally:
        if fd is not None:
            os.close(fd)

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    lines = lines[-MAX_LOG_LINES:]
    secret_values = load_known_secrets(secrets_dir, auth_token)
    return [sanitize_log_line(ln, secret_values) for ln in lines]


def format_restart_error(stderr, secrets_dir, auth_token):
    if not stderr:
        return "VM restart failed"
    secret_values = load_known_secrets(secrets_dir, auth_token)
    lines = []
    for raw in stderr.splitlines():
        clean = sanitize_log_line(raw, secret_values).strip()
        if clean:
            lines.append(clean)
    if not lines:
        return "VM restart failed"
    for line in reversed(lines):
        m = RESTART_ERROR_RE.match(line)
        if m:
            detail = m.group(1).strip()
            if detail:
                return detail
    if len(lines) >= 2 and lines[-1].startswith('See "'):
        return ("%s %s" % (lines[-2], lines[-1]))[:MAX_LOG_LINE_LEN]
    return lines[-1]


def _run_process_group(cmd, env, timeout, text=True, pass_fds=()):
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=pass_fds,
        start_new_session=True,
        text=text,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        raise
    return proc.returncode, stdout, stderr


def read_effective_config(box_dir, env):
    script = '. "$1/lib/common.sh" && printf "%s\\n%s\\n%s\\n" "$RAM_MB" "$CPUS" "$NICE"'
    rc, stdout, _ = _run_process_group(
        ["bash", "-c", script, "_", box_dir],
        env=env,
        timeout=CONFIG_READ_TIMEOUT_S,
        text=True,
    )
    if rc != 0:
        raise RuntimeError("config load failed")
    parts = stdout.splitlines()
    if len(parts) != 3:
        raise RuntimeError("unexpected config output")
    return {
        "RAM_MB": int(parts[0].strip()),
        "CPUS": int(parts[1].strip()),
        "NICE": int(parts[2].strip()),
    }


def validate_config_payload(data):
    if type(data) is not dict or set(data.keys()) != set(CONFIG_BOUNDS.keys()):
        raise RequestError(400, "config must have exact keys RAM_MB, CPUS, NICE")
    validated = {}
    for key in CONFIG_ORDER:
        val = data[key]
        lo, hi = CONFIG_BOUNDS[key]
        if not _is_int(val) or val < lo or val > hi:
            raise RequestError(400, "%s must be an integer between %d and %d" % (key, lo, hi))
        validated[key] = val
    return validated


def render_updated_config(existing_text, updates):
    """Update only allowlisted integer keys while preserving arbitrary user config."""
    lines = existing_text.splitlines() if existing_text else []
    last_simple = {}
    last_any = {}
    key_any_res = {k: re.compile(r"\b%s=" % k) for k in CONFIG_ORDER}

    for idx, line in enumerate(lines):
        stripped = line.lstrip(" \t")
        if stripped.startswith("#"):
            continue
        m = SIMPLE_ASSIGN_RE.match(line)
        if m:
            key = m.group(2)
            last_simple[key] = (idx, m.group(1) or "", m.group(3) or "")
            last_any[key] = idx
            continue
        code_part = line.split("#", 1)[0]
        for k, pat in key_any_res.items():
            if pat.search(code_part):
                last_any[k] = idx

    to_append = []
    for k in CONFIG_ORDER:
        val = int(updates[k])
        if k in last_simple and last_simple[k][0] == last_any.get(k):
            idx, prefix, suffix = last_simple[k]
            lines[idx] = "%s%s=%d%s" % (prefix, k, val, suffix)
        else:
            to_append.append("%s=%d" % (k, val))

    lines.extend(to_append)
    return "\n".join(lines) + "\n"


def atomic_update_config(box_conf, updates):
    if os.path.islink(box_conf):
        raise RuntimeError("refusing to update symlink config")
    mode = 0o600
    existing_text = ""
    if os.path.exists(box_conf):
        st = os.lstat(box_conf)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError("config path is not a regular file")
        mode = stat.S_IMODE(st.st_mode)
        raw = _read_regular_file(box_conf, MAX_CONF_BYTES)
        if len(raw) > MAX_CONF_BYTES:
            raise RuntimeError("config file too large")
        existing_text = raw.decode("utf-8")

    new_text = render_updated_config(existing_text, updates)
    parent = os.path.dirname(os.path.abspath(box_conf))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".box.conf.", dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            fd = None
            f.write(new_text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, box_conf)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


class WebServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    _BUSY_BODY = b'{"error":"server busy, try again"}\n'
    _BUSY_RESPONSE = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Server: imessage-box\r\n"
        b"Cache-Control: no-store\r\n"
        b"Pragma: no-cache\r\n"
        b"X-Content-Type-Options: nosniff\r\n"
        b"X-Frame-Options: DENY\r\n"
        b"Referrer-Policy: no-referrer\r\n"
        b"Content-Security-Policy: " + CSP_HEADER.encode("ascii") + b"\r\n"
        b"Retry-After: 1\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        b"Content-Length: " + str(len(_BUSY_BODY)).encode("ascii") + b"\r\n"
        b"Connection: close\r\n\r\n" + _BUSY_BODY
    )

    def __init__(self, port, box_dir, box_conf, state_dir, vm_name, token):
        self.box_dir = os.path.abspath(box_dir)
        self.box_conf = os.path.abspath(box_conf)
        self.state_dir = os.path.abspath(state_dir)
        self.vm_name = vm_name
        self.web_dir = os.path.join(self.box_dir, "web")
        self.events_path = os.path.join(self.state_dir, "logs", "guest-events.log")
        self.secrets_dir = os.path.join(self.state_dir, "secrets")
        self.qmp_tool = os.path.join(self.state_dir, "vm", "qmp-tools.sock")
        self.auth_token = token
        self.auth_token_bytes = token.encode("utf-8")
        self.mutation_lock = threading.Lock()
        self.shot_lock = threading.Lock()
        self._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(("127.0.0.1", port), WebHandler)

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                request.sendall(self._BUSY_RESPONSE)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def handle_error(self, request, client_address):
        pass


class WebHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "imessage-box"
    sys_version = ""

    def setup(self):
        super().setup()
        self.request.settimeout(REQUEST_TIMEOUT_S)

    def log_message(self, fmt, *args):
        pass

    def _send_security_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("Connection", "close")

    def _send_bytes(self, status, content_type, body, extra_headers=None):
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def _send_json(self, status, obj, extra_headers=None):
        body = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body, extra_headers)

    def _send_json_error(self, status, message, extra_headers=None):
        self._send_json(status, {"error": message}, extra_headers)

    def send_error(self, code, message=None, explain=None):
        try:
            self._send_json_error(code, message or "request error")
        except OSError:
            pass

    def _check_limits_and_host(self):
        if len(self.path) > MAX_PATH_LEN:
            self._send_json_error(414, "request URI too long")
            return False
        if len(self.headers) > MAX_HEADERS:
            self._send_json_error(431, "too many headers")
            return False
        hosts = self.headers.get_all("Host") or []
        expected = "127.0.0.1:%d" % self.server.server_port
        if len(hosts) != 1 or hosts[0] != expected:
            self._send_json_error(403, "forbidden host")
            return False
        return True

    def _check_auth(self):
        auths = self.headers.get_all("Authorization") or []
        if len(auths) != 1:
            self._send_json_error(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
            return False
        val = auths[0]
        if not val.startswith("Bearer "):
            self._send_json_error(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
            return False
        provided = val[7:]
        if not provided or any(ch.isspace() for ch in provided):
            self._send_json_error(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
            return False
        if not hmac.compare_digest(provided.encode("utf-8"), self.server.auth_token_bytes):
            self._send_json_error(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
            return False
        return True

    def _expected_origin(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def _check_origin_post(self):
        origins = self.headers.get_all("Origin") or []
        if len(origins) != 1 or origins[0] != self._expected_origin():
            self._send_json_error(403, "forbidden origin")
            return False
        sfs = self.headers.get_all("Sec-Fetch-Site") or []
        if sfs and (len(sfs) != 1 or sfs[0] != "same-origin"):
            self._send_json_error(403, "forbidden origin")
            return False
        return True

    def _check_origin_get_api(self):
        origins = self.headers.get_all("Origin") or []
        if origins and (len(origins) != 1 or origins[0] != self._expected_origin()):
            self._send_json_error(403, "forbidden origin")
            return False
        sfs = self.headers.get_all("Sec-Fetch-Site") or []
        if sfs and (len(sfs) != 1 or sfs[0] not in ("same-origin", "none")):
            self._send_json_error(403, "forbidden origin")
            return False
        return True

    def _read_json_object(self):
        if self.headers.get("Transfer-Encoding") is not None:
            raise RequestError(400, "Transfer-Encoding is not supported")
        cts = self.headers.get_all("Content-Type") or []
        if len(cts) != 1 or cts[0].split(";", 1)[0].strip().lower() != "application/json":
            raise RequestError(415, "Content-Type must be application/json")
        cls = self.headers.get_all("Content-Length") or []
        if not cls:
            raise RequestError(411, "Content-Length required")
        if len(cls) != 1 or not re.fullmatch(r"[0-9]+", cls[0].strip()):
            raise RequestError(400, "invalid Content-Length")
        length = int(cls[0].strip())
        if length > MAX_BODY_BYTES:
            raise RequestError(413, "request body too large")
        if length == 0:
            raise RequestError(400, "JSON object body required")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise RequestError(400, "incomplete request body")
        try:
            obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise RequestError(400, "invalid JSON")
        if type(obj) is not dict:
            raise RequestError(400, "JSON object body required")
        return obj

    def _child_env(self):
        return _sanitized_env(self.server.box_conf, self.server.state_dir, self.server.vm_name)

    def _serve_static(self, path):
        filename, content_type = STATIC_ROUTES[path]
        full = os.path.join(self.server.web_dir, filename)
        try:
            data = _read_regular_file(full, MAX_STATIC_BYTES)
        except FileNotFoundError:
            return self._send_json_error(404, "not found")
        except (OSError, ValueError):
            return self._send_json_error(404, "not found")
        if len(data) > MAX_STATIC_BYTES:
            return self._send_json_error(500, "asset too large")
        self._send_bytes(200, content_type, data)

    def _handle_status(self):
        status_sh = os.path.join(self.server.box_dir, "status.sh")
        try:
            rc, stdout, _ = _run_process_group(
                [status_sh, "--json", "--fast"],
                env=self._child_env(),
                timeout=STATUS_TIMEOUT_S,
                text=True,
            )
        except subprocess.TimeoutExpired:
            return self._send_json_error(504, "status check timed out")
        except OSError:
            return self._send_json_error(502, "status check unavailable")

        if rc not in (0, 1, 2):
            return self._send_json_error(502, "status check failed")
        try:
            parsed = json.loads(stdout, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            return self._send_json_error(502, "invalid status output")
        clean = validate_status_payload(parsed)
        if clean is None:
            return self._send_json_error(502, "invalid status schema")
        self._send_json(200, clean)

    def _handle_logs(self):
        lines = read_sanitized_logs(
            self.server.events_path,
            self.server.secrets_dir,
            self.server.auth_token,
        )
        self._send_json(200, {"lines": lines})

    def _handle_get_config(self):
        try:
            cfg = read_effective_config(self.server.box_dir, self._child_env())
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
            return self._send_json_error(500, "failed to read configuration")
        self._send_json(200, cfg)

    def _handle_post_config(self):
        try:
            body = self._read_json_object()
            updates = validate_config_payload(body)
        except RequestError as e:
            return self._send_json_error(e.status, e.message)

        try:
            with InstallerLock(self.server.state_dir, self.server.mutation_lock):
                atomic_update_config(self.server.box_conf, updates)
        except LockBusyError:
            return self._send_json_error(409, "another operation or installer is running")
        except (OSError, RuntimeError, UnicodeDecodeError):
            return self._send_json_error(500, "failed to save configuration")

        self._send_json(200, {
            "message": "Configuration saved. Run ./vm.sh apply-config in a terminal to activate.",
        })

    def _handle_post_restart(self):
        try:
            body = self._read_json_object()
        except RequestError as e:
            return self._send_json_error(e.status, e.message)
        if body != {}:
            return self._send_json_error(400, "request body must be {}")

        vm_sh = os.path.join(self.server.box_dir, "vm.sh")
        try:
            with InstallerLock(self.server.state_dir, self.server.mutation_lock) as lock:
                try:
                    rc, _, stderr = _run_process_group(
                        [vm_sh, "restart"],
                        env={**self._child_env(), "BOX_LOCK_FD": str(lock.fd)},
                        timeout=RESTART_TIMEOUT_S,
                        pass_fds=(lock.fd,),
                    )
                except subprocess.TimeoutExpired:
                    return self._send_json_error(504, "VM restart timed out")
        except LockBusyError:
            return self._send_json_error(409, "another operation or installer is running")
        except OSError:
            return self._send_json_error(500, "failed to invoke VM restart")

        if rc != 0:
            if SUDO_AUTH_RE.search(ANSI_RE.sub("", stderr or "")):
                return self._send_json_error(
                    503,
                    "non-interactive restart needs passwordless sudo; run ./vm.sh restart in a terminal",
                )
            return self._send_json_error(
                500,
                format_restart_error(stderr, self.server.secrets_dir, self.server.auth_token),
            )

        self._send_json(200, {"message": "VM restarted."})

    def _handle_post_shot(self):
        try:
            body = self._read_json_object()
        except RequestError as e:
            return self._send_json_error(e.status, e.message)
        if body != {}:
            return self._send_json_error(400, "request body must be {}")

        if not self.server.shot_lock.acquire(timeout=2.0):
            return self._send_json_error(409, "screenshot capture already in progress")
        try:
            boxctl_py = os.path.join(self.server.box_dir, "lib", "boxctl.py")
            with tempfile.TemporaryDirectory(prefix="imbox-shot-") as td:
                out_png = os.path.join(td, "shot.png")
                try:
                    rc, _, _ = _run_process_group(
                        [sys.executable, boxctl_py, "shot", self.server.qmp_tool, out_png],
                        env=self._child_env(),
                        timeout=SHOT_TIMEOUT_S,
                        text=False,
                    )
                except subprocess.TimeoutExpired:
                    return self._send_json_error(504, "screenshot capture timed out")
                except OSError:
                    return self._send_json_error(500, "screenshot capture failed")

                if rc != 0:
                    return self._send_json_error(503, "screenshot unavailable (is the VM running?)")
                try:
                    png = _read_regular_file(out_png, MAX_PNG_BYTES)
                except (OSError, ValueError):
                    return self._send_json_error(500, "invalid screenshot output")
                if len(png) > MAX_PNG_BYTES or not png.startswith(PNG_MAGIC):
                    return self._send_json_error(500, "invalid screenshot image")
        finally:
            self.server.shot_lock.release()

        self._send_bytes(200, "image/png", png)

    def do_GET(self):
        if not self._check_limits_and_host():
            return
        if "?" in self.path:
            return self._send_json_error(400, "query parameters not allowed")
        if self.path in STATIC_ROUTES:
            return self._serve_static(self.path)
        if self.path.startswith("/api/"):
            if not self._check_auth():
                return
            if not self._check_origin_get_api():
                return
            if self.path == "/api/status":
                return self._handle_status()
            if self.path == "/api/logs":
                return self._handle_logs()
            if self.path == "/api/config":
                return self._handle_get_config()
            if self.path in ("/api/restart", "/api/shot"):
                return self._send_json_error(405, "method not allowed")
            return self._send_json_error(404, "not found")
        self._send_json_error(404, "not found")

    def do_POST(self):
        if not self._check_limits_and_host():
            return
        if "?" in self.path:
            return self._send_json_error(400, "query parameters not allowed")
        if not self.path.startswith("/api/"):
            return self._send_json_error(405, "method not allowed")
        if not self._check_auth():
            return
        if not self._check_origin_post():
            return
        if self.path == "/api/config":
            return self._handle_post_config()
        if self.path == "/api/restart":
            return self._handle_post_restart()
        if self.path == "/api/shot":
            return self._handle_post_shot()
        if self.path in ("/api/status", "/api/logs"):
            return self._send_json_error(405, "method not allowed")
        self._send_json_error(404, "not found")

    def _method_not_allowed(self):
        if not self._check_limits_and_host():
            return
        self._send_json_error(405, "method not allowed")

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed
    do_HEAD = _method_not_allowed
    do_TRACE = _method_not_allowed
    do_CONNECT = _method_not_allowed


def main(argv=None):
    if hasattr(os, "geteuid") and os.geteuid() == 0 and os.environ.get("ALLOW_ROOT") != "1":
        sys.stderr.write("ERROR: do not run web.py as root (set ALLOW_ROOT=1 to override)\n")
        return 1

    p = argparse.ArgumentParser(description="imessage-box local web console server")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--box-dir", required=True)
    p.add_argument("--box-conf", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--vm-name", required=True)
    args = p.parse_args(argv)

    if args.port < 0 or args.port > 65535:
        sys.stderr.write("ERROR: invalid port\n")
        return 1

    token = secrets.token_urlsafe(32)
    try:
        srv = WebServer(
            args.port,
            args.box_dir,
            args.box_conf,
            args.state_dir,
            args.vm_name,
            token,
        )
    except OSError as e:
        sys.stderr.write("ERROR: cannot bind 127.0.0.1:%d (%s)\n" % (args.port, e.strerror or e))
        return 1

    def _stop(signum, frame):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    print("http://127.0.0.1:%d/#%s" % (srv.server_port, token), flush=True)
    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
