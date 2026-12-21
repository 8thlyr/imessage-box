#!/usr/bin/env bash
# Show a QR code to pair the BlueBubbles mobile app with this box.
# Payload matches BlueBubbles server/client JSON array: ["<password>","<server_url>"].
#   ./pair.sh                    display QR code in an interactive terminal
#   ./pair.sh --url URL          override the advertised server URL
#   ./pair.sh --output PATH      write a private (0600) QR PNG instead of terminal output
#   ./pair.sh -h, --help         show this help
set -euo pipefail

SCRIPT_PATH="${BASH_SOURCE[0]}"
if [[ -L "$SCRIPT_PATH" ]]; then SCRIPT_PATH="$(realpath "$SCRIPT_PATH")"; fi
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"

case "${1:-}" in
  -h|--help)
    sed -n '2,7p' "$SCRIPT_PATH"
    exit 0 ;;
esac

# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

URL_SET=0
URL_OVERRIDE=""
OUTPUT_SET=0
OUTPUT_PATH=""

while (( $# )); do
  case "$1" in
    --url)
      (( $# >= 2 )) || die "--url requires a value"
      URL_SET=1; URL_OVERRIDE="$2"; shift ;;
    --url=*)
      URL_SET=1; URL_OVERRIDE="${1#--url=}" ;;
    --output|-o)
      (( $# >= 2 )) || die "$1 requires a file path"
      OUTPUT_SET=1; OUTPUT_PATH="$2"; shift ;;
    --output=*)
      OUTPUT_SET=1; OUTPUT_PATH="${1#--output=}" ;;
    -h|--help)
      sed -n '2,7p' "$SCRIPT_PATH"
      exit 0 ;;
    *)
      die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

if (( URL_SET )) && [[ -z "$URL_OVERRIDE" ]]; then
  die "--url requires a non-empty http:// or https:// URL"
fi
if (( OUTPUT_SET )); then
  [[ -n "$OUTPUT_PATH" ]] || die "--output requires a non-empty file path"
  [[ "$OUTPUT_PATH" != "-" ]] || die "--output requires a file path, not '-'"
fi

TARGET_URL="${URL_OVERRIDE:-$(server_url)}"
PW_FILE="$SECRETS/bluebubbles-password"
IS_TTY=0
if [[ -t 0 && -t 1 ]]; then
  IS_TTY=1
fi

python3 - "$TARGET_URL" "$PW_FILE" "$OUTPUT_PATH" "$IS_TTY" "$BOX_CONF" <<'PY'
import ipaddress
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import urllib.parse


def fail(msg):
    sys.stderr.write("ERROR: " + msg + "\n")
    sys.exit(1)


def unreachable_reason(host):
    bare = host.strip().split("%", 1)[0]
    ip = None
    try:
        ip = ipaddress.ip_address(bare)
    except ValueError:
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(bare))
        except OSError:
            ip = None
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback:
            return "loopback"
        if ip.is_unspecified:
            return "wildcard"
        return None
    norm = bare.rstrip(".").lower()
    if norm in ("localhost", "ip6-localhost", "ip6-loopback") or norm.endswith(".localhost"):
        return "loopback"
    if norm in ("*", "0.0.0.0"):
        return "wildcard"
    return None


def validate_url(raw_url, box_conf):
    if not raw_url:
        fail("server URL is empty")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        fail("server URL must not contain whitespace or control characters")
    if '"' in raw_url:
        fail("server URL must not contain quotes")
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        fail("invalid server URL: %s" % raw_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        fail("server URL must start with http:// or https:// (got: %s)" % raw_url)
    if parsed.username is not None or parsed.password is not None:
        fail("server URL must not include embedded credentials")
    if parsed.query or parsed.fragment or "?" in raw_url or "#" in raw_url:
        fail("server URL must not include a query string or fragment")
    try:
        port = parsed.port
    except ValueError:
        fail("server URL has an invalid port: %s" % raw_url)
    if parsed.netloc.endswith(":"):
        fail("server URL has an empty port: %s" % raw_url)
    if port is not None and not (1 <= port <= 65535):
        fail("server URL port must be between 1 and 65535: %s" % raw_url)
    host = parsed.hostname
    if not host:
        fail("server URL is missing a hostname: %s" % raw_url)
    if parsed.netloc.startswith("["):
        try:
            ipaddress.IPv6Address(host.split("%", 1)[0])
        except ValueError:
            fail("server URL has an invalid IPv6 address: %s" % raw_url)
    reason = unreachable_reason(host)
    if reason:
        fail(
            "refusing %s URL (%s): a phone cannot reach this host's %s address.\n"
            "  Pass a reachable URL: ./pair.sh --url https://your-box.tailnet.ts.net\n"
            "  Or set SERVER_URL / BIND_ADDR (e.g. Tailscale or LAN IP) in %s and run ./vm.sh apply-config\n"
            "  (or re-run ./install.sh --bind tailscale)."
            % (reason, raw_url, reason, box_conf)
        )
    path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, "", ""))


def validate_output_path(output_path):
    if output_path.endswith(os.sep) or (os.altsep and output_path.endswith(os.altsep)):
        fail("output path must be a file, not a directory: %s" % output_path)
    if os.path.lexists(output_path):
        st = os.lstat(output_path)
        if stat.S_ISLNK(st.st_mode):
            fail("refusing to write QR PNG through symlink: %s" % output_path)
        if stat.S_ISDIR(st.st_mode):
            fail("output path is a directory: %s" % output_path)
        if not stat.S_ISREG(st.st_mode):
            fail("refusing to write QR PNG to non-regular file: %s" % output_path)
        if st.st_uid != os.geteuid():
            fail("refusing to overwrite file not owned by current user: %s" % output_path)
    parent = os.path.dirname(os.path.abspath(output_path))
    if not os.path.isdir(parent):
        fail("output directory does not exist: %s" % parent)
    return parent


def read_password(pw_file):
    try:
        st = os.stat(pw_file)
    except FileNotFoundError:
        fail("BlueBubbles password not found at %s (run ./install.sh first)" % pw_file)
    except OSError as exc:
        fail("cannot read BlueBubbles password at %s: %s" % (pw_file, exc.strerror or exc))
    if not stat.S_ISREG(st.st_mode):
        fail("BlueBubbles password path is not a regular file: %s" % pw_file)
    if st.st_size > 65536:
        fail("BlueBubbles password file is unexpectedly large: %s" % pw_file)
    try:
        with open(pw_file, "r", encoding="utf-8") as fh:
            password = fh.read().rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        fail("cannot read BlueBubbles password at %s: %s" % (pw_file, getattr(exc, "strerror", None) or exc))
    if not password:
        fail("BlueBubbles password file is empty: %s" % pw_file)
    return password


def main():
    raw_url, pw_file, output_path, is_tty, box_conf = sys.argv[1:6]
    url = validate_url(raw_url, box_conf)

    parent = None
    if output_path:
        parent = validate_output_path(output_path)
    elif is_tty != "1":
        fail(
            "refusing to print pairing QR to a non-interactive terminal "
            "(it embeds your BlueBubbles password).\n"
            "  Run ./pair.sh interactively in a terminal, or pass --output PATH to write a private (0600) PNG."
        )

    password = read_password(pw_file)

    qrencode = shutil.which("qrencode")
    if not qrencode:
        fail(
            "qrencode is required to generate a pairing QR locally (no remote QR service is used).\n"
            "  Install it with your package manager (e.g. apt/pacman/dnf install qrencode).\n"
            "  Or enter settings manually in BlueBubbles: URL %s, password in %s"
            % (url, pw_file)
        )

    # Exact BlueBubbles client/server QR payload: JSON.stringify([password, serverURL])
    # Passed only via stdin pipe so the secret never appears in argv, env, or logs.
    payload = json.dumps([password, url], separators=(",", ":")).encode("utf-8")
    del password

    if output_path:
        res = subprocess.run(
            [qrencode, "-t", "PNG", "-l", "M", "-s", "8", "-m", "4", "-o", "-"],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        del payload
        if res.returncode != 0 or not res.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            fail("qrencode failed to generate PNG (exit %d)" % res.returncode)

        os.umask(0o077)
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".pair-qr-", suffix=".tmp", dir=parent)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(res.stdout)
                out.flush()
                os.fsync(out.fileno())
            if os.path.islink(output_path):
                fail("refusing to write QR PNG through symlink: %s" % output_path)
            os.replace(tmp_path, output_path)
            tmp_path = None
        except OSError as exc:
            fail("cannot write QR PNG to %s: %s" % (output_path, exc.strerror or exc))
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        sys.stdout.write("Wrote private (0600) BlueBubbles pairing QR for %s to %s\n" % (url, output_path))
        sys.stdout.write("Warning: this PNG contains your BlueBubbles password; delete it after scanning.\n")
        return

    res = subprocess.run(
        [qrencode, "-t", "ANSIUTF8", "-l", "M", "-m", "2"],
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    del payload
    if res.returncode != 0 or not res.stdout:
        fail("qrencode failed to render terminal QR (exit %d)" % res.returncode)

    sys.stderr.write("BlueBubbles pairing QR for %s\n" % url)
    sys.stderr.write("Scan in BlueBubbles (Server Connection -> Scan QR Code).\n")
    sys.stderr.write("Warning: this QR embeds your BlueBubbles password; clear your terminal when done.\n\n")
    sys.stderr.flush()
    sys.stdout.buffer.write(res.stdout)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
PY
