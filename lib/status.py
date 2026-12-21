#!/usr/bin/env python3
"""Collect and render imessage-box status in text or JSON (schema 1).

Python 3.8+ stdlib only. Invoked by status.sh after sourcing lib/common.sh.
"""
import argparse
import http.client
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import urllib.parse

from boxctl import QMP

MAX_BB_BODY = 65536
_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])")
_VERSION_RE = re.compile(r"^v?\d[0-9A-Za-z._+() -]{0,63}$")
_UPTIME_RE = re.compile(r"^\d+(?:-\d{1,2})?(?::\d{2}){1,2}$")
_INFO_KEYS = ("detected_imessage", "server_version", "os_version", "private_api", "helper_connected", "proxy_service")


def sanitize_text(val):
    if val is None:
        return "None"
    s = val if isinstance(val, str) else str(val)
    s = _ANSI_RE.sub("", s)
    return "".join(ch for ch in s if ch.isprintable())


def sanitize_version(val):
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or not _VERSION_RE.match(s) or ".." in s or not any(c.isdigit() for c in s):
        return None
    return s


def find_vm_pid(pidfile, vm_name):
    try:
        with open(pidfile, "r", encoding="utf-8", errors="replace") as f:
            pid = int(f.read().strip())
        if pid <= 0:
            return None
        os.kill(pid, 0)
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace")
    except (OSError, ValueError, OverflowError):
        return None
    if f"-name {vm_name} " not in cmdline:
        return None
    return pid


def sample_live_cpu(pid, dt):
    def read_ticks():
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        if rest[0] in ("Z", "X", "x"):
            raise ProcessLookupError("process exited")
        return int(rest[11]) + int(rest[12])

    clk = os.sysconf("SC_CLK_TCK")
    t0, c0 = time.monotonic(), read_ticks()
    time.sleep(dt)
    t1, c1 = time.monotonic(), read_ticks()
    val = max(0.0, (c1 - c0) / clk / max(t1 - t0, 1e-6) * 100.0)
    return round(val, 1), f"{val:.1f}"


def stopped_vm():
    return {
        "running": False,
        "pid": None,
        "uptime": None,
        "rss_mb": None,
        "cpu_percent": None,
        "cpu_sample": None,
        "_cpu_display": None,
        "_cpu_note": "",
    }


def probe_vm(pidfile, vm_name, fast, sample_s):
    pid = find_vm_pid(pidfile, vm_name)
    if pid is None:
        return stopped_vm()
    try:
        ps = subprocess.run(
            ["ps", "-o", "etime=,rss=,%cpu=", "-p", str(pid)],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        parts = ps.stdout.strip().split()
        if ps.returncode != 0 or len(parts) != 3:
            raise ValueError("ps output unavailable")
        etime = parts[0]
        rss_mb = int(parts[1]) // 1024
        ps_cpu_str = parts[2]
        ps_cpu_val = float(ps_cpu_str)
        if not math.isfinite(ps_cpu_val) or ps_cpu_val < 0.0:
            ps_cpu_val = None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return stopped_vm()

    cpu_val = ps_cpu_val
    cpu_display = ps_cpu_str
    cpu_sample = "average"
    cpu_note = " ps avg"
    if not fast:
        try:
            live_val, live_str = sample_live_cpu(pid, sample_s)
            if math.isfinite(live_val):
                cpu_val = live_val
                cpu_display = live_str
                cpu_sample = "live"
                cpu_note = ""
        except (OSError, ValueError, IndexError):
            pass
        if find_vm_pid(pidfile, vm_name) != pid:
            return stopped_vm()

    safe_uptime = etime if _UPTIME_RE.match(etime) else None
    return {
        "running": True,
        "pid": pid,
        "uptime": safe_uptime,
        "rss_mb": rss_mb,
        "cpu_percent": cpu_val,
        "cpu_sample": cpu_sample,
        "_uptime_text": sanitize_text(etime),
        "_cpu_display": sanitize_text(cpu_display),
        "_cpu_note": cpu_note,
    }


def file_allocated_bytes(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return int(st.st_blocks) * 512


def probe_disk(vmd):
    overlay_path = os.path.join(vmd, "disk.qcow2")
    base_path = os.path.join(vmd, "base.qcow2")
    return {
        "overlay_bytes": file_allocated_bytes(overlay_path),
        "base_bytes": file_allocated_bytes(base_path),
        "_overlay_path": overlay_path,
        "_base_path": base_path,
    }


def probe_service(vm_name):
    unit = f"{vm_name}.service"
    try:
        cat = subprocess.run(
            ["systemctl", "cat", unit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"exists": False, "active": False, "enabled": False, "enabled_text": "", "active_text": ""}
    if cat.returncode != 0:
        return {"exists": False, "active": False, "enabled": False, "enabled_text": "", "active_text": ""}

    def run_sc(subcmd):
        try:
            res = subprocess.run(
                ["systemctl", subcmd, unit],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return res.returncode, res.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return 1, ""

    en_rc, en_out = run_sc("is-enabled")
    ac_rc, ac_out = run_sc("is-active")
    return {
        "exists": True,
        "active": ac_rc == 0 and ac_out in ("", "active"),
        "enabled": en_rc == 0 and en_out in ("", "enabled", "enabled-runtime"),
        "enabled_text": sanitize_text(en_out),
        "active_text": sanitize_text(ac_out),
    }


def _reject_json_constant(val):
    raise ValueError(f"invalid JSON constant: {val}")


def parse_bb_json(raw):
    if not raw or not raw.strip():
        return None
    try:
        payload = json.loads(raw.decode("utf-8", errors="strict"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    status = payload.get("status")
    if status is not None:
        if isinstance(status, bool) or not isinstance(status, int) or not (200 <= status < 300):
            return None
    return payload


def bb_get(host, port, endpoint, password, deadline):
    conn = None
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        conn = http.client.HTTPConnection(host, port, timeout=remaining)
        query = urllib.parse.urlencode({"password": password})
        conn.request("GET", f"/api/v1/{endpoint}?{query}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if conn.sock is not None:
            conn.sock.settimeout(remaining)
        resp = conn.getresponse()
        if not (200 <= resp.status < 300):
            return None
        if resp.length is not None and resp.length > MAX_BB_BODY:
            return None
        chunks = []
        total = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            chunk = resp.read1(min(4096, MAX_BB_BODY + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_BB_BODY:
                return None
        if resp.length is not None and resp.length > 0:
            return None
        return b"".join(chunks)
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def probe_bluebubbles(pw_path, host, port_str, timeout=5.0):
    base = {
        "installed": False,
        "reachable": False,
        "version": None,
        "os_version": None,
        "private_api": None,
        "helper_connected": None,
        "signed_in": None,
        "_info_valid": False,
        "_raw_version": None,
        "_raw_os_version": None,
        "_raw_proxy": None,
        "_raw_account": "",
    }
    if not os.path.isfile(pw_path):
        return base
    base["installed"] = True
    try:
        with open(pw_path, "r", encoding="utf-8", errors="replace") as f:
            password = f.read().rstrip("\r\n")
        port = int(port_str)
        if not (1 <= port <= 65535):
            return base
    except (OSError, ValueError):
        return base

    deadline = time.monotonic() + timeout
    ping_raw = bb_get(host, port, "ping", password, deadline)
    ping_payload = parse_bb_json(ping_raw)
    if ping_payload is None or (ping_payload.get("message") != "pong" and ping_payload.get("data") != "pong"):
        return base
    base["reachable"] = True

    info_raw = bb_get(host, port, "server/info", password, deadline)
    payload = parse_bb_json(info_raw)
    d = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(d, dict) or not any(k in d for k in _INFO_KEYS):
        return base

    acct_raw = d.get("detected_imessage")
    acct_clean = sanitize_text(acct_raw).strip() if isinstance(acct_raw, str) else ""
    base["_info_valid"] = True
    base["version"] = sanitize_version(d.get("server_version"))
    base["os_version"] = sanitize_version(d.get("os_version"))
    base["private_api"] = d.get("private_api") if isinstance(d.get("private_api"), bool) else None
    base["helper_connected"] = d.get("helper_connected") if isinstance(d.get("helper_connected"), bool) else None
    base["signed_in"] = bool(acct_clean)
    base["_raw_version"] = sanitize_text(d.get("server_version"))
    base["_raw_os_version"] = sanitize_text(d.get("os_version"))
    base["_raw_proxy"] = sanitize_text(d.get("proxy_service"))
    base["_raw_account"] = acct_clean
    return base


def probe_vnc(vm_running, qmp_sock):
    if not vm_running:
        return {"enabled": None, "_host": None, "_service": None}
    try:
        st_mode = os.stat(qmp_sock).st_mode
        if not stat.S_ISSOCK(st_mode):
            return {"enabled": None, "_host": None, "_service": None}
        with QMP(qmp_sock, timeout=5) as q:
            info = q.run("query-vnc")
        if not isinstance(info, dict) or not isinstance(info.get("enabled"), bool):
            return {"enabled": None, "_host": None, "_service": None}
        if info["enabled"]:
            return {
                "enabled": True,
                "_host": sanitize_text(info.get("host", "?")),
                "_service": sanitize_text(info.get("service", "?")),
            }
        return {"enabled": False, "_host": None, "_service": None}
    except (OSError, EOFError, RuntimeError, ValueError, TypeError, KeyError):
        return {"enabled": None, "_host": None, "_service": None}


def compute_exit_code(vm, bb):
    if not vm["running"]:
        return 1
    if not bb["installed"] or not bb["reachable"] or not bb["_info_valid"]:
        return 1
    return 0 if bb["signed_in"] is True else 2


def du_human(paths):
    try:
        res = subprocess.run(["du", "-h", "--", *paths], capture_output=True, text=True, timeout=5)
        if res.returncode == 0:
            sizes = [line.split("\t", 1)[0].strip() for line in res.stdout.splitlines() if line.strip()]
            if len(sizes) == len(paths):
                return sizes
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ["?"] * len(paths)


def render_text(cfg, vm, disk, svc, bb, vnc):
    if vm["running"]:
        print(
            "VM           running (%s, pid %s, up %s, RSS %s MB, CPU %s%%%s)"
            % (cfg["vm_name"], vm["pid"], vm["_uptime_text"], vm["rss_mb"], vm["_cpu_display"], vm["_cpu_note"])
        )
    else:
        print("VM           not running")

    if disk["overlay_bytes"] is not None:
        if disk["base_bytes"] is not None:
            disk_sz, base_sz = du_human([disk["_overlay_path"], disk["_base_path"]])
            print("disk         overlay %s + base %s" % (disk_sz, base_sz))
        else:
            (disk_sz,) = du_human([disk["_overlay_path"]])
            print("disk         %s" % disk_sz)

    if svc["exists"]:
        print("service      %s.service %s, %s" % (cfg["vm_name"], svc["enabled_text"], svc["active_text"]))

    if not bb["installed"]:
        print("BlueBubbles  not installed yet (run ./install.sh)")
        return

    if bb["reachable"]:
        if not bb["_info_valid"]:
            print("BlueBubbles  up (server/info unavailable)")
            print("iMessage     unknown (server/info unavailable)")
        else:
            if bb["private_api"] is True:
                papi = "on (helper connected)" if bb["helper_connected"] is True else "on (helper disconnected)"
            else:
                papi = "off"
            print(
                "BlueBubbles  up (server %s on macOS %s, proxy %s, private API %s)"
                % (bb["_raw_version"], bb["_raw_os_version"], bb["_raw_proxy"], papi)
            )
            if bb["signed_in"]:
                print("iMessage     signed in as %s" % bb["_raw_account"])
            else:
                print("iMessage     not signed in (run ./signin.sh)")
    else:
        print("BlueBubbles  not answering on %s:%s" % (cfg["local_addr"], cfg["bb_port"]))

    print("client URL   %s (password: %s)" % (cfg["client_url"], cfg["bb_pw_path"]))
    if vm["running"]:
        if vnc["enabled"] is True:
            print(
                "VNC          on %s:%s (password: %s; disable with ./vm.sh vnc off)"
                % (vnc["_host"], vnc["_service"], cfg["vnc_pw_path"])
            )
        else:
            print("VNC          off (enable with ./vm.sh vnc on)")
    else:
        print(
            "VNC          %s:%s (mode: %s, password: %s)"
            % (cfg["bind_addr"], cfg["vnc_port"], cfg["vnc_mode"], cfg["vnc_pw_path"])
        )


def render_json(vm, disk, svc, bb, vnc, exit_code):
    payload = {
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
    print(json.dumps(payload, allow_nan=False))


def main(argv):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--json", dest="as_json", action="store_true")
    opts = parser.parse_args(argv[1:])

    env = os.environ
    try:
        sample_s = max(0.0, float(env.get("STATUS_CPU_SAMPLE_S", "0.5")))
        if not math.isfinite(sample_s):
            sample_s = 0.5
        sample_s = min(sample_s, 10.0)
    except ValueError:
        sample_s = 0.5

    try:
        bb_timeout_s = float(env.get("STATUS_BB_TIMEOUT_S", "5"))
        if not math.isfinite(bb_timeout_s) or bb_timeout_s <= 0.0:
            bb_timeout_s = 5.0
        bb_timeout_s = min(bb_timeout_s, 30.0)
    except ValueError:
        bb_timeout_s = 5.0

    secrets = env["SECRETS"]
    cfg = {
        "vm_name": env["VM_NAME"],
        "vmd": env["VMD"],
        "secrets": secrets,
        "bb_pw_path": os.path.join(secrets, "bluebubbles-password"),
        "vnc_pw_path": os.path.join(secrets, "vnc-password"),
        "qmp_sock": env["QMP_SOCK"],
        "pidfile": env["PIDFILE"],
        "bind_addr": env["BIND_ADDR"],
        "local_addr": env["LOCAL_ADDR"],
        "bb_port": env["BB_PORT"],
        "vnc_port": env["VNC_PORT"],
        "vnc_mode": env["VNC_MODE"],
        "client_url": env["CLIENT_URL"],
    }

    vm = probe_vm(cfg["pidfile"], cfg["vm_name"], opts.fast, sample_s)
    disk = probe_disk(cfg["vmd"])
    svc = probe_service(cfg["vm_name"])
    bb = probe_bluebubbles(cfg["bb_pw_path"], cfg["local_addr"], cfg["bb_port"], timeout=bb_timeout_s)
    vnc = probe_vnc(vm["running"], cfg["qmp_sock"]) if (opts.as_json or bb["installed"]) else {"enabled": None}
    exit_code = compute_exit_code(vm, bb)

    if opts.as_json:
        render_json(vm, disk, svc, bb, vnc, exit_code)
    else:
        render_text(cfg, vm, disk, svc, bb, vnc)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
