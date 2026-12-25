#!/usr/bin/env python3
"""Unit and mock-QMP tests for lib/boxctl.py (Python stdlib only)."""
import contextlib
import io
import json
import os
import plistlib
import socket
import sys
import tempfile
import threading
import unittest
import zlib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import boxctl  # noqa: E402


class TestBoxctlUnit(unittest.TestCase):
    def test_kcpassword_padding_and_xor(self):
        with tempfile.TemporaryDirectory() as d:
            pwf = os.path.join(d, "pw")
            out = os.path.join(d, "kcpassword")
            with open(pwf, "w") as f:
                f.write("secret\n")
            boxctl.kcpassword(pwf, out)
            with open(out, "rb") as f:
                data = f.read()
            self.assertEqual(len(data), 12)
            key = [0x7D, 0x89, 0x52, 0x23, 0xD2, 0xBC, 0xDD, 0xEA, 0xA3, 0xB9, 0x1F]
            dec = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
            self.assertTrue(dec.startswith(b"secret\x00"))

    def test_screenshot_pixels(self):
        with tempfile.TemporaryDirectory() as d:
            class Screen:
                def getpeername(self):
                    return os.path.join(d, "qmp.sock")

                def run(self, command, filename):
                    with open(filename, "wb") as f:
                        f.write(self.frame)

            q = Screen()
            q.s = q
            q.frame = b"P6\n9 2\n255\n"
            with self.assertRaises(RuntimeError):
                boxctl.screendump(q)
            # Whitespace in the first pixel must survive PPM parsing. Width 9
            # means two pixels in the first row contribute to the screen stats.
            rgb = bytes(range(10, 64))
            q.frame += rgb
            self.assertEqual(boxctl.screen_stats(q)[:2], (23, 2))
            out = os.path.join(d, "test.png")
            boxctl.write_png(out, *boxctl.screendump(q))
            with open(out, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
                compressed = bytearray()
                while True:
                    size = int.from_bytes(f.read(4), "big")
                    tag = f.read(4)
                    self.assertTrue(tag)
                    data = f.read(size)
                    self.assertEqual(int.from_bytes(f.read(4), "big"), zlib.crc32(tag + data))
                    if tag == b"IDAT":
                        compressed.extend(data)
                    if tag == b"IEND":
                        break
            self.assertEqual(zlib.decompress(compressed), b"\0" + rgb[:27] + b"\0" + rgb[27:])

    def test_opencore_patching(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src.plist")
            dst = os.path.join(d, "dst.plist")
            sec = os.path.join(d, "sec")
            os.mkdir(sec)
            for k, v in {
                "smbios-model": "iMacPro1,1",
                "smbios-serial": "C02TEST00001",
                "smbios-mlb": "C0200000000000001",
                "smbios-uuid": "11111111-2222-3333-4444-555555555555",
                "smbios-rom-mac": "52:54:00:11:22:33",
            }.items():
                with open(os.path.join(sec, k), "w") as f:
                    f.write(v + "\n")
            base = {
                "PlatformInfo": {"Generic": {}},
                "Kernel": {"Add": [{"BundlePath": "AppleMCEReporterDisabler.kext", "Enabled": False}]},
                "NVRAM": {"Add": {boxctl.NV_APPLE: {}}, "Delete": {}},
                "Misc": {"Boot": {}, "Security": {}},
            }
            with open(src, "wb") as f:
                plistlib.dump(base, f)

            boxctl.opencore(src, dst, "run", sec, "off")
            with open(dst, "rb") as f:
                out = plistlib.load(f)
            self.assertEqual(out["PlatformInfo"]["Generic"]["ROM"], bytes.fromhex("525400112233"))
            self.assertEqual(out["Kernel"]["Add"][0]["BundlePath"], "MCEReporterDisabler.kext")
            self.assertTrue(out["Kernel"]["Add"][0]["Enabled"])
            self.assertEqual(out["NVRAM"]["Add"][boxctl.NV_APPLE]["csr-active-config"], bytes.fromhex("EF0F0000"))
            self.assertEqual(out["Misc"]["Security"]["ScanPolicy"], boxctl.SCAN["run"])

            boxctl.opencore(src, dst, "recovery", sec, "on")
            with open(dst, "rb") as f:
                out2 = plistlib.load(f)
            self.assertEqual(out2["NVRAM"]["Add"][boxctl.NV_APPLE]["csr-active-config"], bytes.fromhex("00000000"))
            self.assertEqual(out2["Misc"]["Security"]["ScanPolicy"], boxctl.SCAN["recovery"])


class _MockQMP:
    """Minimal QMP server over a Unix socket so CLI tests need no qemu binary."""

    def __init__(self, path):
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(4)
        self.srv.settimeout(0.2)
        self.vnc = {"enabled": False, "host": "", "service": ""}
        self.password = None
        self.quit = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.quit:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                self._client(conn)

    def _client(self, conn):
        with conn.makefile("rwb") as f:
            f.write(b'{"QMP": {"version": {"qemu": {"major": 9, "minor": 0, "micro": 0}, '
                    b'"package": ""}, "capabilities": []}}\n')
            f.flush()
            while not self.quit:
                line = f.readline()
                if not line:
                    break
                req = json.loads(line)
                name, args = req.get("execute"), req.get("arguments", {})
                reply = {}
                if name == "query-vnc":
                    reply = dict(self.vnc)
                elif name == "display-update":
                    addrs = args.get("addresses", [])
                    if addrs:
                        self.vnc = {"enabled": True, "host": addrs[0]["host"],
                                    "service": addrs[0]["port"]}
                    else:
                        self.vnc = {"enabled": False, "host": "", "service": ""}
                elif name == "set_password":
                    self.password = args.get("password")
                elif name == "screendump":
                    with open(args["filename"], "wb") as out:
                        out.write(b"P6\n9 2\n255\n" + bytes(54))
                elif name == "quit":
                    self.quit = True
                elif name != "qmp_capabilities":
                    f.write((json.dumps({"error": {"class": "CommandNotFound",
                                                   "desc": name}}) + "\n").encode())
                    f.flush()
                    continue
                f.write((json.dumps({"return": reply}) + "\n").encode())
                f.flush()

    def close(self):
        self.quit = True
        try:
            self.srv.close()
        except OSError:
            pass
        self.thread.join(timeout=2)


class TestBoxctlQMP(unittest.TestCase):
    def test_ondemand_vnc_and_screendump(self):
        with tempfile.TemporaryDirectory() as d:
            sock = os.path.join(d, "qmp.sock")
            pwf = os.path.join(d, "vnc-pw")
            png = os.path.join(d, "shot.png")
            with open(pwf, "w") as f:
                f.write("AbCd1234\n")
            srv = _MockQMP(sock)
            try:
                def run_cli(*args):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(boxctl.main(["boxctl.py", *args]), 0)
                    return out.getvalue().strip()

                self.assertEqual(run_cli("vnc-status", sock), "off")

                # Screenshot works while VNC is off
                run_cli("shot", sock, png)
                with open(png, "rb") as f:
                    self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

                run_cli("vnc-on", sock, "127.0.0.1", "5901", pwf)
                self.assertEqual(run_cli("vnc-status", sock), "on 127.0.0.1:5901")
                self.assertEqual(srv.password, "AbCd1234")

                run_cli("vnc-off", sock)
                self.assertEqual(run_cli("vnc-status", sock), "off")

                run_cli("quit", sock)
            finally:
                srv.close()


if __name__ == "__main__":
    unittest.main()
