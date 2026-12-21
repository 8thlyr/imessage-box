#!/usr/bin/env python3
"""Offline community compatibility database for imessage-box (Python 3.8+ stdlib)."""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
MAX_REPORT_BYTES = 4096

CPU_VENDORS = ("intel", "amd", "other", "unknown")
RAM_BUCKETS = ("<4gb", "4-7gb", "8-15gb", "16-31gb", "32-63gb", "64gb+", "unknown")
DISK_BUSES = ("nvme", "sata", "unknown")
STATUSES = ("working", "failed")
STAGES = (
    "preflight",
    "download",
    "vm-build",
    "smoke-test",
    "macos-install",
    "provision",
    "firstboot",
    "snapshot",
    "service",
    "signin",
    "complete",
)
ROLLING_DISTROS = {
    "arch",
    "cachyos",
    "endeavouros",
    "gentoo",
    "manjaro",
    "opensuse-tumbleweed",
    "void",
}
REQUIRED_KEYS = frozenset({
    "schema_version",
    "date",
    "cpu_vendor",
    "cpu_model",
    "distro",
    "distro_version",
    "kernel",
    "qemu_version",
    "ram_bucket",
    "disk_bus",
    "nested",
    "status",
    "stage",
    "source",
})

RE_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
RE_CPU_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,79}$")
RE_DISTRO = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
RE_DISTRO_VER = re.compile(r"^(rolling|unknown|[0-9]{1,4}(\.[0-9]{1,4}){0,2})$")
RE_VER_NUM = re.compile(r"^(unknown|[0-9]{1,2}\.[0-9]{1,3}(\.[0-9]{1,4})?)$")
RE_SOURCE = re.compile(r"^(REPORT\.md(#[a-z0-9-]+)?|README\.md(#[a-z0-9-]+)?|community-pr)$")

RE_IPV4 = re.compile(r"(?<![A-Za-z0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![A-Za-z0-9])")
RE_UUID = re.compile(
    r"(?<![A-Za-z0-9])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![A-Za-z0-9])"
)
RE_LONG_HEX = re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{12,}(?![A-Za-z0-9])")
RE_APPLE_SERIAL = re.compile(r"(?<![A-Za-z0-9])C02[A-Z0-9]{8,}(?![A-Za-z0-9])")
RE_MAC = re.compile(r"(?<![A-Za-z0-9])(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}(?![A-Za-z0-9])")
RE_SENSITIVE_TOKEN = re.compile(r"[/\\@:=]")


def _has_sensitive_pattern(text: str) -> bool:
    return bool(
        RE_IPV4.search(text)
        or RE_UUID.search(text)
        or RE_LONG_HEX.search(text)
        or RE_APPLE_SERIAL.search(text)
        or RE_MAC.search(text)
    )


def sanitize_cpu_model(raw: Optional[str]) -> str:
    if not raw or not isinstance(raw, str):
        return "unknown"
    text = re.sub(r"[^\x20-\x7e]+", " ", raw)
    text = re.sub(r"\((?:R|TM|C)\)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"@\s*[0-9]+(?:\.[0-9]+)?\s*[GM]Hz\b", " ", text, flags=re.IGNORECASE)
    tokens = []
    for tok in text.split():
        if tok.upper() == "CPU":
            continue
        if RE_SENSITIVE_TOKEN.search(tok) or _has_sensitive_pattern(tok):
            continue
        cleaned = re.sub(r"[^A-Za-z0-9._+-]+", "", tok)
        if cleaned and not _has_sensitive_pattern(cleaned):
            tokens.append(cleaned)
    out = " ".join(tokens).strip(" ._-+")[:80].strip()
    if not out or not RE_CPU_MODEL.match(out) or _has_sensitive_pattern(out):
        return "unknown"
    return out


def detect_cpu_vendor(vendor_id: Optional[str], model: Optional[str]) -> str:
    v = (vendor_id or "").strip().lower()
    m = (model or "").strip().lower()
    if "genuineintel" in v or "intel" in m:
        return "intel"
    if "authenticamd" in v or "amd" in m:
        return "amd"
    if v or (m and m != "unknown"):
        return "other"
    return "unknown"


def sanitize_distro(raw: Optional[str]) -> str:
    if not raw or not isinstance(raw, str):
        return "unknown"
    val = raw.strip().strip('"').strip("'").lower()
    if not val or RE_SENSITIVE_TOKEN.search(val) or _has_sensitive_pattern(val):
        return "unknown"
    val = re.sub(r"[^a-z0-9._-]+", "-", val).strip("._-")[:32]
    if not val or not RE_DISTRO.match(val) or _has_sensitive_pattern(val):
        return "unknown"
    return val


def sanitize_distro_version(raw: Optional[str], distro: str) -> str:
    val = (raw or "").strip().strip('"').strip("'") if isinstance(raw, str) else ""
    if val.lower() == "rolling":
        return "rolling"
    m = re.match(r"^([0-9]{1,4}(?:\.[0-9]{1,4}){0,2})(?:$|[^0-9.])", val)
    if m:
        return m.group(1)
    if distro in ROLLING_DISTROS:
        return "rolling"
    return "unknown"


def sanitize_kernel(raw: Optional[str]) -> str:
    if not raw or not isinstance(raw, str):
        return "unknown"
    m = re.match(r"^\s*([0-9]{1,2}\.[0-9]{1,3}(?:\.[0-9]{1,4})?)(?:$|[^0-9.])", raw)
    return m.group(1) if m else "unknown"


def sanitize_qemu_version(raw: Optional[str]) -> str:
    if not raw or not isinstance(raw, str):
        return "unknown"
    m = re.search(r"version\s+([0-9]{1,2}\.[0-9]{1,3}(?:\.[0-9]{1,4})?)(?:$|[^0-9.])", raw)
    if not m:
        m = re.match(r"^\s*([0-9]{1,2}\.[0-9]{1,3}(?:\.[0-9]{1,4})?)(?:$|[^0-9.])", raw)
    return m.group(1) if m else "unknown"


def ram_kb_to_bucket(mem_total_kb: Optional[int]) -> str:
    if mem_total_kb is None or mem_total_kb <= 0:
        return "unknown"
    gib = mem_total_kb / 1048576.0
    if gib < 3.5:
        return "<4gb"
    if gib < 7.2:
        return "4-7gb"
    if gib < 14.5:
        return "8-15gb"
    if gib < 29.0:
        return "16-31gb"
    if gib < 58.0:
        return "32-63gb"
    return "64gb+"


def sanitize_disk_bus(raw: Optional[str]) -> str:
    val = (raw or "").strip().lower() if isinstance(raw, str) else ""
    return val if val in ("nvme", "sata") else "unknown"


def parse_nested_arg(raw: Optional[str]) -> Optional[bool]:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in ("true", "yes", "1"):
        return True
    if val in ("false", "no", "0", "none", "bare-metal"):
        return False
    if val in ("unknown", "null", ""):
        return None
    raise ValueError("invalid --nested value: %s (expected true, false, or unknown)" % raw)


def sanitize_nested(virt_out: Optional[str], has_hypervisor: Optional[bool]) -> Optional[bool]:
    if virt_out is not None:
        val = virt_out.strip().lower()
        if val in ("none", "false", "no", "0", "bare-metal"):
            return False
        if val and val not in ("unknown", "null"):
            return True
    if has_hypervisor is not None:
        return bool(has_hypervisor)
    return None


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _parse_cpuinfo(text: Optional[str]) -> Tuple[Optional[str], Optional[str], Optional[bool]]:
    if not text:
        return None, None, None
    vendor = model = None
    has_hv = None
    for line in text.splitlines():
        key, sep, val = line.partition(":")
        if not sep:
            continue
        k = key.strip().lower()
        v = val.strip()
        if k == "vendor_id" and vendor is None:
            vendor = v
        elif k == "model name" and model is None:
            model = v
        elif k == "flags" and has_hv is None:
            has_hv = "hypervisor" in v.split()
    return vendor, model, has_hv


def _parse_os_release(text: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not text:
        return None, None
    vals: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals.get("ID"), vals.get("VERSION_ID")


def _parse_meminfo_kb(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def infer_stage_from_state(state_dir: Optional[str], status: str) -> str:
    if not state_dir:
        return "complete" if status == "working" else "preflight"
    progress = os.path.join(state_dir, "progress")
    markers = (
        ("snapshot", "complete" if status == "working" else "service"),
        ("firstboot", "firstboot" if status == "working" else "snapshot"),
        ("provisioned", "provision" if status == "working" else "firstboot"),
        ("macos-installed", "macos-install" if status == "working" else "provision"),
        ("stage1-started", "macos-install"),
        ("vm-built", "vm-build" if status == "working" else "macos-install"),
    )
    for marker, stage in markers:
        if os.path.isfile(os.path.join(progress, marker)):
            return stage
    return "complete" if status == "working" else "preflight"


def probe_environment(probe_dir: Optional[str] = None) -> Dict[str, Any]:
    """Read host or fixture directory files cleanly (never touches network)."""
    if probe_dir is not None:
        if not os.path.isdir(probe_dir):
            raise ValueError("probe directory does not exist: %s" % probe_dir)
        cpu_txt = _read_text(os.path.join(probe_dir, "cpuinfo"))
        os_txt = _read_text(os.path.join(probe_dir, "os-release"))
        mem_txt = _read_text(os.path.join(probe_dir, "meminfo"))
        kern_txt = _read_text(os.path.join(probe_dir, "kernel"))
        qemu_txt = _read_text(os.path.join(probe_dir, "qemu-version"))
        virt_txt = _read_text(os.path.join(probe_dir, "virt"))
    else:
        cpu_txt = _read_text("/proc/cpuinfo")
        os_txt = _read_text("/etc/os-release")
        mem_txt = _read_text("/proc/meminfo")
        try:
            kern_txt = os.uname().release
        except AttributeError:
            kern_txt = None
        qemu_txt = None
        try:
            p = subprocess.run(
                ["qemu-system-x86_64", "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=5,
                check=False,
            )
            if p.returncode == 0:
                qemu_txt = p.stdout.splitlines()[0] if p.stdout else None
        except (OSError, subprocess.SubprocessError):
            qemu_txt = None
        virt_txt = None
        try:
            p = subprocess.run(
                ["systemd-detect-virt", "--vm"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
                check=False,
            )
            if p.stdout.strip():
                virt_txt = p.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            virt_txt = None

    vendor_id, model_raw, has_hv = _parse_cpuinfo(cpu_txt)
    distro_raw, ver_raw = _parse_os_release(os_txt)
    mem_kb = _parse_meminfo_kb(mem_txt)
    cpu_model = sanitize_cpu_model(model_raw)
    distro = sanitize_distro(distro_raw)
    return {
        "cpu_vendor": detect_cpu_vendor(vendor_id, cpu_model),
        "cpu_model": cpu_model,
        "distro": distro,
        "distro_version": sanitize_distro_version(ver_raw, distro),
        "kernel": sanitize_kernel(kern_txt),
        "qemu_version": sanitize_qemu_version(qemu_txt),
        "ram_bucket": ram_kb_to_bucket(mem_kb),
        "nested": sanitize_nested(virt_txt, has_hv),
    }


def collect_report(
    status: str,
    stage: Optional[str] = None,
    disk_bus: Optional[str] = None,
    nested_override: Optional[str] = None,
    probe_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    report_date: Optional[str] = None,
) -> Dict[str, Any]:
    if status not in STATUSES:
        raise ValueError("status must be 'working' or 'failed'")
    env = probe_environment(probe_dir=probe_dir)
    resolved_stage = stage or infer_stage_from_state(state_dir, status)
    nested = env["nested"]
    if nested_override is not None:
        nested = parse_nested_arg(nested_override)
    date_str = report_date or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    report = {
        "schema_version": SCHEMA_VERSION,
        "date": date_str,
        "cpu_vendor": env["cpu_vendor"],
        "cpu_model": env["cpu_model"],
        "distro": env["distro"],
        "distro_version": env["distro_version"],
        "kernel": env["kernel"],
        "qemu_version": env["qemu_version"],
        "ram_bucket": env["ram_bucket"],
        "disk_bus": sanitize_disk_bus(disk_bus),
        "nested": nested,
        "status": status,
        "stage": resolved_stage,
        "source": "community-pr",
    }
    errs = validate_report(report)
    if errs:
        raise ValueError("; ".join(errs))
    return report


def validate_report(data: Any) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, dict):
        return ["report must be a JSON object"]

    keys = set(data.keys())
    extra = sorted(keys - REQUIRED_KEYS)
    missing = sorted(REQUIRED_KEYS - keys)
    if extra:
        errors.append("disallowed field(s): " + ", ".join(extra))
    if missing:
        errors.append("missing required field(s): " + ", ".join(missing))
    if errors:
        return errors

    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        errors.append("schema_version must be integer %d" % SCHEMA_VERSION)

    date_val = data["date"]
    if type(date_val) is not str or not RE_DATE.match(date_val):
        errors.append("date must be YYYY-MM-DD")
    else:
        try:
            datetime.date.fromisoformat(date_val)
        except ValueError:
            errors.append("date is not a valid calendar date: %s" % date_val)

    if data["cpu_vendor"] not in CPU_VENDORS:
        errors.append("cpu_vendor must be one of: " + ", ".join(CPU_VENDORS))

    cpu = data["cpu_model"]
    if type(cpu) is not str or not RE_CPU_MODEL.match(cpu) or _has_sensitive_pattern(cpu):
        errors.append("cpu_model is invalid or contains disallowed characters/identifiers")

    distro = data["distro"]
    if type(distro) is not str or not RE_DISTRO.match(distro) or _has_sensitive_pattern(distro):
        errors.append("distro is invalid or contains disallowed characters/identifiers")

    dver = data["distro_version"]
    if type(dver) is not str or not RE_DISTRO_VER.match(dver):
        errors.append("distro_version must be numeric (e.g. 24.04), 'rolling', or 'unknown'")

    kern = data["kernel"]
    if type(kern) is not str or not RE_VER_NUM.match(kern):
        errors.append("kernel must be numeric X.Y[.Z] or 'unknown'")

    qver = data["qemu_version"]
    if type(qver) is not str or not RE_VER_NUM.match(qver):
        errors.append("qemu_version must be numeric X.Y[.Z] or 'unknown'")

    if data["ram_bucket"] not in RAM_BUCKETS:
        errors.append("ram_bucket must be one of: " + ", ".join(RAM_BUCKETS))

    if data["disk_bus"] not in DISK_BUSES:
        errors.append("disk_bus must be one of: " + ", ".join(DISK_BUSES))

    nested = data["nested"]
    if nested is not None and type(nested) is not bool:
        errors.append("nested must be true, false, or null")

    if data["status"] not in STATUSES:
        errors.append("status must be one of: " + ", ".join(STATUSES))

    if data["stage"] not in STAGES:
        errors.append("stage must be one of: " + ", ".join(STAGES))

    if data["status"] == "failed" and data["stage"] == "complete":
        errors.append("failed report cannot have stage 'complete'")

    src = data["source"]
    if type(src) is not str or not RE_SOURCE.match(src):
        errors.append("source must be REPORT.md[#section], README.md[#section], or community-pr")

    return errors


def _no_dup_pairs(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate JSON key: %s" % k)
        out[k] = v
    return out


def load_json_strict(path: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    try:
        if path == "-":
            raw = sys.stdin.buffer.read(MAX_REPORT_BYTES + 1)
        else:
            st = os.stat(path)
            if not stat.S_ISREG(st.st_mode):
                return None, ["not a regular file"]
            if st.st_size > MAX_REPORT_BYTES:
                return None, ["file exceeds %d bytes" % MAX_REPORT_BYTES]
            with open(path, "rb") as f:
                raw = f.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            return None, ["input exceeds %d bytes" % MAX_REPORT_BYTES]
        text = raw.decode("utf-8")
        data = json.loads(text, object_pairs_hook=_no_dup_pairs)
    except OSError as exc:
        return None, ["cannot read file: %s" % exc.strerror]
    except UnicodeDecodeError:
        return None, ["invalid UTF-8"]
    except (json.JSONDecodeError, ValueError) as exc:
        return None, ["invalid JSON: %s" % exc]
    errs = validate_report(data)
    if errs:
        return None, errs
    return data, []


def report_fingerprint(report: Dict[str, Any]) -> str:
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def format_report_json(report: Dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def canonical_filename(report: Dict[str, Any]) -> str:
    cpu_slug = re.sub(r"[^a-z0-9]+", "-", report["cpu_model"].lower()).strip("-")[:32] or "unknown"
    distro_slug = re.sub(r"[^a-z0-9]+", "-", report["distro"].lower()).strip("-")[:16] or "unknown"
    short_hash = report_fingerprint(report)[:8]
    return "%s-%s-%s-%s-%s.json" % (
        report["date"],
        distro_slug,
        cpu_slug,
        report["disk_bus"],
        short_hash,
    )


def load_database(reports_dir: str) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[Tuple[str, List[str]]]]:
    valid: List[Tuple[str, Dict[str, Any]]] = []
    invalid: List[Tuple[str, List[str]]] = []
    if not os.path.isdir(reports_dir):
        return valid, [(reports_dir, ["reports directory does not exist"])]
    entries = sorted(f for f in os.listdir(reports_dir) if f.endswith(".json"))
    for name in entries:
        full = os.path.join(reports_dir, name)
        if not os.path.isfile(full):
            continue
        rep, errs = load_json_strict(full)
        if errs or rep is None:
            invalid.append((full, errs))
        else:
            valid.append((name, rep))
    return valid, invalid


def filter_reports(
    items: Sequence[Tuple[str, Dict[str, Any]]],
    search: Optional[str] = None,
    vendor: Optional[str] = None,
    cpu: Optional[str] = None,
    distro: Optional[str] = None,
    status: Optional[str] = None,
    stage: Optional[str] = None,
    disk_bus: Optional[str] = None,
    nested: Optional[str] = None,
    ram_bucket: Optional[str] = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    nested_want: Any = ...
    if nested is not None:
        nested_want = parse_nested_arg(nested)
    out = []
    q = search.lower().strip() if search else None
    cpu_q = cpu.lower().strip() if cpu else None
    distro_q = distro.lower().strip() if distro else None
    for name, r in items:
        if vendor and r["cpu_vendor"] != vendor.lower():
            continue
        if cpu_q and cpu_q not in r["cpu_model"].lower():
            continue
        if distro_q and distro_q != r["distro"].lower() and not r["distro"].lower().startswith(distro_q):
            continue
        if status and r["status"] != status.lower():
            continue
        if stage and r["stage"] != stage.lower():
            continue
        if disk_bus and r["disk_bus"] != disk_bus.lower():
            continue
        if ram_bucket and r["ram_bucket"] != ram_bucket.lower():
            continue
        if nested_want is not ... and r["nested"] is not nested_want:
            continue
        if q:
            hay = " ".join([
                r["date"],
                r["cpu_vendor"],
                r["cpu_model"],
                r["distro"],
                r["distro_version"],
                r["kernel"],
                r["qemu_version"],
                r["ram_bucket"],
                r["disk_bus"],
                "nested" if r["nested"] is True else ("bare-metal" if r["nested"] is False else "unknown"),
                r["status"],
                r["stage"],
                r["source"],
            ]).lower()
            if q not in hay:
                continue
        out.append((name, r))
    out.sort(key=lambda pair: (pair[1]["date"], pair[0]), reverse=True)
    return out


def _nested_str(val: Optional[bool]) -> str:
    if val is True:
        return "yes"
    if val is False:
        return "no"
    return "unknown"


def render_table(items: Sequence[Tuple[str, Dict[str, Any]]]) -> str:
    headers = ("DATE", "STATUS", "STAGE", "DISTRO", "CPU", "QEMU", "RAM", "BUS", "NESTED", "SOURCE")
    rows = []
    for _, r in items:
        distro_col = r["distro"] if r["distro_version"] == "unknown" else "%s %s" % (r["distro"], r["distro_version"])
        rows.append((
            r["date"],
            r["status"],
            r["stage"],
            distro_col,
            r["cpu_model"],
            r["qemu_version"],
            r["ram_bucket"],
            r["disk_bus"],
            _nested_str(r["nested"]),
            r["source"],
        ))
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if len(cell) > widths[i]:
                widths[i] = len(cell)
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    working = sum(1 for _, r in items if r["status"] == "working")
    failed = len(items) - working
    lines.append("")
    lines.append("%d report(s) (%d working, %d failed)" % (len(items), working, failed))
    return "\n".join(lines)


def _atomic_write(path: str, content: str, mode: int = 0o644) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".compat-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_list(args: argparse.Namespace) -> int:
    valid, invalid = load_database(args.dir)
    if invalid:
        for path, errs in invalid:
            print("ERROR: invalid database entry %s: %s" % (path, "; ".join(errs)), file=sys.stderr)
        return 1
    try:
        matched = filter_reports(
            valid,
            search=args.search,
            vendor=args.vendor,
            cpu=args.cpu,
            distro=args.distro,
            status=args.status,
            stage=args.stage,
            disk_bus=args.disk_bus,
            nested=args.nested,
            ram_bucket=args.ram_bucket,
        )
    except ValueError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([r for _, r in matched], indent=2, sort_keys=True))
    else:
        print(render_table(matched))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    try:
        report = collect_report(
            status=args.status,
            stage=args.stage,
            disk_bus=args.disk_bus,
            nested_override=args.nested,
            probe_dir=args.probe_dir,
            state_dir=args.state_dir,
            report_date=args.date,
        )
    except ValueError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2

    payload = format_report_json(report)
    default_output = args.default_output or os.path.join(args.state_dir, "compat-report.json")
    want_write = bool(args.write or args.output is not None) and not args.preview
    if not want_write:
        print(
            "Preview of anonymized compatibility report (offline only; nothing written or sent):",
            file=sys.stderr,
        )
        sys.stdout.write(payload)
        if not args.preview:
            print(
                "To save this file locally, re-run with --write --yes (writes to %s) or --output FILE --yes."
                % default_output,
                file=sys.stderr,
            )
        return 0

    if args.output is not None:
        if not args.output or args.output == "-":
            print("ERROR: --output requires a non-empty file path, not '-'", file=sys.stderr)
            return 2
        if args.output.endswith(os.sep) or (os.altsep and args.output.endswith(os.altsep)):
            print("ERROR: output path must be a file, not a directory: %s" % args.output, file=sys.stderr)
            return 2

    raw_dest = args.output if args.output is not None else default_output
    if os.path.lexists(raw_dest):
        st = os.lstat(raw_dest)
        if stat.S_ISLNK(st.st_mode):
            print("ERROR: refusing to write report through symlink: %s" % raw_dest, file=sys.stderr)
            return 2
        if stat.S_ISDIR(st.st_mode):
            print("ERROR: output path is a directory: %s" % raw_dest, file=sys.stderr)
            return 2
        if not stat.S_ISREG(st.st_mode):
            print("ERROR: refusing to write report to non-regular file: %s" % raw_dest, file=sys.stderr)
            return 2

    dest = os.path.abspath(raw_dest)
    dest_real = os.path.realpath(dest)
    reports_real = os.path.realpath(args.reports_dir)
    if os.path.commonpath([dest_real, reports_real]) == reports_real:
        print(
            "ERROR: collect refuses to write directly into %s; save outside the repo or in STATE_DIR, then use './compat.sh import'"
            % reports_real,
            file=sys.stderr,
        )
        return 2

    print("Anonymized compatibility report preview (offline only; never auto-submitted):", file=sys.stderr)
    sys.stderr.write(payload)
    if not args.yes:
        if not sys.stdin.isatty():
            print("ERROR: explicit opt-in required; re-run with --yes to write %s" % dest, file=sys.stderr)
            return 2
        try:
            ans = input("Write this anonymized report to %s? [y/N] " % dest).strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("Aborted; nothing written.", file=sys.stderr)
            return 1

    state_abs = os.path.abspath(args.state_dir)
    state_real = os.path.realpath(state_abs)
    if os.path.commonpath([dest_real, state_real]) == state_real:
        if os.geteuid() == 0 and os.getenv("ALLOW_ROOT") != "1":
            print("Run compat.sh collect as your normal user.", file=sys.stderr)
            return 1
        os.makedirs(state_abs, mode=0o700, exist_ok=True)
        with open(os.path.join(state_abs, "install.lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("The installer is busy. Try again later.", file=sys.stderr)
                return 1
            _atomic_write(dest, payload, mode=0o600)
    else:
        _atomic_write(dest, payload, mode=0o600)
    print("Wrote anonymized report to %s" % dest)
    print("Validate offline: ./compat.sh validate %s" % dest, file=sys.stderr)
    print("To submit via PR: ./compat.sh import %s (in a fork branch)" % dest, file=sys.stderr)
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    targets = args.paths or [args.dir]
    checked = 0
    failed = 0
    seen_fps: Dict[str, str] = {}

    def check_file(path: str) -> None:
        nonlocal checked, failed
        checked += 1
        rep, errs = load_json_strict(path)
        if errs or rep is None:
            failed += 1
            print("FAIL %s: %s" % (path, "; ".join(errs)), file=sys.stderr)
            return
        fp = report_fingerprint(rep)
        if path != "-" and fp in seen_fps:
            if os.path.realpath(path) != os.path.realpath(seen_fps[fp]):
                failed += 1
                print("FAIL %s: duplicate of %s" % (path, seen_fps[fp]), file=sys.stderr)
                return
        seen_fps[fp] = path
        if args.verbose:
            print("OK   %s" % path)

    for target in targets:
        if target == "-":
            check_file("-")
        elif os.path.isdir(target):
            entries = sorted(os.listdir(target))
            json_files = [f for f in entries if f.endswith(".json")]
            if not json_files:
                failed += 1
                print("FAIL %s: no .json report files found" % target, file=sys.stderr)
                continue
            for name in json_files:
                check_file(os.path.join(target, name))
        else:
            check_file(target)

    if failed:
        print("Validation failed: %d error(s) across %d file(s)" % (failed, checked), file=sys.stderr)
        return 1
    print("OK: %d report(s) valid" % checked)
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    rep, errs = load_json_strict(args.file)
    if errs or rep is None:
        print("FAIL %s: %s" % (args.file, "; ".join(errs)), file=sys.stderr)
        return 1

    if os.path.exists(args.dir) and not os.path.isdir(args.dir):
        print("ERROR: destination is not a directory: %s" % args.dir, file=sys.stderr)
        return 1

    fp = report_fingerprint(rep)
    dest_name = canonical_filename(rep)
    dest_path = os.path.join(args.dir, dest_name)
    payload = format_report_json(rep)

    def _check_existing() -> Optional[int]:
        existing_valid, existing_invalid = load_database(args.dir) if os.path.exists(args.dir) else ([], [])
        if existing_invalid:
            for path, ierrs in existing_invalid:
                print("ERROR: existing invalid entry %s: %s" % (path, "; ".join(ierrs)), file=sys.stderr)
            return 1
        for name, item in existing_valid:
            if report_fingerprint(item) == fp:
                print("Already present in %s as %s (exact duplicate skipped)" % (args.dir, name))
                return 0
        return None

    if args.dry_run:
        early = _check_existing()
        if early is not None:
            return early
        print("[dry-run] would import to %s" % dest_path)
        sys.stdout.write(payload)
        return 0

    os.makedirs(args.dir, exist_ok=True)
    dir_fd = os.open(args.dir, os.O_RDONLY)
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        early = _check_existing()
        if early is not None:
            return early
        _atomic_write(dest_path, payload, mode=0o644)
    finally:
        os.close(dir_fd)

    print("Imported %s" % dest_path)
    return 0


def build_parser(default_reports_dir: str, default_state_dir: str, default_disk_bus: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="compat.sh", add_help=True)
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", aliases=["search"], help="List and filter compatibility reports")
    pl.add_argument("--dir", default=default_reports_dir, help="Reports directory")
    pl.add_argument("-q", "--search", help="Case-insensitive substring search across all fields")
    pl.add_argument("--vendor", choices=CPU_VENDORS, help="Filter by CPU vendor")
    pl.add_argument("--cpu", help="Filter by CPU model substring")
    pl.add_argument("--distro", help="Filter by distro slug")
    pl.add_argument("--status", choices=STATUSES, help="Filter by working/failed")
    pl.add_argument("--stage", choices=STAGES, help="Filter by lifecycle stage")
    pl.add_argument("--disk-bus", choices=DISK_BUSES, help="Filter by disk bus")
    pl.add_argument("--nested", help="Filter by nested virt (true|false|unknown)")
    pl.add_argument("--ram-bucket", choices=RAM_BUCKETS, help="Filter by host RAM bucket")
    pl.add_argument("--json", action="store_true", help="Output JSON array")
    pl.set_defaults(func=cmd_list)

    pc = sub.add_parser("collect", help="Build and preview an explicit opt-in anonymized report (offline)")
    pc.add_argument("--status", required=True, choices=STATUSES, help="Outcome: working or failed")
    pc.add_argument("--stage", choices=STAGES, help="Stage reached or failed at")
    pc.add_argument("--disk-bus", default=default_disk_bus, help="Disk bus (default from box.conf)")
    pc.add_argument("--nested", help="Override nested virt detection (true|false|unknown)")
    pc.add_argument("--date", help="Override report date (YYYY-MM-DD)")
    pc.add_argument("--probe-dir", help="Read host probe fixtures from directory instead of live host")
    pc.add_argument("--state-dir", default=default_state_dir, help="State dir for stage inference")
    pc.add_argument("--reports-dir", default=default_reports_dir, help=argparse.SUPPRESS)
    pc.add_argument("--default-output", default=None, help=argparse.SUPPRESS)
    pc.add_argument("--preview", action="store_true", help="Print anonymized JSON preview only (write nothing)")
    pc.add_argument("--write", action="store_true", help="Save anonymized report to STATE_DIR/compat-report.json")
    pc.add_argument("--output", help="Save anonymized report to an explicit file path")
    pc.add_argument("--yes", action="store_true", help="Confirm opt-in without interactive prompt")
    pc.set_defaults(func=cmd_collect)

    pv = sub.add_parser("validate", help="Validate report JSON file(s) or directory offline")
    pv.add_argument("paths", nargs="*", help="Files, directories, or '-' for stdin (default: compatibility/reports)")
    pv.add_argument("--dir", default=default_reports_dir, help="Default reports directory")
    pv.add_argument("-v", "--verbose", action="store_true", help="Print OK line per valid file")
    pv.set_defaults(func=cmd_validate)

    pi = sub.add_parser("import", help="Validate and import a community report into compatibility/reports/")
    pi.add_argument("file", help="Path to a validated JSON report (or '-' for stdin)")
    pi.add_argument("--dir", default=default_reports_dir, help="Destination reports directory")
    pi.add_argument("--dry-run", action="store_true", help="Validate and show target path without writing")
    pi.set_defaults(func=cmd_import)

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    default_reports = os.environ.get("COMPAT_REPORTS_DIR") or os.path.join(repo, "compatibility", "reports")
    default_state = os.environ.get("STATE_DIR") or os.path.join(repo, "state")
    default_bus = os.environ.get("DISK_BUS") or "nvme"
    parser = build_parser(default_reports, default_state, default_bus)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except OSError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
